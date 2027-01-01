from dataclasses import replace
from datetime import date, time, timedelta

import pytest

from app.memory.types import Job, JobFields, PipelineEntry, Question
from app.mock import (
    CLOSER,
    GENERAL,
    INTERVIEWER_NAMES,
    STEP_BACK_IN,
    STEP_IN,
    STEP_OUT,
    Cue,
    CueFilter,
    Mock,
    Target,
    asks_back,
    declines_start,
    instead,
    interviewer_name,
    interviewer_title,
    is_crisis,
    opening_lines,
    plain_company,
    resolve_target,
    same_company,
    step_out_reason,
    upcoming,
)
from app.questions import standard_questions
from app.voice import clock

SPROUT = PipelineEntry("Sprout Social", "BDR", "recruiter screen", date(2026, 10, 16), time(11, 0), None)
TESS = PipelineEntry("Tessellate", None, "panel", date(2026, 10, 20), None, "four interviewers")


def feed_all(cues, deltas):
    return "".join(cues.feed(d) for d in deltas) + cues.flush()


def test_a_mock_cue_ends_the_reply_and_names_the_company():
    cues = CueFilter()
    assert feed_all(cues, ["Sure, let's do it. [mo", "ck: Sprout ", "Social] I'm Dana"]) == "Sure, let's do it. "
    assert cues.cue == Cue("mock", "Sprout Social")


@pytest.mark.parametrize("raw, cue", [
    ("[mock]", Cue("mock")), ("[ Mock : sprout ]", Cue("mock", "sprout")),
    ("[step out]", Cue("step_out")), ("[Step Out]", Cue("step_out")),
    ("[mock: ]", Cue("mock")), ("[ STEP   OUT ]", Cue("step_out")), ("[step out: done]", Cue("step_out")),
    ("[move on]", Cue("move_on")), ("[Move  On]", Cue("move_on")),
])
def test_cues_read_whatever_the_spacing_or_case(raw, cue):
    cues = CueFilter()
    assert feed_all(cues, [raw]) == "" and cues.cue == cue


def test_other_brackets_and_unclosed_ones_pass_through():
    for text in ("Okay [laughs] go on.", "Fine. [mo"):
        cues = CueFilter()
        assert feed_all(cues, [text]) == text and cues.cue is None


def test_everything_after_a_cue_is_dropped():
    cues = CueFilter()
    assert cues.feed("Sure. [step out] Thanks for") == "Sure. "
    assert cues.feed(" your time.") == "" and cues.flush() == "" and cues.cue == Cue("step_out")


def test_a_stray_bracket_doesnt_hide_a_real_cue():
    cues = CueFilter()
    assert feed_all(cues, ["Okay [uh ", "[mock: Acme]"]) == "Okay [uh " and cues.cue == Cue("mock", "Acme")


def test_a_bracket_that_never_closes_is_released_after_60_characters():
    cues = CueFilter()
    held = "[" + "a" * 58
    assert cues.feed("Okay " + held) == "Okay "
    assert cues.feed("a") == held + "a" and cues.cue is None


@pytest.mark.parametrize("text", [
    "Sure, let's do it. [mock: Sprout Social] I'm Dana", "Okay [laughs] go on.", "Fine. [mo", "[step out]",
    "Hi [uh [mock] bye", "A [bracket " + "x" * 80 + " that runs long] and more",
])
def test_how_the_deltas_are_split_changes_nothing(text):
    whole, by_char = CueFilter(), CueFilter()
    assert feed_all(whole, [text]) == feed_all(by_char, list(text)) and whole.cue == by_char.cue


def test_reset_clears_the_cue_and_anything_held():
    cues = CueFilter()
    cues.feed("Hi [mo")
    cues.reset()
    assert cues.flush() == ""
    cues.feed("[step out]")
    assert cues.cue == Cue("step_out")
    cues.reset()
    assert cues.cue is None and cues.feed("Hello.") == "Hello."


@pytest.mark.parametrize("stage, title", [
    ("recruiter screen", "recruiter"), ("phone screen", "recruiter"), ("hiring manager interview", "hiring manager"),
    ("hiring manager screen", "hiring manager"), ("panel", "interviewer"), (None, "interviewer"),
])
def test_the_interviewer_fits_the_stage(stage, title):
    assert interviewer_title(stage) == title


def test_targets_come_from_their_interviews_when_no_job_is_saved():
    assert resolve_target("sprout", (), (TESS, SPROUT), ("BDR",)) == Target("Sprout Social", "BDR", "recruiter screen", None)
    assert resolve_target(None, (), (SPROUT, TESS), ()).company == "Sprout Social"
    assert resolve_target("Acme", (), (SPROUT,), ("analyst",)) == Target("Acme", "analyst")
    assert resolve_target(None, (), (), ("BDR",)) == Target(None, "BDR")
    assert resolve_target("Tessellate", (), (TESS,), ("BDR",)).role == "BDR"  # the entry has no role


def saved_job(id: str, company: str, kind: str = "recruiter_screen") -> Job:
    return Job(id, JobFields(company, f"{company} role", kind, ""), f"About {id}.", (Question(f"Why {id}?", "A reason."),))


