"""`keystone mcp check`: the table the `keystone-check` Action comments (ADR-095).

For each changed lockfile: parse the base and head versions by code, keep only added or changed
dependencies, look each up in the pack, and test it against `.keystone.yml` (policy as code,
validated by pydantic, thresholds compared by code). Warn-only by default: the exit status is
non-zero only when the policy says `mode: fail` and a rule matched. Wording: signals.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from keystone.gate import lockfiles
from keystone.gate.pack import METHOD_URL, SIGNALS_NOTE, VERSIONS_NOTE, Pack, parse_package

MARKER = "<!-- keystone-check -->"
MAX_ROWS = 100  # the comment lists at most this many; the summary says how many were left out


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fragility_percentile: float | None = Field(default=90, ge=0, le=100)
    risk: float | None = Field(default=None, ge=0, le=100)
    open_severities: list[str] = ["CRITICAL"]
    malicious: bool = True
    not_in_pack: bool = False


class Policy(BaseModel):
    """`.keystone.yml`. Unknown keys are refused, so a typo never silently disables a rule."""

    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    mode: Literal["warn", "fail"] = "warn"
    warn: Rules = Rules()
    ignore: list[str] = []

    @field_validator("ignore")
    @classmethod
    def _keys(cls, value: list[str]) -> list[str]:
        for p in value:
            parse_package(p)  # ValueError -> a validation error naming the entry
        return value


def load_policy(path: Path | None) -> Policy:
    if path is None or not path.exists():
        return Policy()
    return Policy.model_validate(yaml.safe_load(path.read_text("utf-8")) or {})


def findings(row: dict[str, Any], rules: Rules) -> list[str]:
    out = []
    pct = row.get("fragility_percentile")
    if (
        rules.fragility_percentile is not None
        and pct is not None
        and pct >= rules.fragility_percentile
    ):
        out.append(
            f"fragility at the {pct:g}th percentile (policy: >= {rules.fragility_percentile:g})"
        )
    risk = row.get("risk")
    if rules.risk is not None and risk is not None and risk >= rules.risk:
        out.append(f"risk {risk:g} (policy: >= {rules.risk:g})")
    wanted = {s.upper() for s in rules.open_severities}
    for sev in ("CRITICAL", "HIGH"):  # only advisories that name no fix release
        n = row.get(f"{sev.lower()}_without_fix") or 0
        if sev in wanted and n:
            out.append(f"{n} {sev.lower()} advisor{'y' if n == 1 else 'ies'} with no fix listed")
    if rules.malicious and (row.get("malicious") or 0):
        out.append(f"{row['malicious']} malicious-package report(s) in OSV")
    if rules.not_in_pack and not row.get("in_pack"):
        out.append("not in the pack (no signal)")
    return out


@dataclass
class Result:
    rows: list[dict[str, Any]] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    as_of: str | None = None
    mode: str = "warn"

    @property
    def flagged(self) -> int:
        return sum(1 for r in self.rows if r["findings"])

    @property
    def exit_code(self) -> int:
        return 1 if self.mode == "fail" and (self.flagged or self.errors) else 0


def run(pairs: list[tuple[str, str, str]], pack: Pack | None, policy: Policy) -> Result:
    """`pairs`: (file name, old text, new text); old is "" for a new file."""
    ignored = {parse_package(p) for p in policy.ignore}
    res = Result(as_of=pack.as_of if pack else None, mode=policy.mode)
    for name, old, new in pairs:
        kind = lockfiles.kind_for(name)
        try:
            k = kind or lockfiles.sniff(new)
            changes = lockfiles.diff(
                lockfiles.parse(old, k) if old.strip() else [], lockfiles.parse(new, k)
            )
        except lockfiles.LockfileError as exc:
            res.errors.append(f"{name}: {exc}")
            continue
        res.files.append(name)
        for c in changes:
            if c.key in ignored:
                continue
            summary = pack.summary(c.key) if pack else {"package_key": c.key, "in_pack": False}
            row = {
                "file": name,
                "change": c.change,
                "old": list(c.old),
                "new": list(c.new),
                **summary,
            }
            row["findings"] = findings(row, policy.warn)
            res.rows.append(row)
    return res


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)[:120]
    for ch in "\\`*_[]()!@#|<>":  # lockfile text is the PR author's: no mentions, links, HTML
        text = text.replace(ch, "\\" + ch)
    return text.replace("\n", " ").replace("\r", " ") or "-"


def _num(value: Any) -> str:
    return "-" if value is None else f"{value:g}"


def markdown(res: Result, *, pack_note: str | None = None) -> str:
    lines = [MARKER, "### Keystone signals for added or changed dependencies", ""]
    if pack_note:
        lines += [f"> {pack_note}", ""]
    lines.append(
        f"{len(res.rows)} added or changed dependencies in "
        f"{', '.join(res.files) or 'no lockfile'}; "
        f"{res.flagged} match a rule in `.keystone.yml` (mode: **{res.mode}**). "
        f"Pack as of {(res.as_of or 'unknown')[:10]}."
    )
    lines.append("")
    if res.rows:
        lines += [
            "| Package | Change | Repository | Fragility (percentile) | Risk | Advisories "
            "| Top signals | Policy |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        ordered = sorted(res.rows, key=lambda r: (not r["findings"], r["package_key"]))
        for r in ordered[:MAX_ROWS]:
            change = f"{r['change']} {', '.join(r['new']) or ''}".strip()
            pct = r.get("fragility_percentile")
            frag = (
                "not in pack"
                if not r.get("in_pack")
                else (
                    f"{_num(r.get('fragility'))} ({_num(pct)})"
                    if r.get("fragility") is not None
                    else "not scored"
                )
            )
            adv = r.get("open_advisories") if r.get("in_pack") else None
            adv_text = (
                "-"
                if adv is None
                else (
                    f"{adv} ({r.get('critical', 0)} critical, {r.get('high', 0)} high; "
                    f"{r.get('without_fix', 0)} with no fix listed)"
                    if adv
                    else "0"
                )
            )
            lines.append(
                "| "
                + " | ".join(
                    [
                        _cell(r["package_key"]),
                        _cell(change),
                        _cell(", ".join(r.get("repositories") or [])),
                        frag,
                        _num(r.get("risk")),
                        adv_text,
                        _cell(", ".join(r.get("top_signals") or [])),
                        _cell("; ".join(r["findings"])) if r["findings"] else "-",
                    ]
                )
                + " |"
            )
        if len(ordered) > MAX_ROWS:
            lines.append(
                f"\n{len(ordered) - MAX_ROWS} more rows not shown (see the job summary JSON)."
            )
    for err in res.errors:
        lines.append(f"\n- could not parse {_cell(err)}")
    lines += [
        "",
        f"<sub>{SIGNALS_NOTE} {VERSIONS_NOTE} A package not in the pack has no signal, which is "
        f"not a clean bill. Method: {METHOD_URL}. Policy as code in `.keystone.yml`; "
        "warn-only unless it says `mode: fail`.</sub>",
    ]
    return "\n".join(lines) + "\n"
