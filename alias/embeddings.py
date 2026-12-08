"""Text embeddings through LM Studio (nomic-embed-text by default).

Used by the second brain for meaning-based search. If the embedding model is
missing or LM Studio is down, callers fall back to keyword search; a short
back-off keeps a dead server from slowing every search down.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

import numpy as np

from alias.config import Settings
from alias.llm import ModelClient, ModelError

log = logging.getLogger("alias.embeddings")
DOC_PREFIX = "search_document: "      # nomic-embed-text task prefixes
QUERY_PREFIX = "search_query: "
BACKOFF_S = 30.0


class Embedder:
    def __init__(self, get_settings: Callable[[], Settings], client_factory: Callable[[str], ModelClient] = ModelClient,
                 runtime: Any = None):
        self.get_settings = get_settings
        self.client_factory = client_factory
        self.runtime = runtime            # alias.runtime.Runtime: the "embedding" role may name another model/engine
        self._down_until = 0.0
        self.last_error: dict[str, str] | None = None

    def _target(self) -> tuple[str, str]:
        """(base_url, model) for embeddings."""
        s = self.get_settings()
        if not s.embedding_model.strip():
            return s.lm_url, ""          # turned off in Settings
        if self.runtime is not None:
            try:
                t = self.runtime.resolve("embedding", s)
                return t.base_url, t.model_key.strip()
            except ModelError:
                pass
        return s.lm_url, s.embedding_model.strip()

    def model(self) -> str:
        return self._target()[1]

    def available(self) -> bool:
        return bool(self.model()) and time.time() >= self._down_until

    def embed(self, texts: list[str]) -> np.ndarray:
        """Unit-length float32 vectors, one row per text. Raises ModelError."""
        base_url, model = self._target()
        if not model:
            raise ModelError("embed.off", "Meaning-based search is turned off (no embedding model set).")
        client = self.client_factory(base_url)
        try:
            vectors = client.embed(model, texts)
        except ModelError as exc:
            self._down_until = time.time() + BACKOFF_S
            self.last_error = exc.as_dict()
            raise
        finally:
            client.close()
        self.last_error = None
        return normalize(np.asarray(vectors, dtype=np.float32))


def normalize(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=-1, keepdims=True)
    norms[norms == 0] = 1.0
    return (m / norms).astype(np.float32)
