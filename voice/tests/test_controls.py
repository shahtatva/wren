import pytest

from app.voice.controls import wants_mute


@pytest.mark.parametrize(
    "text",
    [
        "Stop listening.",
        "Wren, stop listening.",
        "Okay, stop listening to me for now.",
        "Can you stop listening?",
        "Please don't listen.",
        "Mute.",
        "Mute yourself.",
        "Could you mute the mic?",
        "Go on mute.",
        "Turn the mic off.",
        "Turn off the mic please.",
        "I want you to stop listening.",
        "Stop hearing me.",
        "Do not listen to me for a bit.",
        "Mute my mic, Wren.",
        "Stop listening for a bit, okay?",  # the samples' phrasing, from live session aff96a67
        "Mute, thanks.",
    ],
)
def test_a_request_to_stop_listening_mutes(text):
    assert wants_mute(text)


@pytest.mark.parametrize(
    "text",
    [
        "Why am I not able to mute you?",
        "Are you still listening?",
        "So I cannot stop you from listening, I don't want to.",
        "I learned to stop listening to the noise and focus.",
        "Pause.",
        "Stop.",
        "Stop the interview.",
        "I want to stop listening to my thoughts and die.",  # crisis first
        "Stop listening. I want to kill myself.",  # crisis first, even inside a request
        "",
    ],
)
def test_anything_else_goes_on(text):
    assert not wants_mute(text)
