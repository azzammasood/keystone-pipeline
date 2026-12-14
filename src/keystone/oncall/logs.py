"""Reading a masked GitHub Actions job log (ADR-099).

Two shapes are accepted: the job log the REST API returns (`<timestamp> <text>` per line) and
`gh run view --log-failed` (`<job>\\t<step>\\t<timestamp> <text>`). Each line is normalised to
its text: the prefix, the timestamp and ANSI colour codes are removed. Secrets were masked by
Actions before the log was written; nothing here unmasks or adds anything.

Actions prints each `run:` step's script and env inside `##[group]` ... `##[endgroup]` before
running it. Those lines are the source, not the output (an `echo "::error::..."` in a script is
not an error that happened), so they are kept out of matching and out of what the model sees.

The failing step is the one holding the last `##[error]` line before the failure-issue step
(`if: failure()` steps come after it; an earlier error can be a `continue-on-error` step that
the job survived). Without that step, the last error in the log. Its command is the
`##[group]Run ...` line that opened it.
"""

import re
from dataclasses import dataclass, field

# Real escape bytes (the REST job log) and gh's caret rendering of them (`^[[1;91m`).
_ANSI = re.compile(r"(?:\x1b|\^\[)\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
_PREFIX = re.compile(r"^[^\t]*\t[^\t]*\t(?=\ufeff?\d{4}-\d\d-\d\dT)")
_TIME = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
GROUP_RUN = "##[group]Run "
ERROR = "##[error]"
STAGE_MARK = "oncall-stage: "  # the line `keystone oncall stage` prints into a failed job
# The workflows' `if: failure()` step, by the first line of its script (ADR-099).
FAILURE_STEPS = ("failure-issue.sh", "keystone oncall stage")


def normalise(raw: str) -> str:
    line = _PREFIX.sub("", raw.rstrip("\r\n"))
    line = _TIME.sub("", line)
    return _ANSI.sub("", line).rstrip()


@dataclass
class Section:
    step: str  # the failing step's command or action, "" when the log has no step marker
    lines: list[str] = field(default_factory=list)  # output lines only, in order
    error_found: bool = False


def output_lines(lines: list[str]) -> list[tuple[str, bool]]:
    """(line, is_output): lines inside a `##[group]` block are the step's script and env."""
    out: list[tuple[str, bool]] = []
    in_group = False
    for line in lines:
        if line.startswith("##[group]"):
            in_group = True
            out.append((line, False))
        elif line.startswith("##[endgroup]"):
            in_group = False
            out.append((line, False))
        else:
            out.append((line, not in_group))
    return out


def failing_section(text: str, max_lines: int = 400) -> Section:
    """The failing step's output lines (up to and including its last `##[error]`)."""
    lines = [normalise(r) for r in text.splitlines()]
    marked = output_lines(lines)
    cutoff = next(
        (
            i
            for i, (ln, _) in enumerate(marked)
            if ln.startswith(GROUP_RUN) and any(m in ln for m in FAILURE_STEPS)
        ),
        len(marked),
    )
    errors = [i for i, (ln, out) in enumerate(marked[:cutoff]) if out and ln.startswith(ERROR)]
    last_error = errors[-1] if errors else None
    end = last_error + 1 if last_error is not None else cutoff
    start, step = 0, ""
    for i in range(end - 1, -1, -1):
        if marked[i][0].startswith(GROUP_RUN):
            start, step = i, marked[i][0][len(GROUP_RUN) :].strip()
            break
    body = [ln for ln, out in marked[start:end] if out and ln.strip()]
    return Section(step=step, lines=body[-max_lines:], error_found=last_error is not None)


def stage_lines(text: str) -> list[str]:
    """JSON payloads of `oncall-stage:` lines anywhere in the log (outside script groups)."""
    lines = [normalise(r) for r in text.splitlines()]
    return [
        ln[len(STAGE_MARK) :]
        for ln, out in output_lines(lines)
        if out and ln.startswith(STAGE_MARK)
    ]
