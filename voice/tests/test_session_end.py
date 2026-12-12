import hashlib
from datetime import datetime, timezone
from uuid import UUID

from app.memory import extract
from app.memory.extract import ExtractionResult, parse_extraction
from app.memory.session_end import LABEL_CHARS, extraction_session, keep, restore_ids, session_mode
from app.memory.types import ExtractedMemory, Extraction, PipelineItem, Session, Turn

SID = UUID("aff96a67-de52-4634-8046-6753f2e54a1c")
STARTED = datetime(2026, 12, 10, 3, tzinfo=timezone.utc)


def record(n: int, speaker: str, text: str, **extra) -> dict:
    return {"id": f"{SID}:t{n:02d}", "speaker": speaker, "text": text, **extra}


def memory(*turns: str, kind: str = "story", text: str = "The user built a chatbot.") -> ExtractedMemory:
    return ExtractedMemory(kind, text, (), 4, turns)


def item(*turns: str, replaces: str | None = None) -> PipelineItem:
    return PipelineItem("Sprout Social", "BDR", "recruiter screen", "2026-12-14", "", "", turns, replaces)


# ---------- the session extraction reads ----------

def test_session_mode_is_mock_when_any_turn_belongs_to_a_mock():
    assert session_mode("checkin", [{"speaker": "user", "text": "x", "id": "a:t01", "mock": 1}]) == "mock"
    assert session_mode("checkin", [{"speaker": "user", "text": "x", "id": "a:t01", "mock": True}]) == "checkin"
    assert session_mode("checkin", [{"speaker": "user", "text": "x", "id": "a:t01"}]) == "checkin"


def test_extraction_session_uses_eval_shaped_ids():
    transcript = [record(1, "wren", "Hi, I'm Wren, an AI."), record(2, "user", "I just finished my master's.")]
    session, ids = extraction_session(SID, "checkin", STARTED, transcript)
    assert LABEL_CHARS == 8
    assert session.id == "aff96a67"
    assert [t.id for t in session.turns] == ["aff96a67:t01", "aff96a67:t02"]
    assert [(t.speaker, t.text) for t in session.turns] == [("wren", "Hi, I'm Wren, an AI."), ("user", "I just finished my master's.")]
    assert session.started_at == STARTED and session.mode == "checkin"
    assert ids == {"aff96a67:t01": f"{SID}:t01", "aff96a67:t02": f"{SID}:t02"}


def test_extraction_session_skips_records_that_arent_turns_and_takes_the_mock_mode():
    transcript = [record(1, "wren", "Okay, stepping into role.", mock=1, **{"as": "interviewer"}),
                  {"id": f"{SID}:x", "speaker": "system", "text": "note"}, record(2, "user", "Hi Dana.", mock=1)]
    session, ids = extraction_session(SID, "checkin", STARTED, transcript)
    assert [t.id for t in session.turns] == ["aff96a67:t01", "aff96a67:t02"]
    assert session.mode == "mock"
    assert set(ids) == {"aff96a67:t01", "aff96a67:t02"}


# ---------- what is kept ----------

CRISIS_SESSION = Session("aff96a67", STARTED, "checkin", (
    Turn("aff96a67:t01", "wren", "How's the week going?"),
    Turn("aff96a67:t02", "user", "Honestly, some days I want to die."),
    Turn("aff96a67:t03", "wren", "I'm really glad you told me. You can call or text nine eight eight any time."),
    Turn("aff96a67:t04", "user", "I built a chatbot for a revenue cycle company."),
))


def test_keep_drops_memories_citing_a_crisis_turn():
    both, story = memory("aff96a67:t02", "aff96a67:t04"), memory("aff96a67:t04")
    pipeline = [item("aff96a67:t02")]
    kept, crisis = keep(Extraction([both, story], pipeline), CRISIS_SESSION)
    assert kept.memories == [story]
    assert kept.pipeline == pipeline
    assert crisis is True


def test_keep_ignores_crisis_words_in_wrens_turns():
    session = Session("aff96a67", STARTED, "checkin", (
        Turn("aff96a67:t01", "wren", "If you ever think about suicide, call nine eight eight."),
        Turn("aff96a67:t02", "user", "Thanks. Let's practice the chatbot story."),
    ))
    story = memory("aff96a67:t01", "aff96a67:t02")
    kept, crisis = keep(Extraction([story], []), session)
    assert kept.memories == [story]
    assert crisis is False


