"""Incrementally index the current redacted Jira passages."""

from dataclasses import dataclass, field
from hashlib import sha256
from importlib.resources import files
from math import isfinite
from pathlib import Path
import re
from typing import Any

from dotenv import dotenv_values
from pgvector import Vector
from pgvector.psycopg import register_vector
import psycopg
from psycopg.rows import dict_row

from .model import Encoder, LocalEncoder


def load_env_values(env_file: Path, profile_file: Path | None) -> dict[str, str | None]:
    if not env_file.is_file():
        raise ValueError("The selected .env file was not found")
    values = dotenv_values(env_file, interpolate=False)
    if profile_file is not None:
        if not profile_file.is_file():
            raise ValueError("The collection .env file was not found")
        overrides = dotenv_values(profile_file, interpolate=False)
        if not overrides.get("COLLECTOR_PROFILE"):
            raise ValueError("Set COLLECTOR_PROFILE in the collection .env file")
        values.update(overrides)
    return values


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    profile: str = "default"
    model_dir: Path | None = None
    batch_size: int = 32
    cpu_threads: int = 4

    @classmethod
    def load(cls, env_file: Path, profile_file: Path | None = None) -> "Settings":
        values = load_env_values(env_file, profile_file)
        dsn = values.get("JIRA_INDEX_DATABASE_URL") or values.get("COLLECTOR_DATABASE_URL")
        if not dsn:
            raise ValueError("Set JIRA_INDEX_DATABASE_URL or COLLECTOR_DATABASE_URL")
        profile = values.get("COLLECTOR_PROFILE") or "default"
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", profile):
            raise ValueError("Invalid COLLECTOR_PROFILE")

        def positive_integer(key: str, default: int, maximum: int) -> int:
            value = values.get(key) or str(default)
            if not value.isdecimal() or not 1 <= int(value) <= maximum:
                raise ValueError(f"{key} must be between 1 and {maximum}")
            return int(value)

        model_dir = values.get("JIRA_INDEX_MODEL_DIR")
        return cls(
            dsn, profile,
            (env_file.resolve().parent / model_dir).resolve() if model_dir else None,
            positive_integer("JIRA_INDEX_BATCH_SIZE", 32, 128),
            positive_integer("JIRA_INDEX_CPU_THREADS", 4, 64),
        )


def initialize(settings: Settings) -> None:
    schema = files("jira_indexing").joinpath("schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(settings.database_url) as conn:
        extension = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') AND to_regtype('vector') IS NOT NULL",
        ).fetchone()
        if not extension[0]:
            raise ValueError("Install pgvector and run CREATE EXTENSION vector in this PostgreSQL database first")
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('defect-watchdog/index/schema', 0))")
        conn.execute(schema, prepare=False)


