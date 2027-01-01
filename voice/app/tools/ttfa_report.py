"""Time-to-first-audio report: python -m app.tools.ttfa_report [path] [--session <id> [--production]]

Reads the per-turn records the voice server appends to voice/logs/turns.jsonl and prints
p50/p95 by mode, with the median of each stage, so a slow number says where the time
went. Only voice turns count: typed turns and the opening line have no end of speech.

It also reports the owner's thinking pauses: how long they were quiet before going on, each
time a turn had committed and they resumed (pauses_ms). The speaking gates are tuned from them.

--session reads one session's turn records from the database instead (sessions.transcript,
in a read-only transaction). With --production it's the production database
(voice/.env.production), so a production session can be read back: Render's logs can't.
"""

import argparse
import json
import math
import sys
from pathlib import Path

from app.config import MissingSetting, describe_database, load_database_url, use_production_database
from app.runtime import LOG_DIR
from app.voice.metrics import reply_ready

# gate_wait_ms: how long a ready reply waited at the speaking gate (0 when the pipeline was slower than it)
STAGES = ("endpoint_ms", "retrieval_ms", "llm_ttft_ms", "tts_ttfb_ms", "gate_wait_ms")


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile, so every reported number is a turn that really happened."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def load_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def ready_share(records: list[dict]) -> int | None:
    """The spec's speed target, as a percentage of the turns it can judge (app.voice.metrics.reply_ready)."""
    judged = [ready for ready in map(reply_ready, records) if ready is not None]
    return round(100 * sum(judged) / len(judged)) if judged else None


def summarize(records: list[dict]) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for record in records:
        # The mute and crisis lines are fixed lines with no model call: they would make the figures look faster than
        # they are. A reply too late to be heard has no ttfa_ms, but it counts against the ready share.
        measured = record.get("ttfa_ms") is not None or reply_ready(record) is not None
        if measured and record.get("switch") not in ("mute", "crisis", "step_out:crisis"):
            groups.setdefault(f"{record.get('mode')} {record.get('input')}", []).append(record)
    rows = []
    for group, turns in sorted(groups.items()):
        heard = [t for t in turns if t.get("ttfa_ms") is not None]
        ttfa = [t["ttfa_ms"] for t in heard]
        row = {"group": group, "turns": len(heard), "ttfa_p50": percentile(ttfa, 50), "ttfa_p95": percentile(ttfa, 95)}
        for stage in STAGES:
            row[stage.removesuffix("_ms") + "_p50"] = percentile([t[stage] for t in heard if t.get(stage) is not None], 50)
        row["ready_pct"] = ready_share(turns)
        rows.append(row)
    return rows


def pause_summary(turns: list[dict]) -> dict:
    """How many thinking pauses the turns absorbed, with their p50 and p90 in ms."""
    # A continued turn's record carries the pauses its merged turn carries again: count each once.
    pauses = [p for t in turns if t.get("outcome") != "continued" for p in (t.get("pauses_ms") or [])]
    return {"count": len(pauses), "p50": percentile(pauses, 50), "p90": percentile(pauses, 90)}


def records_from_transcript(transcript: list) -> list[dict]:
    """The turn records saved with Wren's turns in a session's transcript."""
    return [t["metrics"] for t in transcript if isinstance(t, dict) and isinstance(t.get("metrics"), dict)]


def load_session(session: str) -> list[dict]:
    """One session's turn records, read from the database in a read-only transaction. `session` is its id,
    or the start of it, as the debug panel shows."""
    import psycopg

    try:
        url = load_database_url()
    except MissingSetting as e:
        raise SystemExit(str(e)) from None
    print(describe_database(url))
    try:
        with psycopg.connect(url) as conn:
            conn.read_only = True
            rows = conn.execute(
                "select id, transcript from public.sessions where id::text like %s || '%%' limit 2", (session.lower(),)
            ).fetchall()
    except psycopg.Error as e:  # never print the connection string
        raise SystemExit(f"Couldn't read the session: {type(e).__name__}") from None
    if len(rows) != 1:
        raise SystemExit(f"{'No' if not rows else 'More than one'} session matches {session!r}.")
    return records_from_transcript(list(rows[0][1] or []))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report time to first audio from the voice server's turn log.")
    parser.add_argument("path", nargs="?", type=Path, default=LOG_DIR / "turns.jsonl")
    parser.add_argument("--session", help="read this session's turns from the database instead (its id, or the start of it)")
    parser.add_argument("--production", action="store_true", help="with --session: the production database (voice/.env.production)")
    args = parser.parse_args(argv)
    if args.production:
        if not args.session:
            parser.error("--production goes with --session: without one, this reads the turn log on this machine")
        use_production_database()
    records = load_session(args.session) if args.session else load_records(args.path)
    source = f"session {args.session}" if args.session else str(args.path)
    rows = summarize(records)
    pauses = pause_summary(records)
    p50, p90 = ("-" if v is None else v for v in (pauses["p50"], pauses["p90"]))
    print(f"Pauses before resuming: {pauses['count']}, p50 {p50} ms, p90 {p90} ms")
    if not rows:
        print(f"No voice turns in {source} yet.")
        return 0
    print(
        f"{'group':<16}{'turns':>6}{'ttfa p50':>10}{'ttfa p95':>10}{'endpoint':>10}{'retrieval':>11}{'llm ttft':>10}"
        f"{'tts ttfb':>10}{'gate wait':>11}{'ready':>8}"
    )
    for r in rows:
        cells = [r["ttfa_p50"], r["ttfa_p95"], r["endpoint_p50"], r["retrieval_p50"], r["llm_ttft_p50"], r["tts_ttfb_p50"]]
        last = "-" if r["gate_wait_p50"] is None else r["gate_wait_p50"]
        ready = "-" if r["ready_pct"] is None else f"{r['ready_pct']}%"
        print(f"{r['group']:<16}{r['turns']:>6}" + "".join(f"{'-' if c is None else c:>10}" for c in cells) + f"{last:>11}{ready:>8}")
    print(
        "Target (docs/spec.md): the reply is ready when Wren's wait ends in 90% of spoken turns. "
        "Stage columns are medians."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