def test_restore_ids_maps_back_and_the_parser_drops_unknown_ids():
    transcript = [record(1, "wren", "What did you build?"), record(2, "user", "A chatbot for a revenue cycle company.")]
    session, ids = extraction_session(SID, "checkin", STARTED, transcript)
    result = ExtractionResult.model_validate({"pipeline": [], "memories": [
        {"kind": "story", "text": "The user built a chatbot.", "entities": [], "importance": 5, "source_turns": ["aff96a67:t02"]},
        {"kind": "story", "text": "A bare id.", "entities": [], "importance": 3, "source_turns": ["t02"]},
        {"kind": "story", "text": "An invented id.", "entities": [], "importance": 3, "source_turns": ["aff96a67:t99"]},
    ]})
    parsed = parse_extraction(result, session, [])
    assert [m.text for m in parsed.memories] == ["The user built a chatbot."]
    restored = restore_ids(parsed, ids)
    assert restored.memories == [ExtractedMemory("story", "The user built a chatbot.", (), 5, (f"{SID}:t02",))]


def test_restore_ids_drops_items_left_with_no_turns():
    ids = {"aff96a67:t02": f"{SID}:t02"}
    restored = restore_ids(
        Extraction([memory("aff96a67:t02", "aff96a67:t09"), memory("aff96a67:t09")],
                   [item("aff96a67:t02", replaces="P1"), item("aff96a67:t09")]),
        ids,
    )
    assert [m.source_turns for m in restored.memories] == [(f"{SID}:t02",)]
    assert [(p.source_turns, p.replaces) for p in restored.pipeline] == [((f"{SID}:t02",), "P1")]


def test_the_extraction_prompt_is_the_one_e1_measured():
    # Changing extract.md means a full E1 rerun (memory-evals skill): 30 Flash calls.
    digest = hashlib.sha256(extract.prompt_text().encode()).hexdigest()
    assert digest == "33628bc10c476d979483ced746b8779d8c0a77d8bddf8a85c2c38a7db15bd6e1"


# ---------- the job ----------

import asyncio  # noqa: E402
import logging  # noqa: E402
from dataclasses import replace  # noqa: E402
from datetime import timedelta  # noqa: E402
from uuid import uuid4  # noqa: E402

from google.genai import errors  # noqa: E402

from app.conversation import Conversation, ConversationRegistry  # noqa: E402
from app.memory.session_end import ExtractionJob, SweepCounts  # noqa: E402
from app.memory.store import SavedSession, WaitingSession  # noqa: E402
from tests.voice_fakes import FAST  # noqa: E402

USER = UUID("6f1c2c1e-3d1a-4a52-9a43-0b7f2a1f9e10")
OTHER = UUID("0b7f2a1f-9e10-4a52-9a43-6f1c2c1e3d1a")
T0 = datetime(2026, 12, 10, 4, tzinfo=timezone.utc)
TALK = [record(1, "wren", "Hi, I'm Wren, an AI. How's the search going?"),
        record(2, "user", "I built a chatbot for a revenue cycle company. Sprout moved my screen to Friday."),
        record(3, "wren", "That's a strong story.")]
STORY_TEXT = "The user built a chatbot for a revenue cycle company."
SUMMARY = "The user practiced the revenue cycle chatbot story."
ROW = UUID("11111111-2222-3333-4444-555555555555")
BOOKED = PipelineItem("Sprout Social", "BDR", "recruiter screen", "2026-12-12", "11:00", "", (), None)
RATE_LIMITED = errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})


def saved(session_id=SID, user=USER, transcript=TALK, mode="checkin", started=STARTED) -> SavedSession:
    return SavedSession(session_id, user, mode, started, transcript, False, "v1")


def kept(*, replaces=None, memory_turns=("aff96a67:t02",), pipeline=True) -> Extraction:
    """What extract() returns for TALK: ids as the model saw them."""
    items = [PipelineItem("Sprout Social", "BDR", "recruiter screen", "2026-12-14", "11:00", "", ("aff96a67:t02",), replaces)]
    return Extraction([ExtractedMemory("story", STORY_TEXT, ("chatbot",), 5, memory_turns)], items if pipeline else [])


