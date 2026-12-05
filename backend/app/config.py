import os
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

# Anchor .env to backend/ so CLI scripts and tests load keys regardless of CWD.
BACKEND_DIR = Path(__file__).resolve().parents[1]

_DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
_DEFAULT_GEMINI_JUDGE_MODEL = "gemini-2.5-pro"
_DEFAULT_NVIDIA_MODEL = "mistralai/mistral-large-2-instruct"
_DEFAULT_NVIDIA_JUDGE_MODEL = "meta/llama-3.3-70b-instruct"
_DEFAULT_GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
_DEFAULT_NVIDIA_EMBEDDING_MODEL = "nvidia/nv-embedqa-e5-v5"


class Settings(BaseSettings):
    APP_NAME: str = "Zero500"
    APP_VERSION: str = "0.4.0"
    DEBUG: bool = True

    # Provider selection: "nvidia" or "gemini".
    # If left empty, auto-selects "nvidia" when NVIDIA_API_KEY is set, else "gemini".
    LLM_PROVIDER: str = ""
    LLM_MODEL: str = ""
    LLM_JUDGE_PROVIDER: str = ""
    LLM_JUDGE_MODEL: str = ""

    # Gemini Configuration
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = _DEFAULT_GEMINI_MODEL
    GEMINI_JUDGE_MODEL: str = _DEFAULT_GEMINI_JUDGE_MODEL

    # NVIDIA NIM Configuration (OpenAI-compatible endpoint)
    NVIDIA_API_KEY: str = ""
    NVIDIA_BASE_URL: str = "https://integrate.api.nvidia.com/v1"
    NVIDIA_MODEL: str = _DEFAULT_NVIDIA_MODEL
    NVIDIA_JUDGE_MODEL: str = _DEFAULT_NVIDIA_JUDGE_MODEL
    NVIDIA_MAX_TOKENS: int = 4096
    NVIDIA_TIMEOUT_SECONDS: float = 180.0
    NVIDIA_STREAM: bool = True
    NVIDIA_ENABLE_THINKING: bool = False

    # Database Configuration
    DATABASE_URL: str = ""

    # Embedding & Chunking Configuration
    # EMBEDDING_PROVIDER: "gemini" or "nvidia" (auto-selects gemini if GEMINI_API_KEY is set, else nvidia)
    EMBEDDING_PROVIDER: str = ""
    EMBEDDING_MODEL: str = _DEFAULT_GEMINI_EMBEDDING_MODEL
    NVIDIA_EMBEDDING_MODEL: str = _DEFAULT_NVIDIA_EMBEDDING_MODEL
    EMBEDDING_DIMENSIONS: int = 768
    CHUNK_SIZE: int = 500
    CHUNK_OVERLAP: int = 50

    # RAG Retrieval & Grounding Configuration
    RETRIEVAL_MODE: Literal["none", "dense", "hybrid"] = "hybrid"
    RETRIEVAL_TOP_K: int = 3
    MIN_RETRIEVAL_SIMILARITY: float = 0.64
    ENABLE_RERANKER: bool = True
    PROMPT_VERSION: str = "v2.0-grounded-hybrid-rag"

    model_config = SettingsConfigDict(
        env_file=(".env", str(BACKEND_DIR / ".env")),
        extra="ignore",
    )

    def resolve_llm_provider(self) -> str:
        raw = (os.environ.get("LLM_PROVIDER") or self.LLM_PROVIDER or "").strip().lower()
        if raw:
            return raw
        if (os.environ.get("NVIDIA_API_KEY") or self.NVIDIA_API_KEY or "").strip():
            return "nvidia"
        return "gemini"

    def resolve_llm_model(self, provider: str | None = None) -> str:
        resolved_provider = (
            provider.strip().lower() if provider else self.resolve_llm_provider()
        )
        explicit = (os.environ.get("LLM_MODEL") or self.LLM_MODEL or "").strip()
        if explicit:
            return explicit
        if resolved_provider == "nvidia":
            return (
                os.environ.get("NVIDIA_MODEL") or self.NVIDIA_MODEL or _DEFAULT_NVIDIA_MODEL
            ).strip()
        return (
            os.environ.get("GEMINI_MODEL") or self.GEMINI_MODEL or _DEFAULT_GEMINI_MODEL
        ).strip()

    def resolve_judge_provider(self) -> str:
        raw = (
            os.environ.get("LLM_JUDGE_PROVIDER") or self.LLM_JUDGE_PROVIDER or ""
        ).strip().lower()
        return raw or self.resolve_llm_provider()

    def resolve_judge_model(self, provider: str | None = None) -> str:
        resolved_provider = (
            provider.strip().lower() if provider else self.resolve_judge_provider()
        )
        explicit = (os.environ.get("LLM_JUDGE_MODEL") or self.LLM_JUDGE_MODEL or "").strip()
        if explicit:
            return explicit
        if resolved_provider == "nvidia":
            return (
                os.environ.get("NVIDIA_JUDGE_MODEL")
                or self.NVIDIA_JUDGE_MODEL
                or _DEFAULT_NVIDIA_JUDGE_MODEL
            ).strip()
        return (
            os.environ.get("GEMINI_JUDGE_MODEL")
            or self.GEMINI_JUDGE_MODEL
            or _DEFAULT_GEMINI_JUDGE_MODEL
        ).strip()

    def resolve_embedding_provider(self) -> str:
        raw = (
            os.environ.get("EMBEDDING_PROVIDER") or self.EMBEDDING_PROVIDER or ""
        ).strip().lower()
        if raw:
            return raw
        if (os.environ.get("GEMINI_API_KEY") or self.GEMINI_API_KEY or "").strip():
            return "gemini"
        if (os.environ.get("NVIDIA_API_KEY") or self.NVIDIA_API_KEY or "").strip():
            return "nvidia"
        return "gemini"

    def resolve_embedding_model(self, provider: str | None = None) -> str:
        resolved_provider = (
            provider.strip().lower() if provider else self.resolve_embedding_provider()
        )
        if resolved_provider == "nvidia":
            return (
                os.environ.get("NVIDIA_EMBEDDING_MODEL")
                or self.NVIDIA_EMBEDDING_MODEL
                or _DEFAULT_NVIDIA_EMBEDDING_MODEL
            ).strip()
        return (
            os.environ.get("EMBEDDING_MODEL")
            or self.EMBEDDING_MODEL
            or _DEFAULT_GEMINI_EMBEDDING_MODEL
        ).strip()


settings = Settings()
