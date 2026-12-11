"""Timing knobs for the voice loop. Starting values come from the design; tune them with the bench."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Tuning:
    vad_silence_ms: int = 300  # quiet after speech before the session sends Finalize
    endpointing_ms: int = 300  # Nova-3's own pause detection; measured too slow to rely on (see vad.py)
    utterance_end_ms: int = 1000  # Nova-3 backstop gap; 1000 is Deepgram's minimum
    hold_checkin_s: float = 0.0  # extra wait after speech_final before a turn commits
    hold_mock_s: float = 0.7  # mocks are patient: people pause to think mid-answer
    confirm_window_s: float = 1.2  # how long a paused barge-in waits for real words
    pause_cap_s: float = 2.5  # a pause that gets no words ends by then, however noisy the room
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
    mock_questions: int = 4  # an interviewer's main questions; the last is "what questions do you have for me?"
    max_reply_tokens: int = 400
    max_step_out_tokens: int = 800  # the reply after a step-out: debriefs ran into the usual cap and lost their fix
    playback_grace_s: float = 3.0  # finish a reply this long after its audio should have ended, played or not
    echo_tail_s: float = 2.0  # after Wren stops, drop transcripts made only of Wren's words (speaker tail)

    def hold_s(self, mode: str) -> float:
        return self.hold_mock_s if mode == "mock" else self.hold_checkin_s
