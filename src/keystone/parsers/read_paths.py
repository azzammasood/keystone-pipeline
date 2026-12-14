"""Every GH Archive key path the parser reads (F6 drift triage, ADR-100).

Built from `parsers/gharchive.py` by hand and checked against it by tracing: the tests parse
every fixture hour and a set of branch-covering records through a dict that records each key
the parser looks up (`get`, `[]`, `in`), and fail when the parser reads a path missing here or
when a path here is never read. Paths are dotted from the record root; a parent dict is listed
when the parser looks it up itself. Paths deeper than the drift registry's `MAX_DEPTH`
(`payload.pull_request.user.id`) are listed too; triage compares them at the registry depth.

A drift finding on a path listed here touches parsed columns; a finding on any other path is
additive for the parser (the allow-list projection never reads it).
"""

from keystone.parsers.drift import MAX_DEPTH

ENVELOPE_PATHS = frozenset(
    {
        "actor",
        "actor.id",
        "actor.login",
        "actor_attributes",
        "actor_attributes.login",
        "created_at",
        "id",
        "payload",
        "public",
        "repo",
        "repo.id",
        "repo.name",
        "repository",
        "repository.id",
        "repository.name",
        "repository.owner",
        "type",
        "url",
    }
)

PAYLOAD_PATHS = frozenset(
    {
        "payload.action",
        "payload.before",
        "payload.comment",
        "payload.comment.created_at",
        "payload.comment.id",
        "payload.comment_id",
        "payload.distinct_size",
        "payload.head",
        "payload.issue",
        "payload.issue.closed_at",
        "payload.issue.created_at",
        "payload.issue.id",
        "payload.issue.number",
        "payload.issue.pull_request",
        "payload.issue.user",
        "payload.issue.user.id",
        "payload.issue.user.login",
        "payload.issue_id",
        "payload.number",
        "payload.object",
        "payload.object_name",
        "payload.pull_request",
        "payload.pull_request.closed_at",
        "payload.pull_request.created_at",
        "payload.pull_request.merged",
        "payload.pull_request.merged_at",
        "payload.pull_request.number",
        "payload.pull_request.user",
        "payload.pull_request.user.id",
        "payload.pull_request.user.login",
        "payload.ref",
        "payload.ref_type",
        "payload.release",
        "payload.release.prerelease",
        "payload.release.published_at",
        "payload.release.tag_name",
        "payload.repository_id",
        "payload.size",
    }
)

READ_PATHS = ENVELOPE_PATHS | PAYLOAD_PATHS


def at_depth(path: str, depth: int = MAX_DEPTH) -> str:
    """A path cut to the registry depth (`a.b.c.d` -> `a.b.c`)."""
    return ".".join(path.split(".")[:depth])


# The read paths as the drift registry and the shape observer spell them (depth <= MAX_DEPTH).
READ_AT_DEPTH = frozenset(at_depth(p) for p in READ_PATHS)


def is_read(path: str) -> bool:
    """True when a registry-style path (`payload.pull_request.user`, `payload.commits[]`) is
    read by the parser, or is a dict the parser reads below. Array paths are never read."""
    return "[]" not in path and path in READ_AT_DEPTH
