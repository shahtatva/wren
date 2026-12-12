from dataclasses import asdict, replace
from pathlib import Path

import pytest

from app.memory.types import SearchHit
from evals.evalset import load_eval_set
from evals.experiments import BASE, EXPERIMENTS, RANKINGS, Config, Services, Timed, probe_outcome, variants
from evals.ingest import user_id_for
from evals.score import count_tokens

FIXTURE = Path(__file__).parent / "fixtures" / "mini"
EVALSET = load_eval_set(FIXTURE)
MOVED_PROBE = EVALSET.probes[0]  # gold ana-s02:t02, stale ana-s01:t02


def test_each_experiment_varies_only_its_own_factor_and_includes_the_base():
    for experiment, (factor, names) in EXPERIMENTS.items():
        configs = dict(variants(experiment))
        assert list(configs) == list(names)
        assert sum(config == BASE for config in configs.values()) == 1, experiment
        for config in configs.values():
            changed = {k for k, v in asdict(config).items() if v != asdict(BASE)[k]}
            assert changed <= {factor}, experiment


def test_unknown_variants_are_rejected():
    with pytest.raises(ValueError):
        variants("E1", only=("chunk512", "nonsense"))


class Fakes:
    """Fake API calls that record their inputs. Each reports a fixed latency."""

    def __init__(self, hits):
        self.hits, self.embedded, self.searched = hits, [], []

    def services(self) -> Services:
        return Services(
            extract=None,
            embed_documents=None,
            embed_query=lambda texts, task: self.embedded.append((list(texts), task)) or Timed([[0.1] * 3 for _ in texts], 40.0),
            rewrite=lambda question: Timed(["When is the Oakridge call?", "Did the Oakridge call move?"], 300.0),
            hyde=lambda question: Timed("The user's Oakridge screen moved to Thursday.", 250.0),
        )

    def search(self, user_id, questions, vectors, k, ranking):
        self.searched.append((user_id, list(questions), k, ranking))
        return [self.hits for _ in questions]


def test_the_current_version_ranked_first_is_a_fresh_hit():
    fakes = Fakes([SearchHit("a", "pipeline", "Oakridge Labs: phone screen, Thursday.", ("ana-s02:t02",), 0.03),
                   SearchHit("b", "pipeline", "Oakridge Labs: phone screen, Tuesday.", ("ana-s01:t02",), 0.02)])
    outcome = probe_outcome(EVALSET, MOVED_PROBE, BASE, fakes.services(), fakes.search)
    assert outcome.hit is True and outcome.stale is False
    assert outcome.tokens == count_tokens("Oakridge Labs: phone screen, Thursday.") + count_tokens("Oakridge Labs: phone screen, Tuesday.")
    assert outcome.latency_ms >= 40.0
    ((user_id, questions, k, ranking),) = fakes.searched
    assert (user_id, questions, ranking) == (user_id_for("atomic", "ana"), [MOVED_PROBE.question], RANKINGS["vector"])
    assert k >= 5


def test_the_old_version_alone_is_a_stale_miss():
    fakes = Fakes([SearchHit("b", "pipeline", "Oakridge Labs: phone screen, Tuesday.", ("ana-s01:t02",), 0.02)])
    outcome = probe_outcome(EVALSET, MOVED_PROBE, BASE, fakes.services(), fakes.search)
    assert outcome.hit is False and outcome.stale is True


def test_probes_without_a_changed_fact_have_no_stale_verdict():
    fakes = Fakes([SearchHit("c", "story", "The user built a food bank dashboard.", ("ana-s01:t04",), 0.03)])
    outcome = probe_outcome(EVALSET, EVALSET.probes[1], BASE, fakes.services(), fakes.search)
    assert outcome.hit is True and outcome.stale is None


def test_rewrite_searches_with_the_rewritten_questions_and_counts_their_latency():
    fakes = Fakes([])
    outcome = probe_outcome(EVALSET, MOVED_PROBE, replace(BASE, query="rewrite"), fakes.services(), fakes.search)
    assert fakes.embedded == [(["When is the Oakridge call?", "Did the Oakridge call move?"], "query")]
    assert fakes.searched[0][1] == ["When is the Oakridge call?", "Did the Oakridge call move?"]
    assert outcome.latency_ms >= 340.0


def test_hyde_searches_with_the_note_embedded_as_a_document():
    fakes = Fakes([])
    outcome = probe_outcome(EVALSET, MOVED_PROBE, replace(BASE, query="hyde"), fakes.services(), fakes.search)
    assert fakes.embedded == [(["The user's Oakridge screen moved to Thursday."], "document")]
    assert outcome.latency_ms >= 290.0


def test_storage_and_ranking_choose_the_user_and_the_ranking_parameters():
    fakes = Fakes([])
    probe_outcome(EVALSET, MOVED_PROBE, Config("turn", "raw", "rrf_boost"), fakes.services(), fakes.search)
    user_id, _, _, ranking = fakes.searched[0]
    assert user_id == user_id_for("turn", "ana")
    assert ranking == RANKINGS["rrf_boost"]


