"""Per-turn timings: one log line per turn, the record saved with the transcript, and the
numbers the browser's debug panel shows.

Time to first audio (TTFA) runs from the end of the user's speech to the first audio
byte sent to the browser. Every stage between them is timed too, so a slow turn says
where the time went. All times are clock.now() values; the record turns them into
milliseconds and UTC timestamps.
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from app.voice import clock

logger = logging.getLogger(__name__)

# Sending the first audio takes a moment after the wait ends. In 14 logged turns on the current waits (2026-12), on-time
# replies started 2 to 43 ms after it and late ones 150 ms or more.
READY_SLACK_MS = 100


def _ms(start: float | None, end: float | None) -> int | None:
    if start is None or end is None:
        return None
    return round((end - start) * 1000)


@dataclass
class TurnTiming:
    turn: int
    mode: str
    input: Literal["voice", "text", "opening"]
    speech_end: float | None = None  # the user's last word, mapped to server time
    committed: float | None = None  # the turn was handed to run_turn
    retrieval_start: float | None = None
    retrieval_end: float | None = None
    llm_start: float | None = None
    llm_first_token: float | None = None
    first_segment: float | None = None  # first speakable sentence ready
    tts_first_byte: float | None = None
    first_audio_sent: float | None = None
    memories: int = 0
    retrieval_fallback: str | None = None
    model: str | None = None
    chat_fallback: str | None = None
    context_tokens: int | None = None
    outcome: str | None = None  # complete, interrupted, continued, failed
    barge_in_ms: float | None = None  # the browser's onset-to-pause time, when interrupted
    # dropped_tail, dropped_stacked, dropped_claim, dropped_question (the closing turn's reaction), retried,
    # reshaped (an opening asked for again after it missed its shape) or gave_up: see run_turn
    reply_repair: str | None = None
    finish_reason: str | None = None  # why the model's stream ended: "length" means the token cap
    completion_tokens: int | None = None  # reasoning plus reply, as the provider counted them
    # mock_start, mock_resume or step_out:<why>. ":undone" follows only when a reply on a live socket undid its
    # own switch: it was cut before any of the switch line was heard, the floor hadn't moved on and no other
    # writer had saved a turn since. A crisis step-out is never undone, and a closing socket undoes nothing.
    switch: str | None = None
    held_ms: int | None = None  # an opening is held until it's whole: from its first whole sentence to when it's spoken
    # Not metrics, so record() leaves them out: what the turn's save stamps (types.Used). The memories retrieval put
    # in the context, and the pipeline row an opening asked about.
    memory_ids: tuple[str, ...] = ()
    asked_about: str | None = None
    # For each earlier commit folded into this turn because the owner went on, how long they were quiet
    # first: from their last word's arrival to their voice coming back. It's what the pause gates are tuned from.
    pauses_ms: list[int] = field(default_factory=list)
    # The speaking gate, for spoken turns (None for typed ones and the opening): whether the words sounded
    # unfinished, the gate they got, and how long the reply waited at it once ready (0 when it was slower).
    unfinished: bool | None = None
    speak_after_ms: int | None = None
    gate_wait_ms: int | None = None

    def ttfa_ms(self) -> int | None:
        return _ms(self.speech_end, self.first_audio_sent)

    def record(self) -> dict:
        return {
            "turn": self.turn,
            "mode": self.mode,
            "input": self.input,
            "outcome": self.outcome,
            "ttfa_ms": self.ttfa_ms(),
            "endpoint_ms": _ms(self.speech_end, self.committed),
            "retrieval_ms": _ms(self.retrieval_start, self.retrieval_end),
            "llm_ttft_ms": _ms(self.llm_start, self.llm_first_token),
            "segment_ms": _ms(self.llm_first_token, self.first_segment),
            "tts_ttfb_ms": _ms(self.first_segment, self.tts_first_byte),
            "turn_to_audio_ms": _ms(self.committed, self.first_audio_sent),
            "speech_end_at": clock.iso(self.speech_end),
            "committed_at": clock.iso(self.committed),
            "first_token_at": clock.iso(self.llm_first_token),
            "first_audio_at": clock.iso(self.first_audio_sent),
            "memories": self.memories,
            "retrieval_fallback": self.retrieval_fallback,
            "model": self.model,
            "chat_fallback": self.chat_fallback,
            "context_tokens": self.context_tokens,
            "barge_in_ms": None if self.barge_in_ms is None else round(self.barge_in_ms),
            "reply_repair": self.reply_repair,
            "finish_reason": self.finish_reason,
            "completion_tokens": self.completion_tokens,
            "switch": self.switch,
            "held_ms": self.held_ms,
            "pauses_ms": list(self.pauses_ms),
            "unfinished": self.unfinished,
            "speak_after_ms": self.speak_after_ms,
            "gate_wait_ms": self.gate_wait_ms,
        }


def reply_ready(record: dict) -> bool | None:
    """The spec's speed target, for one turn's record: was Wren's voice ready when the wait it chose ended?

    None when there's nothing to judge: no wait (typed, the opening, a fixed line), or a turn cut off as the wait
    ended. gate_wait_ms alone isn't enough, because it's above 0 once the reply's text is ready, before its audio is.
    A cough during the wait restarts the reply, and can count as late when it wasn't.
    """
    if record.get("gate_wait_ms") is None:
        return None
    if record.get("ttfa_ms") is None:  # no audio: at 0 the reply was so late that the user was talking again
        return False if record["gate_wait_ms"] == 0 else None
    return record["ttfa_ms"] - record["speak_after_ms"] <= READY_SLACK_MS


def log_turn(session_id: str, timing: TurnTiming) -> None:
    r = timing.record()
    level = logging.WARNING if reply_ready(r) is False else logging.INFO

    def v(key: str) -> object:
        return "-" if r[key] is None else r[key]

    logger.log(
        level,
        "turn session=%s turn=%s mode=%s input=%s outcome=%s switch=%s ttfa_ms=%s endpoint_ms=%s retrieval_ms=%s "
        "llm_ttft_ms=%s segment_ms=%s tts_ttfb_ms=%s turn_to_audio_ms=%s memories=%s context_tokens=%s "
        "model=%s fallback=%s barge_in_ms=%s speak_after_ms=%s gate_wait_ms=%s speech_end_at=%s first_token_at=%s "
        "first_audio_at=%s",
        session_id, r["turn"], r["mode"], r["input"], v("outcome"), v("switch"), v("ttfa_ms"), v("endpoint_ms"),
        v("retrieval_ms"), v("llm_ttft_ms"), v("segment_ms"), v("tts_ttfb_ms"), v("turn_to_audio_ms"),
        r["memories"], v("context_tokens"), v("model"),
        r["chat_fallback"] or r["retrieval_fallback"] or "-",
        v("barge_in_ms"), v("speak_after_ms"), v("gate_wait_ms"), v("speech_end_at"), v("first_token_at"),
        v("first_audio_at"),
    )


class TurnLog:
    """Appends each turn's record to a JSON-lines file, so time-to-first-audio percentiles
    can be reported even when the database isn't set up. voice/logs/ is git-ignored."""

    def __init__(self, path: Path):
        self._path = path

    def _append(self, line: str) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    async def write(self, session_id: str, record: dict) -> None:
        await asyncio.to_thread(self._append, json.dumps({"session": session_id, **record}))