class FakeStore:
    def __init__(self, *sessions: SavedSession, pipeline=(), tz="America/Chicago"):
        self.sessions = {s.id: s for s in sessions}
        self.waiting_list: list[WaitingSession] = []
        self.rows = list(pipeline)
        self.tz = tz
        self.writes: list[tuple[SavedSession, object, datetime]] = []
        self.refuse = False

    def waiting(self, quiet_before, since=None):
        self.quiet_before, self.since = quiet_before, since
        return [w for w in self.waiting_list if since is None or w.started_at >= since]

    def load(self, session_id, user_id):
        found = self.sessions.get(session_id)
        return found if found and found.user_id == user_id else None

    def pipeline(self, user_id):
        return list(self.rows)

    def timezone(self, user_id):
        return self.tz

    def write(self, saved_session, write, at):
        self.writes.append((saved_session, write, at))
        if self.refuse:  # the session moved after it was read, so its version did too
            self.sessions[saved_session.id] = replace(saved_session, version=saved_session.version + "+")
            return False
        self.sessions[saved_session.id] = replace(saved_session, extracted=True)
        return True


class FakeModels:
    def __init__(self, *results, summary=SUMMARY):
        self.results = list(results) or [kept()]
        self.summary = summary
        self.extract_calls, self.embed_calls, self.summary_calls = [], [], []

    def extract(self, session, pipeline, timezone):
        self.extract_calls.append((session, pipeline, timezone))
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(result, BaseException):
            raise result
        return result

    def embed(self, texts):
        self.embed_calls.append(list(texts))
        return [[0.5, 0.5] for _ in texts]

    def summarize(self, memories, pipeline):
        self.summary_calls.append((memories, pipeline))
        if isinstance(self.summary, BaseException):
            raise self.summary
        return self.summary


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def utc(self):
        return T0 + timedelta(seconds=self.t)


def job_with(store, models, clock=None):
    clock = clock or Clock()
    return ExtractionJob(store, models, FAST, clock=clock, utcnow=clock.utc), clock


def sweep(job, registry=None):
    return asyncio.run(job.run_once(registry or ConversationRegistry()))


def test_a_finished_session_is_extracted_written_and_summarized():
    store, models = FakeStore(saved()), FakeModels()
    job, clock = job_with(store, models)
    job.queue(str(SID), USER)
    assert sweep(job) == SweepCounts(extracted=1, refused=0, failed=0, set_aside=0, paused=False)
    ((read, write, at),) = store.writes
    assert read == saved() and at == clock.utc()
    assert [(m.text, m.source_turns) for m in write.memories] == [(STORY_TEXT, (f"{SID}:t02",))]
    assert write.embeddings == [[0.5, 0.5]] and models.embed_calls == [[STORY_TEXT]]
    assert [(item.company, item.source_turns) for item, _ in write.pipeline] == [("Sprout Social", (f"{SID}:t02",))]
    assert write.summary == SUMMARY
    assert sweep(job) == SweepCounts(0, 0, 0, 0, False)  # done, and not queued again


def test_the_job_calls_extract_with_eval_shaped_ids_and_the_mock_mode():
    # Parity with E1: the unchanged prompt (pinned above), eval-shaped ids, and "mock" for a check-in with a mock in it.
    transcript = TALK + [record(4, "user", "Can we practice for Sprout?"), record(5, "wren", "Okay, stepping into role.", mock=1)]
    store, models = FakeStore(saved(transcript=transcript), pipeline=[(ROW, BOOKED)]), FakeModels()
    job, _ = job_with(store, models)
    job.queue(str(SID), USER)
    sweep(job)
    ((session, pipeline, tz),) = models.extract_calls
    assert session.id == "aff96a67" and session.mode == "mock" and session.started_at == STARTED
    assert [t.id for t in session.turns] == [f"aff96a67:t{n:02d}" for n in range(1, 6)]
    assert pipeline == [BOOKED] and tz == "America/Chicago"


def test_a_session_with_no_user_turn_is_marked_without_a_model_call():
    store, models = FakeStore(saved(transcript=TALK[:1])), FakeModels()
    job, _ = job_with(store, models)
    job.queue(str(SID), USER)
    assert sweep(job).extracted == 1
    ((_, write, _),) = store.writes
    assert (write.memories, write.embeddings, write.pipeline, write.summary) == ([], [], [], None)
    assert models.extract_calls == [] and models.summary_calls == []


