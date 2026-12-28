from hashlib import sha256
from importlib.resources import files
import os
from uuid import uuid4

from pgvector.psycopg import register_vector
import psycopg
from psycopg.types.json import Jsonb
import pytest

from jira_indexing.model import LocalEncoder, model_fingerprint
from jira_indexing.pipeline import Settings, index, initialize
from jira_processing.pipeline import Settings as ExtractionSettings
from jira_processing.pipeline import initialize as init_extraction
from jira_processing.pipeline import process


def test_index_settings_from_common_env_and_profile(tmp_path):
    common = tmp_path / ".env"
    common.write_text(
        "COLLECTOR_DATABASE_URL=postgresql://example/staging\n"
        "JIRA_INDEX_MODEL_DIR=./models/bge\nJIRA_INDEX_BATCH_SIZE=16\n",
        encoding="utf-8",
    )
    profile = tmp_path / ".env.pay"
    profile.write_text("COLLECTOR_PROFILE=payments\nJIRA_INDEX_CPU_THREADS=2\n", encoding="utf-8")
    settings = Settings.load(common, profile)
    assert (settings.profile, settings.batch_size, settings.cpu_threads) == ("payments", 16, 2)
    assert settings.model_dir == tmp_path / "models" / "bge"
    assert "postgresql://" not in repr(settings)


def test_model_fingerprint_tracks_weights_and_rejects_custom_modules(tmp_path):
    config, weights, modules = [tmp_path / name for name in ("config.json", "model.safetensors", "modules.json")]
    config.write_text("{}")
    weights.write_bytes(b"version one")
    modules.write_text('[{"type":"sentence_transformers.models.Transformer","path":""}]')
    first = model_fingerprint(tmp_path)
    weights.write_bytes(b"version two")
    assert first != model_fingerprint(tmp_path)
    modules.write_text('[{"type":"custom_code.Class","path":""}]')
    with pytest.raises(ValueError, match="built-in"):
        model_fingerprint(tmp_path)


class FakeEncoder:
    dimensions = 3

    def __init__(self, fingerprint):
        self.fingerprint = fingerprint
        self.inputs = []

    def encode(self, texts):
        self.inputs.extend(texts)
        return [[1.0, 0.0, 0.0] for _ in texts]


@pytest.fixture(scope="session")
def real_encoder():
    path = os.getenv("JIRA_INDEX_TEST_MODEL_DIR")
    if not path:
        pytest.skip("Set JIRA_INDEX_TEST_MODEL_DIR to test real offline model inference")
    from pathlib import Path

    return LocalEncoder(Path(path), batch_size=2, cpu_threads=1)


def test_real_local_model_when_available(real_encoder):
    vectors = real_encoder.encode(["A synthetic checkout timeout", "A synthetic login failure"])
    assert len(vectors) == 2
    assert real_encoder.dimensions == len(vectors[0]) == 384
    assert vectors[0] != vectors[1]
    assert sum(component**2 for component in vectors[0]) == pytest.approx(1, abs=0.0001)


def test_pgvector_from_extraction_then_reuse_replace_and_expire(request):
    dsn = os.getenv("JIRA_INDEX_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set JIRA_INDEX_TEST_DATABASE_URL for the pgvector integration test")
    site, profile = uuid4(), "index_" + uuid4().hex[:12]
    settings = Settings(dsn, profile=profile, batch_size=1)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute(files("jira_collector").joinpath("schema.sql").read_text(encoding="utf-8"), prepare=False)
        init_extraction(ExtractionSettings(dsn, profile=profile))
        initialize(settings)
        register_vector(conn)
        try:
            for number in ("10", "20"):
                conn.execute(
                    """INSERT INTO jira_ingest.issues
                       (cloud_id, profile, issue_id, issue_key, project_key, issue_type, updated_at, payload)
                       VALUES (%s,%s,%s,%s,'PAY','Bug',CURRENT_TIMESTAMP,%s)""",
                    (site, profile, number, f"PAY-{number}", Jsonb({"fields": {"summary": "Checkout timeout"}})),
                )
            assert process(ExtractionSettings(dsn, profile=profile), 10)["passages"] == 2
            model = FakeEncoder("model-a")
            result = index(settings, 10, model=model)
            assert (result["indexed"], result["generated"], result["reused"]) == (2, 1, 1)
            assert model.inputs == ["Checkout timeout"]
            assert index(settings, 10, model=model)["indexed"] == 0
            assert conn.execute(
                """SELECT issue_key, vector_dims(embedding), embedding <=> '[1,0,0]'::vector
                   FROM jira_index.current_passages WHERE profile=%s AND search_text @@ plainto_tsquery('simple', 'timeout')
                   ORDER BY issue_key""", (profile,),
            ).fetchall() == [("PAY-10", 3, 0.0), ("PAY-20", 3, 0.0)]

            text = "Payment retry failed"
            conn.execute(
                "UPDATE jira_extract.passages SET body=%s, text_hash=%s WHERE profile=%s AND issue_id='10'",
                (text, sha256(text.encode()).hexdigest(), profile),
            )
            assert conn.execute(
                "SELECT count(*) FROM jira_index.current_passages WHERE profile=%s", (profile,),
            ).fetchone() == (1,)
            assert index(settings, 10, model=model)["generated"] == 1
            assert model.inputs[-1] == text

            upgraded = FakeEncoder("model-b")
            assert index(settings, 1, model=upgraded)["indexed"] == 1
            assert conn.execute(
                "SELECT model_fingerprint FROM jira_index.current_passages WHERE profile=%s", (profile,),
            ).fetchall() == [("model-b",)]
            assert index(settings, 10, model=upgraded)["indexed"] == 1
            if os.getenv("JIRA_INDEX_TEST_MODEL_DIR"):
                local_model = request.getfixturevalue("real_encoder")
                result = index(settings, 10, model=local_model)
                assert (result["indexed"], result["generated"], result["dimensions"]) == (2, 2, 384)
                assert conn.execute(
                    """SELECT vector_dims(embedding), model_fingerprint
                       FROM jira_index.current_passages WHERE profile=%s ORDER BY issue_key""", (profile,),
                ).fetchall() == [(384, local_model.fingerprint)] * 2
            conn.execute("DELETE FROM jira_ingest.issues WHERE cloud_id=%s", (site,))
            assert conn.execute(
                "SELECT count(*) FROM jira_index.embeddings WHERE profile=%s", (profile,),
            ).fetchone() == (0,)
        finally:
            conn.execute("DELETE FROM jira_ingest.issues WHERE cloud_id=%s", (site,))
            conn.execute("DELETE FROM jira_index.collections WHERE profile=%s", (profile,))
