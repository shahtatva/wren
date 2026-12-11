import json

import pytest

from app.voice.protocol import (
    USER_TEXT_MAX, BargeIn, Hello, Playback, TextTooLong, UserText, pack_audio, parse_client, unpack_audio,
)


def test_hello_defaults():
    hello = parse_client(json.dumps({"type": "hello"}))
    assert isinstance(hello, Hello)
    assert (hello.mode, hello.tz, hello.session_id, hello.voice_out, hello.token) == ("checkin", "UTC", None, True, None)


def test_hello_with_an_unknown_time_zone_falls_back_to_utc():
    assert parse_client(json.dumps({"type": "hello", "tz": "Mars/Olympus"})).tz == "UTC"
    assert parse_client(json.dumps({"type": "hello", "tz": "America/Chicago"})).tz == "America/Chicago"


def test_client_messages_parse_by_type():
    assert parse_client('{"type": "user_text", "text": "  Sprout moved  "}') == UserText(type="user_text", text="Sprout moved")
    assert isinstance(parse_client('{"type": "playback", "turn": 3, "seg": 0, "event": "end"}'), Playback)
    barge = parse_client('{"type": "barge_in", "turn": 3, "seg": 1, "played_ms": 840.5, "onset_ms": 130}')
    assert isinstance(barge, BargeIn) and barge.played_ms == 840.5


@pytest.mark.parametrize(
    "raw",
    [
        '{"type": "shout"}',
        '{"type": "user_text", "text": "   "}',
        '{"type": "hello", "mode": "therapy"}',
        "not json",
        "[]",
    ],
)
def test_unknown_type_is_rejected(raw):
    with pytest.raises(ValueError):
        parse_client(raw)


def test_audio_header_round_trips_and_wraps_turn_numbers():
    frame = pack_audio(65537, 3, b"\x01\x02\x03\x04")
    assert frame[:4] == b"\x00\x01\x00\x03"  # big-endian uint16 turn, then seg
    assert unpack_audio(frame) == (1, 3, b"\x01\x02\x03\x04")
    with pytest.raises(ValueError):
        unpack_audio(b"\x00\x01")


def test_a_bad_message_error_never_repeats_the_input():
    story = "my private story " * 400  # over the 6,000-character limit
    with pytest.raises(ValueError) as caught:
        parse_client(json.dumps({"type": "user_text", "text": story}))
    assert "private story" not in str(caught.value) and "string_too_long" in str(caught.value)


def test_a_pasted_job_description_fits():
    # Live session aff96a67 (2026-12-10): a pasted job description vanished at the old 2,000-character cap.
    text = "x" * USER_TEXT_MAX
    assert USER_TEXT_MAX >= 6000
    assert parse_client(json.dumps({"type": "user_text", "text": text})) == UserText(type="user_text", text=text)


def test_typed_text_over_the_cap_is_too_long_not_just_bad():
    with pytest.raises(TextTooLong):
        parse_client(json.dumps({"type": "user_text", "text": "x" * (USER_TEXT_MAX + 1)}))
    assert issubclass(TextTooLong, ValueError)  # still a bad message everywhere else
    with pytest.raises(ValueError) as other:
        parse_client('{"type": "user_text", "text": "   "}')
    assert not isinstance(other.value, TextTooLong)