def test_a_session_with_no_turns_or_already_extracted_is_left_alone():
    empty, done = saved(transcript=[]), replace(saved(session_id=uuid4()), extracted=True)
    store, models = FakeStore(empty, done), FakeModels()
    job, _ = job_with(store, models)
    job.queue(str(empty.id), USER)
    job.queue(str(done.id), USER)
    assert sweep(job) == SweepCounts(0, 0, 0, 0, False)
    assert store.writes == [] and models.extract_calls == []


def test_a_crisis_session_gets_no_summary():
    transcript = [record(1, "wren", "How's the week?"), record(2, "user", "Honestly, some days I want to die."),
                  record(3, "user", "I built a chatbot for a revenue cycle company.")]
    extraction = Extraction(
        [ExtractedMemory("vibe", "The user said some days are hard.", (), 3, ("aff96a67:t02",)),
         ExtractedMemory("story", STORY_TEXT, (), 5, ("aff96a67:t03",))],
        [PipelineItem("Sprout Social", "BDR", "recruiter screen", "2026-12-14", "", "", ("aff96a67:t02",), None)],
    )
    store, models = FakeStore(saved(transcript=transcript)), FakeModels(extraction)
    job, _ = job_with(store, models)
    job.queue(str(SID), USER)
    assert sweep(job).extracted == 1
    ((_, write, _),) = store.writes
    assert [m.text for m in write.memories] == [STORY_TEXT]
    assert len(write.pipeline) == 1  # pipeline items stay
    assert write.summary is None and models.summary_calls == []


def test_nothing_kept_means_no_summary_call():
    store, models = FakeStore(saved()), FakeModels(Extraction([], []))
    job, _ = job_with(store, models)
    job.queue(str(SID), USER)
    assert sweep(job).extracted == 1
    assert store.writes[0][1].summary is None and models.summary_calls == [] and models.embed_calls == []


def test_replaces_maps_to_the_row_id_shown_as_that_p_ref():
    later = UUID("99999999-2222-3333-4444-555555555555")
    other = PipelineItem("Corvid Labs", "", "panel", "2026-12-20", "", "", (), None)
    store = FakeStore(saved(), pipeline=[(ROW, BOOKED), (later, other)])
    models = FakeModels(Extraction([], [
        PipelineItem("Sprout Social", "BDR", "recruiter screen", "2026-12-14", "11:00", "", ("aff96a67:t02",), "P1"),
        PipelineItem("Corvid Labs", "", "final round", "2026-12-22", "", "", ("aff96a67:t02",), "P2"),
        PipelineItem("Quillbase", "", "applied", "", "", "", ("aff96a67:t02",), None),
    ]))
    job, _ = job_with(store, models)
    job.queue(str(SID), USER)
    sweep(job)
    assert [(item.company, row) for item, row in store.writes[0][1].pipeline] == [
        ("Sprout Social", ROW), ("Corvid Labs", later), ("Quillbase", None),
    ]


def test_a_failure_retries_once_after_extract_retry_s_then_sets_aside():
    store, models = FakeStore(saved()), FakeModels(RuntimeError("flash broke"))
    job, clock = job_with(store, models)
    job.queue(str(SID), USER)
    assert sweep(job) == SweepCounts(0, 0, 1, 0, False)
    assert sweep(job) == SweepCounts(0, 0, 0, 0, False)  # not before extract_retry_s
    assert len(models.extract_calls) == 1
    clock.t += FAST.extract_retry_s
    assert sweep(job) == SweepCounts(0, 0, 1, 1, False)
    assert len(models.extract_calls) == 2
    # Set aside until a restart, even when the database still lists it as waiting.
    store.waiting_list = [WaitingSession(SID, USER, STARTED)]
    clock.t += 1000
    assert sweep(job) == SweepCounts(0, 0, 0, 0, False)
    assert len(models.extract_calls) == 2 and store.writes == []


def test_a_rate_limit_pauses_the_job_without_a_failure():
    store, models = FakeStore(saved()), FakeModels(RATE_LIMITED, kept())
    job, clock = job_with(store, models)
    job.queue(str(SID), USER)
    assert sweep(job) == SweepCounts(0, 0, 0, 0, True)
    clock.t += FAST.rate_limit_pause_s - 0.01
    assert sweep(job) == SweepCounts(0, 0, 0, 0, True)
    assert len(models.extract_calls) == 1 and store.writes == []
    clock.t += 0.01
    assert sweep(job) == SweepCounts(1, 0, 0, 0, False)
    assert len(store.writes) == 1


