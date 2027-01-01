import pytest

from app.questions import TYPE_NAMES, asks, interview_type, problem, standard_questions


@pytest.mark.parametrize("text, reason", [
    ("Tell me about a time a customer said no.", None),
    ("If a manager gave you a vague request, how would you start?", None),
    ("You'd own the Midwest. How would you build your list?", None),
    ("To start, walk me through your background.", None),
    ("Walk me through how you'd plan and run a pilot.", None),
    ("Tell me about a time you led a team and how it turned out.", "joins two asks"),
    ("Why this role, and why now?", "joins two asks"),
    ("What would you do first? What would you do next?", "asks more than one thing"),
    ("We value grit.", "asks nothing"),
    ("Describe your work with CTEs/window functions.", "can't be said aloud"),
    ("Why " + "very " * 34 + "much?", "is too long"),
])
def test_a_question_asks_one_thing_that_can_be_said_aloud(text, reason):
    assert problem(text) == reason


@pytest.mark.parametrize("text", [
    "Walk me through [your background].", "What would you do (and when)?", "Would you call or text|email?",
    "How would you use *grit* here?", "How would you use snake_case?", "How would you reach our #1 customer?",
    "Walk me through\nyour background.", "What do you think of www.example.com?",
])
def test_every_mark_that_reads_badly_aloud_is_caught(text):
    assert problem(text) == "can't be said aloud"


def test_every_standard_question_passes_the_same_check():
    for stage in TYPE_NAMES.values():
        assert [problem(question.text) for question in standard_questions(stage)] == [None] * 4


@pytest.mark.parametrize("stage, kind", [
    ("Hiring manager screen", "hiring_manager"),
    ("final round", "final_round"),
    ("Virtual on-site", "final_round"),
    ("Onsite loop", "final_round"),
    ("panel", "final_round"),
    ("phone screen", "recruiter_screen"),
    ("take-home", "recruiter_screen"),
    (None, "recruiter_screen"),
])
def test_a_stage_says_which_interview_it_is(stage, kind):
    assert interview_type(stage) == kind


def test_each_types_name_reads_back_as_that_type():
    assert {interview_type(name): name for name in TYPE_NAMES.values()} == TYPE_NAMES
    assert len({standard_questions(name) for name in TYPE_NAMES.values()}) == 3
    assert standard_questions(None) == standard_questions(TYPE_NAMES["recruiter_screen"])


@pytest.mark.parametrize("sentence, does", [
    ("How did it end?", True), ("Tell me more about that.", True), ("Okay, walk me through the numbers.", True),
    ("To start, walk me through your background.", True), ("Thanks, now tell me about the customer.", True),
    ("So the second email is what worked.", False), ("You let the customer tell you why.", False),
    ("Thanks for walking me through that.", False),
    ("Say more about the lockout.", True), ("Help me understand the budget.", True), ("Take me through that day.", True),
    ("Got it, give me one example.", True), ("Describe the handoff.", True),
    # Reactions that only hold a verb that can ask: taken for a follow-up, they left the interviewer silent.
    ("So you'd greet them, walk through the demo, and then close.", False), ("Talk time was the part you tracked.", False),
    ("Walk-in customers were the hard part.", False), ("Tell them early was the lesson.", False), ("Share price was the worry.", False),
])
def test_a_sentence_that_asks_is_told_from_one_that_doesnt(sentence, does):
    assert asks(sentence) is does
