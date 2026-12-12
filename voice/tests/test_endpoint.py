import pytest

from app.voice.endpoint import Commit, EndOfTurn, sounds_unfinished
from app.voice.events import Transcript, UtteranceEnd


def final(text: str, end: float, speech_final: bool = False) -> Transcript:
    return Transcript(text=text, is_final=True, speech_final=speech_final, start=max(0.0, end - 1.0), end=end)


def interim(text: str, end: float) -> Transcript:
    return Transcript(text=text, is_final=False, speech_final=False, start=max(0.0, end - 1.0), end=end)


def test_commits_on_speech_final_with_no_hold():
    policy = EndOfTurn(lambda text: 0.0)
    assert policy.on_transcript(interim("Sprout moved", 1.1), now=1.2) is None
    commit = policy.on_transcript(final("Sprout moved my screen.", 1.9, speech_final=True), now=2.3)
    assert commit == Commit(text="Sprout moved my screen.", speech_end=1.9)
    assert not policy.has_words()


def test_finals_before_speech_final_are_joined():
    policy = EndOfTurn(lambda text: 0.0)
    assert policy.on_transcript(final("So the screen", 1.0), now=1.1) is None
    commit = policy.on_transcript(final("moved to Friday.", 2.0, speech_final=True), now=2.3)
    assert commit == Commit(text="So the screen moved to Friday.", speech_end=2.0)


def test_hold_waits_and_new_words_cancel_it():
    policy = EndOfTurn(lambda text: 0.7)
    assert policy.on_transcript(final("I led the project,", 1.0, speech_final=True), now=1.3) is None
    assert policy.poll(now=1.9) is None
    assert policy.on_transcript(interim("and then", 1.8), now=1.95) is None  # they kept going
    assert policy.poll(now=2.1) is None  # the old deadline (2.0) no longer applies
    assert policy.on_transcript(final("and then we cut churn.", 3.0, speech_final=True), now=3.3) is None
    assert policy.poll(now=3.9) is None
    assert policy.poll(now=4.0) == Commit(text="I led the project, and then we cut churn.", speech_end=3.0)


def test_empty_speech_final_after_words_commits():
    policy = EndOfTurn(lambda text: 0.0)
    assert policy.on_transcript(final("That's all.", 2.0), now=2.1) is None
    assert policy.on_transcript(Transcript("", True, True, 2.0, 2.4), now=2.5) == Commit("That's all.", 2.0)


def test_utterance_end_commits_when_speech_final_never_came():
    policy = EndOfTurn(lambda text: 0.0)
    assert policy.on_transcript(final("I think so", 2.4), now=2.6) is None
    assert policy.on_utterance_end(UtteranceEnd(last_word_end=2.4), now=3.5) == Commit("I think so", 2.4)


def test_utterance_end_with_minus_one_is_ignored():
    policy = EndOfTurn(lambda text: 0.0)
    policy.on_transcript(final("I think so", 2.4), now=2.6)
    assert policy.on_utterance_end(UtteranceEnd(last_word_end=-1), now=3.5) is None
    assert policy.caption() == "I think so"


def test_interim_results_never_commit():
    policy = EndOfTurn(lambda text: 0.0)
    assert policy.on_transcript(interim("tell me about", 0.8), now=0.9) is None
    assert policy.poll(now=10.0) is None
    assert policy.on_utterance_end(UtteranceEnd(last_word_end=0.8), now=10.0) is None
    assert policy.caption() == "tell me about"


def test_long_answer_with_pauses_commits_everything_once():
    policy = EndOfTurn(lambda text: 0.7)
    pieces = [f"part {i} of the answer," for i in range(30)]
    now = 0.0
    for i, piece in enumerate(pieces):
        now += 3.0
        # Every few sentences the speaker pauses long enough for speech_final, then carries on.
        pause = i % 4 == 3
        assert policy.on_transcript(final(piece, end=now, speech_final=pause), now=now + 0.3) is None
        if pause:
            assert policy.poll(now=now + 0.6) is None
            assert policy.on_transcript(interim("and", now + 0.5), now=now + 0.65) is None
    assert policy.on_transcript(final("That's it.", now + 2, speech_final=True), now=now + 2.3) is None
    commit = policy.poll(now=now + 3.1)
    assert commit == Commit(" ".join(pieces + ["That's it."]), now + 2)
    assert policy.poll(now=now + 9) is None


def test_a_finalize_result_is_an_end_of_turn_candidate():
    policy = EndOfTurn(lambda text: 0.0)
    assert policy.on_transcript(final("My screen moved", 1.2), now=1.3) is None
    flushed = Transcript("to Monday.", is_final=True, speech_final=False, start=1.3, end=2.1, from_finalize=True)
    assert policy.on_transcript(flushed, now=2.5) == Commit("My screen moved to Monday.", 2.1)


def test_speech_resumed_cancels_the_hold():
    policy = EndOfTurn(lambda text: 0.7)
    policy.on_transcript(final("I led the project,", 1.0, speech_final=True), now=1.3)
    policy.speech_resumed()  # the silence detector heard them again, before any new words
    assert policy.poll(now=5.0) is None
    assert policy.caption() == "I led the project,"


def test_clear_drops_everything():
    policy = EndOfTurn(lambda text: 0.7)
    policy.on_transcript(final("half a thought", 1.0, speech_final=True), now=1.1)
    policy.clear()
    assert policy.poll(now=5.0) is None and policy.caption() == "" and not policy.has_words()


def flushed(text: str, end: float) -> Transcript:
    """A final that Finalize produced."""
    return Transcript(text, is_final=True, speech_final=False, start=max(0.0, end - 1.0), end=end, from_finalize=True)


