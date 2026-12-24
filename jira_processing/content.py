"""Turn Jira text into redacted passages with source locations."""

from dataclasses import dataclass
import re
from typing import Any, Iterable, Iterator
from urllib.parse import urlsplit, urlunsplit


MAX_PASSAGE_CHARS = 1200
PRIVATE_KEY = re.compile(
    r"-----BEGIN [^\r\n-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^\r\n-]*PRIVATE KEY-----|$)",
    re.IGNORECASE,
)
CREDENTIAL_HEADER = re.compile(r"(?im)\b(?:proxy-)?authorization\s*[:=]\s*[^\r\n]+|\bset-cookie\s*:[^\r\n]+")
SECRET = re.compile(
    r"""(?ix)\b(?:password|passwd|pwd|api[-_ ]?key|client[-_ ]?secret|
    (?:access|refresh|auth)[-_ ]?token|account[-_ ]?(?:id|number)|customer[-_ ]?id)\b
    ["']?[ \t]*[:=][ \t]*(?:"[^"\r\n]*"| '[^'\r\n]*'|[^\s,;}\]]+)"""
)
BEARER = re.compile(r"(?i)\bbearer[ \t]+[A-Za-z0-9._~+/=-]{8,}")
EMAIL = re.compile(r"(?i)\b[A-Z0-9.!#$%&'*+/=?^_\x60{|}~-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
PHONE = re.compile(r"(?i)(\b(?:phone|mobile|telephone)[ \t]*[:=][ \t]*)\+?\d[\d .()-]{6,}\d")
JWT = re.compile(r"\beyJ[0-9A-Za-z_-]+\.[0-9A-Za-z_-]+\.[0-9A-Za-z_-]+\b")
URL = re.compile(r"""(?i)\bhttps?://[^\s"'<>]+""")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True)
class Passage:
    source_kind: str
    source_id: str
    locator: str
    body: str


def redact(text: str) -> str:
    def clean_url(match: re.Match[str]) -> str:
        try:
            url = urlsplit(match.group())
            return urlunsplit((url.scheme, url.netloc.rsplit("@", 1)[-1], url.path, "", ""))
        except ValueError:
            return "[REDACTED_URL]"

    text = PRIVATE_KEY.sub(lambda match: "[REDACTED_PRIVATE_KEY]" + "\n" * match.group().count("\n"), text)
    text = CREDENTIAL_HEADER.sub("[REDACTED_CREDENTIAL_HEADER]", text)
    text = SECRET.sub("[REDACTED_SENSITIVE_VALUE]", text)
    text = BEARER.sub("[REDACTED_TOKEN]", text)
    text = JWT.sub("[REDACTED_TOKEN]", text)
    text = URL.sub(clean_url, text)
    text = EMAIL.sub("[REDACTED_EMAIL]", text)
    text = PHONE.sub(r"\1[REDACTED_PHONE]", text)
    return CONTROL.sub("", text)


def safe_label(value: str) -> str:
    return " ".join(redact(value).split())[:240]


def passages(kind: str, source_id: str, locator: str, text: str) -> Iterator[Passage]:
    locator = safe_label(locator)
    source_id = safe_label(source_id)
    current: list[str] = []
    length = 0
    start = end = 1

    def passage() -> Passage:
        return Passage(kind, source_id, f"{locator}, lines {start}–{end}", "\n".join(current).strip())

    for number, line in enumerate(redact(text).splitlines(), 1):
        for fragment in (line[i : i + MAX_PASSAGE_CHARS] for i in range(0, len(line) or 1, MAX_PASSAGE_CHARS)):
            if current and length + len(fragment) + 1 > MAX_PASSAGE_CHARS:
                item = passage()
                if item.body:
                    yield item
                current, length = [], 0
            if not current:
                start = number
            end = number
            current.append(fragment)
            length += len(fragment) + 1
    if current:
        item = passage()
        if item.body:
            yield item


def jira_text(value: Any, depth: int = 0) -> str:
    if depth > 30 or value is None:
        return ""
    if isinstance(value, str):
        return value
    if type(value) in {int, float, bool}:
        return str(value)
    if isinstance(value, list):
        return "\n".join(jira_text(item, depth + 1) for item in value)
    if isinstance(value, dict):
        if value.get("type") == "hardBreak":
            return "\n"
        if isinstance(value.get("text"), str):
            return value["text"]
        if isinstance(value.get("content"), list):
            separator = "" if value.get("type") in {"paragraph", "heading", "codeBlock"} else "\n"
            return separator.join(jira_text(node, depth + 1) for node in value["content"])
        for key in ("value", "name", "description"):
            if key in value:
                return jira_text(value[key], depth + 1)
    return ""


def issue_passages(payload: dict[str, Any]) -> Iterable[Passage]:
    fields = payload.get("fields")
    if isinstance(fields, dict):
        for key, value in fields.items():
            if key in {"summary", "description", "environment", "resolution", "labels", "components"} or key.startswith("customfield_"):
                yield from passages("field", key, f"Jira field {key}", jira_text(value))
    comments = payload.get("comments")
    if isinstance(comments, dict):
        comments = comments.get("comments")
    for item in comments if isinstance(comments, list) else ():
        if isinstance(item, dict) and item.get("id") is not None:
            source_id = str(item["id"])
            yield from passages("comment", source_id, f"Jira comment {source_id}", jira_text(item.get("body")))
    history = payload.get("changelog")
    if isinstance(history, dict):
        history = history.get("histories")
    for entry in history if isinstance(history, list) else ():
        if not isinstance(entry, dict) or entry.get("id") is None or not isinstance(entry.get("items"), list):
            continue
        change = [
            f'{item.get("field", "Field")}: {item.get("fromString") or ""} → {item.get("toString") or ""}'
            for item in entry["items"] if isinstance(item, dict)
            and (item.get("fromString") is not None or item.get("toString") is not None)
        ]
        yield from passages("history", str(entry["id"]), f'Jira change {entry["id"]}', "\n".join(change))
