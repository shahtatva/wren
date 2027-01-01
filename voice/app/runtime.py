"""Everything the routes need, built once per process: settings, model clients, adapters.

Built lazily on the first request, so importing the app (as the health check and tests
do) needs no keys. Tests put their own Runtime on app.state.runtime.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol
from uuid import UUID

from app.auth import SupabaseAuth
from app.chat import make_chat
from app.config import Settings, VoiceSettings, describe_database, load_settings, load_voice_settings
from app.conversation import ConversationRegistry
from app.memory.live import Memory, MemoryProvider
from app.memory.session_end import ExtractionJob
from app.plan import Planner, make_planner
from app.turn import Chat
from app.voice.metrics import TurnLog
from app.voice.stt import Stt, connect_nova
from app.voice.tts import AuraTts, Tts
from app.voice.tuning import Tuning

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
logger = logging.getLogger(__name__)


class Memories(Protocol):
    async def for_user(self, user_id: UUID) -> Memory: ...

    async def age_confirmed(self, user_id: UUID) -> bool: ...  # raises when the database can't answer

    async def confirm_age(self, user_id: UUID, at: datetime, tz: str) -> None: ...


@dataclass
class Runtime:
    voice: VoiceSettings
    tuning: Tuning
    chat: Chat
    registry: ConversationRegistry
    memory: Memories
    connect_stt: Callable[[], Awaitable[Stt]] | None  # None: no voice input, text only
    tts: Tts | None  # None: replies arrive as text only
    turn_log: TurnLog | None = None
    auth: SupabaseAuth | None = None  # None: no sign-in, only the loopback dev identity
    extraction: ExtractionJob | None = None  # None: sessions aren't extracted when they end (tests)
    planner: Planner | None = None  # plans a saved job's questions. None: it's saved without a plan (tests)


def extraction_for(settings: Settings, tuning: Tuning) -> ExtractionJob | None:
    """The session-end extraction job, when this server is the one that runs it (WREN_EXTRACT_SESSIONS=1)."""
    if not settings.extract_sessions:
        logger.info("session-end extraction is off in this server (set WREN_EXTRACT_SESSIONS=1 to run it)")
        return None
    return ExtractionJob.build(settings, tuning)


def build_runtime() -> Runtime:
    settings, voice, tuning = load_settings(), load_voice_settings(), Tuning()
    logger.info(describe_database(settings.database_url))  # an exported DATABASE_URL beats voice/.env

    async def connect_stt() -> Stt:
        return await connect_nova(voice.deepgram_api_key, voice.deepgram_stt_model, tuning)

    return Runtime(
        voice=voice,
        tuning=tuning,
        chat=make_chat(settings, voice, max_tokens=tuning.max_reply_tokens),
        registry=ConversationRegistry(),
        memory=MemoryProvider(settings, tuning),
        connect_stt=connect_stt,
        tts=AuraTts(
            voice.deepgram_api_key, voice.deepgram_tts_model, interviewer_model=voice.deepgram_interviewer_tts_model
        ),
        turn_log=TurnLog(LOG_DIR / "turns.jsonl"),
        auth=SupabaseAuth(settings.supabase_url, settings.supabase_secret_key),
        extraction=extraction_for(settings, tuning),
        planner=make_planner(settings),
    )


def get_runtime(app) -> Runtime:
    runtime = getattr(app.state, "runtime", None)
    if runtime is None:
        runtime = app.state.runtime = build_runtime()
    return runtime