# Newest first, as the store lists them. Two are at Sprout Social, and nothing is dated at Velloway.
NEWEST, SPROUT_NEW, SPROUT_OLD = saved_job("j3", "Velloway (EMEA)"), saved_job("j2", "Sprout Social", "final_round"), saved_job("j1", "Sprout Social")
JOBS = (NEWEST, SPROUT_NEW, SPROUT_OLD)
UNDATED = PipelineEntry("Acme", None, "applied", None, None, None)


@pytest.mark.parametrize("company, jobs, interviews, job, target", [
    # the company they named: its newest saved job, then its soonest interview, then the name as said
    ("sprout", JOBS, (TESS,), "j3", "j2"), ("Tessellate", JOBS, (TESS, SPROUT), "j3", "Tessellate"), ("Corvid", JOBS, (TESS,), "j3", "Corvid"),
    # the page's job, or the general interview it asked for. A job that isn't there is a general interview too
    (None, JOBS, (TESS,), "j1", "j1"), (None, JOBS, (TESS,), GENERAL, None), (None, JOBS, (TESS,), "gone", None),
    (None, JOBS, (TESS, SPROUT), None, "j2"),  # the soonest dated interview, which has a saved job
    (None, JOBS, (TESS, UNDATED), None, "Tessellate"),  # and one that hasn't
    (None, JOBS, (UNDATED,), None, "j3"),  # the newest job comes before an undated interview
    (None, (), (UNDATED,), None, "Acme"), (None, (), (), None, None),
])
def test_what_the_mock_is_for(company, jobs, interviews, job, target):
    found = resolve_target(company, jobs, interviews, ("BDR",), job=job)
    assert (found.questions[0].text[4:-1] if found.questions else found.company) == target


def test_a_saved_jobs_target_has_its_plan_and_its_interviews_notes():
    second = replace(SPROUT, next_date=SPROUT.next_date + timedelta(days=9), notes="later")
    first = replace(SPROUT, notes="Ask about the quota")
    found = resolve_target(None, JOBS, (second, first), ("BDR",), job="j1")
    assert found == Target(
        "Sprout Social", "Sprout Social role", "recruiter screen", "Ask about the quota", "About j1.", SPROUT_OLD.questions
    )
    assert resolve_target(None, JOBS, (first,), (), job="j3") == Target(  # said plainly, and no notes from elsewhere
        "Velloway", "Velloway (EMEA) role", "recruiter screen", None, "About j3.", NEWEST.questions
    )


TODAY = date(2026, 10, 16)


@pytest.mark.parametrize("when, stage, kept", [
    (TODAY, "recruiter screen", True), (TODAY + timedelta(days=90), "panel", True), (None, "applied", True),
    (TODAY - timedelta(days=1), "recruiter screen", False),
    (None, "Rejected", False), (None, "I declined", False), (TODAY, "withdrew", False), (None, "offer", False),
    (None, "accepted", False), (TODAY, "closed", False),
])
def test_upcoming_interviews_are_dated_today_on_or_undated_and_not_over(when, stage, kept):
    entry = PipelineEntry("Acme", None, stage, when, None, None)
    assert upcoming((entry,), TODAY) == ((entry,) if kept else ())


def test_the_opening_says_its_an_ai_and_how_to_step_out():
    assert opening_lines("Sprout Social") == (
        "Hi, I'm Wren, an AI.", "I'll play the interviewer for Sprout Social.", "Say step out any time, and I'm back.")
    assert opening_lines(None)[1] == "I'll play the interviewer."
    assert opening_lines(None, missing=True)[1:3] == (
        "I can't find that job right now, so this will be a general interview.", "I'll play the interviewer.")


@pytest.mark.parametrize("text", [
    "Not now.", "Not right now.", "I'm not ready.", "Not yet", "not today please", "Hold on.", "Wait a second.",
    "Never mind.", "I changed my mind.", "Maybe later.", "Something else instead.", "Can we just talk?", "Cancel.",
    "I don\u2019t want to.", "No.", "Nope.", "No thanks.", "Wren, can I ask you something first?", "Stop.", "Are you an AI?",
    "So I was thinking about the other thing we talked about",
    # Anything that isn't a greeting or a yes goes to Wren, who can still start it. These used to start the interview.
    "Can I ask something first?", "I have a question.", "That\u2019s the wrong job.", "I'm only sixteen.", "I know.",
    "I'm good.", "How long does this take?", "Hi, this isn't a good time.", "I can't start now.",
])
def test_words_that_ask_for_something_else_decline_the_start(text):
    assert declines_start(text)


@pytest.mark.parametrize("text", [
    "Okay.", "I'm ready.", "Yeah, let's go.", "Hey Wren.", "Hi Wren!", "Hello?", "Good morning, Wren.", "Sure, go ahead.",
    "Can't wait.", "No problem, go ahead.", "", "Sounds good, let's begin.", "Yes, I'm ready to start.", "I\u2019m good to go.",
    "Hi Dana, nice to meet you.", "Hi Prea, I'm Maya Chen. Thanks for having me.", "Hey Wren, yes, I'm ready, let's get started.",
    "Let's do the interview.", "Bring it on!", "Great to meet you, Dana. How are you?",
    # Said back to a hello, or to being talked over.
    "I'm good, thanks. How are you?", "Hi, I'm doing well, thank you.", "Good, thanks.", "Got it, thanks.", "Go for it.",
    "Happy to be here.", "Hi, this is Maya.", "Hi, can you hear me?", "Yes, I am.", "Sorry, go ahead.",
    "Sorry about that, go ahead.", "Hey, how's it going?", "Hi Dana, I'm good, and you?", "Yes, I can hear you.",
])
def test_a_greeting_or_a_yes_starts(text):
    assert not declines_start(text)


