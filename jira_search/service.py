"""Read-only hybrid ranking and source references for indexed Jira evidence."""

from dataclasses import dataclass, field
from importlib.resources import files
from math import isfinite
from pathlib import Path
import re
from urllib.parse import urlsplit

from pgvector import Vector
from pgvector.psycopg import register_vector
import psycopg
from psycopg.rows import dict_row
from psycopg.sql import SQL
from psycopg.types.json import Jsonb

from jira_indexing.model import Encoder, LocalEncoder
from jira_indexing.pipeline import load_env_values


BGE_QUERY_PREFIX = "Represent this sentence for searching relevant passages:"
ISSUE_KEY = re.compile(r"\b[A-Z][A-Z0-9_]*-[0-9]+\b")
SEARCH_WORD = re.compile(r"\w+(?:[-._]\w+)*", re.UNICODE)
STOP_WORDS = frozenset(
    "a an and are as at be can could did do does for from had has have how i in "
    "is it me of on or our please show that the their this to was we were what "
    "when where which who will with would you your".split()
)


def scoped_query(filename: str):
    queries = files("jira_search")
    return SQL(queries.joinpath(filename).read_text(encoding="utf-8")).format(
        application_rule=SQL(queries.joinpath("application_rule.sql").read_text(encoding="utf-8")),
    )


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    profile: str = "default"
    model_dir: Path | None = None
    cpu_threads: int = 4
    query_prefix: str = BGE_QUERY_PREFIX
    issue_limit: int = 5
    source_limit: int = 3
    candidate_limit: int = 50
    excerpt_chars: int = 360

    @classmethod
    def load(cls, env_file: Path, profile_file: Path | None = None) -> "Settings":
        values = load_env_values(env_file, profile_file)
        dsn = values.get("JIRA_SEARCH_DATABASE_URL") or values.get("COLLECTOR_DATABASE_URL")
        if not dsn:
            raise ValueError("Set JIRA_SEARCH_DATABASE_URL or COLLECTOR_DATABASE_URL")
        profile = values.get("COLLECTOR_PROFILE") or "default"
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", profile):
            raise ValueError("Invalid COLLECTOR_PROFILE")

        def integer(key: str, default: int, minimum: int, maximum: int) -> int:
            value = values.get(key) or str(default)
            if not value.isdecimal() or not minimum <= int(value) <= maximum:
                raise ValueError(f"{key} must be between {minimum} and {maximum}")
            return int(value)

        model_dir = values.get("JIRA_INDEX_MODEL_DIR")
        return cls(
            database_url=dsn, profile=profile,
            model_dir=(env_file.resolve().parent / model_dir).resolve() if model_dir else None,
            cpu_threads=integer("JIRA_INDEX_CPU_THREADS", 4, 1, 64),
            query_prefix=(values.get("JIRA_SEARCH_QUERY_PREFIX", BGE_QUERY_PREFIX) or "").strip(),
            issue_limit=integer("JIRA_SEARCH_LIMIT", 5, 1, 50),
            source_limit=integer("JIRA_SEARCH_SOURCES_PER_ISSUE", 3, 1, 10),
            candidate_limit=integer("JIRA_SEARCH_CANDIDATES", 50, 1, 500),
            excerpt_chars=integer("JIRA_SEARCH_EXCERPT_CHARS", 360, 80, 1200),
        )


def keyword_terms(query: str) -> list[str]:
    return list(dict.fromkeys(
        word for word in SEARCH_WORD.findall(query.casefold())
        if 1 < len(word) <= 64 and word not in STOP_WORDS
    ))[:24]