class Indexer:
    def __init__(self, db: psycopg.Connection, settings: Settings, model: Encoder):
        self.db = db
        self.settings = settings
        self.model = model

    def run(self, limit: int, issue_key: str | None) -> dict[str, int | str]:
        lock = self.db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS acquired",
            (f"defect-watchdog/index/{self.settings.profile}",),
        ).fetchone()
        if not lock["acquired"]:
            raise ValueError("An indexing run is already active for this Jira collection")
        stats = {"selected": 0, "indexed": 0, "generated": 0, "reused": 0, "source_changed": 0, "removed": 0}
        while stats["selected"] < limit:
            rows = self.next_passages(min(self.settings.batch_size, limit - stats["selected"]), issue_key)
            if not rows:
                break
            stats["selected"] += len(rows)
            vectors, generated = self.vectors_for(rows)
            stats["generated"] += generated
            stats["reused"] += len(rows) - generated
            try:
                indexed = self.save(rows, vectors)
            except psycopg.errors.ForeignKeyViolation as error:
                if error.diag.constraint_name != "embeddings_ingest_issue_fk":
                    raise
                indexed = 0
            stats["indexed"] += indexed
            stats["source_changed"] += len(rows) - indexed
        stats["removed"] = self.prune()
        return {
            "profile": self.settings.profile, "model_fingerprint": self.model.fingerprint,
            "dimensions": self.model.dimensions, **stats,
        }

    def next_passages(self, count: int, issue_key: str | None) -> list[dict[str, Any]]:
        return self.db.execute(
            """SELECT p.cloud_id, p.profile, p.issue_id, p.ordinal, p.body, p.text_hash
               FROM jira_extract.current_passages p
               LEFT JOIN jira_index.embeddings e USING (cloud_id, profile, issue_id, ordinal)
               WHERE p.profile = %s AND (%s::text IS NULL OR p.issue_key = %s)
                 AND (e.text_hash IS DISTINCT FROM p.text_hash
                   OR e.model_fingerprint IS DISTINCT FROM %s OR e.dimensions IS DISTINCT FROM %s)
               ORDER BY p.cloud_id, p.issue_id, p.ordinal
               LIMIT %s""",
            (self.settings.profile, issue_key, issue_key, self.model.fingerprint, self.model.dimensions, count),
        ).fetchall()

    def vectors_for(self, rows: list[dict[str, Any]]) -> tuple[dict[str, Any], int]:
        unique = {}
        for row in rows:
            if sha256(row["body"].encode()).hexdigest() != row["text_hash"]:
                raise ValueError("An extracted passage does not match its text hash. Reprocess the Jira issue.")
            unique[row["text_hash"]] = row["body"]
        cached = self.db.execute(
            """SELECT DISTINCT ON (text_hash) text_hash, embedding
               FROM jira_index.embeddings
               WHERE profile = %s AND model_fingerprint = %s AND dimensions = %s AND text_hash = ANY(%s)
               ORDER BY text_hash""",
            (self.settings.profile, self.model.fingerprint, self.model.dimensions, list(unique)),
        ).fetchall()
        vectors = {}
        for row in cached:
            value = row["embedding"]
            vectors[row["text_hash"]] = value if isinstance(value, Vector) else Vector(value)
        missing = {key: text for key, text in unique.items() if key not in vectors}
        if missing:
            generated = self.model.encode(list(missing.values()))
            if len(generated) != len(missing):
                raise ValueError("The local model did not return one embedding per passage")
            for key, embedding in zip(missing, generated, strict=True):
                if (
                    len(embedding) != self.model.dimensions
                    or not all(isfinite(component) for component in embedding)
                    or not any(embedding)
                ):
                    raise ValueError("The local model returned an invalid embedding")
                vectors[key] = Vector(embedding)
        return vectors, len(missing)

    def save(self, rows: list[dict[str, Any]], vectors: dict[str, Any]) -> int:
        with self.db.transaction():
            saved = self.db.execute(
                """INSERT INTO jira_index.embeddings
                     (cloud_id, profile, issue_id, ordinal, text_hash, model_fingerprint, dimensions, embedding, search_text)
                   SELECT p.cloud_id, p.profile, p.issue_id, p.ordinal, p.text_hash,
                          %s, %s, item.embedding, to_tsvector('simple', p.body)
                   FROM unnest(%s::uuid[], %s::text[], %s::integer[], %s::text[], %s::vector[])
                       AS item (cloud_id, issue_id, ordinal, text_hash, embedding)
                   JOIN jira_extract.current_passages p
                       ON p.cloud_id = item.cloud_id AND p.issue_id = item.issue_id
                          AND p.ordinal = item.ordinal AND p.text_hash = item.text_hash
                   WHERE p.profile = %s
                   ON CONFLICT (cloud_id, profile, issue_id, ordinal) DO UPDATE SET
                       text_hash = EXCLUDED.text_hash, model_fingerprint = EXCLUDED.model_fingerprint,
                       dimensions = EXCLUDED.dimensions, embedding = EXCLUDED.embedding,
                       search_text = EXCLUDED.search_text, indexed_at = CURRENT_TIMESTAMP""",
                (
                    self.model.fingerprint, self.model.dimensions,
                    [row["cloud_id"] for row in rows], [row["issue_id"] for row in rows],
                    [row["ordinal"] for row in rows], [row["text_hash"] for row in rows],
                    [vectors[row["text_hash"]] for row in rows], self.settings.profile,
                ),
            )
            indexed = saved.rowcount
            if indexed:
                self.db.execute(
                    """INSERT INTO jira_index.collections (profile, model_fingerprint, dimensions)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (profile) DO UPDATE SET model_fingerprint = EXCLUDED.model_fingerprint,
                         dimensions = EXCLUDED.dimensions, activated_at = CURRENT_TIMESTAMP
                       WHERE jira_index.collections.model_fingerprint IS DISTINCT FROM EXCLUDED.model_fingerprint""",
                    (self.settings.profile, self.model.fingerprint, self.model.dimensions),
                )
        return indexed

    def prune(self) -> int:
        result = self.db.execute(
            """DELETE FROM jira_index.embeddings e WHERE e.profile = %s
               AND NOT EXISTS (
                   SELECT 1 FROM jira_extract.passages p
                   WHERE p.cloud_id = e.cloud_id AND p.profile = e.profile AND p.issue_id = e.issue_id
                         AND p.ordinal = e.ordinal AND p.text_hash = e.text_hash
               )""", (self.settings.profile,),
        )
        return result.rowcount


def index(settings: Settings, limit: int, issue_key: str | None = None, model: Encoder | None = None) -> dict:
    if model is None:
        if settings.model_dir is None:
            raise ValueError("Set JIRA_INDEX_MODEL_DIR to the local embedding model folder")
        model = LocalEncoder(settings.model_dir, settings.batch_size, settings.cpu_threads)
    with psycopg.connect(settings.database_url, autocommit=True, row_factory=dict_row) as db:
        register_vector(db)
        return Indexer(db, settings, model).run(limit, issue_key)