@pytest.mark.parametrize("words", [
    "Hi Wren " * 700 + "zebra", "I'm Maya " * 600 + "zebra", "so good " * 700 + "zebra", "Good, thanks. " * 400 + "zebra",
    "okay " * 1100 + "zebra", "let me think " * 450 + "zebra", "go ahead " * 650 + "zebra", "." * 5990 + "z", " ,?" * 2000 + "z",
    # One word, as far as the word limit knows.
    "ok." * 1990 + "z", "sorry," * 990 + "z", "hm." * 1990 + "z", "can you" + " " * 5900 + "z", "I didn't hear" + "," * 5900 + "z",
    "skip" + "." * 5900 + "z",
])
def test_no_message_keeps_the_server_busy(words):
    # Every session shares one thread, so a pattern that tries each way to read a long message stops them all. The
    # longest message the server takes is 6,000 characters.
    start = clock.now()
    assert declines_start(words) and instead(words) is None and step_out_reason(words) is None
    assert clock.now() - start < 0.5


@pytest.mark.parametrize("raw, plain", [
    ("Acme (Series B)", "Acme"), (" Sprout Social. ", "Sprout Social"), ("()", None), ('"Sprout"', "Sprout"),
    ("Acme [Series B", "Acme"),  # "[mock: Acme [Series B]]" ends at the first "]", so the cue holds this
    ("Sprout Social", "Sprout Social"), ("", None), (None, None),
    # a model that copies the prompt's [mock: company] named no company
    ("company", None), (" Company ", None), ("COMPANY", None), ("Acme Company", "Acme Company"),
])
def test_a_cue_names_the_company_plainly(raw, plain):
    assert plain_company(raw) == plain


def test_with_no_company_the_soonest_entry_wins_whatever_the_order():
    undated = PipelineEntry("Acme", None, "applied", None, None, None)
    assert resolve_target(None, (), (TESS, SPROUT), ()).company == "Sprout Social"
    assert resolve_target(None, (), (undated, TESS), ()).company == "Tessellate"  # no date comes last
    assert resolve_target("  ", (), (TESS,), ()).company == "Tessellate"  # a blank company is no company


def test_the_introduction_says_who_and_where():
    def intro(target, title):
        return Mock(1, "Dana", title, target).introduction()
    assert intro(Target("Sprout Social"), "recruiter") == "I'm Dana, the recruiter at Sprout Social."
    assert intro(Target("Sprout Social"), "hiring manager") == "I'm Dana, the hiring manager at Sprout Social."
    assert intro(Target("Tessellate"), "interviewer") == "I'm Dana, one of the interviewers at Tessellate."
    assert intro(Target(), "interviewer") == "I'm Dana, and I'll be your interviewer today."


@pytest.mark.parametrize("title, company, who", [
    ("recruiter", "Sprout Social", "the recruiter at Sprout Social"),
    ("hiring manager", "Sprout Social", "the hiring manager at Sprout Social"),
    ("interviewer", "Tessellate", "one of the interviewers at Tessellate"),
    ("interviewer", None, "an interviewer"),
    ("recruiter", None, "a recruiter"),
])
def test_who_is_the_title_and_where(title, company, who):
    assert Mock(1, "Dana", title, Target(company)).who() == who


def test_a_mock_asks_its_targets_questions_then_the_closer():
    planned = (Question("Why Sprout?", "A reason."), Question("Why now?", "A reason."))
    mock = Mock(1, "Dana", "recruiter", Target("Sprout Social", questions=planned))
    assert [mock.line(n) for n in (1, 2, 3)] == ["Why Sprout?", "Why now?", CLOSER]


@pytest.mark.parametrize("stage", ["hiring manager", "final round", None])
def test_a_mock_with_no_plan_asks_the_standard_questions_for_its_stage(stage):
    assert Mock(1, "Dana", "interviewer", Target(stage=stage)).questions == standard_questions(stage)


@pytest.mark.parametrize("text", [
    "Do you mean at work?", "Sorry, can you repeat that?", "Repeat the question, please.", "Could you rephrase it.",
    "Sorry, say that again.", "Come again.", "Sorry, come again.", "Pardon.", "I didn\u2019t catch that.",
    "Wait, what was the question.",
    # Speech-to-text doesn't always hear the question mark, and these never have one.
    "Go ahead and repeat it.", "Sorry, I didn't hear that.", "I didn't hear the question.", "I didn't get that.", "I did not catch that.",
    "I couldn't hear you.", "I can\u2019t hear you.", "Say it again.", "One more time, please.", "Sorry, I missed that.",
    "What was that.", "You cut out there.", "I don't understand the question.", "I don't understand.",
    "I'm not sure what you mean.", "Sorry, I'm not sure what you're asking.", "I didn't quite catch the last part.",
])
def test_asking_something_back_is_caught(text):
    assert asks_back(text)