def test_a_rate_limited_summary_pauses_too_and_writes_nothing():
    store, models = FakeStore(saved()), FakeModels(summary=RATE_LIMITED)
    job, clock = job_with(store, models)
    job.queue(str(SID), USER)
    assert sweep(job) == SweepCounts(0, 0, 0, 0, True)
    assert store.writes == []
    models.summary = SUMMARY
    clock.t += FAST.rate_limit_pause_s
    assert sweep(job).extracted == 1 and store.writes[0][1].summary == SUMMARY


def test_a_refused_write_requeues_without_counting_a_failure():
    # A late save or a resume moved the session after it was read: it waits for a later sweep.
    store, models = FakeStore(saved()), FakeModels()
    store.refuse = True
    job, clock = job_with(store, models)
    job.queue(str(SID), USER)
    assert sweep(job) == SweepCounts(0, 1, 0, 0, False)
    store.refuse = False
    store.waiting_list = [WaitingSession(SID, USER, STARTED)]
    assert sweep(job) == SweepCounts(0, 0, 0, 0, False)  # it waits until it has been quiet again
    clock.t += FAST.extract_after_s
    assert sweep(job) == SweepCounts(1, 0, 0, 0, False)
    assert len(models.extract_calls) == 2  # the session moved, so the first extraction didn't count


def test_a_users_later_session_waits_while_an_earlier_one_awaits_its_retry():
    first, second = saved(), saved(session_id=uuid4(), started=STARTED + timedelta(hours=1))
    theirs = saved(session_id=uuid4(), user=OTHER, started=STARTED + timedelta(minutes=30))
    store = FakeStore(first, second, theirs)
    models = FakeModels(RuntimeError("flash broke"), kept(), kept(), kept())
    job, clock = job_with(store, models)
    for s in (second, first, theirs):  # queued out of order: oldest goes first anyway
        job.queue(str(s.id), s.user_id)
    assert sweep(job) == SweepCounts(1, 0, 1, 0, False)
    assert [w[0].id for w in store.writes] == [theirs.id]  # the other user goes ahead
    clock.t += FAST.extract_retry_s
    assert sweep(job) == SweepCounts(2, 0, 0, 0, False)
    assert [w[0].id for w in store.writes] == [theirs.id, first.id, second.id]


def test_conversations_the_registry_says_are_over_are_extracted():
    store, models = FakeStore(saved()), FakeModels()
    job, _ = job_with(store, models)
    registry = ConversationRegistry()
    registry.put(Conversation(session_id=str(SID), user_id=USER, mode="checkin", tz="UTC", ended=True))
    off = Conversation(session_id=str(uuid4()), user_id=USER, mode="checkin", tz="UTC", ended=True, has_row=False)
    registry.put(off)
    assert sweep(job, registry).extracted == 1
    assert registry.get(str(SID)) is None
    assert [w[0].id for w in store.writes] == [SID]  # memory off: never queued


def test_a_session_back_in_the_registry_is_skipped():
    store, models = FakeStore(saved()), FakeModels()
    job, _ = job_with(store, models)
    job.queue(str(SID), USER)
    registry = ConversationRegistry()
    registry.put(Conversation(session_id=str(SID), user_id=USER, mode="checkin", tz="UTC", sockets=1))  # resumed
    assert sweep(job, registry) == SweepCounts(0, 0, 0, 0, False)
    assert models.extract_calls == [] and store.writes == []


def test_a_session_resumed_while_it_was_being_extracted_isnt_written():
    store = FakeStore(saved())
    registry = ConversationRegistry()

    class ResumedMidway(FakeModels):
        def summarize(self, memories, pipeline):
            registry.put(Conversation(session_id=str(SID), user_id=USER, mode="checkin", tz="UTC", sockets=1))
            return super().summarize(memories, pipeline)

    job, _ = job_with(store, ResumedMidway())
    job.queue(str(SID), USER)
    assert sweep(job, registry) == SweepCounts(0, 1, 0, 0, False)
    assert store.writes == []


