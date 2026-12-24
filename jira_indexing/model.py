"""Load an approved Sentence Transformers model from disk and encode on CPU."""

from collections.abc import Sequence
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
from typing import Protocol


ENCODING_VERSION = "normalized-cpu-v1"
SAFE_MODULES = {"Transformer", "Pooling", "Normalize"}


class Encoder(Protocol):
    dimensions: int
    fingerprint: str

    def encode(self, texts: Sequence[str]) -> list[list[float]]: ...


def model_fingerprint(directory: Path) -> str:
    expected_files = ("modules.json", "config.json", "model.safetensors")
    if not directory.is_dir() or any(not (directory / name).is_file() for name in expected_files):
        raise ValueError("JIRA_INDEX_MODEL_DIR must contain a local Sentence Transformers model with Safetensors weights")
    try:
        modules = json.loads((directory / "modules.json").read_text(encoding="utf-8"))
        if not isinstance(modules, list) or not modules:
            raise ValueError
        for module in modules:
            name, relative = module["type"], module["path"]
            if name not in {f"sentence_transformers.models.{module}" for module in SAFE_MODULES}:
                raise ValueError
            if not (directory / relative).resolve().is_relative_to(directory):
                raise ValueError
    except (KeyError, TypeError, ValueError, OSError):
        raise ValueError("The local model must use the built-in Transformer, Pooling and Normalize modules") from None

    digest = sha256(ENCODING_VERSION.encode())
    suffixes = {".json", ".txt", ".model", ".safetensors"}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if any(part.startswith(".") for part in relative.parts) or not path.is_file() or path.suffix not in suffixes:
            continue
        if not path.resolve().is_relative_to(directory):
            raise ValueError("The model folder must contain local files")
        digest.update(relative.as_posix().encode())
        digest.update(b"\x00")
        with path.open("rb") as stream:
            digest.update(file_digest(stream, "sha256").digest())
    return digest.hexdigest()


class LocalEncoder:
    def __init__(self, directory: Path, batch_size: int, cpu_threads: int):
        directory = directory.resolve()
        self.fingerprint = model_fingerprint(directory)
        self.batch_size = batch_size
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"

        import torch
        from sentence_transformers import SentenceTransformer

        torch.set_num_threads(cpu_threads)
        try:
            self.model = SentenceTransformer(
                str(directory), device="cpu", trust_remote_code=False, local_files_only=True,
                model_kwargs={"use_safetensors": True},
            )
        except (OSError, RuntimeError, ValueError):
            raise ValueError("Could not load the local model. Check that its tokenizer, config and weights were copied") from None
        dimension_method = getattr(self.model, "get_embedding_dimension", None) or self.model.get_sentence_embedding_dimension
        dimensions = dimension_method()
        if type(dimensions) is not int or not 1 <= dimensions <= 16000:
            raise ValueError("The model returned an invalid embedding dimension")
        self.dimensions = dimensions

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = self.model.encode(
            list(texts), batch_size=self.batch_size, normalize_embeddings=True,
            convert_to_numpy=True, show_progress_bar=False,
        )
        return vectors.tolist()
