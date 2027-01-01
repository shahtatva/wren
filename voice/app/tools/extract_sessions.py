"""Run one session-end extraction sweep by hand, against the database in voice/.env (this machine's).

    python -m app.tools.extract_sessions --dry-run          # list the sessions waiting, with no model call
    python -m app.tools.extract_sessions                    # extract what the server's sweep would, and print counts
    python -m app.tools.extract_sessions --session ID ...   # extract only these, even from before the cutoff
    python -m app.tools.extract_sessions --production ...   # the production database, from voice/.env.production

The registry is empty here, so it finds what the voice server's own database scan would: sessions with a user
turn, not extracted, quiet for five minutes (or 45 minutes past their start with no end), started after
Tuning.extract_since. Sessions from before extraction shipped go in only when the owner names them with
--session. Each extraction is one Flash call, from the 20 a day the live app shares. Never prints anyone's words.
"""

import argparse
import asyncio
import logging
import sys
from uuid import UUID

from app.config import describe_database, load_settings, use_production_database
from app.conversation import ConversationRegistry
from app.memory.session_end import ExtractionJob
from app.voice.tuning import Tuning


def main(argv: list[str] | None = None, job: ExtractionJob | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one session-end extraction sweep against the configured database.")
    parser.add_argument("--dry-run", action="store_true", help="List the waiting sessions without calling a model.")
    parser.add_argument(
        "--session", action="append", type=UUID, metavar="ID",
        help="Extract only this waiting session, even one from before the cutoff. Repeat for more.",
    )
    parser.add_argument("--production", action="store_true", help="Use the production database (voice/.env.production).")
    args = parser.parse_args(argv)
    if args.production:
        use_production_database()
    if job is None:
        settings = load_settings()
        print(describe_database(settings.database_url))
        job = ExtractionJob.build(settings, Tuning())
    if args.dry_run:
        waiting = job.waiting()
        for session, turns in waiting:
            by_hand = "  by hand only (--session)" if job.since and session.started_at < job.since else ""
            print(f"{session.id}  started {session.started_at.isoformat()}  {turns} turns{by_hand}")
        print(f"{len(waiting)} waiting")
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    only = frozenset(args.session) if args.session else None
    counts = asyncio.run(job.run_once(ConversationRegistry(), only=only))
    print(", ".join(f"{name}={value}" for name, value in vars(counts).items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
