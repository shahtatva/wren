"""Build a spoken sample with thinking pauses in it, for the browser session test:

    python -m app.tools.paused_sample

writes evals/audio/paused-checkin.wav. Each phrase is synthesized with Aura-2, as the bench's prompts
are, and the pauses between them are quiet room noise. web/e2e/session_e2e.py --sample plays it as the
fake mic, to check that Wren waits through the pauses (docs/superpowers/specs/2026-12-10-listening-controls-design.md,
"Measuring it"). Uses a little Deepgram credit, once: the clips are cached in voice/logs/bench-audio/.
"""

import array
import asyncio
import io
import math
import random
import sys
import wave
from pathlib import Path

from app.config import load_voice_settings
from app.tools.bench import synthesize

RATE = 16000  # Aura-2 is asked for 16 kHz mono linear16, the rate the page sends
OUT = Path(__file__).resolve().parents[3] / "evals" / "audio" / "paused-checkin.wav"
# A check-in with a pause after a word that needs more ("with"), then a longer one after "and".
PAUSED_CHECKIN: list[str | float] = [
    "I have a phone screen with", 0.6, "Acme on Thursday, and", 1.4, "I want to practice my opener.",
]
REFERENCE = "I have a phone screen with Acme on Thursday and I want to practice my opener"


def _trim(clip: array.array) -> array.array:
    """The clip without the near-silence text-to-speech leaves at its ends, so each pause is as long as asked."""
    n = RATE // 50
    levels = [math.sqrt(sum(x * x for x in clip[i : i + n]) / n) for i in range(0, len(clip) - n + 1, n)]
    if not levels or max(levels) == 0:
        return clip
    loud = [i for i, level in enumerate(levels) if level > 0.02 * max(levels)]
    return clip[loud[0] * n : (loud[-1] + 1) * n]


def build(parts: list[str | float], key: str, model: str, *, seed: int = 7) -> bytes:
    """A 16 kHz mono 16-bit WAV: each string spoken, each number that many seconds of quiet room noise."""
    rng = random.Random(seed)
    track = array.array("h")
    for part in parts:
        if isinstance(part, str):
            clip = array.array("h")
            clip.frombytes(asyncio.run(synthesize(part, key, model)))
            track.extend(_trim(clip))
        else:
            track.extend(rng.randint(-30, 30) for _ in range(round(part * RATE)))
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        wav.writeframes(track.tobytes())
    return out.getvalue()


def main() -> int:
    voice = load_voice_settings()
    OUT.write_bytes(build(PAUSED_CHECKIN, voice.deepgram_api_key, voice.deepgram_tts_model))
    print(f"Wrote {OUT}")
    print(f'Reference: "{REFERENCE}"')
    return 0


if __name__ == "__main__":
    sys.exit(main())
