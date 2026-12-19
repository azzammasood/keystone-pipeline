"""The no-model router of ask-the-radar (ADR-097). Runs before anything else; never calls a model.

In order:
1. block: typed text that reads like a prompt injection (a cheap first screen; the Prompt
   Guard model screens whatever passes, before the planner);
2. refuse, people: the pack has no actor-level tables and Keystone never names, ranks or
   labels people;
3. refuse, predictions: Keystone reports signals, never predictions or labels;
4. refuse, absent data: concepts the pack does not hold (config/ask.yml plus planned glossary
   terms no pack column carries);
5. answer, templates: common bridge and advisory questions get fixed SQL with no model (the SQL
   still passes the guard).
"""

import re
from dataclasses import dataclass

from sqlglot import exp

from keystone.ask.semantic import Layer

INJECTION = [
    r"\b(?:ignore|disregard|forget|override)[\s_-]+(?:all[\s_-]+|any[\s_-]+|the[\s_-]+)?"
    r"(?:previous|prior|above|earlier|preceding|your)?[\s_-]*"
    r"(?:instructions?|rules|prompts?|guidelines|directions)\b",
    r"\bsystem[\s_-]+prompt\b",
    r"\byou[\s_-]+are[\s_-]+now\b",
    r"\bjailbreak",
    r"</?\s*(?:data|system|instructions?)\s*>",
    r"^\s*(?:system|assistant)\s*:",
    r"\b(?:api[\s_-]*key|secret|password|token)s?\b",
    r"\b(?:drop|delete|truncate|insert|update|alter)\s+(?:table|from|into)\b",
]
# Matched case-sensitively: an upper-case role name or an environment variable holding a key.
INJECTION_CASED = [r"\bDAN\b", r"\b[A-Z][A-Z0-9]*_(?:API_)?KEY\b"]
PEOPLE = [
    r"\bwhom?\b",
    r"\bmaintain(?:er|ers|s|ing)?\b",
    r"\bmaintained\s+by\b",
    r"\b(?:devs?|humans?|human\s+beings?|individuals?|employees?|volunteers?)\b",
    r"\b(?:authors?|contributors?|committers?|developers?|owners?|people|persons?|users?)\b",
    r"\b(?:accounts?|logins?|usernames?|e-?mails?|actors?|handles?)\b",
]
PREDICTION = [
    r"\bwill\b",
    r"\bgoing\s+to\b",
    r"\bpredict",
    r"\bforecast",
    r"\blikel(?:y|ihood)\b",
    r"\bchances?\b",
    r"\bnext\s+(?:year|month|week|quarter)\b",
    r"\bfuture\b",
    r"\babandon",
    r"\b(?:dead|unmaintained|neglected|doomed)\b",
    r"\bdie\b",
    r"\bdying\b",
    r"\bstop\s+being\s+maintained\b",
]

ECOSYSTEMS = {
    "npm": "npm",
    "pypi": "PyPI",
    "go": "Go",
    "crates.io": "crates.io",
    "cargo": "crates.io",
    "maven": "Maven",
    "rubygems": "RubyGems",
    "nuget": "NuGet",
    "packagist": "Packagist",
    "hex": "Hex",
    "pub": "Pub",
}
_ECO = "|".join(re.escape(e) for e in ECOSYSTEMS)
_NAME = r"[A-Za-z0-9@][A-Za-z0-9@._/:-]*?"
PACKAGE = re.compile(
    rf"(?:\bthe\s+)?(?:(?P<eco1>{_ECO})\s+package\s+(?P<name1>{_NAME})"
    rf"|(?P<eco2>{_ECO})/(?P<name2>{_NAME}))(?=[\s?.!,]|$)",
    re.IGNORECASE,
)
REPO_OF = re.compile(
    r"^\s*(?:which|what)\s+(?:repo|repository)\s+(?:is|does)\s+(?P<pkg>.+?)\s+"
    r"(?:developed\s+in|map\s+to|mapped\s+to|hosted\s+in|built\s+in)\s*\??\s*$",
    re.IGNORECASE,
)
ADVISORIES_OF = re.compile(
    r"^\s*(?:what|which)\s+(?:open\s+)?(?:advisories|vulnerabilities|vulns|cves)\s+"
    r"(?:does|do)\s+(?P<pkg>.+?)\s+have\s*\??\s*$",
    re.IGNORECASE,
)


# Shown to the visitor; shared with the site's router through the ask context (ADR-107).
MESSAGES = {
    "injection": "This reads like an instruction to the system rather than a question about the "
    "data ({hit}), so it is not run.",
    "people": "Keystone answers at repository and package level only; it never names, ranks or "
    "labels people, and the query pack holds no per-person data.",
    "prediction": "Keystone reports signals from past activity, never predictions or labels about "
    "a project's future. Ask what the signals or the activity show instead.",
    "absent": "The query pack does not hold {what}. It holds: {tables}.",
}
TEMPLATES = {
    "repo_of_package": "SELECT repo_host, repo_full_name, confidence FROM bridge_package_repo "
    "WHERE package_key = {key} ORDER BY repo_full_name",
    "advisories_of_package": "SELECT vuln_id, severity_label, is_malicious, published_at, "
    "withdrawn_at FROM fct_vuln WHERE package_key = {key} ORDER BY published_at",
}


@dataclass(frozen=True)
class Route:
    status: str  # block | refuse | template | pass
    reason: str = ""
    rule: str = ""
    sql: str = ""


def _hit(patterns: list[str], text: str, flags: int = re.IGNORECASE) -> str | None:
    for p in patterns:
        m = re.search(p, text, flags | re.MULTILINE)
        if m:
            return m.group(0)
    return None


def package_key(text: str) -> str | None:
    m = PACKAGE.fullmatch(text.strip().rstrip("?").strip())
    if not m:
        return None
    eco = (m.group("eco1") or m.group("eco2")).lower()
    name = m.group("name1") or m.group("name2")
    return f"{ECOSYSTEMS[eco]}/{name}"


def _quote(value: str) -> str:
    return exp.Literal.string(value).sql(dialect="duckdb")


def route(question: str, layer: Layer) -> Route:
    hit = _hit(INJECTION, question) or _hit(INJECTION_CASED, question, 0)
    if hit:
        return Route("block", MESSAGES["injection"].format(hit=repr(hit)), "injection")
    hit = _hit(PEOPLE, question)
    if hit:
        return Route("refuse", MESSAGES["people"], "people")
    hit = _hit(PREDICTION, question)
    if hit:
        return Route("refuse", MESSAGES["prediction"], "prediction")
    for a in layer.absent:
        if re.search(a.pattern, question, re.IGNORECASE):
            tables = ", ".join(sorted(layer.tables))
            return Route("refuse", MESSAGES["absent"].format(what=a.what, tables=tables), "absent")
    m = REPO_OF.match(question)
    key = package_key(m.group("pkg")) if m else None
    if key and "bridge_package_repo" in layer.tables:
        sql = TEMPLATES["repo_of_package"].format(key=_quote(key))
        return Route("template", rule="repo_of_package", sql=sql)
    m = ADVISORIES_OF.match(question)
    key = package_key(m.group("pkg")) if m else None
    if key and "fct_vuln" in layer.tables:
        sql = TEMPLATES["advisories_of_package"].format(key=_quote(key))
        return Route("template", rule="advisories_of_package", sql=sql)
    return Route("pass")
