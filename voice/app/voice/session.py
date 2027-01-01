"""One browser connection: the turn state machine between speech-to-text, /turn and
text-to-speech. Design: docs/superpowers/specs/2026-10-16-voice-loop-design.md, "Turn lifecycle".

A session is in one of four states:
- listening
- thinking: a reply is being generated and no audio has gone out
- speaking: its audio has gone out
- paused: the browser heard the user over Wren and paused playback

Barge-in pauses fast in the browser and is confirmed here with real words. A pause holds
until the owner is quiet and Nova-3's finals cover their voice, since the words can come
after the voice stops, but never past the cap without words. Echo of
Wren's own words and backchannels resume playback instead. A crisis comes first: it
gets through the echo tail, the backchannel filter and the need for the page's pause,
unless it's Wren's own words heard back in Wren's order (_user_crisis). Speech while thinking
cancels the reply and merges into the user's turn. Wren's turns keep only the words the
user heard, so the next context shows where Wren was cut off.

Wren thinks early and speaks late (docs/superpowers/specs/2026-12-10-listening-controls-design.md).
A spoken turn commits after a short think hold, but its reply reaches the page only once the
owner has been quiet for the speaking gate, counted from their last word: longer when their
words sound unfinished, and longer in a mock. Until then the reply waits in its outbox, the
session stays "thinking", and the owner going on cancels it with nothing shown. A reply
that's slower than the gate goes out as soon as it's ready. Typed turns, the opening and a
crisis never wait.

"Stop listening", said or typed as the whole message, is caught here, not by the model (controls.py):
the mic goes off, the page is told, and Wren says one fixed line. Only a tap turns it back on. Over
Wren's answer to a crisis, the mic goes off and the answer plays on, said or typed.

In a mock interview, run_turn says who speaks each segment. A segment spoken in role
reaches the page with "role": "interviewer", and a "mock" message goes out before each
line that hands over the floor. A reply that changes speaker saves as one turn per
speaker, and the user's words belong to the mock if the interviewer had the floor. A
switch counts only if the user heard at least part of its line. On a live socket, a
reply cut before that line, by a barge-in, the user still talking or a failure, gives
the floor back and tells the page. It undoes only its own switch, and not once the floor
has moved on or another turn has been saved since. A socket that closes undoes nothing:
its page already showed the switch's words, and POST /turn or a reconnect may be using
that floor without having saved a turn yet. Stepping out for a crisis always stands,
heard or not: boundaries break role at once.

Every voice turn logs three timestamps: the end of the user's speech, the first LLM
token and the first audio byte sent, with the time to first audio between them. The
browser gets the same record for its debug panel.
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from fastapi import WebSocket

from app.conversation import Conversation, Run, reply_runs
from app.memory.live import NoMemory, adopt, save_turns
from app.memory.types import Used
from app.mock import Mock, step_out_reason
from app.questions import asks
from app.runtime import Runtime
from app.turn import MUTED_LINE, Spoken, run_turn
from app.voice import clock
from app.voice.bargein import is_echo, is_interruption, real_words, said_by_wren
from app.voice.controls import wants_mute
from app.voice.endpoint import Commit, EndOfTurn, sounds_unfinished
from app.voice.events import SpeechStarted, SttEvent, Transcript, UtteranceEnd
from app.voice.metrics import TurnTiming, log_turn
from app.voice.protocol import (
    USER_TEXT_MAX, BargeIn, End, Hello, Mic, Playback, TextTooLong, UserText, mock_message, pack_audio, parse_client,
)
from app.voice.stt import Stt
from app.voice.timeline import AudioTimeline
from app.voice.vad import BYTES_PER_MS, ROOM_TRUST_FRAMES, ClearVoice, EnergyVad, RoomTalk, rms

logger = logging.getLogger(__name__)

TTS_SAMPLES_PER_MS = 24  # 24 kHz
STT_RETRY_S = (1, 2, 5, 10, 30)
# After speech resumed mid-reply and stopped again with no new words (a cough, a breath),
# how long to wait for Deepgram's finals before answering the first part on its own.
PREFIX_GRACE_S = 0.5
# How long a continued turn waits for words after the owner's voice came back before it's answered on its
# own: it covers Nova-3's lag of about a second, and nothing else re-arms it if the sound was a cough.
PREFIX_RESUME_S = 1.5
# How long after a line of Wren's ends the speakers can still bring it back into the mic.
ECHO_LATE_S = 0.3
# After a tap on Mute, how long speech-to-text stays open for Deepgram's finals for words said just before it:
# they're dropped, unless one is a crisis, which must still reach Wren.
MUTE_CLOSE_S = 1.5
REPLY_FAILED = "I lost my train of thought. Could you say that again?"
SESSION_OVER = "That's our time for this session. Start a new one whenever you're ready."
# A typed message over the cap. The page keeps what was typed (web/lib/voice/client.ts NOTICES.tooLong says the same).
TOO_LONG = f"That's more than I can take in one message. Trim it to {USER_TEXT_MAX:,} characters and send it again."
SESSION_OVER_CLOSE = 4410  # the session cap's close code: the page doesn't reconnect after it


def _user_crisis(text: str, wren_recent: str) -> bool:
    """The owner's crisis, which no filter may drop: the crisis pattern matches, and it isn't Wren's own words
    heard back in Wren's order. A reply that says "suicide" mustn't cut itself off when the mic picks it up."""
    return step_out_reason(text) == "crisis" and not said_by_wren(text, wren_recent)


@dataclass
class Segment:
    index: int
    text: str
    mock: int | None = None  # the mock whose interviewer speaks it, or None for Wren
    switch: bool = False  # the line that hands over the floor
    q: int | None = None  # which planned question it asks
    samples: int = 0  # 24 kHz samples sent to the browser
    started_at: float | None = None  # when the browser started playing it
    ended_at: float | None = None  # when it stopped: played to its end, or the reply was cut off
    played: bool = False  # the browser finished it, or it had no audio

    def duration_ms(self) -> float:
        return self.samples / TTS_SAMPLES_PER_MS


@dataclass
class Reply:
    no: int
    user_text: str | None  # None for the opening line
    timing: TurnTiming
    mock_before: Mock | None  # the conversation's mock as the turn starts, read again under the lock
    switched_to: Mock | None = None  # the mock this reply's own switch line put on the floor
    turns_at_switch: int | None = None  # the conversation's saved turns at that switch
    segments: list[Segment] = field(default_factory=list)
    task: asyncio.Task | None = None
    llm_done: bool = False
    end_sent: bool = False
    finished: bool = False
    pause: tuple[int, float] | None = None  # (segment, played ms) where the browser paused
    paused_s: float = 0.0  # total time the browser held this reply paused
    speak_at: float | None = None  # when the speaking gate opens, on the server clock; None: no gate
    released: bool = False  # the gate opened: what the reply sends goes straight to the page
    releasing: bool = False  # the outbox is going out now
    outbox: list[dict | bytes] = field(default_factory=list)  # what the reply sent before the gate opened
    ready_at: float | None = None  # when the first of the reply itself (not the user's turn) was ready
    fixed: str | None = None  # a line Wren says as it is, with no model call (MUTED_LINE)

    @property
    def shown(self) -> bool:
        """The page has seen this turn: its gate opened."""
        return self.released or self.releasing

    @property
    def answers_crisis(self) -> bool:
        """It answers the owner's crisis, which asking Wren to stop listening never cuts off."""
        return self.user_text is not None and step_out_reason(self.user_text) == "crisis"

    def full_text(self) -> str:
        return " ".join(s.text for s in self.segments)

    def heard(self, now: float) -> list[tuple[Segment, str]]:
        """Each segment the user heard, with the words of it they heard: the fully played segments,
        then the share of the cut segment that played, if a word of it did. Aura-2 gives no word
        timings, so the cut is proportional to playback time, rounded down."""
        heard: list[tuple[Segment, str]] = []
        for seg in self.segments:
            if seg.played:
                heard.append((seg, seg.text))
                continue
            if self.pause and self.pause[0] == seg.index:
                played_ms = self.pause[1]
            elif seg.started_at is not None:
                played_ms = (now - seg.started_at) * 1000
            else:
                break
            words = seg.text.split()
            total = seg.duration_ms()
            fraction = min(1.0, played_ms / total) if total else 0.0
            if cut := words[: int(len(words) * fraction)]:
                heard.append((seg, " ".join(cut)))
            break
        return heard

    def heard_text(self, now: float) -> str:
        return " ".join(words for _, words in self.heard(now))

    def playing_between(self, start: float, end: float) -> str:
        """The lines that were playing at some point from start to end, with ECHO_LATE_S for the speakers."""
        return " ".join(
            s.text for s in self.segments
            if s.started_at is not None and s.started_at <= end and (s.ended_at is None or s.ended_at + ECHO_LATE_S >= start)
        )

    def unheard_follow_up(self, heard: list[tuple[Segment, str]]) -> str | None:
        """The interviewer's follow-up, whole, when what they heard of this reply stops before the end of it. Asked
        to repeat it, the interviewer can then say all of it (Place.asking)."""
        whole = {seg.index for seg, words in heard if words == seg.text}
        return next(
            (s.text for s in self.segments if s.mock is not None and s.q is None and s.index not in whole and asks(s.text)), None
        )


