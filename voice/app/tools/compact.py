"""Memory compaction, against the database in the environment (GitHub Actions) or voice/.env (this machine's).

    python -m app.tools.compact            # dry run: asks Gemini what it would merge, writes nothing, prints counts
    python -m app.tools.compact --show     # dry run that also prints each proposed change with its text
    python -m app.tools.compact --apply    # writes
    python -m app.tools.compact --production ...    # the production database, from voice/.env.production

Design: docs/superpowers/specs/2026-12-12-compaction-design.md. .github/workflows/compaction.yml runs it twice a
week, for users who used Wren in the last seven days, where the logs are public: the output is counts only. Users are numbered in the order they run, never named or
shown by id, and an error prints its type, never its message (a validation error can echo memory text). --show
prints memory text, so it's refused where the CI variable is set. The exit code is 1 when any user failed or the
run couldn't start, so a scheduled run shows red. Each user with similar memories costs one Gemini call.
"""

import argparse
import logging
import os
from collections.abc import Callable
from datetime import datetime, timezone

from app.config import describe_database, load_job_settings, use_production_database
from app.memory import store
from app.memory.compact import ACTIVE_WITHIN, Plan, UserReport, compact_user, judge
from app.memory.embed import embed_texts
from app.voice.tuning import Tuning

STATEMENT_TIMEOUT_MS = 60_000  # the similar-pairs query compares every pair of one user's memories

Result = tuple[UserReport, Plan] | Exception
Run = Callable[[bool], list[Result]]


def run_all(apply: bool) -> list[Result]:
    """Compact every user with memories or interviews who used Wren in the last ACTIVE_WITHIN. A user that fails is
    recorded as its exception, and nothing of theirs is written: the write is one transaction, and it comes last."""
    settings, tuning, now = load_job_settings(), Tuning(), datetime.now(timezone.utc)
    print(describe_database(settings.database_url))
    results: list[Result] = []
    with store.connect(settings.database_url, statement_timeout_ms=STATEMENT_TIMEOUT_MS) as conn:
        for user_id in store.compaction_users(conn, active_since=now - ACTIVE_WITHIN):
            try:
                results.append(compact_user(
                    conn, user_id, now=now, apply=apply, tracked_since=tuning.usage_tracked_since,
                    judge=lambda prompt: judge(prompt, settings),
                    embed=lambda texts: embed_texts(texts, "document", settings),
                    writing=lambda uid=user_id: store.as_user(conn, uid),
                ))
            except Exception as e:  # one user's failure (a rate limit, a bad answer) never stops the others
                results.append(e)
    return results


def _counts(report: UserReport) -> str:
    return (
        f"{report.groups} groups ({report.too_big} too big), {report.merges} merges ({report.merged} memories), "
        f"{report.supersedes} supersedes, {report.drops} drops, {report.followups} follow-ups ({report.settled} settled), "
        f"{report.refused} refused, {report.skipped} skipped"
    )


def _details(plan: Plan) -> list[str]:
    """The proposed changes with their text. Only for --show, in the owner's own terminal."""
    lines = []
    for merge in plan.merges:
        lines.append(f"  merge ({merge.kind}): " + " + ".join(f'"{m.text}"' for m in merge.members) + f' -> "{merge.text}"')
    for old, new in plan.supersedes:
        lines.append(f'  supersede ({old.kind}): "{old.text}" -> "{new.text}"')
    for memory in plan.drops:
        lines.append(f'  drop ({memory.kind}, importance {memory.importance}): "{memory.text}"')
    lines += [f"  follow-up: {f.company} ({f.at:%Y-%m-%d})" for f in plan.due]
    lines += [f"  settled: {f.company} ({f.at:%Y-%m-%d})" for f in plan.settled]
    return lines


def main(argv: list[str] | None = None, run: Run | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compact every user's memories. A dry run unless --apply.")
    parser.add_argument("--apply", action="store_true", help="Write the changes. Without it, nothing is written.")
    parser.add_argument("--show", action="store_true", help="Also print each proposed change with its memory text.")
    parser.add_argument("--production", action="store_true", help="Use the production database (voice/.env.production).")
    args = parser.parse_args(argv)
    if args.show and os.environ.get("CI"):
        print("--show prints memory text, so it's refused where CI is set: those logs can be public.")
        return 2
    if args.production:
        use_production_database()
    logging.getLogger("httpx").setLevel(logging.WARNING)  # request lines carry no text, but keep the log to counts
    try:
        results = (run or run_all)(args.apply)
    except Exception as e:
        print(f"compaction didn't start: {type(e).__name__}")
        return 1
    failed = False
    for n, result in enumerate(results, start=1):
        if isinstance(result, Exception):
            failed = True
            print(f"user {n}: failed ({type(result).__name__})")
            continue
        report, plan = result
        print(f"user {n}: {_counts(report)}")
        if args.show:
            print("\n".join(_details(plan)) or "  nothing to change")
    print("applied" if args.apply else "dry run: nothing written")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