def excerpt(body: str, words: list[str], limit: int) -> str:
    body = " ".join(body.split())
    if len(body) <= limit:
        return body
    pattern = "|".join(re.escape(word) for word in words)
    match = re.search(r"(?<!\w)(?:" + pattern + r")(?!\w)", body, re.IGNORECASE) if pattern else None
    # Reserve room for both truncation markers.
    width = limit - 2
    start = max(0, min(match.start() - width // 3, len(body) - width)) if match else 0
    end = start + width
    return ("…" if start else "") + body[start:end].strip() + ("…" if end < len(body) else "")


def jira_url(value: str | None, issue_key: str) -> str | None:
    if not isinstance(value, str) or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    try:
        url = urlsplit(value)
        if (
            url.scheme == "https" and url.hostname and not url.username and not url.password
            and url.path.endswith(f"/browse/{issue_key}") and not url.query and not url.fragment
        ):
            return value
    except ValueError:
        pass
    return None


def search(
    settings: Settings,
    query: str,
    *,
    projects: tuple[str, ...] = (),
    issue_types: tuple[str, ...] = (),
    issue_keys: tuple[str, ...] = (),
    application_rules: list[dict] | None = None,
    limit: int | None = None,
    model: Encoder | None = None,
) -> dict:
    query = query.strip()
    if not 1 <= len(query) <= 1000:
        raise ValueError("Enter a search query of 1 to 1000 characters")
    issue_limit = settings.issue_limit if limit is None else limit
    if not 1 <= issue_limit <= 50:
        raise ValueError("The issue limit must be between 1 and 50")
    if any(not ISSUE_KEY.fullmatch(key.upper()) for key in issue_keys):
        raise ValueError("Use Jira issue keys such as PAY-241 for --issue-key")
    if model is None:
        if settings.model_dir is None:
            raise ValueError("Set JIRA_INDEX_MODEL_DIR to the same local model folder used for indexing")
        model = LocalEncoder(settings.model_dir, batch_size=1, cpu_threads=settings.cpu_threads)

    query_text = f"{settings.query_prefix} {query}".strip()
    vectors = model.encode([query_text])
    if len(vectors) != 1 or len(vectors[0]) != model.dimensions or not all(isfinite(v) for v in vectors[0]) or not any(vectors[0]):
        raise ValueError("The local model returned an invalid query embedding")
    words = keyword_terms(query)
    result = {"profile": settings.profile, "count": 0, "issues": []}
    with psycopg.connect(settings.database_url, autocommit=True, row_factory=dict_row) as db:
        register_vector(db)
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            active = db.execute(
                "SELECT model_fingerprint, dimensions FROM jira_index.collections WHERE profile = %s",
                (settings.profile,),
            ).fetchone()
            if active is None:
                return result
            if active["model_fingerprint"] != model.fingerprint or active["dimensions"] != model.dimensions:
                raise ValueError("The configured model does not match this collection's active index")
            rows = db.execute(
                scoped_query("query.sql"),
                {
                    "profile": settings.profile, "model": model.fingerprint, "dimensions": model.dimensions,
                    "projects": [project.strip().upper() for project in projects],
                    "issue_types": [kind.strip().lower() for kind in issue_types],
                    "issue_filter": [key.upper() for key in issue_keys],
                    "application_rules": Jsonb(application_rules) if application_rules is not None else None,
                    "mentioned_keys": list(dict.fromkeys(ISSUE_KEY.findall(query.upper())))[:20],
                    "keywords": " OR ".join(f'"{word}"' for word in words),
                    "query_vector": Vector(vectors[0]), "issue_limit": issue_limit,
                    "source_limit": settings.source_limit,
                    "candidate_limit": max(settings.candidate_limit, issue_limit * settings.source_limit),
                },
            ).fetchall()

    issues = {}
    for row in rows:
        key = (row["cloud_id"], row["issue_id"])
        if key not in issues:
            issues[key] = {
                "jira_key": row["issue_key"], "jira_url": jira_url(row["issue_url"], row["issue_key"]),
                "project": row["project_key"], "issue_type": row["issue_type"], "references": [],
            }
        issues[key]["references"].append({
            "source_type": row["source_kind"], "source_id": row["source_id"], "locator": row["locator"],
            "excerpt": excerpt(row["body"], words, settings.excerpt_chars),
            "matched_by": [method for method in ("semantic", "keyword", "exact_key") if row[method]],
        })
    result["issues"] = list(issues.values())
    result["count"] = len(issues)
    return result
