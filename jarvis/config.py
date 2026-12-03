"""Jarvis settings. Every value can be overridden with an environment variable."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    # Brain
    model: str = os.environ.get("JARVIS_MODEL", "claude-opus-5-5")
    # low | medium | high | xhigh | max  (Opus 5.5 defaults to medium if unset)
    effort: str = os.environ.get("JARVIS_EFFORT", "medium")
    max_tokens: int = int(os.environ.get("JARVIS_MAX_TOKENS", "64000"))
    max_steps: int = int(os.environ.get("JARVIS_MAX_STEPS", "40"))

    # Optional API features. Each is dropped automatically if the API rejects it.
    use_fallbacks: bool = _bool("JARVIS_FALLBACKS", True)      # refusal fallbacks
    use_compaction: bool = _bool("JARVIS_COMPACTION", True)    # long-chat compaction
    use_web: bool = _bool("JARVIS_WEB", True)                  # web search + fetch

    # Where Jarvis keeps its state (conversations, memory, tasks, plugins)
    home: Path = field(default_factory=lambda: Path(
        os.environ.get("JARVIS_HOME", Path.home() / ".jarvis")).expanduser())
    # Default working directory for shell commands and relative paths
    workdir: Path = field(default_factory=lambda: Path(
        os.environ.get("JARVIS_WORKDIR", Path.home())).expanduser())

    # Safety: when False, shell commands and file writes need your approval
    auto_approve: bool = _bool("JARVIS_AUTO_APPROVE", False)
    approval_timeout: int = int(os.environ.get("JARVIS_APPROVAL_TIMEOUT", "300"))

    host: str = os.environ.get("JARVIS_HOST", "127.0.0.1")
    port: int = int(os.environ.get("JARVIS_PORT", "8765"))
    user_name: str = os.environ.get("JARVIS_USER_NAME", "")

    def __post_init__(self) -> None:
        for sub in ("conversations", "plugins"):
            (self.home / sub).mkdir(parents=True, exist_ok=True)

    @property
    def conversations_dir(self) -> Path:
        return self.home / "conversations"

    @property
    def plugins_dir(self) -> Path:
        return self.home / "plugins"


settings = Settings()