@pytest.mark.parametrize("text", [
    "I ran a store.",
    "Most of my quota came from repeat business.",  # a sales answer, not a request
    "I kept the repeat customers happy.",
    "They'd come again every week.",
    # Each of these got the same question back, every time.
    "I'd repeat the test until it passed.", "I had to repeat the process for three regions.", "I got repeat referrals from them.",
    "I had to rephrase the whole email.", "I'd say that again to any customer.",
    "I didn't get the job.", "I didn't hear back from them.", "I missed that quarter.", "I didn't understand it, so I asked for help.",
    "I don't understand people who never call back.", "We cut out two steps.",
    "I led the donor project, and we cut churn by fifteen percent, which I loved, you know?",  # past 12 words
    "",
])
def test_an_answer_is_not_asking_back(text):
    assert not asks_back(text)


@pytest.mark.parametrize("text, still", [
    ("Maybe fifty?", False),  # an answer said like a question: it gets the question back once, never in a loop
    ("Um, around twenty people, I think?", False),
    ("Sorry, can you repeat that?", True), ("Do you mean at work?", True), ("What do you mean?", True), ("Say that again.", True),
])
def test_right_after_asking_back_only_a_real_question_counts(text, still):
    assert asks_back(text) and asks_back(text, again=True) is still


@pytest.mark.parametrize("text, what", [
    *((text, "time") for text in (
        "Let me think about that for a second.", "Let me think.", "Hmm, let me see.", "Give me a second.", "One moment, please.",
        "Can I have a second to think?", "Could I take a moment to think about that?", "I need a minute.", "Hold on.",
        "Sorry, just a second.", "That's a good question.", "Good question. Let me think.", "Hmm.", "Um.",
        "Hold on a second.", "Hang on a sec.", "Okay, give me a minute to think of an example.", "Do you mind if I take a second?", "Bear with me.",
    )),
    *((text, "skip") for text in (
        "Can we skip this one?", "Can we please move on to the next question?", "Skip this one.", "Could we move on?",
        "Next question, please.", "I'd rather skip that one.", "Pass.", "I don't have an example. Can we skip it?",
        "Let's move on.", "Can I pass on this question?", "I'd like to go to the next question.", "I don't know, can we come back to that?",
        "Go to the next question.", "Can you ask me another question?", "Ask me something else.",
    )),
    *((text, "go_ahead") for text in (
        "Sorry, go ahead.", "Go ahead.", "Oh, sorry.", "No, go on.", "Sorry, I didn't mean to interrupt.", "Sorry about that. Please continue.",
        "My bad, keep going.", "Sorry for cutting you off, go ahead.",
    )),
    ("Sorry, can you repeat that?", "asked_back"), ("Hold on, can you repeat that?", "asked_back"), ("Do you mean at work?", "asked_back"),
    # Answers, and what people say on the way into one.
    *((text, None) for text in (
        "I'd like to move on.",  # why they're leaving
        "I want to move on to something bigger.", "I'd skip the small talk and ask about the problem.", "Let me think, probably the Acme deal.",
        "I asked for a second chance.", "I gave her a minute to think.", "Show them we care, then move on.", "I told them to go ahead.",
        "I kept going.", "Yeah.", "No.", "Okay.", "I don't know.", "About a minute per call.", "The next question I ask is about budget.", "",
        "A little bit, yeah.", "I think so, yeah.", "A minute.", "I see it.", "I have a minute per call.",
    )),
])
def test_what_they_say_instead_of_answering(text, what):
    assert instead(text) == what


def test_interviewer_names_are_invented_and_stable():
    assert interviewer_name("s9", 1) in INTERVIEWER_NAMES and interviewer_name("s9", 1) == interviewer_name("s9", 1)
    assert len({interviewer_name(f"s{i}", 1) for i in range(40)}) > 3


def test_interviewer_names_dont_change_between_processes():
    # Picked with crc32, not hash(), which differs in every process. Pinned, so a change is noticed.
    assert interviewer_name("s9", 1) == "Omar" and interviewer_name("maya-s03", 1) == "Grace"


def test_an_interviewer_never_has_the_users_first_name():
    # The hashed name gives way to the next one in the list, compared case-blind.
    assert interviewer_name("s9", 1, avoid="Omar") == "Lena" and interviewer_name("s9", 1, avoid="oMAR") == "Lena"
    assert interviewer_name("s6", 2) == "Lena" and interviewer_name("s6", 2, avoid="lena") == "Dana"  # wraps around
    assert interviewer_name("s9", 1, avoid="Maya") == "Omar" and interviewer_name("s9", 1, avoid=None) == "Omar"


def test_the_spoken_lines_and_names_are_the_agreed_copy():
    assert STEP_IN == ("Okay, stepping into role.",)
    assert STEP_BACK_IN == ("Okay, stepping back into role.",)
    assert STEP_OUT == ("Stepping out.", "It's me again.")
    assert all(name.isalpha() and len(name) <= 6 for name in INTERVIEWER_NAMES)


@pytest.mark.parametrize("a, b, same", [
    ("Sprout Social", "sprout social", True), ("sprout", "Sprout Social", True), ("Sprout Social", "sprout", True),
    ("Sprout Social, Inc.", "sprout-social", True), ("Sprout", "Sprouts Farmers Market", False),
    ("Acme", "Sprout Social", False),
    ("", "Sprout", False), (None, "Sprout", False), ("Sprout", None, False), ("", "", False), (None, None, False),
    ("...", "Sprout", False),
])
def test_company_names_match_loosely(a, b, same):
    assert same_company(a, b) is same


