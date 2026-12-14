"""`keystone mcp`: the dependency gate's commands (ADR-095). Kept out of cli.py (one
`add_typer` line there)."""

import json
import subprocess
from pathlib import Path

import typer

from keystone.paths import DATA_DIR

mcp_app = typer.Typer(no_args_is_help=True, help="Dependency gate: MCP server, pack, check.")
DEFAULT_PACK = DATA_DIR / "querypack"


@mcp_app.command("serve")
def mcp_serve(
    pack: Path = typer.Option(DEFAULT_PACK, help="Query pack directory (querypack.json)."),
) -> None:
    """Run the read-only MCP server on stdio over a local query pack."""
    from keystone.gate.server import build

    build(pack).run("stdio")


@mcp_app.command("fetch-pack")
def mcp_fetch_pack(
    out: Path = typer.Option(DEFAULT_PACK, help="Directory to write the pack to."),
    repo: str = typer.Option("azzammasood/keystone-pipeline", help="Repository (owner/name)."),
    tag: str = typer.Option("site-data", help="Release tag holding the pack."),
) -> None:
    """Download the query pack from the site-data release (GitHub API, polite client; files
    already present with the manifest's hash are not downloaded again)."""
    from keystone.gate.fetch import NoPack, fetch_sync

    try:
        got = fetch_sync(out, repo=repo, tag=tag)
    except NoPack as exc:
        typer.echo(f"no pack: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(
        f"query pack as of {got['as_of']}: {got['tables']} tables, {got['bytes']} bytes, "
        f"{got['reused']} unchanged, {got['requests']} requests -> {got['out']}"
    )


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8")


def _git_show(ref: str, path: str) -> str:
    """The file at `ref`; "" only when the file did not exist there (new in this change). A
    missing ref is an error: listing every dependency as added would be wrong."""
    if _git("rev-parse", "--verify", f"{ref}^{{commit}}").returncode:
        raise typer.BadParameter(f"base {ref!r} is not a commit here (fetch it first)")
    if _git("cat-file", "-e", f"{ref}:{path}").returncode:
        return ""
    done = _git("show", f"{ref}:{path}")
    if done.returncode:
        raise typer.BadParameter(f"git show {ref}:{path} failed: {done.stderr.strip()}")
    return done.stdout


@mcp_app.command("check")
def mcp_check(
    lockfiles: list[Path] = typer.Argument(..., help="Lockfiles to check (head versions)."),
    base: str | None = typer.Option(None, help="Git ref of the base; old versions from it."),
    full: bool = typer.Option(False, help="Treat every dependency as added (no base)."),
    pack: Path | None = typer.Option(None, help="Query pack directory; omitted: no signals."),
    policy: Path = typer.Option(Path(".keystone.yml"), help="Policy file (absent: defaults)."),
    markdown: Path | None = typer.Option(None, help="Write the comment table here."),
    json_out: Path | None = typer.Option(None, "--json", help="Write the rows as JSON here."),
    pack_note: str | None = typer.Option(None, help="A note shown above the table."),
) -> None:
    """Signals for added or changed dependencies, tested against `.keystone.yml`. Exit 1 only
    when the policy says `mode: fail` and a rule matched."""
    from keystone.gate import check
    from keystone.gate.pack import Pack, PackError

    if (base is None) == (not full):
        raise typer.BadParameter("give exactly one of --base REF or --full")
    pol = check.load_policy(policy)
    pairs = []
    for f in lockfiles:
        old = "" if full or base is None else _git_show(base, f.as_posix())
        pairs.append((f.as_posix(), old, f.read_text("utf-8-sig")))
    opened = None
    note = pack_note
    if pack is not None:
        try:
            opened = Pack(pack)
        except PackError as exc:
            typer.echo(f"no usable pack: {exc}", err=True)
            note = note or "No query pack available; the table lists the changes without signals."
    try:
        res = check.run(pairs, opened, pol)
    finally:
        if opened is not None:
            opened.close()
    text = check.markdown(res, pack_note=note)
    if markdown:
        markdown.write_text(text, "utf-8")
    else:
        typer.echo(text)
    if json_out:
        doc = {
            "as_of": res.as_of,
            "mode": res.mode,
            "flagged": res.flagged,
            "errors": res.errors,
            "rows": res.rows,
        }
        json_out.write_text(json.dumps(doc, indent=2) + "\n", "utf-8")
    typer.echo(
        f"{len(res.rows)} changed dependencies, {res.flagged} flagged ({res.mode})", err=True
    )
    raise typer.Exit(res.exit_code)
