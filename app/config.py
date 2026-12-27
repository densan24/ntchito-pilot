"""Configuration loader.

Reads config.yaml plus .env. Anything the user might change lives in the YAML;
anything secret lives in the environment.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


@dataclass
class Config:
    raw: dict[str, Any] = field(default_factory=dict)

    # convenience accessors -------------------------------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    # secrets ---------------------------------------------------------------
    @property
    def arena_key(self) -> str | None:
        return os.getenv("ARENA_API_KEY") or None

    @property
    def anthropic_key(self) -> str | None:
        """Legacy/Anthropic-named accessor — resolves to whichever LLM is configured."""
        provider = str(self.get("llm.provider", "anthropic")).lower()
        if provider == "arena":
            return self.arena_key
        return os.getenv("ANTHROPIC_API_KEY") or None

    @property
    def llm_provider(self) -> str:
        return str(self.get("llm.provider", "anthropic")).lower()

    @property
    def llm_key(self) -> str | None:
        if self.llm_provider in ("none", "off", "template", ""):
            return None  # no-AI mode: letters come from the template, scoring from keywords
        if self.llm_provider == "gemini":
            return os.getenv("GEMINI_API_KEY") or None
        if self.llm_provider == "arena":
            return self.arena_key
        return os.getenv("ANTHROPIC_API_KEY") or None

    @property
    def llm_base_url(self) -> str:
        # Anthropic-compatible gateway root (no trailing /v1/messages).
        default = "https://api.arena.ai" if self.llm_provider == "arena" else "https://api.anthropic.com"
        return str(self.get("llm.base_url") or default).rstrip("/")

    @property
    def llm_model(self) -> str:
        if self.llm_provider == "gemini":
            return str(self.get("llm.model") or "gemini-2.5-flash")
        default = "coding-router-preview" if self.llm_provider == "arena" else "claude-sonnet-4-5"
        return str(self.get("llm.model") or self.get("matching.claude_model") or default)

    @property
    def llm_url(self) -> str:
        # Anthropic Messages API path on top of the gateway root.
        return f"{self.llm_base_url}/v1/messages"

    @property
    def telegram_token(self) -> str | None:
        return os.getenv("TELEGRAM_BOT_TOKEN") or None

    @property
    def telegram_chat_id(self) -> str | None:
        return os.getenv("TELEGRAM_CHAT_ID") or None

    @property
    def telegram_approver_id(self) -> str | None:
        return os.getenv("TELEGRAM_APPROVER_ID") or self.telegram_chat_id

    @property
    def gmail_address(self) -> str | None:
        return os.getenv("GMAIL_ADDRESS") or None

    @property
    def gmail_allowed_sender(self) -> str | None:
        return os.getenv("GMAIL_ALLOWED_SENDER") or self.gmail_address

    @property
    def credentials_dir(self) -> Path:
        return ROOT / (os.getenv("GMAIL_CREDENTIALS_DIR") or "credentials")

    @property
    def token_path(self) -> Path:
        return self.credentials_dir / "token.json"

    @property
    def client_secret_path(self) -> Path:
        return self.credentials_dir / "client_secret.json"

    # derived behaviour -----------------------------------------------------
    @property
    def dry_run(self) -> bool:
        if os.getenv("JOBBOT_FORCE_DRY_RUN") == "1":
            return True
        return bool(self.get("sending.dry_run", True))

    @property
    def approval_mode(self) -> str:
        return str(self.get("sending.approval_mode", "A")).upper()

    @property
    def db_path(self) -> Path:
        raw = os.getenv("JOBBOT_DB_PATH") or self.get("database.path", "data/jobbot.db")
        p = Path(raw)
        return p if p.is_absolute() else ROOT / p

    @property
    def profile_json(self) -> Path:
        return ROOT / str(self.get("profile.profile_json", "data/profile.json"))

    @property
    def cv_pdf(self) -> Path:
        return ROOT / str(self.get("profile.cv_pdf", "documents/cv/Daniel_Mikwala_CV.pdf"))

    def resolve(self, relative: str) -> Path:
        p = Path(relative)
        return p if p.is_absolute() else ROOT / p


def load_config(path: str | Path | None = None) -> Config:
    cfg_path = Path(path) if path else ROOT / "config.yaml"
    if not cfg_path.exists():
        raise FileNotFoundError(f"config.yaml not found at {cfg_path}")
    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    return Config(raw=raw)