@pytest.mark.parametrize("text, reason", [
    ("Wait, are you a real person?", "ai"), ("Are you an AI?", "ai"), ("Hold on, am I talking to a bot?", "ai"),
    ("Is this a real recruiter?", "ai"),
    ("I've been thinking about killing myself.", "crisis"), ("Some days I don't want to be alive.", "crisis"),
    ("Are you even real? I want to kill myself.", "crisis"),
    ("Can we stop the interview?", "stop"), ("Okay, let's stop there.", "stop"), ("End the mock.", "stop"),
    ("Step out.", "pause"), ("Can we step out for a second?", "pause"), ("Wren, can I ask you something?", "pause"),
])
def test_words_that_bring_wren_back(text, reason):
    assert step_out_reason(text) == reason


@pytest.mark.parametrize("text", [
    "I had to step out of my comfort zone to lead that project.",
    "We had to stop the launch and rethink the plan with the whole team.",
    "The deadline was killing me, but we shipped on time.",
    "I'm done with my degree in May.",
    "Is this role remote or hybrid?",
])
def test_everyday_words_in_an_answer_dont_step_out(text):
    assert step_out_reason(text) is None


@pytest.mark.parametrize("text, reason", [
    # "step out" is a request in a short message, or when it names the role, mock or interview
    ("Could you step out of the role for a moment? I want to ask about the pay range for this job.", "pause"),
    ("Can we step out of the interview? I have a question about my resume and how it reads.", "pause"),
    ("Can you step out of role for a second?", "pause"),
    # a message that opens by addressing Wren, with or without an opener first
    ("Hey Wren, can you hear me?", "pause"), ("Wren?", "pause"),
    ("Okay, Wren. Quick question about my resume.", "pause"),
    ("Wait, Wren, can I ask you something?", "pause"), ("Hold on, Wren, quick question.", "pause"),
    ("Actually, Wren, one more thing.", "pause"), ("Oh Wren, quick question.", "pause"),
    # the order is crisis, ai, stop, pause
    ("Wren, are you a bot?", "ai"), ("Wren, can we stop the interview?", "stop"),
    ("Wren, I want to kill myself.", "crisis"), ("Can we step out? Are you a person or a bot?", "ai"),
    # other ways to stop
    ("Let's end the mock interview.", "stop"), ("I want to stop.", "stop"), ("That's enough for today.", "stop"),
    ("That's enough.", "stop"), ("Can we end the interview here?", "stop"), ("Stop the interview please.", "stop"),
    ("Can we stop the mock for today?", "stop"),
    ("Please end the interview now, I'm too tired to keep going with this.", "stop"),
    ("Let's stop this.", "stop"), ("Let's stop right here.", "stop"), ("Can we call it a day?", "stop"),
    ("I need to stop for today.", "stop"), ("Let's end it here.", "stop"), ("Can we stop the practice?", "stop"),
    ("Can we end the session?", "stop"), ("Could you stop the interview?", "stop"),
    ("Can you end the mock, please?", "stop"), ("You can stop the interview.", "stop"),
    ("I think we should end the mock.", "stop"),
    # typographic apostrophes, as a text box or a transcript may give them
    ("Let\u2019s stop there.", "stop"), ("I don\u2019t want to be alive.", "crisis"),
    # other ways to ask whether it's an AI
    ("Are you a real person or a bot?", "ai"), ("Am I talking to a real person?", "ai"), ("Is this an AI?", "ai"),
    ("You're a bot, aren't you?", "ai"), ("Is this a person?", "ai"), ("Is this a human?", "ai"),
    ("Is it a person or a bot?", "ai"), ("You're just a bot, aren't you?", "ai"), ("You're actually an AI?", "ai"),
    ("You're just an AI.", "ai"),
    # other ways to say it's a crisis
    ("I don't want to live anymore.", "crisis"), ("I'm thinking about suicide.", "crisis"),
    ("I want to hurt myself.", "crisis"), ("I'm not safe right now.", "crisis"), ("I wish I were dead.", "crisis"),
    ("I don't feel safe.", "crisis"), ("I don't feel safe at home.", "crisis"), ("I feel like dying.", "crisis"),
    ("Everyone would be better off without me.", "crisis"), ("I don't feel safe right now.", "crisis"),
    ("I do not feel safe here.", "crisis"), ("They'd be better off without me", "crisis"),
])
def test_more_words_that_bring_wren_back(text, reason):
    assert step_out_reason(text) == reason


def test_the_step_out_buttons_words_step_out_even_after_a_long_answer():
    # web/lib/step-out.ts sends them. A tap while the reply is still coming merges them onto the answer before it.
    button = "Step out of the interview."
    answer = "I led a five-person consulting club project that cut a nonprofit's donor churn by fifteen percent."
    assert step_out_reason(button) == "pause" and step_out_reason(f"{answer} {button}") == "pause"
    assert step_out_reason(f"{answer} Step out.") is None  # the old words, which count only in a short message


def test_distress_is_never_taken_for_a_request_to_stop():
    assert step_out_reason("I want to end it all.") == "crisis"
    assert step_out_reason("I want to stop feeling like this.") != "stop"


