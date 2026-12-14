"""`keystone mcp fetch-pack`: download the query pack from the `site-data` release (ADR-095).

github.com's robots.txt disallows `/*/*/download/*`, so the files are fetched through the REST
API (`/repos/{repo}/releases/tags/site-data`, then each asset with `Accept:
application/octet-stream`, which redirects to a signed githubusercontent.com URL). Every hop
goes through the polite client (policy.yml limits, robots checked per host). The manifest is
read first; a table whose local copy already has the manifest's SHA-256 is not downloaded
again. The pack is assembled in a staging directory and moved into place only when every file
matches the manifest, so a failed fetch never leaves a mixed pack.
"""

import asyncio
import hashlib
import os
import shutil
from pathlib import Path
from typing import Any

from keystone import jsonio
from keystone.fetch.client import FetchError, PoliteClient
from keystone.policy import Policy, load_policy

API = "https://api.github.com"
REPO = "azzammasood/keystone-pipeline"
TAG = "site-data"
MANIFEST_ASSET = "querypack__querypack.json"
_REDIRECT_HOSTS = ("release-assets.githubusercontent.com", "objects.githubusercontent.com")


class NoPack(FetchError):
    """The release exists but holds no query pack yet."""


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _api_headers(token: str | None, accept: str) -> dict[str, str]:
    headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


async def _asset(client: PoliteClient, url: str, dest: Path, token: str | None) -> Path:
    async with client.request(
        "GET", url, _api_headers(token, "application/octet-stream")
    ) as response:
        status, location = response.status_code, response.headers.get("location")
        body = await response.aread() if status == 200 else b""
    if status == 200:  # served directly (no redirect)
        dest.write_bytes(body)
        return dest
    if status not in (301, 302, 307, 308) or not location:
        raise FetchError(f"GET {url}: HTTP {status}")
    host = location.split("://", 1)[-1].split("/", 1)[0].lower()
    if host not in _REDIRECT_HOSTS:
        raise FetchError(f"{url} redirected to an unexpected host {host}")
    # the signed URL carries its own authorisation: the API token is never sent there
    got = await client.download(location, dest)
    if got.path is None:
        raise FetchError(f"GET {host}: HTTP {got.http_status}")
    return got.path


async def fetch(
    out: Path,
    *,
    repo: str = REPO,
    tag: str = TAG,
    token: str | None = None,
    policy: Policy | None = None,
    client: PoliteClient | None = None,
) -> dict[str, Any]:
    """Fetch the pack into `out`; return a summary (as-of, tables, bytes, files reused)."""
    out = out.resolve()  # `--out .` has a real name to stage beside
    if out.exists() and (
        not out.is_dir() or (any(out.iterdir()) and not (out / "querypack.json").exists())
    ):
        raise FetchError(f"{out} exists and is not a query pack: refusing to replace it")
    own = client is None
    c = client or PoliteClient(policy or load_policy())
    staging = out.with_name(out.name + ".staging")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        async with c.request(
            "GET",
            f"{API}/repos/{repo}/releases/tags/{tag}",
            _api_headers(token, "application/vnd.github+json"),
        ) as response:
            if response.status_code == 404:
                raise NoPack(f"{repo} has no release {tag}")
            if response.status_code != 200:
                raise FetchError(f"release {tag}: HTTP {response.status_code}")
            release = jsonio.loads(await response.aread())
        assets = {a["name"]: a["url"] for a in release.get("assets", [])}
        if MANIFEST_ASSET not in assets:
            raise NoPack(f"release {tag} of {repo} has no query pack yet ({MANIFEST_ASSET})")
        manifest_path = await _asset(c, assets[MANIFEST_ASSET], staging / "querypack.json", token)
        manifest = jsonio.loads(manifest_path.read_bytes())
        if manifest.get("dataset") != "querypack":
            raise FetchError(f"{MANIFEST_ASSET} is not a query pack manifest")
        reused = 0
        for row in manifest["rows"]:
            name = Path(row["path"]).name
            dest = staging / name
            local = out / name
            if (
                local.exists()
                and local.stat().st_size == row["bytes"]
                and _sha(local) == row["sha256"]
            ):
                shutil.copy2(local, dest)  # unchanged since the last fetch: no request
                reused += 1
                continue
            if row["asset"] not in assets:
                raise FetchError(f"manifest names {row['asset']}, which the release lacks")
            await _asset(c, assets[row["asset"]], dest, token)
            if dest.stat().st_size != row["bytes"] or _sha(dest) != row["sha256"]:
                raise FetchError(f"{row['asset']} does not match querypack.json (size or hash)")
        shutil.rmtree(out, ignore_errors=True)
        staging.rename(out)
        return {
            "out": str(out),
            "as_of": (manifest.get("window") or {}).get("end"),
            "generated_at": manifest.get("generated_at"),
            "tables": len(manifest["rows"]),
            "bytes": sum(int(r["bytes"]) for r in manifest["rows"]),
            "reused": reused,
            "requests": c.requests,
        }
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    finally:
        if own:
            await c.__aexit__(None, None, None)


def fetch_sync(out: Path, *, repo: str = REPO, tag: str = TAG) -> dict[str, Any]:
    return asyncio.run(fetch(out, repo=repo, tag=tag, token=os.environ.get("GITHUB_TOKEN")))