class VoiceSession:
    @property
    def mic_on(self) -> bool:
        return self._mic_on

    @mic_on.setter
    def mic_on(self, on: bool) -> None:
        """Whether the owner's mic is on. The conversation keeps it too, so Wren's prompt can say whether it hears
        them: after a mute and a tap on Unmute it once went on as if still muted (phone check, 2026-12-12)."""
        self._mic_on = on
        if getattr(self, "convo", None) is not None:
            self.convo.mic_on = on

    def __init__(self, ws: WebSocket, runtime: Runtime, user_id: UUID, hello: Hello):
        self.ws, self.rt, self.user_id, self.hello = ws, runtime, user_id, hello
        tuning = runtime.tuning
        self.endpoint = EndOfTurn(self._think_hold, tuning.utterance_end_wait_s)
        self.vad = EnergyVad(tuning.vad_silence_ms)
        # Other people talking nearby mustn't stop Wren (docs/superpowers/specs/2026-11-06-room-noise-design.md):
        # how loud the room's talkers get, and when the owner's own voice was last heard over them.
        self.room = RoomTalk()
        self.you = ClearVoice()
        self.timeline = AudioTimeline()
        # On the server clock, how far Nova-3's finals have transcribed the audio. A pause waits for the words of the
        # owner's voice heard after it (_words_pending).
        self._finals_at = 0.0
        self._asked_at = 0.0  # when the session last sent Finalize, on the server clock
        self.state = "listening"
        self.reply: Reply | None = None
        self.stt: Stt | None = None
        self._mic_on = True
        self._turn = 0
        self._prefix = ""  # a committed turn whose reply was cancelled because the user kept talking
        self._prefix_speech_end: float | None = None
        self._prefix_deadline: float | None = None
        self._prefix_pauses: list[int] = []  # how long the owner paused before each part of the prefix went on
        self._muted_at = 0.0
        self._paused_at = 0.0
        self._recent: Reply | None = None  # Wren's last reply, for the echo tail after it ends
        self._recent_wren_until = 0.0
        now = clock.now()
        self._started = self._last_speech = self._last_audio = self._last_keepalive = now
        self._tasks: set[asyncio.Task] = set()
        self._saves: set[asyncio.Task] = set()  # persistence and logging: finished, not cancelled, at shutdown
        self.memory = None
        self.convo: Conversation | None = None
        self._send_lock = asyncio.Lock()
        self._socket_open = True
        self._closing = False
        self._attached = False  # this socket counts in convo.sockets
        self._stt_retry: asyncio.Task | None = None

    @property
    def _speaks(self) -> bool:
        return self.hello.voice_out and self.rt.tts is not None

    # --- plumbing ---

    def _spawn(self, coro, *, save: bool = False) -> asyncio.Task:
        task = asyncio.create_task(coro)
        tasks = self._saves if save else self._tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    async def _send(self, message: dict | bytes) -> None:
        if not self._socket_open:
            return
        async with self._send_lock:
            try:
                if isinstance(message, bytes):
                    await self.ws.send_bytes(message)
                else:
                    await self.ws.send_text(json.dumps(message))
            except Exception:  # the browser went away; the read loop ends the session
                self._socket_open = False

    def _persist(self, records: list[dict], used: Used = Used()) -> None:
        tuning = self.rt.tuning
        saving = save_turns(self.memory, self.convo.session_id, self.user_id, records, tuning.save_retry_s, used=used)
        self._spawn(saving, save=True)

    async def _retrieve(self, text: str):
        return await self.memory.retrieve(self.user_id, text)

    # --- lifecycle ---

    async def run(self) -> None:
        try:
            await self._start()
            self._spawn(self._ticker())
            await self._read_client()
        finally:
            try:
                await self._shutdown()
            finally:
                self._let_go()  # even when shutdown is cancelled: one still counted as attached is never extracted

    async def _start(self) -> None:
        self.memory = await self.rt.memory.for_user(self.user_id)
        known = self.rt.registry.get(self.hello.session_id) if self.hello.session_id else None
        if known is not None and known.user_id == self.user_id:
            self.convo = known
            self.memory = await adopt(self.memory, known, datetime.now(timezone.utc))
            self._spawn(self._reopen(), save=True)  # off the path to "ready"
        else:
            now = datetime.now(timezone.utc)
            mode = "mock" if self.hello.job else self.hello.mode  # what its row says. The conversation keeps the page's
            try:
                opened = await self.memory.open_session(self.user_id, mode, self.hello.tz, self.hello.session_id, now)
            except Exception as e:  # talk anyway, without memory
                logger.warning("opening the session failed, memory off: %s: %s", type(e).__name__, e)
                self.memory = NoMemory(f"session open failed ({type(e).__name__})")
                opened = await self.memory.open_session(self.user_id, mode, self.hello.tz, None, now)
            session_id, background, turns = opened
            self.convo = Conversation(
                session_id, self.user_id, self.hello.mode, self.hello.tz, background, turns,
                has_row=self.memory.status == "on",
            )
            self.rt.registry.put(self.convo)
        self.convo.take_job(self.hello.job)
        self.convo.sockets += 1  # session-end extraction waits for every socket to let go
        self.convo.mic_on = self.mic_on  # a new socket starts listening
        self.convo.ended = False
        self._attached = True
        self.room = self.convo.room  # a reconnect mustn't forget what the room sounds like
        resumed = bool(self.convo.turns)
        await self._connect_stt()
        if self._speaks:
            self._spawn(self.rt.tts.warm())
        await self._send({
            "type": "ready",
            "session_id": self.convo.session_id,
            "voice": self.stt is not None,
            "memory": self.memory.status,
            "model": self.rt.voice.groq_chat_model,
            "resumed": resumed,
        })
        # The interviewer still has the floor. With nothing heard yet, the opening below hands it over again (reopen).
        if resumed and self.convo.mock is not None and self.convo.mock.on:
            await self._send(mock_message(self.convo.mock))
        if self.stt is None and self.rt.connect_stt is not None:
            await self._send({"type": "voice", "available": False, "reason": "stt_unavailable"})
        if not resumed:
            await self._start_reply(None, "opening", speech_end=None)

    async def _shutdown(self) -> None:
        self._closing = True
        self._socket_open = False
        reply = self.reply
        if reply is not None and not reply.finished:
            if reply.task is not None:
                reply.task.cancel()
            # The page already showed the switch's words, and POST /turn or a reconnect may be using that
            # floor without having saved a turn yet, so a closing socket undoes no switch.
            await self._finish(reply, "interrupted", undo=False)
        self._save_prefix()  # the owner's words, shown on the page, never answered
        for task in list(self._tasks):
            task.cancel()
        stt, self.stt = self.stt, None
        if stt is not None:
            try:
                await stt.close()
            except Exception:
                pass
        # A reconnect may already be attached (a phone back before this socket was noticed gone): the session goes on.
        others = self.convo is not None and self.convo.sockets > self._attached
        if self.convo is not None and self.memory is not None and not others:
            try:
                await self.memory.close_session(self.convo.session_id, self.user_id, datetime.now(timezone.utc))
            except Exception as e:
                logger.warning("closing the session failed: %s: %s", type(e).__name__, e)
        if self._saves:
            await asyncio.wait(list(self._saves), timeout=5)
        self._let_go()  # after the saves, so the job reads every turn

    def _let_go(self) -> None:
        """This socket stops counting on its conversation, and the extraction job looks at once. Once only."""
        if self._attached:
            self._attached = False
            self.convo.detach()
            if self.convo.sockets <= 0:
                self.convo.mic_on = None  # no socket: nobody can be heard, and nobody muted anything
            if self.rt.extraction is not None:
                self.rt.extraction.wake()

    async def _reopen(self) -> None:
        try:
            await self.memory.reopen(self.convo.session_id, self.user_id)
        except Exception as e:
            logger.warning("reopening the session failed: %s: %s", type(e).__name__, e)

    # --- speech-to-text ---

    async def _connect_stt(self) -> None:
        if self.rt.connect_stt is None or self._closing:
            return
        try:
            stt = await self.rt.connect_stt()
        except Exception as e:
            logger.warning("speech-to-text connection failed: %s: %s", type(e).__name__, e)
            self._schedule_stt_retry()
            return
        self.stt = stt
        self.timeline.reset()
        self._finals_at = clock.now()  # words for the old stream's audio will never come
        self.endpoint.clear()  # words held from the last stream end there: its clock is gone with it
        self.vad = EnergyVad(self.rt.tuning.vad_silence_ms)
        self._last_speech = self._last_audio = clock.now()
        self._spawn(self._read_stt(stt))

    def _schedule_stt_retry(self) -> None:
        if self._stt_retry is not None and not self._stt_retry.done():
            return

        async def retry():
            for delay in STT_RETRY_S:
                await asyncio.sleep(delay)
                if self._closing or self.stt is not None:
                    return
                await self._connect_stt()
                if self.stt is not None:
                    await self._send({"type": "voice", "available": True})
                    return

        self._stt_retry = self._spawn(retry())

    async def _read_stt(self, stt: Stt) -> None:
        try:
            async for event in stt.events():
                await self._on_stt(event)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("speech-to-text stream failed: %s: %s", type(e).__name__, e)
        if self.stt is stt and not self._closing:
            self.stt = None
            await self._send({"type": "voice", "available": False, "reason": "stt_closed"})
            await self._let_go_of_held_words()  # the stream that would have finished them is gone
            self._schedule_stt_retry()

    async def _close_stt(self, reason: str) -> None:
        stt, self.stt = self.stt, None
        if stt is not None:
            self._spawn(stt.close())
            await self._send({"type": "voice", "available": False, "reason": reason})

    async def _to_stt(self, stt: Stt, send) -> bool:
        """Awaits one send to Deepgram, with a deadline. False if it didn't go through.

        A send that stalls would freeze whichever loop awaits it (the socket reader or the
        ticker), so after `stt_send_timeout_s` speech-to-text is dropped like a broken connection.
        """
        try:
            await asyncio.wait_for(send, self.rt.tuning.stt_send_timeout_s)
            return True
        except TimeoutError:
            logger.warning("a send to speech-to-text stalled (%s); dropping the connection", send.__qualname__)
            if self.stt is stt and not self._closing:
                await self._close_stt("stt_stalled")
                self._schedule_stt_retry()
            return False
        except Exception:
            return False  # the reader notices the closed stream

    async def _finalize(self, stt: Stt) -> None:
        """Ask Nova-3 for finals for all the audio sent so far, and note when."""
        self._asked_at = clock.now()
        await self._to_stt(stt, stt.finalize())

    def _room_only(self) -> bool:
        """The owner is normally quiet now: Wren is speaking, or preparing its opening."""
        reply = self.reply
        return self.state == "speaking" or (self.state == "thinking" and reply is not None and reply.user_text is None)

    @property
    def _turn_mode(self) -> str:
        return self.convo.turn_mode if self.convo is not None else self.hello.mode

    def _think_hold(self, text: str) -> float:
        """The think hold for these words, with any part of the turn already said: none for a crisis or a
        request to stop listening, longer when the words sound unfinished, and longer in a mock. It reads
        the mode on every call, so it follows the interviewer on and off the floor, and a reconnect that
        lands mid-mock."""
        text = f"{self._prefix} {text}".strip()
        if self._skips_gate(text):
            return 0.0
        mode = self._turn_mode
        return self.rt.tuning.think_hold_s(mode, sounds_unfinished(text, mock=mode == "mock"))

    def _owner_speaking(self, now: float) -> bool:
        """The silence detector hears speech, and it's the owner's own voice, not people talking nearby: a
        turn doesn't end on a final that arrives while they're talking again."""
        return self.vad.speaking and self.you.clear_within(now, self.rt.tuning.vad_silence_ms / 1000)

    def _heard_you(self, now: float) -> bool:
        """The owner's own voice was heard recently enough to be behind words arriving now."""
        return self.you.heard_within(now, self.rt.tuning.heard_you_s)

    def _note_final(self, t: Transcript) -> None:
        """Nova-3 has transcribed the audio up to where this final's window ends: move the mark there, on the server
        clock. It never moves back."""
        covered = self.timeline.arrival_of(t.through if t.through is not None else t.end)
        if covered is not None and covered > self._finals_at:
            self._finals_at = covered

    def _words_pending(self) -> bool:
        """The owner's voice was heard after the audio Nova-3 has finalized, so the words for it may still be on their
        way. A pause waits for them, but not while speech-to-text is down: none can come."""
        heard = self.you.last_at
        return self.stt is not None and heard is not None and heard > self._finals_at

    async def _on_audio(self, pcm: bytes) -> None:
        if not self.mic_on or self.stt is None:
            return
        now = clock.now()
        self.timeline.add(len(pcm), now)
        self._last_audio = now
        if not await self._to_stt(self.stt, self.stt.send(pcm)):
            return
        level = rms(pcm)
        room_only = self._room_only()
        if room_only:
            self.room.observe(level)
        # Until the room has been heard for a while, a moment the owner is normally quiet in stays
        # theirs to be quiet in: otherwise talk that starts early would count as their voice.
        clear = self.room.clearly_you(level) and not (room_only and self.room.frames < ROOM_TRUST_FRAMES)
        self.you.push(clear, now, len(pcm) / BYTES_PER_MS)
        # Deepgram's words lag about a second behind the audio, so resumed voice is the first sign
        # the user hadn't finished. Wren hasn't said anything yet: start over. Only the owner's own
        # voice counts, held long enough: not the room's talkers, and not a cough. The opening
        # answers nobody, so it isn't cancelled this way; real words still do (_on_stt).
        if (
            self.you.last_at == now and self.state == "thinking"
            and self.reply is not None and self.reply.user_text is not None
        ):
            await self._continue(self.reply)
        heard = self.vad.push(pcm)
        if heard == "start":
            self._last_speech = now
            self.endpoint.speech_resumed()
        elif heard == "end":
            if (stt := self.stt) is not None:
                await self._finalize(stt)
            if self._prefix and not self.endpoint.has_words():
                self._prefix_deadline = now + PREFIX_GRACE_S

    async def _on_stt(self, event: SttEvent) -> None:
        if isinstance(event, Transcript) and event.is_final:
            self._note_final(event)  # first, muted or not: words the filters below drop still end a pause's wait
        if not self.mic_on:
            # Muted: words Deepgram is still finishing from before the mute are dropped, except a crisis. It
            # lands about a second after it was said, so after a quick tap, and it must never be dropped.
            if isinstance(event, Transcript) and event.is_final and step_out_reason(event.text) == "crisis":
                await self._start_reply(event.text.strip(), "voice", speech_end=self.timeline.arrival_of(event.end))
            return
        now = clock.now()
        if isinstance(event, SpeechStarted):
            self._last_speech = now
            return
        if isinstance(event, UtteranceEnd):
            if commit := self.endpoint.on_utterance_end(event, now, speaking=self._owner_speaking(now)):
                await self._commit(commit)
            return
        assert isinstance(event, Transcript)
        text = event.text.strip()
        reply = self.reply
        if text and self.state in ("listening", "thinking") and self._recent is not None and now < self._recent_wren_until:
            if is_echo(text, self._could_echo(self._recent, event, now)) and not _user_crisis(text, self._recent.full_text()):
                return  # Nova-3 catching up on the tail of Wren's last reply
        if text:
            self._last_speech = now
            if reply is not None and self.state in ("speaking", "paused"):
                # A crisis comes first, before the filters below: Wren's own words in Wren's order are dropped,
                # even a crisis, and anything else that is a crisis gets through (CLAUDE.md, Wren's boundaries).
                crisis = _user_crisis(text, reply.full_text())
                # Asking Wren to stop listening counts like a crisis line: it needs no page pause, and one word
                # ("Mute.") is enough. Wren's own words about muting, heard back from the speakers, aren't it.
                control = wants_mute(text) and not is_echo(text, reply.full_text())
                if not crisis and not control and not is_interruption(text, self._could_echo(reply, event, now)):
                    return  # echo of Wren, or a backchannel: never part of the user's turn
                if self.state == "speaking" and not crisis and not control:
                    # Only the page's pause lets words in while Wren speaks: it heard voice clearly
                    # louder than the room's talkers. Without one, these are the room's.
                    logger.info("ignored words while Wren spoke: no pause from the page")
                    return
                # Asking Wren to stop listening never cuts off its answer to a crisis: the commit below turns the mic
                # off and the answer plays on (_mute_on_request). A pause from the page ends once they're quiet.
                if crisis or not control or not reply.answers_crisis:
                    await self._interrupt(reply)
            elif reply is not None and self.state == "thinking" and real_words(text):
                if not self._heard_you(now) and step_out_reason(text) != "crisis":
                    logger.info("ignored words while Wren prepared a reply: not the owner's voice")
                    return  # the room's talkers, not the owner going on. A crisis always gets through
                await self._continue(reply)
            elif reply is not None and self.state == "thinking" and not self._heard_you(now):
                # A "yeah" or "okay" with no voice of the owner's behind it is the room's. It mustn't become a
                # turn and cancel the reply, or replace the opening.
                logger.info("ignored a backchannel while Wren prepared a reply: not the owner's voice")
                return
        # Only these two commit points wait for the silence detector's quiet. Resumed voice while a reply is
        # being prepared still merges through _continue (in _on_audio and above), whatever it hears.
        commit = self.endpoint.on_transcript(event, now, speaking=self._owner_speaking(now))
        if commit is not None:
            await self._commit(commit)
        elif text:
            await self._send({"type": "stt", "text": self.endpoint.caption(), "final": event.is_final})

    def _could_echo(self, reply: Reply, event: Transcript, now: float) -> str:
        """The words of Wren's that what was just heard could be an echo of: the whole reply's, since Nova-3's words lag
        the audio. For a request to step out, only the lines playing while it was said, by the audio's own times. The
        opening of a practice says "step out" itself, and would swallow the request for as long as it plays."""
        if step_out_reason(event.text) is None:
            return reply.full_text()
        start, end = self.timeline.arrival_of(event.start), self.timeline.arrival_of(event.end)
        return reply.playing_between(now if start is None else start, now if end is None else end)

    def _asks_to_mute(self, text: str, before: str) -> bool:
        """These words ask Wren to stop listening, as their own message. After words of the same turn that sound
        unfinished, they're the end of an answer instead ("I just learned to... stop listening."), unless the
        whole thing is still a request ("Wren, um... stop listening")."""
        if not wants_mute(text):
            return False
        if not before or not sounds_unfinished(before, mock=self._turn_mode == "mock"):
            return True
        return wants_mute(f"{before} {text}")

    def _take_prefix(self) -> tuple[str, float | None, list[int]]:
        """The words of a cancelled reply still waiting for the rest of the turn, when its speech ended and
        the pauses it absorbed. The prefix is cleared."""
        taken = self._prefix, self._prefix_speech_end, self._prefix_pauses
        self._prefix, self._prefix_speech_end, self._prefix_deadline, self._prefix_pauses = "", None, None, []
        return taken

    async def _commit(self, commit: Commit) -> None:
        reply = self.reply
        thinking = reply is not None and not reply.finished and self.state == "thinking"
        before = f"{self._prefix} {reply.user_text or ''}" if thinking else self._prefix  # the turn so far
        if self._asks_to_mute(commit.text, before.strip()):
            await self._mute_on_request(commit.text, "voice", speech_end=self.timeline.arrival_of(commit.speech_end))
            return
        if thinking:
            # Wren hasn't said a word of it: the owner went on, so their words join the turn (never _interrupt).
            # When their voice came back isn't known here, so no pause is recorded.
            await self._continue(reply, timed=False)
        prefix, _, pauses = self._take_prefix()
        text = f"{prefix} {commit.text}".strip()
        await self._start_reply(text, "voice", speech_end=self.timeline.arrival_of(commit.speech_end), pauses=pauses)

    # --- replies ---

    async def _start_reply(
        self, user_text: str | None, kind: str, speech_end: float | None, pauses: list[int] | None = None,
        fixed: str | None = None,
    ) -> None:
        if self.reply is not None and not self.reply.finished:
            await self._interrupt(self.reply)
        self._turn = self._turn % 65535 + 1
        # Provisional: _generate reads the mode and the mock again under the conversation lock, since a
        # POST /turn on this session can move the floor first. Only a reply that never gets the lock keeps them.
        now = clock.now()
        timing = TurnTiming(
            turn=self._turn, mode=self.convo.turn_mode, input=kind, speech_end=speech_end, committed=now,
            pauses_ms=list(pauses or []),
        )
        reply = Reply(self._turn, user_text, timing, mock_before=self.convo.mock, fixed=fixed)
        if kind == "voice" and user_text is not None and not self._skips_gate(user_text):
            mode = self.convo.turn_mode
            timing.unfinished = sounds_unfinished(user_text, mock=mode == "mock")
            after = self.rt.tuning.speak_after_s(mode, timing.unfinished)
            timing.speak_after_ms = round(after * 1000)
            reply.speak_at = (speech_end if speech_end is not None else now) + after
        if reply.speak_at is None or now >= reply.speak_at:
            reply.released = True
            if reply.speak_at is not None:
                timing.gate_wait_ms = 0
        self.reply, self.state = reply, "thinking"
        if user_text is not None:
            user_turn = {"type": "user_turn", "turn": reply.no, "text": user_text}
            if reply.released:
                await self._send(user_turn)
            else:
                reply.outbox.append(user_turn)
        if self._speaks:
            self._spawn(self.rt.tts.warm())  # keeps the Deepgram connection hot while retrieval and the LLM run
        reply.task = asyncio.create_task(self._generate(reply))

    async def _generate(self, reply: Reply) -> None:
        try:
            async with self.convo.lock:
                if reply.user_text is None:
                    self.convo.reopen()
                reply.mock_before, reply.timing.mode = self.convo.mock, self.convo.turn_mode
                if reply.fixed is not None:
                    lines = self._say(reply.fixed)
                else:
                    lines = run_turn(
                        self.convo, reply.user_text, retrieve=self._retrieve, chat=self.rt.chat,
                        timing=reply.timing, tuning=self.rt.tuning,
                    )
                async for spoken in lines:
                    if spoken.switch:  # run_turn handed over the floor in this same step: this is its mock
                        reply.switched_to, reply.turns_at_switch = self.convo.mock, len(self.convo.turns)
                        await self._reply_send(reply, mock_message(reply.switched_to))
                    seg = Segment(len(reply.segments), spoken, mock=spoken.mock, switch=spoken.switch, q=spoken.q)
                    reply.segments.append(seg)
                    message = {"type": "segment", "turn": reply.no, "seg": seg.index, "text": spoken}
                    if seg.mock is not None:
                        message["role"] = "interviewer"
                    await self._reply_send(reply, message)
                    await self._speak(reply, seg)
                    await self._await_gate(reply)  # a whole first segment, audio and all, goes out at once
            await self._await_gate(reply)
            reply.llm_done = reply.end_sent = True
            await self._reply_send(reply, {"type": "reply_end", "turn": reply.no, "outcome": "complete"})
            await self._maybe_finish(reply)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("reply failed: %s", e)
            await self._finish(reply, "failed", first={"type": "error", "code": "reply_failed", "message": REPLY_FAILED})

    @staticmethod
    async def _say(line: str):
        """A fixed line, in Wren's own voice."""
        yield Spoken(line)

    async def _speak(self, reply: Reply, seg: Segment) -> None:
        if self._speaks:
            try:
                async for pcm in self.rt.tts.stream(seg.text, in_role=seg.mock is not None):
                    if reply.timing.tts_first_byte is None:
                        reply.timing.tts_first_byte = clock.now()
                    seg.samples += len(pcm) // 2
                    await self._reply_send(reply, pack_audio(reply.no, seg.index, pcm))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # the text still reaches the browser; Wren just doesn't say it
                logger.warning("text-to-speech failed for a segment: %s: %s", type(e).__name__, e)
        if seg.samples == 0:
            seg.played = True
        end = {"type": "segment_end", "turn": reply.no, "seg": seg.index, "samples": seg.samples}
        await self._reply_send(reply, end)

    # --- the speaking gate ---

    def _skips_gate(self, text: str) -> bool:
        """A crisis never waits, not for the think hold and not for the gate, and nor does asking Wren to stop
        listening: the mic goes off at once."""
        return step_out_reason(text) == "crisis" or wants_mute(text)

    async def _deliver(self, reply: Reply, message: dict | bytes) -> None:
        """Send one of the reply's messages to the page. The first audio frame to actually leave is the
        reply's first audio: the turn is speaking from then on, and its metrics go out."""
        await self._send(message)
        if isinstance(message, bytes) and reply.timing.first_audio_sent is None:
            reply.timing.first_audio_sent = clock.now()
            if self.state == "thinking" and self.reply is reply:
                self.state = "speaking"
            await self._send({"type": "metrics", **reply.timing.record()})

    async def _reply_send(self, reply: Reply, message: dict | bytes) -> None:
        """Everything a reply sends goes through here: to the page once its gate has opened, into the
        outbox before. A reply that's ready only after the gate has passed opens it at once."""
        if reply.released:
            await self._deliver(reply, message)
            return
        if reply.ready_at is None:
            reply.ready_at = clock.now()
        reply.outbox.append(message)  # while it's being released, the release sends it in turn
        if not reply.releasing and clock.now() >= reply.speak_at:
            await self._release(reply)

    async def _release(self, reply: Reply) -> None:
        """Open the gate: send the user's turn and whatever the reply has ready, in order."""
        if reply.shown or reply.finished:
            return
        reply.releasing = True
        now = clock.now()
        reply.timing.gate_wait_ms = round((now - reply.ready_at) * 1000) if reply.ready_at is not None else 0
        try:
            while reply.outbox and not reply.finished:
                await self._deliver(reply, reply.outbox.pop(0))
        finally:  # even when cancelled midway: the page may have seen some of it
            reply.released, reply.releasing = True, False
        await self._maybe_finish(reply)  # it may have ended while it went out

    async def _await_gate(self, reply: Reply) -> None:
        """Wait for the gate if it hasn't opened, then open it."""
        if reply.shown or reply.speak_at is None:
            return
        if (wait := reply.speak_at - clock.now()) > 0:
            await asyncio.sleep(wait)
        await self._release(reply)

    async def _maybe_finish(self, reply: Reply) -> None:
        # Not while its gate is opening: the release sends the rest, then finishes it.
        if reply.llm_done and not reply.releasing and all(s.played for s in reply.segments):
            await self._finish(reply, "complete")

    async def _interrupt(self, reply: Reply) -> None:
        if reply.finished:
            return
        if reply.task is not None and not reply.task.done():
            reply.task.cancel()
        await self._finish(reply, "interrupted", first={"type": "interrupt", "turn": reply.no})

    async def _continue(self, reply: Reply, *, timed: bool = True) -> None:
        """The user kept talking before Wren said anything: drop the reply, keep their words. `timed`: their
        voice coming back is what ended it, now, so the turn record keeps how long they paused (not when
        they typed, or when only their words arrived with a commit)."""
        if reply.finished:
            return
        if reply.task is not None and not reply.task.done():
            reply.task.cancel()
        self._prefix = f"{self._prefix} {reply.user_text or ''}".strip()
        if self._prefix_speech_end is None:
            self._prefix_speech_end = reply.timing.speech_end
        self._prefix_pauses.extend(reply.timing.pauses_ms)
        if timed and reply.timing.speech_end is not None:
            self._prefix_pauses.append(round((clock.now() - reply.timing.speech_end) * 1000))
        self._prefix_deadline = clock.now() + PREFIX_RESUME_S  # if no words follow, answer what they said
        await self._finish(reply, "continued")

    async def _finish(self, reply: Reply, outcome: str, *, first: dict | None = None, undo: bool = True) -> None:
        """End the turn. Everything up to the first await settles it: what the user heard, the undo, the
        saved turns and the hold. So any turn that starts after this one ends, on the socket or by POST
        /turn, starts from who really has the floor. Then the browser hears first (the interrupt or the
        error), mock if a switch was undone, the metrics and reply_end. undo=False keeps any switch: the
        closing socket passes it."""
        if reply.finished:
            return
        reply.finished = True
        timing = reply.timing
        timing.outcome = outcome
        if outcome == "continued":
            timing.barge_in_ms = None
        if outcome == "complete":
            heard = [(seg, seg.text) for seg in reply.segments]
        elif outcome == "continued" or not reply.shown:  # dropped, or never on the page: none of it was heard
            heard = []
        else:
            heard = reply.heard(clock.now())
        for seg in reply.segments:  # whatever was still playing stops here
            if seg.started_at is not None and seg.ended_at is None:
                seg.ended_at = clock.now()
        # A switch counts only if the user heard at least part of its line. On a live socket, a reply cut
        # before that line undoes its own switch, unless the floor has moved on or a turn has been saved
        # since. This reply's turns are saved below, so a turn saved since is another writer's, which may
        # build on the switch. A writer still in flight hasn't saved yet, so a closing socket (undo=False)
        # undoes nothing. Stepping out for a crisis stands even unheard: boundaries break role at once.
        switched = reply.switched_to
        undone = (
            undo and switched is not None and self.convo.mock is switched
            and len(self.convo.turns) == reply.turns_at_switch
            and switched.last_step_out != "crisis" and not any(seg.switch for seg, _ in heard)
        )
        if undone:
            self.convo.mock = reply.mock_before
            timing.switch = f"{timing.switch}:undone"  # the turn log shows it was tried, not that it happened
        if outcome != "continued":
            self._save_turn(reply, heard)
        if outcome in ("complete", "interrupted") and reply.segments:
            self._recent = reply
            self._recent_wren_until = clock.now() + self.rt.tuning.echo_tail_s
        log_turn(self.convo.session_id, timing)
        record = timing.record()
        if self.rt.turn_log is not None:
            self._spawn(self.rt.turn_log.write(self.convo.session_id, record), save=True)
        # A reply cancelled before its gate opened was never on the page: it gets only the metrics, for the
        # debug panel. One that failed there shows the user's turn first, so the error has something to answer.
        shown = reply.shown
        if not shown and outcome == "failed":
            for message in reply.outbox:
                if isinstance(message, dict) and message["type"] == "user_turn":
                    await self._send(message)
            shown = True
        reply.outbox.clear()
        if shown and first is not None:
            await self._send(first)
        if shown and undone:
            await self._send(mock_message(self.convo.mock))
        await self._send({"type": "metrics", **record})
        if shown and not reply.end_sent:
            await self._send({"type": "reply_end", "turn": reply.no, "outcome": outcome})
        if self.reply is reply:
            self.reply, self.state = None, "listening"

    def _save_turn(self, reply: Reply, heard: list[tuple[Segment, str]]) -> None:
        """Add the turn to the conversation and save it: the user's words, then Wren's as heard, one
        turn per speaker. Only the last can be cut off, and the first carries the turn's metrics."""
        before = reply.mock_before
        records = []
        if reply.user_text is not None:  # their words belong to the mock if the interviewer had the floor
            # A control (asking Wren to stop listening) is said to Wren, not the interviewer: it isn't an answer.
            theirs = before.id if before is not None and before.on and reply.fixed is None else None
            records.append(self.convo.add("user", reply.user_text, mock=theirs).record())
        runs = reply_runs(Run(words, seg.mock, seg.q) for seg, words in heard)  # a question counts once part was heard
        cut = " ".join(words for _, words in heard) != reply.full_text()
        for i, (text, mock, q) in enumerate(runs):
            last = i == len(runs) - 1
            wren = self.convo.add(
                "wren", text, interrupted=cut and last, mock=mock, in_role=mock is not None, q=q,
                asked=reply.unheard_follow_up(heard) if cut and last and mock is not None else None,
            ).record()
            if i == 0:
                wren["metrics"] = reply.timing.record()
            records.append(wren)
        if records:
            self._persist(records, Used(reply.timing.memory_ids, reply.timing.asked_about))

    # --- the browser ---

    async def _read_client(self) -> None:
        while True:
            try:
                message = await self.ws.receive()
            except Exception:  # the socket is already gone
                return
            if message["type"] == "websocket.disconnect":
                return
            if message.get("bytes") is not None:
                await self._on_audio(message["bytes"])
                continue
            if message.get("text") is None:
                continue
            try:
                msg = parse_client(message["text"])
            except TextTooLong as e:
                logger.info("ignoring a bad client message: %s", e)
                await self._send({"type": "error", "code": "too_long", "message": TOO_LONG})
                continue
            except ValueError as e:
                logger.info("ignoring a bad client message: %s", e)
                continue
            if isinstance(msg, UserText):
                await self._on_user_text(msg.text)
            elif isinstance(msg, Playback):
                await self._on_playback(msg)
            elif isinstance(msg, BargeIn):
                await self._on_barge_in(msg)
            elif isinstance(msg, Mic):
                await self._on_mic(msg.on)
            elif isinstance(msg, End):
                self.convo.ended = True  # session-end extraction takes it once no socket is attached
                return

    async def _on_user_text(self, text: str) -> None:
        if wants_mute(text):
            await self._mute_on_request(text, "text", speech_end=None)
            return
        reply = self.reply
        if reply is not None and not reply.finished:
            if self.state == "thinking":
                await self._continue(reply, timed=False)
            else:
                await self._interrupt(reply)
        self.endpoint.clear()
        prefix, _, pauses = self._take_prefix()
        text = f"{prefix} {text}".strip()
        await self._start_reply(text, "text", speech_end=None, pauses=pauses)

    def _save_prefix(self) -> None:
        """Save words of the owner's still waiting for the rest of their turn, as their turn, unanswered."""
        if self._prefix and self.convo is not None:
            mock = self.convo.mock
            theirs = mock.id if mock is not None and mock.on else None  # the interviewer's floor, as in _save_turn
            self._persist([self.convo.add("user", self._take_prefix()[0], mock=theirs).record()])

    async def _mute_on_request(self, text: str, kind: str, speech_end: float | None) -> None:
        """The owner asked Wren to stop listening (design section 8): stop any reply, turn the mic off and
        drop what it was holding, tell the page, then say so in one fixed line, with no model call. The mock,
        if one is on, stays where it is. Only the owner's tap turns the mic back on."""
        reply = self.reply
        # A crisis comes first: Wren's answer to one is never cut off, and one still waiting is answered.
        answering_crisis = reply is not None and not reply.finished and reply.answers_crisis
        if reply is not None and not reply.finished and not answering_crisis:
            await self._interrupt(reply)
        self.mic_on, self._muted_at = False, clock.now()
        crisis = self._held_crisis()
        self.endpoint.clear()
        if crisis is None:
            self._save_prefix()
        await self._send({"type": "mic", "on": False, "reason": "asked"})
        if crisis is not None:
            await self._answer(crisis)
        elif not answering_crisis:
            await self._start_reply(text, kind, speech_end=speech_end, fixed=MUTED_LINE)
            self.reply.timing.switch = "mute"

    def _held_crisis(self) -> tuple[str, float | None] | None:
        """The owner's words not answered yet, a waiting prefix and what the endpoint holds, when the crisis
        pattern matches them, with when they ended. A mute or a lost connection must never drop those."""
        held = self.endpoint.caption()
        text = f"{self._prefix} {held}".strip()
        if not text or step_out_reason(text) != "crisis":
            return None
        end = self.endpoint.last_word_end
        return text, self.timeline.arrival_of(end) if held and end is not None else self._prefix_speech_end

    async def _answer(self, held: tuple[str, float | None]) -> None:
        """Answer held words now, as the owner's turn: a crisis skips the gate, and the mic stays as it is."""
        self.endpoint.clear()
        _, _, pauses = self._take_prefix()
        text, speech_end = held
        await self._start_reply(text, "voice", speech_end=speech_end, pauses=pauses)

    async def _let_go_of_held_words(self) -> None:
        """Hearing stopped (a tap on Mute, or speech-to-text gone) while the endpoint held words waiting for the
        rest of the turn. They mustn't join what's said later, so they go, unless they're a crisis."""
        if (crisis := self._held_crisis()) is not None:
            await self._answer(crisis)
        else:
            self.endpoint.clear()

    async def _on_playback(self, msg: Playback) -> None:
        reply = self.reply
        if reply is None or msg.turn != reply.no or msg.seg >= len(reply.segments):
            return
        seg = reply.segments[msg.seg]
        if msg.event == "start":
            seg.started_at = seg.started_at or clock.now()
        else:
            seg.played, seg.ended_at = True, clock.now()
            await self._maybe_finish(reply)

    async def _on_barge_in(self, msg: BargeIn) -> None:
        reply = self.reply
        if reply is not None and msg.turn == reply.no and self.state in ("speaking", "paused"):
            if self.state == "speaking":  # when already paused, it's the same pause reported twice
                self.state, self._paused_at = "paused", clock.now()
                reply.pause = (msg.seg, msg.played_ms)
                reply.timing.barge_in_ms = msg.onset_ms
            return
        # The browser paused a reply this server isn't playing: it finished, or it's another turn.
        # Nothing here would ever end that pause, so let the browser carry on.
        await self._send({"type": "resume", "turn": msg.turn})

    async def _on_mic(self, on: bool) -> None:
        was_on, self.mic_on = self.mic_on, on
        if not on and was_on:
            self._muted_at = clock.now()
            await self._let_go_of_held_words()
            if (stt := self.stt) is not None:  # ask Deepgram for its finals now: a crisis among them gets through
                await self._finalize(stt)
        reply = self.reply
        if on and reply is not None and not reply.finished and reply.fixed is not None:
            await self._interrupt(reply)  # "I've stopped listening" mustn't go on once it isn't true
        if on and self.stt is None and not self._closing:
            await self._connect_stt()
            if self.stt is not None:
                await self._send({"type": "voice", "available": True})

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(0.05)
            try:
                if await self._tick():
                    return
            except Exception:  # one bad tick mustn't stop holds, resumes and idle checks for good
                logger.exception("voice session tick failed")

    async def _tick(self) -> bool:
        """One pass of the timers. Returns True when the session is over."""
        tuning = self.rt.tuning
        now = clock.now()
        if commit := self.endpoint.poll(now):
            await self._commit(commit)
        if self._prefix_deadline is not None and now >= self._prefix_deadline:
            self._prefix_deadline = None
            if self._prefix and self._owner_speaking(now):  # still talking, and the words are on their way
                self._prefix_deadline = now + PREFIX_GRACE_S
            elif self._prefix and not self.endpoint.has_words():  # it wasn't more words after all
                text, speech_end, pauses = self._take_prefix()
                await self._start_reply(text, "voice", speech_end=speech_end, pauses=pauses)
        reply = self.reply
        # The gate opens on time even while the reply is still being prepared: the page shows the turn.
        if reply is not None and reply.speak_at is not None and now >= reply.speak_at and not reply.shown:
            # In its own task: on a slow link the release can take a while, and the timers mustn't wait on it.
            self._spawn(self._release(reply))
        # Resume a pause only once the user has gone quiet and Nova-3's finals cover their voice: Deepgram's words lag
        # the audio, so someone still talking is still interrupting before their words arrive, and the words for
        # speech that has stopped can still be on their way (_words_pending). Only the owner's own voice holds a
        # pause, not the room's talkers, and never past the cap without words.
        paused_for = now - self._paused_at
        quiet = not self.you.clear_within(now, tuning.vad_silence_ms / 1000)
        if self.state == "paused" and quiet and self._words_pending() and self._asked_at < self.you.last_at:
            # The silence detector sends Finalize when it hears quiet, but steady room talk can keep it from ever
            # hearing any. Ask for the owner's words now, or the pause would wait for them until the cap.
            await self._finalize(self.stt)
        if (
            self.state == "paused" and reply is not None and paused_for >= tuning.confirm_window_s
            and ((quiet and not self._words_pending()) or paused_for >= tuning.pause_cap_s)
        ):
            reply.paused_s += now - self._paused_at
            self.state, reply.pause, reply.timing.barge_in_ms = "speaking", None, None
            await self._send({"type": "resume", "turn": reply.no})
        # A browser that never reports the end of playback mustn't leave the turn speaking forever.
        # Time it spent paused doesn't count: the audio still had that much left to play.
        if (
            reply is not None and self.state == "speaking" and reply.llm_done
            and reply.timing.first_audio_sent is not None
            and now > reply.timing.first_audio_sent + sum(s.duration_ms() for s in reply.segments) / 1000
            + reply.paused_s + tuning.playback_grace_s
        ):
            logger.warning("turn %s: the browser never reported the end of playback; finishing it", reply.no)
            await self._finish(reply, "complete")
        if self.stt is not None:
            if self.state == "listening" and not self.mic_on:
                if now - self._muted_at >= MUTE_CLOSE_S:  # after the finals for words said just before the tap
                    await self._close_stt("muted")  # the page says Muted: no notice about pausing
            elif self.state == "listening" and now - self._last_speech >= tuning.idle_s:
                await self._close_stt("idle")
            elif now - self._last_audio >= tuning.keepalive_s and now - self._last_keepalive >= tuning.keepalive_s:
                self._last_keepalive = now
                await self._to_stt(self.stt, self.stt.keep_alive())
        if now - self._started >= tuning.session_cap_s:
            await self._send({"type": "error", "code": "session_over", "message": SESSION_OVER})
            await self.ws.close(code=SESSION_OVER_CLOSE)
            return True
        return False