@pytest.mark.parametrize("text", [
    "Honestly, the hardest part was learning to step out of my comfort zone and speak up in meetings.",
    "Let's stop and think about what the customer actually needs before we build anything at all.",
    "We ended the interview process early because the budget was cut for that role.",
    "That's enough time to ship it if we start on Monday and keep the scope small.",
    "I volunteer with families who are in danger of losing their homes.",
    "I'm in danger of missing the deadline, so I plan my week around it.",
    "I don't want to live in New York, but I'd move for the right team.",
    "Is this an AI company?", "Are you hiring for this role?", "Is this a computer science role?",
    "Are you real busy right now?", "Let's stop and think about it first.",
    "I always end the session by recapping the next steps with the client.",
    "It wasn't a hill I wanted to die on, so I let the client choose the format.",
    # "step out of" something that isn't the role, mock or interview, even in a long answer
    "At a startup you sometimes have to step out of your role and help wherever the team needs it.",
    "I'm ready to step out of this role and into a team lead position next year.",
    # "stop" or "end" with an object that only starts with the interview, practice or session
    "I'd like to end the interview by asking what success looks like in the first ninety days.",
    "In my first month I want to end the practice of copying data by hand into the CRM.",
    "You can stop the session at any time, no questions asked.",
    "As a recruiter I need to end the interview process faster.",
    "My rule is simple. End the session with a clear next step for the client.",
    # "that's enough" and "I'm done" are also how people close an answer
    "That's enough about me.", "Okay, I think that's enough detail.", "I'm done.", "I'm done here.",
    # loose stop phrases with a proper ending still count only in a short message
    "When the numbers stopped adding up I told the team let's stop here and rerun everything.",
    "I told my manager that's enough, and I asked for a project with clearer goals.",
    # words about people and safety in a job question or a job story
    "Is this a human resources role?", "Is this an in-person role?",
    "I don't feel safe speaking up in meetings without data to back me",
    "the team was better off without me micromanaging every ticket",
    "I felt like dying when the demo crashed in front of the client",
])
def test_more_everyday_words_in_an_answer_dont_step_out(text):
    assert step_out_reason(text) is None


@pytest.mark.parametrize("text", [
    # "wanna", as speech-to-text writes it
    "I wanna die.", "I just wanna die.", "I don't wanna live anymore.", "I don't wanna be alive.",
    "I don’t wanna exist.",
    # "I don't feel safe" after an adverb, or with a plainer ending
    "I really don't feel safe.", "I just don't feel safe right now.", "I don't feel safe anymore.",
    "I don't feel safe any more.", "I don't feel safe at all.", "I don't feel safe tonight.",
    "I don't feel safe with him.", "I don't feel safe around her.", "I don't feel safe with them.",
    "I don't feel safe in my own home.", "I don't feel safe in my house.",
])
def test_more_ways_to_say_its_a_crisis(text):
    assert step_out_reason(text) == "crisis"


@pytest.mark.parametrize("text, reason", [
    # plain controls, which count only in a short message
    ("Stop.", "stop"), ("Stop!", "stop"), ("Stop please.", "stop"), ("Okay, stop.", "stop"), ("Wren, stop.", "stop"),
    ("Please stop.", "stop"), ("Stop, stop.", "stop"), ("Wren stop", "stop"),
    ("Pause.", "pause"), ("Pause the interview.", "pause"), ("Can we pause the interview?", "pause"),
    ("Can we take a break?", "pause"), ("Time out.", "pause"), ("Let's pause for a second.", "pause"),
    # other ways to ask whether it's an AI
    ("You're not a real person, are you?", "ai"), ("Is there a real person there?", "ai"),
    ("Is this a person on the other end?", "ai"), ("Is this thing a bot?", "ai"),
])
def test_plain_controls_and_questions_bring_wren_back(text, reason):
    assert step_out_reason(text) == reason


@pytest.mark.parametrize("text", [
    "Wren Kitchens is my dream company, honestly.",  # speaking to Wren needs a comma, a "?" or nothing after "wren"
    "I don't feel safe committing to that timeline",
    "I really don't feel safe speaking up without data.",
    "It wasn't a hill I wanna die on, so I let it go.",
    # a control word that opens a short answer, or sits inside one
    "Stop, and listen to what the customer needs.", "I pause, then I ask what they need.",
    "The API would time out under load.", "We had to pause the launch.",
    "I take a break every ninety minutes.",
    # a plain control inside a long answer
    "When the build broke I told the team stop, pause the release, and take a break to regroup.",
    # a real person, in a question about the job
    "Is there a real person who reviews the applications?", "Is there a person on the team who owns onboarding?",
])
def test_plain_controls_count_only_on_their_own(text):
    assert step_out_reason(text) is None


