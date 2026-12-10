"""Runtime settings, read once from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    return int(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    # Where Twilio can reach this server, e.g. https://makecall.fly.dev (no trailing slash).
    public_url: str = "http://localhost:8000"
    db_path: str = "makecall.db"

    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""

    # The conversation model. Every turn of the call goes through it, so a faster
    # model means shorter pauses on the line; see README "Latency".
    model: str = "claude-opus-5-5"
    effort: str = "low"
    summary_model: str = "claude-opus-5-5"

    # Guardrails.
    allowed_prefixes: tuple[str, ...] = ("+1",)
    daily_call_limit: int = 20
    max_call_minutes: int = 10
    timezone: str = "America/Los_Angeles"

    # Optional voice overrides; empty means Twilio's default for the language.
    tts_provider: str = ""
    voice_en: str = ""
    voice_zh: str = ""

    # Seconds of silence after pickup before the agent speaks first.
    opener_delay_s: float = 3.5
    # Multiplier on the estimated time to finish speaking before hanging up.
    # Tests set it to 0.
    speech_wait_factor: float = 1.0

    @property
    def ws_base(self) -> str:
        if self.public_url.startswith("https://"):
            return "wss://" + self.public_url[len("https://"):]
        if self.public_url.startswith("http://"):
            return "ws://" + self.public_url[len("http://"):]
        return self.public_url

    @property
    def twilio_configured(self) -> bool:
        return bool(self.twilio_account_sid and self.twilio_auth_token and self.twilio_from_number)

    @classmethod
    def from_env(cls) -> "Settings":
        prefixes = tuple(p.strip() for p in _env("MAKECALL_ALLOWED_PREFIXES", "+1").split(",") if p.strip())
        return cls(
            public_url=_env("MAKECALL_PUBLIC_URL", "http://localhost:8000").rstrip("/"),
            db_path=_env("MAKECALL_DB", "makecall.db"),
            twilio_account_sid=_env("TWILIO_ACCOUNT_SID"),
            twilio_auth_token=_env("TWILIO_AUTH_TOKEN"),
            twilio_from_number=_env("TWILIO_FROM_NUMBER"),
            model=_env("MAKECALL_MODEL", "claude-opus-5-5"),
            effort=_env("MAKECALL_EFFORT", "low"),
            summary_model=_env("MAKECALL_SUMMARY_MODEL", "claude-opus-5-5"),
            allowed_prefixes=prefixes,
            daily_call_limit=_env_int("MAKECALL_DAILY_CALL_LIMIT", 20),
            max_call_minutes=_env_int("MAKECALL_MAX_CALL_MINUTES", 10),
            timezone=_env("MAKECALL_TIMEZONE", "America/Los_Angeles"),
            tts_provider=_env("MAKECALL_TTS_PROVIDER"),
            voice_en=_env("MAKECALL_VOICE_EN"),
            voice_zh=_env("MAKECALL_VOICE_ZH"),
        )
