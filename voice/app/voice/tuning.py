"""Timing knobs for the voice loop. Starting values come from the design; tune them with the bench."""

from dataclasses import dataclass
from datetime import datetime, timezone

# Session-end extraction shipped after this. The server never sweeps up a session that started earlier: the owner
# picks those one by one with `python -m app.tools.extract_sessions --session ID` (their call, 2026-12-11).
EXTRACTION_SHIPPED = datetime(2026, 12, 12, tzinfo=timezone.utc)
# Replies started recording which memories they used (last_used_at) after this. Compaction drops a minor memory only
# when it was created later, because an earlier one's use was never recorded. Set it to when the change is deployed,
# or later: too early lets a use that was never recorded count as no use, while too late only spares a few memories.
USAGE_TRACKING_SHIPPED = datetime(2026, 12, 19, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Tuning:
    vad_silence_ms: int = 300  # quiet after speech before the session sends Finalize
    endpointing_ms: int = 300  # Nova-3's own pause detection; measured too slow to rely on (see vad.py)
    utterance_end_ms: int = 1000  # Nova-3 backstop gap; 1000 is Deepgram's minimum
    # The most an UtteranceEnd waits while the silence detector still hears speech: a noisy room may never go quiet
    utterance_end_wait_s: float = 1.0
    # Two clocks (docs/superpowers/specs/2026-12-10-listening-controls-design.md). The think hold delays when a
    # turn commits and Wren starts preparing its reply; the speaking gate delays when the reply may reach the
    # page, counted from the owner's last word. Both are longer when the words sound unfinished, and both are
    # longer in a mock, where a patient interviewer is the point. Re-tune them from the turns' pauses_ms.
    # 2026-12-19: the owner's 14 mid-turn pauses ran a median 1.33 s. 0.8 s covered 2 of them, and 1.5 s covers 10.
    think_checkin_s: float = 0.0
    think_checkin_unfinished_s: float = 0.8
    think_mock_s: float = 0.6
    think_mock_unfinished_s: float = 1.2
    speak_checkin_s: float = 1.5
    speak_checkin_unfinished_s: float = 2.0
    speak_mock_s: float = 2.0
    speak_mock_unfinished_s: float = 3.0
    confirm_window_s: float = 1.2  # the least a paused barge-in waits for real words
    # A pause ends by then without words, however noisy the room, even if Nova-3's finals never came.
    pause_cap_s: float = 2.5
    heard_you_s: float = 2.0  # words count as the owner's if their voice was heard this recently
    idle_s: float = 120.0  # close speech-to-text after this long without speech
    session_cap_s: float = 2700.0  # 45 minutes
    hello_timeout_s: float = 5.0
    keepalive_s: float = 4.0  # Deepgram closes after 10 s with neither audio nor KeepAlive
    stt_send_timeout_s: float = 2.0  # a send to Deepgram that takes longer has stalled: drop the connection
    history_turns: int = 6
    memories_k: int = 8
    retrieval_timeout_s: float = 1.5  # the most a turn waits for memories before answering without them
    save_retry_s: float = 1.0  # a turn whose save failed is saved once more after this pause
    pipeline_days: int = 7
    opener_feedback: int = 3  # how many of the latest feedback memories the opener sees
    # Session-end extraction (memory/session_end.py)
    extract_after_s: float = 300.0  # a conversation with no socket and no turn is over after this long quiet
    sweep_s: float = 60.0  # how often the job looks for finished sessions, unless it's woken sooner
    extract_retry_s: float = 120.0  # a session whose extraction failed is tried once more after this
    rate_limit_pause_s: float = 900.0  # a rate-limit answer pauses the whole job this long
    memory_off_evict_s: float = 1800.0  # a conversation that began with memory off leaves the registry after this
    knows_saving_window_s: float = 600.0  # "What Wren knows" says it's saving for a session that ended this recently
    extract_since: datetime | None = EXTRACTION_SHIPPED  # the sweep skips sessions that started earlier; None takes all
    usage_tracked_since: datetime | None = USAGE_TRACKING_SHIPPED  # compaction drops only memories created later
    mock_questions: int = 4  # an interviewer's main questions; the last is "what questions do you have for me?"
    max_reply_tokens: int = 400
    max_step_out_tokens: int = 800  # the reply after a step-out: debriefs ran into the usual cap and lost their fix
    playback_grace_s: float = 3.0  # finish a reply this long after its audio should have ended, played or not
    echo_tail_s: float = 2.0  # after Wren stops, drop transcripts made only of Wren's words (speaker tail)

    def think_hold_s(self, mode: str, unfinished: bool) -> float:
        """How long after a candidate end the turn waits before it commits."""
        if mode == "mock":
            return self.think_mock_unfinished_s if unfinished else self.think_mock_s
        return self.think_checkin_unfinished_s if unfinished else self.think_checkin_s

    def speak_after_s(self, mode: str, unfinished: bool) -> float:
        """How long after the owner's last word a ready reply may start reaching the page."""
        if mode == "mock":
            return self.speak_mock_unfinished_s if unfinished else self.speak_mock_s
        return self.speak_checkin_unfinished_s if unfinished else self.speak_checkin_s