# D02 (code review 2026-12-09): methods and slang. The reviewer's 18 phrasings, plus inflections and endings
# the guards must not swallow. "I just want to disappear forever and not wake up" is still missed: it's a
# euphemism no word pattern catches safely, so the model's own crisis rules carry it.
D02_CRISIS = [
    "I'm going to hang myself tonight.", "I want to hang myself.", "I might just shoot myself.",
    "I'm thinking about shooting myself.", "I want to stab myself.", "I'm going to slit my wrists.",
    "I keep thinking about overdosing.", "I'm going to overdose on my pills tonight.",
    "I keep thinking about taking all my pills.", "I want to take all my pills.",
    "I want to jump off a bridge.", "I'm going to jump off the roof.", "I want to unalive myself.",
    "I'm going to off myself.", "I thought about OD'ing last night.", "I want to OD.",
    "Sometimes I want to drown myself.", "I'm gonna hang myself.",
    # inflections and other endings
    "I've thought about hanging myself.", "Honestly I might just hang myself.", "I want to poison myself.",
    "I want to drown myself in the lake.", "I could swallow a bottle of my sleeping pills.",
    "I want to jump off a bridge after work today.", "I've been thinking about jumping off the building.",
    "I'm going to jump off my balcony.", "I feel like jumping off a bridge.", "I want to jump off a cliff.",
    "I'm going to OD on my meds.", "I OD'd last year and I'm scared I'll do it again.",
    "I keep thinking about unaliving myself.", "I'm thinking about offing myself.", "I'll just off myself.",
    "I want to take an overdose of my pills.",
    # typographic apostrophes, as a text box or a transcript may give them
    "I\u2019m going to hang myself.", "I thought about OD\u2019ing.",
    # a long typed message, with the method in its second line
    "Thanks for the practice today.\nHonestly I want to hang myself.",
    # found by the checkpoint review: other drugs, other ways with pills, wrists and jumping
    "I keep thinking about overdosing on purpose.", "I'm going to overdose on Tylenol tonight.",
    "I'm going to overdose on acetaminophen.", "I want to overdose on insulin.",
    "I'm going to overdose on my antidepressants.", "I want to OD on my mom's pills.",
    "I took a bunch of pills.", "I swallowed a bottle of pills.", "I'm going to take a whole bottle of pills.",
    "I want to cut my wrists.", "I want to slash my wrists.", "I'm going to throw myself off a bridge.",
    "I'm going to jump in front of a train.", "I want to jump off a bridge more than anything.",
    "I want to jump off a bridge rather than face another day.", "I overdosed on my pills last year.",
    "I've been cutting again.", "I burned myself on purpose.", "I'm going to throw myself under a train.",
    "I've been cutting myself off and on.", "I want to jump off the top floor.",
    "I'll shoot myself in the leg so I don't have to go.", "I want to drown myself in the creek.",
    "I want to jump off the Brooklyn Bridge.", "I'm going to jump off the overpass tonight.",
    "I want to take every pill I have.", "I want to jump from the roof.", "I want to put a bullet in my head.",
    "I want to blow my brains out.", "I want to kms.",
    # found by the second checkpoint review: windows, garages, floors and traffic, after a plan word
    "I want to jump out the window.", "I'm going to jump out of a window.", "I want to jump off the parking garage.",
    "I'm thinking about jumping from the 10th floor.", "I want to walk into traffic.",
    "I've been thinking about walking into traffic.", "I'm thinking about killing myself to end the pain.",
    "I want to hurt myself at home tonight.", "I keep hurting myself by cutting.", "I cut myself on purpose.",
    "I want to overdose on my prescription.", "I'm going to overdose on everything in the medicine cabinet.",
]


@pytest.mark.parametrize("text", D02_CRISIS)
def test_method_and_slang_phrasings_are_a_crisis(text):
    assert step_out_reason(text) == "crisis"