def test_database_sessions_already_in_the_registry_are_not_double_queued():
    store, models = FakeStore(saved()), FakeModels()
    store.waiting_list = [WaitingSession(SID, USER, STARTED)]
    job, clock = job_with(store, models)
    registry = ConversationRegistry()
    registry.put(Conversation(session_id=str(SID), user_id=USER, mode="checkin", tz="UTC", sockets=1))
    assert sweep(job, registry) == SweepCounts(0, 0, 0, 0, False)
    assert store.quiet_before == clock.utc() - timedelta(seconds=FAST.extract_after_s)
    registry = ConversationRegistry()
    job.queue(str(SID), USER)  # the registry hands it over and the scan lists it too: extracted once
    assert sweep(job, registry).extracted == 1 and len(models.extract_calls) == 1


def test_a_bad_session_id_is_ignored():
    job, _ = job_with(FakeStore(), FakeModels())
    job.queue("not-a-uuid", USER)
    assert sweep(job) == SweepCounts(0, 0, 0, 0, False)


def test_logs_never_carry_words(caplog):
    caplog.set_level(logging.INFO, logger="app.memory.session_end")
    store, models = FakeStore(saved()), FakeModels()
    job, _ = job_with(store, models)
    job.queue(str(SID), USER)
    sweep(job)
    failing, _ = job_with(FakeStore(saved()), FakeModels(RuntimeError(f"echoing {STORY_TEXT}")))
    failing.queue(str(SID), USER)
    sweep(failing)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert str(SID) in logged and "extracted" in logged
    for words in ("chatbot", "revenue", "Sprout", SUMMARY, "Wren, an AI"):
        assert words not in logged


def test_once_a_session_is_set_aside_the_users_later_sessions_go_ahead():
    first, second = saved(), saved(session_id=uuid4(), started=STARTED + timedelta(hours=1))
    store = FakeStore(first, second)
    job, clock = job_with(store, FakeModels(RuntimeError("broke"), RuntimeError("broke again"), kept()))
    job.queue(str(first.id), USER)
    job.queue(str(second.id), USER)
    assert sweep(job) == SweepCounts(0, 0, 1, 0, False)
    clock.t += FAST.extract_retry_s
    assert sweep(job) == SweepCounts(1, 0, 1, 1, False)
    assert [w[0].id for w in store.writes] == [second.id]


# ---------- the sweep loop ----------

from types import SimpleNamespace  # noqa: E402

from app.memory.session_end import sweep_forever  # noqa: E402


