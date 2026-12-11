"""Run one session-end extraction sweep by hand, against the database in voice/.env.

    python -m app.tools.extract_sessions --dry-run   # list the sessions waiting, with no model call
    python -m app.tools.extract_sessions             # extract them, and print the counts

The registry is empty here, so it finds what the voice server's own database scan would: sessions with a user
turn, not extracted, quiet for five minutes (or 45 minutes past their start with no end). Each extraction is one
Flash call, from the 20 a day the live app shares. Never prints anyone's words.
"""

import argparse
import asyncio
import logging
import sys

from app.config import load_settings
from app.conversation import ConversationRegistry
from app.memory.session_end import ExtractionJob
from app.voice.tuning import Tuning


def main(argv: list[str] | None = None, job: ExtractionJob | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one session-end extraction sweep against the configured database.")
    parser.add_argument("--dry-run", action="store_true", help="List the waiting sessions without calling a model.")
    args = parser.parse_args(argv)
    job = job or ExtractionJob.build(load_settings(), Tuning())
    if args.dry_run:
        waiting = job.waiting()
        for session, turns in waiting:
            print(f"{session.id}  started {session.started_at.isoformat()}  {turns} turns")
        print(f"{len(waiting)} waiting")
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    counts = asyncio.run(job.run_once(ConversationRegistry()))
    print(", ".join(f"{name}={value}" for name, value in vars(counts).items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