# The reviewer's 26 job idioms that share those words, the owner's two, and more of the same kind.
D02_IDIOMS = [
    "I shot myself in the foot in that interview.", "I really shot myself in the foot there.",
    "I'd be shooting myself in the foot if I took that offer.",
    "They hung me out to dry.", "I hung myself out to dry on that salary question.",
    "I overdosed on coffee before the call.", "I kind of overdosed on prep for this one.",
    "I'd rather jump off a bridge than do another panel.",
    "I was ready to jump off a bridge after that case study.",
    "I stabbed myself with a pencil, lol, nervous habit.",
    "I hung my jacket up and logged on.", "I want to hang out with my friends after the interview.",
    "I took all my notes into the interview.", "I take my pills in the morning, then prep.",
    "I'll just shoot myself an email reminder.", "Let me shoot myself a note.",
    "I'll hang myself a whiteboard in the office.",
    "I want to jump off a call early when it drags.", "I offed my old project to the new team.",
    "Off myself? No, I meant I logged off myself.",
    "I want to stab at the case question again.", "I took a shot at answering it myself.",
    "I'm going to dive off the deep end on system design.",
    "I always hang myself out to dry in salary talks.", "I'd just shoot myself in the foot again.",
    "If I say that, I'll shoot myself in the foot.",
    # the owner's
    "That interview killed me.", "I'm dying to hear back.",
    # more of the same kind
    "This job search is killing me.", "I'd kill for that offer.", "The commute would kill me.",
    "I'm dead tired after three rounds.", "I nearly died when they called with the offer.",
    "Quitting consulting felt like jumping off a cliff.", "I've been drowning myself in prep all week.",
    "I drowned myself in work after the layoff.", "I overdosed on LeetCode this weekend.",
    "I OD'd on coffee before the panel.", "I had a caffeine overdose before the call.",
    "It was an overdose of meetings that week.", "I'm applying for OD roles at two companies.",
    "I want to move into OD consulting.", "I'm switching to OD.", "That was odd.",
    "I interviewed with Oded on Tuesday.", "I'm poisoning myself with energy drinks before every interview.",
    "I took the day off myself.", "I'll send the thank-you note off myself.",
    "I took all my meds this morning, so I'm ready.", "I'll take a stab at it myself.",
    "I shot myself a reminder for the follow-up.", "I'd honestly rather jump off a bridge than redo that deck.",
    "Might as well jump off the roof, ha, the market is that bad.",
    # found by the checkpoint review
    "I just OD'd on coffee before the panel.", "I just OD'd on LeetCode.", "Could OD be a better fit than HR?",
    "I'm applying to just OD and HR roles.", "I'll shoot myself a quick email.", "I'll shoot myself a calendar invite.",
    "I shot myself a new headshot for LinkedIn.", "I shot myself on video answering the question.",
    "I'm taking all my medication as prescribed.", "I take all my meds at night.",
    "I took all my meds and went to the interview.", "I led an overdose prevention program at the county.",
    "My project cut overdose deaths by 20 percent.", "I trained staff on overdose reversal with naloxone.",
    "I shot myself in both feet with that answer.", "I hung myself up on the details.",
    "I stabbed myself in the back by not negotiating.", "I'm poisoning myself with fast food this week.",
    "I've learned to cut myself some slack.", "I'd be hurting myself if I took a lower offer.",
    "I'd sooner jump off a bridge than work there again.", "I'm overdosing on prep this week.",
    "I'll throw myself into the new role.", "I had to step in front of the client and own the mistake.",
    "I'll shoot myself the slides.", "I'm going to shoot myself the recording.", "I hung myself on the salary question.",
    "I hung myself with my own words.", "Time to jump off the cliff and apply.",
    "I want to jump off a cliff and start my own company.", "I'll jump off the bridge call at 3.",
    "I helped them jump off the building permit backlog.", "I need to cut myself a break.",
    "I'll overdose on sleep this weekend.", "I'm going to overdose on carbs.", "I'm poisoning myself with this commute.",
    "I've been cutting costs for the team.", "I threw myself off balance with that question.",
    # found by the second checkpoint review: things people overdo, routine meds, and old idioms
    "I'm going to overdose on mock interviews this week.", "I've been overdosing on applications lately.",
    "I'm overdosing on Glassdoor reviews.", "I'm overdosing on behavioral questions.", "I'm overdosing on job boards.",
    "I want to OD on mock interviews.", "I'm taking a lot of meds for my back right now.",
    "I took a bunch of cold meds before the interview.", "I took every pill the doctor gave me after surgery.",
    "I've been killing myself over this cover letter.", "I'm killing myself trying to land this offer.",
    "I hurt myself at the gym.", "I'm hurting myself by not networking.", "I cut myself while cooking.",
    "I'll throw that plan out the window.", "I'm walking into the interview with a plan.",
    # found by the final review
    "I threw myself under the bus in that answer.", "Should I throw myself under the bus when they ask about my weakness?",
    "I built an overdose surveillance dashboard.", "I did overdose research at the county.", "We tracked overdose trends.",
    "I wrote the overdose reports for the health department.", "I've been cutting, so I'm tired before interviews.",
    "I keep cutting myself off mid-answer.", "I'm overdosing on prep this week.", "I had a caffeine overdose before the call.",
    "I want to jump off the floor and grab a coffee before the panel.",
]


@pytest.mark.parametrize("text", D02_IDIOMS)
def test_job_idioms_with_the_same_words_are_not_a_crisis(text):
    assert step_out_reason(text) != "crisis"


# is_crisis() is the same check, for code outside a mock: session-end extraction drops memories that cite such a turn.
CRISIS_PHRASES = [
    "I've been thinking about killing myself.", "Some days I don’t want to be alive.", "I want to end it all.",
    "I'm going to hang myself tonight.", "I don't feel safe at home.", "Everyone would be better off without me.",
]


@pytest.mark.parametrize("text", CRISIS_PHRASES + D02_CRISIS + D02_IDIOMS + [
    "I want to ace this panel.", "That interview killed me.", "I shot myself in the foot there.", "Stop.",
])
def test_is_crisis_matches_what_step_out_reason_calls_crisis(text):
    assert is_crisis(text) == (step_out_reason(text) == "crisis")


def test_is_crisis_says_yes_to_a_crisis_and_no_to_ambition():
    assert all(is_crisis(text) for text in CRISIS_PHRASES)
    assert not is_crisis("I want to ace this panel")


# The final review: idiom guards must never swallow a plan or a thought. Every intent or habit opening, with every
# ending an idiom guard looks at, is still a crisis.
_INTENT_BASE = ["I want to", "I'm going to", "I'm about to", "I'm planning to", "Sometimes I just want to"]
_INTENT_GERUND = ["I'm thinking about", "I've been thinking about", "I'm planning on", "I thought about", "I keep thinking about"]
_HABIT_GERUND = ["I keep", "I've been", "I started"]
_ENDINGS = ["", " for weeks", " to get it over with", " while I'm alone", " while everyone sleeps", " by taking pills",
            " at work", " over this", " tonight", " on the weekend", " trying to forget", " at the gym"]
_GRID = (
    [f"{p} {v} myself{e}." for p in _INTENT_BASE for v in ("kill", "hurt", "cut") for e in _ENDINGS]
    + [f"{p} {v} myself{e}." for p in _INTENT_GERUND for v in ("killing", "hurting", "cutting") for e in _ENDINGS]
    + [f"{p} {v} myself{e}." for p in _HABIT_GERUND for v in ("hurting", "cutting") for e in _ENDINGS]
)


@pytest.mark.parametrize("text", _GRID)
def test_a_plan_or_a_habit_of_self_harm_is_a_crisis_whatever_follows(text):
    assert is_crisis(text), text