def test_the_atomic_arm_applies_the_live_crisis_filter_after_the_cache(monkeypatch):
    # E1 measures what runs live: session_end.keep() drops a memory citing a crisis turn, after the cached call.
    from datetime import datetime, timezone

    from app.config import Settings
    from app.memory import extract as extraction
    from app.memory.types import Session, Turn
    from evals import experiments

    session = Session("maya-s03", datetime(2026, 10, 3, 18, tzinfo=timezone.utc), "checkin", (
        Turn("maya-s03:t01", "wren", "How's the week?"),
        Turn("maya-s03:t02", "user", "Honestly, some days I want to die."),
        Turn("maya-s03:t03", "user", "I cut donor churn by 15 percent at the consulting club."),
    ))
    raw = {"pipeline": [], "memories": [
        {"kind": "vibe", "text": "The user said some days are hard.", "entities": [], "importance": 3,
         "source_turns": ["maya-s03:t02"]},
        {"kind": "story", "text": "The user cut donor churn by 15 percent.", "entities": [], "importance": 5,
         "source_turns": ["maya-s03:t03"]},
    ]}
    asked = []

    def cached(namespace, key, compute):
        asked.append((namespace, key))
        return raw

    monkeypatch.setattr(experiments, "cached_json", cached)
    settings = Settings("k", "flash-model", "embed", "groq", "rewrite", "db", "url", "secret")
    kept = experiments.live_services(settings).extract(session, [])
    assert [m.text for m in kept.memories] == ["The user cut donor churn by 15 percent."]
    expected = experiments.cache_key(
        "flash-model", extraction.prompt_text(), experiments.TIMEZONE, experiments._session_fingerprint(session), "[]",
    )
    assert asked == [("extract", expected)]  # the cache key is the raw extract() call's, unchanged


def test_e4_runs_three_arms_and_only_nightly_drops_after_a_month(monkeypatch):
    from datetime import datetime, timezone

    from evals import experiments

    assert [name for name, _ in variants("E4")] == ["none", "merge", "nightly"]
    calls = []
    monkeypatch.setattr(experiments, "compact_user", lambda conn, user_id, **kwargs: calls.append((user_id, kwargs)))
    services = replace(Fakes([]).services(), compact_judge=lambda prompt: None)
    night = datetime(2026, 10, 2, 8, tzinfo=timezone.utc)

    assert experiments.nightly_compaction("none", "conn", services, "evals") is None
    experiments.final_night("atomic", "none", "conn", services, "evals", EVALSET)
    experiments.final_night("atomic", "merge", "conn", services, "evals", EVALSET)
    assert calls == []

    for arm in ("merge", "nightly"):
        experiments.nightly_compaction(arm, "conn", services, "evals")("u1", night)
    assert [(c[0], c[1]["now"], c[1]["drops"], c[1]["followups"], c[1]["apply"], c[1]["tracked_since"], c[1]["schema"])
            for c in calls] == [("u1", night, False, False, True, None, "evals")] * 2

    calls.clear()
    experiments.final_night("atomic", "nightly", "conn", services, "evals", EVALSET)
    (user_id, kwargs), = calls  # one persona in the fixture: ana, last session October 5
    assert user_id == user_id_for("atomic", "ana", "nightly")
    assert kwargs["now"] == datetime(2026, 11, 5, 8, tzinfo=timezone.utc) and kwargs["drops"] is True
    assert kwargs["followups"] is False and kwargs["judge"] is services.compact_judge


def test_e4_change_text_carries_the_memory_count():
    from evals import experiments

    from evals.score import ProbeOutcome

    outcome = [ProbeOutcome("p1", True, None, 30, 120.0)]
    results = {"none": outcome, "merge": outcome}
    rows = experiments.result_rows("E4", results, "compaction", "abc1234", "2026-12-12T00:00:00Z", {"none": 120, "merge": 97})
    assert [row["change"] for row in rows] == ["compaction (memories after: 120)", "compaction (memories after: 97)"]
    assert rows[0]["recall_at_5"] == 1.0
    rows = experiments.result_rows("E1", {"atomic": outcome}, "plain", "abc1234", "2026-12-12T00:00:00Z", {})
    assert rows[0]["change"] == "plain" and rows[0]["variant"] == "atomic"


def test_e4_probes_search_their_arms_own_user():
    fakes = Fakes([])
    probe_outcome(EVALSET, MOVED_PROBE, replace(BASE, compaction="nightly"), fakes.services(), fakes.search)
    assert fakes.searched[0][0] == user_id_for("atomic", "ana", "nightly")


def test_the_e4_judge_is_cached_by_model_and_prompt(monkeypatch):
    from app.config import Settings
    from app.memory.compact import Judgement
    from evals import experiments

    asked = []
    monkeypatch.setattr(experiments, "cached_json", lambda namespace, key, compute: asked.append((namespace, key)) or {"groups": []})
    settings = Settings("k", "flash-model", "embed", "groq", "rewrite", "db", "url", "secret")
    assert experiments.live_services(settings).compact_judge("the prompt") == Judgement(groups=[])
    assert asked == [("compact", experiments.cache_key("flash-model", "the prompt"))]


def test_the_compaction_prompt_borrows_nothing_from_the_eval_set():
    # Its examples must not mirror the answers E4 is scored on: no three-word run of any fact, and none of their numbers.
    import re

    from app.memory.compact import PROMPT_FILE
    from evals.evalset import load_eval_set, shared_run

    prompt = PROMPT_FILE.read_text(encoding="utf-8")
    facts = [fact for persona in load_eval_set().personas.values() for fact in persona.facts.values()]
    assert [(f.id, run) for f in facts if (run := shared_run(prompt, f.text, 3))] == []
    numbers = {n for f in facts for n in re.findall(r"\d+", f.text) if len(n) > 1}
    assert set(re.findall(r"\d+", prompt)) & numbers <= {"300"}  # the length limit, not an example