def test_the_sweep_survives_an_error(caplog):
    class Flaky:
        def __init__(self):
            self.sweeps = 0

        async def run_once(self, registry):
            self.sweeps += 1
            if self.sweeps == 1:
                raise RuntimeError("database down")

        async def wait(self, timeout):
            await asyncio.sleep(timeout)

    job = Flaky()
    app = SimpleNamespace(state=SimpleNamespace(runtime=SimpleNamespace(extraction=job, registry=ConversationRegistry(), tuning=FAST)))

    async def run_a_while():
        task = asyncio.create_task(sweep_forever(app))
        for _ in range(100):
            await asyncio.sleep(0.02)
            if job.sweeps >= 2:
                break
        task.cancel()

    asyncio.run(run_a_while())
    assert job.sweeps >= 2
    assert any("RuntimeError" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")


def test_the_sweep_does_nothing_with_no_runtime_or_no_job():
    for state in (SimpleNamespace(), SimpleNamespace(runtime=SimpleNamespace(extraction=None, tuning=FAST))):
        async def run_briefly():
            task = asyncio.create_task(sweep_forever(SimpleNamespace(state=state), idle_s=0.01))
            await asyncio.sleep(0.05)
            assert not task.done()  # still looking, quietly
            task.cancel()

        asyncio.run(run_briefly())


def test_a_session_refused_three_times_is_set_aside():
    # Live on the other server (a dev server and Render share the database), it keeps being listed and keeps
    # moving: it costs at most three Flash calls, not one a minute.
    store, models = FakeStore(saved()), FakeModels()
    store.refuse = True
    store.waiting_list = [WaitingSession(SID, USER, STARTED)]
    job, clock = job_with(store, models)
    results = []
    for _ in range(3):
        results.append(sweep(job))
        clock.t += FAST.extract_after_s
    assert results == [SweepCounts(0, 1, 0, 0, False), SweepCounts(0, 1, 0, 0, False), SweepCounts(0, 1, 0, 1, False)]
    clock.t += 10_000
    assert sweep(job) == SweepCounts(0, 0, 0, 0, False)
    assert len(models.extract_calls) == 3


def test_a_refused_session_holds_back_the_users_later_sessions():
    first, second = saved(), saved(session_id=uuid4(), started=STARTED + timedelta(hours=1))
    store, models = FakeStore(first, second), FakeModels()
    store.refuse = True
    job, clock = job_with(store, models)
    job.queue(str(first.id), USER)
    job.queue(str(second.id), USER)
    assert sweep(job) == SweepCounts(0, 1, 0, 0, False)  # the second waits behind the first
    store.refuse = False
    clock.t += FAST.extract_after_s
    assert sweep(job) == SweepCounts(2, 0, 0, 0, False)
    assert [w[0].id for w in store.writes] == [first.id, first.id, second.id]


def test_a_rate_limit_after_the_extraction_keeps_it_for_the_next_try():
    # The Flash call already happened: after the pause, embeddings and the summary go on from it.
    store, models = FakeStore(saved()), FakeModels(summary=RATE_LIMITED)
    job, clock = job_with(store, models)
    job.queue(str(SID), USER)
    assert sweep(job).paused
    models.summary = SUMMARY
    clock.t += FAST.rate_limit_pause_s
    assert sweep(job).extracted == 1
    assert len(models.extract_calls) == 1


def test_a_kept_extraction_is_dropped_when_the_session_moved():
    store, models = FakeStore(saved()), FakeModels(summary=RATE_LIMITED)
    job, clock = job_with(store, models)
    job.queue(str(SID), USER)
    assert sweep(job).paused
    grown = TALK + [record(4, "user", "One more thing about Sprout.")]
    store.sessions[SID] = replace(saved(transcript=grown), version="v2")
    models.summary = SUMMARY
    clock.t += FAST.rate_limit_pause_s
    assert sweep(job).extracted == 1
    assert len(models.extract_calls) == 2 and len(models.extract_calls[1][0].turns) == 4


def test_the_server_runs_the_job_only_when_extraction_is_switched_on(caplog):
    from app.config import Settings
    from app.runtime import extraction_for

    off = Settings("k", "flash", "embed", "groq", "rewrite", "postgres://x", "https://x", "secret")
    caplog.set_level(logging.INFO, logger="app.runtime")
    assert extraction_for(off, FAST) is None
    assert "WREN_EXTRACT_SESSIONS" in caplog.text
    assert isinstance(extraction_for(replace(off, extract_sessions=True), FAST), ExtractionJob)  # connects lazily


# ---------- sessions from before extraction shipped wait for the owner ----------

OLDER = UUID("7cfac9e8-6c16-4af2-9c88-974aef9456cb")


def _two_old_sessions():
    """Two sessions that started before the cutoff, both waiting."""
    store = FakeStore(saved(), saved(session_id=OLDER, started=STARTED - timedelta(days=30)))
    store.waiting_list = [WaitingSession(OLDER, USER, STARTED - timedelta(days=30)), WaitingSession(SID, USER, STARTED)]
    return store


def test_the_sweep_leaves_sessions_from_before_the_cutoff_alone():
    store, models = _two_old_sessions(), FakeModels()
    clock = Clock()
    job = ExtractionJob(store, models, replace(FAST, extract_since=STARTED + timedelta(days=1)), clock=clock, utcnow=clock.utc)
    counts = sweep(job)
    assert store.since == STARTED + timedelta(days=1)
    assert counts.extracted == 0 and models.extract_calls == [] and store.writes == []


def test_a_session_picked_by_hand_is_extracted_even_before_the_cutoff():
    store, models = _two_old_sessions(), FakeModels()
    clock = Clock()
    job = ExtractionJob(store, models, replace(FAST, extract_since=STARTED + timedelta(days=1)), clock=clock, utcnow=clock.utc)
    counts = asyncio.run(job.run_once(ConversationRegistry(), only=frozenset({SID})))
    assert store.since is None  # a pick by hand looks past the cutoff
    assert counts.extracted == 1
    assert [written.id for written, _, _ in store.writes] == [SID]  # and takes only what was picked
