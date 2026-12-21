"""Record one MCP session with the dependency gate (F1 evidence, ADR-095).

`python -m keystone.gate.record [--pack DIR] [--out FILE]` starts `keystone mcp serve` over
stdio with the official MCP SDK's client, as a coding agent's host would, and walks through
what an agent does before adding a dependency: discover the tools, read the limitations, look
up a package's signals and open advisories, scan a lockfile, diff two lockfiles and compare two
packages. Every request and (shortened) reply is written to a Markdown transcript. It is a
scripted client, not a language-model agent: it shows the protocol and the answers, not a
model's choices.
"""

import asyncio
import json
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from keystone.paths import DATA_DIR, DOCS_DIR

PACK = DATA_DIR / "querypack"
OUT = DOCS_DIR / "mcp-session.md"
MAX_LINES = 40

OLD_REQUIREMENTS = "requests==2.31.0\nurllib3==2.0.7\n"
NEW_REQUIREMENTS = "requests==2.32.3\nurllib3==2.0.7\njinja2==3.1.4\npyyaml==6.0.2\n"

STEPS: list[tuple[str, str, dict[str, Any]]] = [
    ("Signals for one package before adding it", "package_signals", {"ecosystem": "PyPI", "name": "requests"}),  # noqa: E501
    ("Its open advisories", "open_vulns", {"package": "PyPI/requests"}),
    ("Scan a whole lockfile", "scan_lockfile", {"text": NEW_REQUIREMENTS, "kind": "requirements"}),
    ("Only what a change adds or bumps", "diff_lockfiles", {"old": OLD_REQUIREMENTS, "new": NEW_REQUIREMENTS, "kind": "requirements"}),  # noqa: E501
    ("Two candidates side by side", "compare", {"packages": ["PyPI/requests", "PyPI/httpx"]}),
    ("Bad input is a clean tool error", "open_vulns", {"package": "not a package"}),
]  # fmt: skip


def _short(value: Any) -> str:
    text = json.dumps(value, indent=1, default=str)
    lines = text.splitlines()
    if len(lines) > MAX_LINES:
        lines = [*lines[:MAX_LINES], f"... ({len(lines) - MAX_LINES} more lines)"]
    return "\n".join(lines)


def _payload(result: Any) -> Any:
    if getattr(result, "structured_content", None):
        return result.structured_content
    parts = [getattr(c, "text", "") for c in result.content]
    joined = "\n".join(p for p in parts if p)
    try:
        return json.loads(joined)
    except ValueError:
        return joined


async def record(pack: Path) -> str:
    # The installed console script, as a host's MCP config would name it.
    exe = shutil.which("keystone", path=str(Path(sys.executable).parent)) or "keystone"
    params = StdioServerParameters(command=exe, args=["mcp", "serve", "--pack", str(pack)])
    out = [
        "# MCP session with the Keystone dependency gate",
        "",
        f"Recorded {datetime.now(UTC).strftime('%Y-%m-%d %H:%M')} UTC by "
        "`python -m keystone.gate.record` (ADR-095): the official MCP SDK's stdio client starts "
        "`keystone mcp serve` on the published query pack, as a coding agent's host would, and "
        "makes the calls an agent makes before adding a dependency. A scripted client, not a "
        "language-model agent. Replies are shortened to "
        f"{MAX_LINES} lines; nothing else is edited.",
        "",
    ]
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        info = init.server_info
        out += [
            "## Handshake",
            "",
            f"Server `{info.name}` {info.version}, protocol {init.protocol_version}.",
            "",
        ]
        tools = await session.list_tools()
        out += ["## Tools offered", ""]
        for t in tools.tools:
            ro = getattr(t.annotations, "read_only_hint", None) if t.annotations else None
            desc = " ".join((t.description or "").split())
            out.append(f"- `{t.name}` (read-only: {ro}): {desc}")
        res = await session.list_resources()
        out += ["", "## Resources", ""]
        out += [f"- `{r.uri}`: {r.description}" for r in res.resources]
        lim = await session.read_resource("keystone://limitations")
        body = json.loads(getattr(lim.contents[0], "text", "{}"))
        out += ["", "`keystone://limitations`:", "", "```json", _short(body), "```", ""]
        for title, tool, args in STEPS:
            result = await session.call_tool(tool, args)
            out += [
                f"## {title}",
                "",
                f"`{tool}` with",
                "",
                "```json",
                _short(args),
                "```",
                "",
                f"Reply (error: {bool(result.is_error)}):",
                "",
                "```json",
                _short(_payload(result)),
                "```",
                "",
            ]
    return "\n".join(out)


def main() -> None:  # pragma: no cover - a maintenance command
    args = sys.argv[1:]
    pack = Path(args[args.index("--pack") + 1]) if "--pack" in args else PACK
    out = Path(args[args.index("--out") + 1]) if "--out" in args else OUT
    out.write_text(asyncio.run(record(pack)), "utf-8")
    print(f"{out}: {out.stat().st_size} bytes")


if __name__ == "__main__":  # pragma: no cover
    main()
