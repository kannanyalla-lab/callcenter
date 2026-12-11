"""Process-wide settings, read from environment variables (or a .env file)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Postgres in production, e.g. postgresql+psycopg://user:pass@host/db
    database_url: str = "sqlite:///./callcenter.db"

    # Platform admin key. Every /admin and /dev request must send it as X-Admin-Key.
    admin_api_key: str = "change-me"

    # Claude. Credentials come from ANTHROPIC_API_KEY (read by the SDK itself).
    claude_model: str = "claude-opus-5-5"
    claude_effort: str = "medium"  # low | medium | high | xhigh | max
    claude_max_tokens: int = 4000
    # Opt in to server-side refusal fallbacks (supported on claude-opus-5-5).
    claude_fallbacks: bool = True

    # Voice calls. Lower effort shortens the pause before the assistant starts speaking.
    voice_claude_model: str = "claude-opus-5-5"
    voice_claude_effort: str = "low"
    sarvam_stt_model: str = "saaras:v4"
    sarvam_stt_mode: str = "codemix"  # handles Malayalam/Hindi mixed with English words
    sarvam_tts_model: str = "bulbul:v3"
    # LiveKit (LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET) and SARVAM_API_KEY are read
    # directly by their SDKs.

    # Meta WhatsApp Cloud API
    whatsapp_verify_token: str = "change-me"  # echoed back during webhook verification
    whatsapp_app_secret: str = ""  # signs webhook payloads (X-Hub-Signature-256)
    whatsapp_api_version: str = "v23.0"
    whatsapp_api_base: str = "https://graph.facebook.com"

    # A conversation older than this starts a fresh model context
    # (the patient's profile and upcoming appointments carry over).
    conversation_idle_hours: int = 24


@lru_cache
def get_settings() -> Settings:
    return Settings()
