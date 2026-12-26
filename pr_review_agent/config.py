from __future__ import annotations

import hashlib
import json
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


DEFAULT_REVIEWABLE_EXTENSIONS = frozenset(
    {
        ".c",
        ".cpp",
        ".cs",
        ".css",
        ".dart",
        ".go",
        ".h",
        ".html",
        ".java",
        ".js",
        ".json",
        ".jsx",
        ".kt",
        ".less",
        ".php",
        ".py",
        ".r",
        ".rb",
        ".rs",
        ".scala",
        ".scss",
        ".sh",
        ".sql",
        ".svelte",
        ".swift",
        ".ts",
        ".tsx",
        ".vue",
        ".xml",
        ".yaml",
        ".yml",
    }
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
    )

    github_app_id: str | None = Field(default=None, validation_alias="GITHUB_APP_ID")
    github_private_key: str | None = Field(default=None, validation_alias="GITHUB_PRIVATE_KEY")
    github_webhook_secret: str | None = Field(default=None, validation_alias="GITHUB_WEBHOOK_SECRET")
    github_bot_login: str = Field(default="", validation_alias="GITHUB_BOT_LOGIN")
    groq_api_key: str | None = Field(default=None, validation_alias="GROQ_API_KEY")
    openai_api_key: str | None = Field(default=None, validation_alias="OPENAI_API_KEY")
    llm_provider: Literal["groq", "openai"] = Field(default="groq", validation_alias="LLM_PROVIDER")
    fallback_llm_provider: Literal["groq", "openai"] | None = Field(
        default=None,
        validation_alias="FALLBACK_LLM_PROVIDER",
    )
    review_model: str = Field(default="openai/gpt-oss-120b", validation_alias="REVIEW_MODEL")
    summary_model: str | None = Field(default="llama-3.3-70b-versatile", validation_alias="SUMMARY_MODEL")
    fallback_review_model: str | None = Field(default="llama-3.3-70b-versatile", validation_alias="FALLBACK_REVIEW_MODEL")
    fallback_summary_model: str | None = Field(default="llama-3.1-8b-instant", validation_alias="FALLBACK_SUMMARY_MODEL")
    port: int = Field(default=3000, validation_alias="PORT")
    environment: str = Field(default="production", validation_alias="NODE_ENV")
    log_level: str = Field(default="INFO", validation_alias="LOG_LEVEL")
    log_format: Literal["plain", "json"] = Field(default="plain", validation_alias="LOG_FORMAT")
    database_url: str | None = Field(default=None, validation_alias="DATABASE_URL")
    worker_lease_seconds: int = Field(default=60, ge=5, validation_alias="WORKER_LEASE_SECONDS")
    worker_heartbeat_seconds: int = Field(default=20, ge=1, validation_alias="WORKER_HEARTBEAT_SECONDS")
    worker_max_attempts: int = Field(default=3, ge=1, validation_alias="WORKER_MAX_ATTEMPTS")
    max_concurrent_per_installation: int = Field(
        default=2, ge=1, validation_alias="MAX_CONCURRENT_PER_INSTALLATION"
    )
    publication_mode: Literal["off", "shadow", "advisory", "blocking", "approval"] = Field(
        default="advisory",
        validation_alias="PUBLICATION_MODE",
    )
    review_engine: Literal["legacy", "pydantic_ai"] = Field(
        default="legacy",
        validation_alias="REVIEW_ENGINE",
    )
    allowed_fallback_providers: Annotated[tuple[str, ...], NoDecode] = Field(
        default_factory=tuple,
        validation_alias="ALLOWED_FALLBACK_PROVIDERS",
    )
    max_files_to_review: int = Field(default=10, ge=1, validation_alias="MAX_FILES_TO_REVIEW")
    max_file_size_kb: int = Field(default=100, ge=1, validation_alias="MAX_FILE_SIZE_KB")
    review_timeout_ms: int = Field(default=30000, ge=1, validation_alias="REVIEW_TIMEOUT_MS")
    max_patch_chars: int = Field(default=12000, ge=1, validation_alias="MAX_PATCH_CHARS")
    max_file_context_chars: int = Field(default=8000, ge=1, validation_alias="MAX_FILE_CONTEXT_CHARS")
    max_comments_per_review: int = Field(default=20, ge=0, validation_alias="MAX_COMMENTS_PER_REVIEW")
    review_simple_changes: bool = Field(default=False, validation_alias="REVIEW_SIMPLE_CHANGES")
    post_review_summary: bool = Field(default=True, validation_alias="POST_REVIEW_SUMMARY")
    enable_incremental_reviews: bool = Field(default=True, validation_alias="ENABLE_INCREMENTAL_REVIEWS")
    enable_conversation: bool = Field(default=True, validation_alias="ENABLE_CONVERSATION")
    enable_test_plan: bool = Field(default=True, validation_alias="ENABLE_TEST_PLAN")
    config_file_path: str = Field(default=".pr_review_agent.toml", validation_alias="CONFIG_FILE_PATH")
    delivery_ttl_seconds: int = Field(default=900, ge=1, validation_alias="DELIVERY_TTL_SECONDS")
    include_patterns: Annotated[tuple[str, ...], NoDecode] = Field(
        default_factory=tuple, validation_alias="INCLUDE_PATTERNS"
    )
    exclude_patterns: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("*.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock"),
        validation_alias="EXCLUDE_PATTERNS",
    )
    bot_aliases: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("@pr-review-agent", "@agent"),
        validation_alias="BOT_ALIASES",
    )
    ignore_keywords: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("@agent ignore", "@pr-review-agent ignore"),
        validation_alias="IGNORE_KEYWORDS",
    )
    summary_only_keywords: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("@agent summary-only", "@pr-review-agent summary-only"),
        validation_alias="SUMMARY_ONLY_KEYWORDS",
    )
    staff_review_commands: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("/staff-review",),
        validation_alias="STAFF_REVIEW_COMMANDS",
    )
    authorized_rerun_associations: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("OWNER", "MEMBER", "COLLABORATOR"),
        validation_alias="AUTHORIZED_RERUN_ASSOCIATIONS",
    )
    generated_markers: Annotated[tuple[str, ...], NoDecode] = Field(
        default=(
            "@generated",
            "generated by",
            "auto-generated",
            "automatically generated",
            "do not edit",
        ),
        validation_alias="GENERATED_MARKERS",
    )
    request_parallelism: int = Field(default=3, ge=1, validation_alias="REQUEST_PARALLELISM")
    webhook_actions: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("opened", "synchronize", "reopened", "ready_for_review"),
        validation_alias="WEBHOOK_ACTIONS",
    )
    reviewable_extensions: frozenset[str] = Field(default=DEFAULT_REVIEWABLE_EXTENSIONS)
    fallback_groq_api_key: str | None = Field(default=None, validation_alias="FALLBACK_GROQ_API_KEY")
    fallback_openai_api_key: str | None = Field(default=None, validation_alias="FALLBACK_OPENAI_API_KEY")

    @field_validator(
        "include_patterns",
        "exclude_patterns",
        "bot_aliases",
        "ignore_keywords",
        "summary_only_keywords",
        "staff_review_commands",
        "authorized_rerun_associations",
        "allowed_fallback_providers",
        "generated_markers",
        "webhook_actions",
        mode="before",
    )
    @classmethod
    def _parse_csv_values(cls, value: Any) -> tuple[str, ...]:
        if value is None or value == "":
            return ()
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return ()
            if stripped.startswith("["):
                try:
                    decoded = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError("Invalid JSON array for list setting") from exc
                if not isinstance(decoded, list):
                    raise ValueError("JSON setting must be an array")
                return tuple(str(item).strip() for item in decoded if str(item).strip())
            return tuple(item.strip() for item in stripped.split(",") if item.strip())
        if isinstance(value, (list, tuple, set, frozenset)):
            return tuple(str(item).strip() for item in value if str(item).strip())
        raise ValueError("List setting must be a comma-separated string, JSON array, or sequence")

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> str:
        return str(value or "INFO").upper()

    @property
    def api_key(self) -> str | None:
        if self.llm_provider == "groq":
            return self.groq_api_key
        return self.openai_api_key

    @property
    def fallback_api_key(self) -> str | None:
        if self.fallback_llm_provider == "groq":
            return self.fallback_groq_api_key or self.groq_api_key
        if self.fallback_llm_provider == "openai":
            return self.fallback_openai_api_key or self.openai_api_key
        return None

    @property
    def normalized_private_key(self) -> str | None:
        if not self.github_private_key:
            return None
        key = self.github_private_key.strip()
        if len(key) >= 2 and key[0] == key[-1] and key[0] in {"'", '"'}:
            key = key[1:-1]
        key = key.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\r\n", "\n")
        return key.strip()

    @property
    def resolved_summary_model(self) -> str:
        return self.summary_model or self.review_model

    @property
    def resolved_fallback_review_model(self) -> str:
        return self.fallback_review_model or self.review_model

    @property
    def resolved_fallback_summary_model(self) -> str:
        return self.fallback_summary_model or self.resolved_summary_model

    def missing_runtime_variables(self) -> tuple[str, ...]:
        missing = []
        if not self.github_app_id:
            missing.append("GITHUB_APP_ID")
        if not self.github_private_key:
            missing.append("GITHUB_PRIVATE_KEY")
        if not self.github_webhook_secret:
            missing.append("GITHUB_WEBHOOK_SECRET")
        if not self.api_key:
            missing.append("GROQ_API_KEY" if self.llm_provider == "groq" else "OPENAI_API_KEY")
        return tuple(missing)

    def validate_runtime(self) -> None:
        missing = self.missing_runtime_variables()
        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

    def should_review_path(self, path: str) -> bool:
        from pr_review_agent.diff import matches_glob

        suffix = Path(path).suffix.lower()
        if suffix not in self.reviewable_extensions:
            return False
        if self.include_patterns and not any(matches_glob(path, pattern) for pattern in self.include_patterns):
            return False
        if any(matches_glob(path, pattern) for pattern in self.exclude_patterns):
            return False
        return True

    def should_ignore_pr(self, text: str) -> bool:
        lowered = text.lower()
        return any(keyword.lower() in lowered for keyword in self.ignore_keywords)

    def is_summary_only(self, text: str) -> bool:
        lowered = text.lower()
        return any(keyword.lower() in lowered for keyword in self.summary_only_keywords)

    def is_bot_mentioned(self, text: str) -> bool:
        lowered = text.lower()
        return any(alias.lower() in lowered for alias in self.bot_aliases)

    def is_authorized_rerun_actor(self, author_association: str | None) -> bool:
        if not author_association:
            return False
        allowed = {item.upper() for item in self.authorized_rerun_associations}
        return author_association.strip().upper() in allowed

    def extract_staff_review_prompt(self, text: str) -> str | None:
        lines = (text or "").splitlines()
        first_idx = next((i for i, line in enumerate(lines) if line.strip()), None)
        if first_idx is None:
            return None
        first_line = lines[first_idx].lstrip()
        if first_line.startswith((">", "```", "~~~")):
            return None
        first_lower = first_line.lower()
        remainder = "\n".join(lines[first_idx + 1 :]).strip()
        for command in self.staff_review_commands:
            normalized = command.strip()
            if not normalized:
                continue
            normalized_lower = normalized.lower()
            if first_lower == normalized_lower:
                return remainder
            prefix = f"{normalized_lower} "
            if first_lower.startswith(prefix):
                inline_prompt = first_line[len(normalized) :].strip()
                return f"{inline_prompt}\n{remainder}".strip() if remainder else inline_prompt
        return None

    def with_overrides(self, overrides: dict[str, Any]) -> "Settings":
        allowed = {
            "review_model",
            "summary_model",
            "fallback_review_model",
            "fallback_summary_model",
            "max_files_to_review",
            "max_comments_per_review",
            "review_simple_changes",
            "post_review_summary",
            "enable_incremental_reviews",
            "enable_conversation",
            "enable_test_plan",
            "include_patterns",
            "exclude_patterns",
            "ignore_keywords",
            "summary_only_keywords",
            "staff_review_commands",
            "bot_aliases",
            "generated_markers",
        }
        normalized = {key: value for key, value in overrides.items() if key in allowed and value is not None}
        merged = self.model_dump()
        merged.update(normalized)
        return Settings.model_validate(merged)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def parse_repo_config(content: str) -> dict[str, Any]:
    data = tomllib.loads(content)
    section = data.get("review") or data.get("pr_review_agent") or data
    if not isinstance(section, dict):
        return {}
    return section
