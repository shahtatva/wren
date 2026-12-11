import pytest

from app.config import Settings
from app.memory import summary
from app.memory.summary import MAX_SUMMARY_CHARS, SUMMARY_KINDS, summarize, summary_prompt
from app.memory.types import ExtractedMemory, PipelineItem

SETTINGS = Settings("gemini-key", "flash-model", "embed-model", "groq-key", "rewrite-model", "postgres://x", "https://x", "secret")
LITE = Settings("gemini-key", "flash-model", "embed-model", "groq-key", "rewrite-model", "postgres://x", "https://x", "secret",
               gemini_summary_model="lite-model")

STORY = ExtractedMemory("story", "The user built a chatbot for a revenue cycle company.", ("chatbot",), 5, ("s:t17",))
FEEDBACK = ExtractedMemory("feedback", "Wren noticed in a debrief that the challenge answer drifted.", (), 4, ("s:t25",))
VIBE = ExtractedMemory("vibe", "The user felt nervous before the mock.", (), 2, ("s:t03",))
SPROUT = PipelineItem("Sprout Social", "BDR", "recruiter screen", "2026-12-14", "11:00", "", ("s:t05",), None)
SENTENCE = "The user practiced the chatbot story and worked on making the challenge answer concrete."


def test_summary_prompt_never_sees_vibe_or_the_transcript():
    prompt = summary_prompt([STORY, VIBE, FEEDBACK], [SPROUT])
    assert STORY.text in prompt and FEEDBACK.text in prompt and "Sprout Social" in prompt
    assert VIBE.text not in prompt and "nervous" not in prompt
    assert "s:t17" not in prompt  # no turn ids, so nothing that points back into the transcript
    assert SUMMARY_KINDS == ("story", "feedback", "episode")


def test_summary_prompt_is_none_with_nothing_to_sum_up():
    assert summary_prompt([], []) is None
    assert summary_prompt([VIBE], []) is None
    assert summary_prompt([], [SPROUT]) is not None


def fake_model(monkeypatch, answers):
    """Each call takes the next answer: a string is the summary, an exception is raised."""
    calls = []

    def generate_json(prompt, schema, settings, *, model=None):
        calls.append(model)
        answer = answers[len(calls) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return schema(summary=answer)

    monkeypatch.setattr(summary, "generate_json", generate_json)
    return calls


def test_summarize_uses_the_summary_model_or_falls_back_to_flash(monkeypatch):
    calls = fake_model(monkeypatch, [SENTENCE, SENTENCE])
    assert summarize([STORY], [], LITE) == SENTENCE
    assert summarize([STORY], [], SETTINGS) == SENTENCE
    assert calls == ["lite-model", "flash-model"]


def test_summarize_makes_no_call_with_nothing_to_sum_up(monkeypatch):
    calls = fake_model(monkeypatch, [])
    assert summarize([VIBE], [], SETTINGS) is None
    assert calls == []


def test_summarize_retries_once_then_gives_none(monkeypatch):
    calls = fake_model(monkeypatch, [RuntimeError("busy"), SENTENCE])
    assert summarize([STORY], [], SETTINGS) == SENTENCE
    assert len(calls) == 2
    calls = fake_model(monkeypatch, [RuntimeError("busy"), RuntimeError("still busy"), SENTENCE])
    assert summarize([STORY], [], SETTINGS) is None
    assert len(calls) == 2


@pytest.mark.parametrize("answer", ["", "   ", "x" * (MAX_SUMMARY_CHARS + 1)])
def test_summarize_rejects_empty_and_overlong_answers(monkeypatch, answer):
    fake_model(monkeypatch, [answer, answer])
    assert summarize([STORY], [], SETTINGS) is None


def test_summarize_trims_its_answer(monkeypatch):
    fake_model(monkeypatch, [f"  {SENTENCE}\n"])
    assert summarize([STORY], [], SETTINGS) == SENTENCE


def test_a_rate_limit_is_raised_at_once_not_retried(monkeypatch):
    # The job pauses on it and extracts the session later. A None here would save the session with no summary for good.
    from google.genai import errors

    limited = errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})
    calls = fake_model(monkeypatch, [limited, SENTENCE])
    with pytest.raises(errors.ClientError):
        summarize([STORY], [], SETTINGS)
    assert len(calls) == 1