def test_a_candidate_end_waits_while_the_user_is_speaking_again():
    policy = EndOfTurn(lambda text: 0.0)
    assert policy.on_transcript(flushed("scheduled for", 6.2), now=6.3, speaking=True) is None
    assert policy.has_words()
    commit = policy.on_transcript(flushed("Thursday.", 7.1), now=7.4, speaking=False)
    assert commit == Commit(text="scheduled for Thursday.", speech_end=7.1)


def test_utterance_end_waits_while_the_user_is_still_speaking():
    policy = EndOfTurn(lambda text: 0.0)
    assert policy.on_transcript(final("I have a recruiter screening with", 3.7), now=3.8) is None
    assert policy.on_utterance_end(UtteranceEnd(last_word_end=3.7), now=4.8, speaking=True) is None
    assert policy.poll(now=5.5) is None


def test_utterance_end_commits_after_the_wait_if_speech_never_stops():
    policy = EndOfTurn(lambda text: 0.0, utterance_end_wait_s=1.0)
    policy.on_transcript(final("I have a recruiter screening with", 3.7), now=3.8)
    assert policy.on_utterance_end(UtteranceEnd(last_word_end=3.7), now=4.8, speaking=True) is None
    assert policy.poll(now=5.81) == Commit(text="I have a recruiter screening with", speech_end=3.7)


def test_new_words_cancel_an_utterance_end_wait():
    policy = EndOfTurn(lambda text: 0.0, utterance_end_wait_s=1.0)
    policy.on_transcript(final("I have a recruiter screening with", 3.7), now=3.8)
    policy.on_utterance_end(UtteranceEnd(last_word_end=3.7), now=4.8, speaking=True)
    assert policy.on_transcript(interim("Dolan", 4.6), now=5.0) is None
    assert policy.poll(now=6.0) is None
    assert policy.has_words()


def test_a_final_held_while_the_user_is_speaking_commits_after_the_wait_if_no_words_follow():
    policy = EndOfTurn(lambda text: 0.0, utterance_end_wait_s=1.0)
    assert policy.on_transcript(flushed("I have a screening scheduled for", 6.2), now=6.3, speaking=True) is None
    assert policy.poll(now=7.2) is None
    assert policy.poll(now=7.31) == Commit(text="I have a screening scheduled for", speech_end=6.2)


@pytest.mark.parametrize(
    "text",
    [
        "I have a phone screen with",
        "and the hardest part was",
        "So we mapped every answer to the",
        "I was going to, um",
        "Thursday, and",
        "because",
        "it was...",
        "It was hard, you know",
        "My manager said—",
    ],
)
def test_sounds_unfinished(text):
    assert sounds_unfinished(text)


@pytest.mark.parametrize(
    "text",
    [
        "I have a phone screen with Acme on Thursday.",
        "What questions do you have for me?",
        "Yes.",
        "That's what I'd bring to the team.",
        "I think so.",
        "My screen is at 3.",
        "The interview is at 2:30.",
        "I applied to 5.",
        "",
    ],
)
def test_sounds_finished(text):
    assert not sounds_unfinished(text)


def test_a_short_mock_answer_counts_only_when_it_stops_where_more_is_needed():
    assert sounds_unfinished("So the", mock=True)
    assert sounds_unfinished("Well, I", mock=True)
    assert not sounds_unfinished("Yes, I did.", mock=True)
    assert not sounds_unfinished("My manager and I led it.", mock=True)


# The owner's phone check, session de0a6951 (2026-12-12): each of these was taken as a finished turn after
# 0.8 s, and Wren spoke over the rest. Nova-3 ends every sentence it thinks is done with . ? or !: all 33
# finished turns saved so far do, and none of the 6 cut-offs did.
@pytest.mark.parametrize(
    "text",
    [
        "Recently, during my interaction as a senior consultant with a small indie gaming studio, we",
        "We basically",
        "Can you",
        "No. You",
        "Well, I",
        "I led the rollout",
    ],
)
def test_words_without_closing_punctuation_sound_unfinished(text):
    assert sounds_unfinished(text)
    assert sounds_unfinished(text, mock=True)


@pytest.mark.parametrize(
    "text",
    [
        "I have a screen with dot ai.",
        "It is for an implementation specialist role.",
        "Okay. Sure.",
        "Okay. Now can you listen to me?",
        "please stop listening to me for a moment?",
        "It went great!",
        'He said "ship it."',
    ],
)
def test_closing_punctuation_from_the_same_session_sounds_finished(text):
    assert not sounds_unfinished(text)


def test_an_unfinished_final_waits_the_think_hold():
    policy = EndOfTurn(lambda text: 0.8 if text.endswith("with") else 0.0)
    assert policy.on_transcript(flushed("I have a screen with", 0.9), now=1.0) is None
    assert policy.poll(now=1.7) is None
    assert policy.poll(now=1.81) == Commit(text="I have a screen with", speech_end=0.9)


def test_a_finished_final_commits_at_once_under_the_same_policy():
    policy = EndOfTurn(lambda text: 0.8 if text.endswith("with") else 0.0)
    assert policy.on_transcript(flushed("I have a screen on Thursday.", 0.9), now=1.0) == Commit(
        "I have a screen on Thursday.", 0.9
    )


def test_an_empty_final_clears_a_stale_interim():
    policy = EndOfTurn(lambda text: 0.0)
    assert policy.on_transcript(interim("hmm", 1.0), now=1.1) is None
    assert policy.on_transcript(Transcript("", True, True, 1.0, 1.2), now=1.3) is None
    assert not policy.has_words()
