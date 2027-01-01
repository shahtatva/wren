"""Settings for the voice server and the eval harness, read from voice/.env."""

import os
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import psycopg
from dotenv import dotenv_values, load_dotenv
from psycopg.conninfo import conninfo_to_dict

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
PRODUCTION_ENV_FILE = ENV_FILE.with_name(".env.production")  # one line, DATABASE_URL. Only --production reads it
EMBED_DIM = 768  # fixed by the memories.embedding column
# Plans a saved job's interview questions. Flash Lite by name, and never GEMINI_FLASH_MODEL as the models beside it do:
# Flash's 20 calls a day stay with extraction.
PLAN_MODEL = "gemini-3.5-flash-lite"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
START_LOCAL_DATABASE = "Open Docker Desktop, then run `npx supabase@2.121.0 db start` from the repo root."


class MissingSetting(RuntimeError):
    pass


class RemoteDatabase(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str
    gemini_flash_model: str
    gemini_embed_model: str
    groq_api_key: str
    groq_rewrite_model: str
    database_url: str
    supabase_url: str
    supabase_secret_key: str
    gemini_summary_model: str = ""  # the session summary's model. Empty: gemini_flash_model
    gemini_compact_model: str = ""  # nightly compaction's model. Empty: gemini_flash_model
    gemini_plan_model: str = PLAN_MODEL  # plans a job's interview questions (app/plan.py)
    # Run session-end extraction in this server. Off unless WREN_EXTRACT_SESSIONS=1: a local server would spend the
    # live app's 20 Flash calls a day on test sessions.
    extract_sessions: bool = False


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise MissingSetting(f"{name} is not set. Add it to voice/.env (see voice/.env.example).")
    return value


def load_database_url() -> str:
    """DATABASE_URL alone, for what needs the database and no API key."""
    load_dotenv(ENV_FILE, override=False)
    return _require("DATABASE_URL")


def use_production_database() -> None:
    """Point this process at production, for a tool that was given --production. Takes DATABASE_URL from
    voice/.env.production, and nothing else from it. Without one it stops: falling back would read the wrong database."""
    url = (dotenv_values(PRODUCTION_ENV_FILE).get("DATABASE_URL") or "").strip()
    if not url:
        raise MissingSetting("DATABASE_URL is not set in voice/.env.production (see voice/.env.example).")
    if is_local_database(url):
        raise MissingSetting("DATABASE_URL in voice/.env.production is this machine's database, not production's.")
    os.environ["DATABASE_URL"] = url


def describe_database(url: str) -> str:
    """Which database a tool is about to use, without its address."""
    return "database: this machine" if is_local_database(url) else "database: remote"


def is_local_database(url: str) -> bool:
    """Whether every host the address names is this machine. An address with no host isn't: PGHOST decides there."""
    try:
        info = conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        return False
    hosts = [host for key in ("host", "hostaddr") if info.get(key) for host in str(info[key]).split(",")]
    return bool(info.get("host")) and all(host in LOCAL_HOSTS for host in hosts)


def require_local_database(url: str, what: str) -> None:
    """Stop `what` from running on a database that isn't on this machine, unless WREN_ALLOW_REMOTE_DB is 1.
    The message never holds the address: it has a password in it."""
    if is_local_database(url) or os.environ.get("WREN_ALLOW_REMOTE_DB", "").strip() == "1":
        return
    raise RemoteDatabase(
        f"{what} only run on a database on this machine, and DATABASE_URL points somewhere else. {START_LOCAL_DATABASE} "
        "To use the other database anyway, set WREN_ALLOW_REMOTE_DB=1."
    )


def load_settings() -> Settings:
    load_dotenv(ENV_FILE, override=False)
    return Settings(
        gemini_api_key=_require("GEMINI_API_KEY"),
        gemini_flash_model=_require("GEMINI_FLASH_MODEL"),
        gemini_embed_model=_require("GEMINI_EMBED_MODEL"),
        groq_api_key=_require("GROQ_API_KEY"),
        groq_rewrite_model=_require("GROQ_REWRITE_MODEL"),
        database_url=_require("DATABASE_URL"),
        supabase_url=_require("SUPABASE_URL"),
        supabase_secret_key=_require("SUPABASE_SECRET_KEY"),
        gemini_summary_model=os.environ.get("GEMINI_SUMMARY_MODEL", "").strip(),
        gemini_compact_model=os.environ.get("GEMINI_COMPACT_MODEL", "").strip(),
        gemini_plan_model=os.environ.get("GEMINI_PLAN_MODEL", "").strip() or PLAN_MODEL,
        extract_sessions=os.environ.get("WREN_EXTRACT_SESSIONS", "").strip() == "1",
    )


def load_job_settings() -> Settings:
    """Settings for the nightly compaction job (app.tools.compact), which runs on GitHub Actions with two secrets:
    the Gemini key and the database URL. Keys it never uses are left empty."""
    load_dotenv(ENV_FILE, override=False)
    return Settings(
        gemini_api_key=_require("GEMINI_API_KEY"),
        gemini_flash_model=_require("GEMINI_FLASH_MODEL"),
        gemini_embed_model=_require("GEMINI_EMBED_MODEL"),
        groq_api_key="",
        groq_rewrite_model="",
        database_url=_require("DATABASE_URL"),
        supabase_url="",
        supabase_secret_key="",
        gemini_compact_model=os.environ.get("GEMINI_COMPACT_MODEL", "").strip(),
    )


@dataclass(frozen=True)
class VoiceSettings:
    """Settings only the voice server reads, so the eval harness runs without a Deepgram key."""

    deepgram_api_key: str
    deepgram_stt_model: str
    deepgram_tts_model: str
    groq_chat_model: str
    groq_chat_fallback_model: str | None  # Groq limits are per model, so a second one absorbs 429s
    allowed_origins: tuple[str, ...]
    dev_user_id: UUID | None  # the loopback-only dev identity; a deploy leaves it unset
    # The chat's last resort after the Groq models, tried in order. Empty: GEMINI_FLASH_MODEL.
    gemini_chat_models: tuple[str, ...] = ()
    # The Aura-2 voice for the interviewer in mock interviews. None: Wren's voice.
    deepgram_interviewer_tts_model: str | None = None


def _dev_user_id() -> UUID | None:
    value = os.environ.get("WREN_DEV_USER_ID", "").strip()
    if not value:
        return None
    try:
        return UUID(value)
    except ValueError:
        raise MissingSetting("WREN_DEV_USER_ID must be a user id from auth.users (a UUID).") from None


def allowed_origins() -> tuple[str, ...]:
    """Browser origins that may use the voice server. Read at startup for CORS."""
    load_dotenv(ENV_FILE, override=False)
    return tuple(o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "http://localhost:3000").split(",") if o.strip())


def load_voice_settings() -> VoiceSettings:
    load_dotenv(ENV_FILE, override=False)
    return VoiceSettings(
        deepgram_api_key=_require("DEEPGRAM_API_KEY"),
        deepgram_stt_model=_require("DEEPGRAM_STT_MODEL"),
        deepgram_tts_model=_require("DEEPGRAM_TTS_MODEL"),
        groq_chat_model=_require("GROQ_CHAT_MODEL"),
        groq_chat_fallback_model=os.environ.get("GROQ_CHAT_FALLBACK_MODEL", "").strip() or None,
        allowed_origins=tuple(o.strip() for o in _require("ALLOWED_ORIGINS").split(",") if o.strip()),
        dev_user_id=_dev_user_id(),
        gemini_chat_models=tuple(
            m.strip() for m in os.environ.get("GEMINI_CHAT_FALLBACK_MODELS", "").split(",") if m.strip()
        ),
        deepgram_interviewer_tts_model=os.environ.get("DEEPGRAM_INTERVIEWER_TTS_MODEL", "").strip() or None,
    )
