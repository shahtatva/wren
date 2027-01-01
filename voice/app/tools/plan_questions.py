"""Plan a mock interview from a job post in a file, and print it, to judge the questions by eye.

    python -m app.tools.plan_questions post.txt --company Brightloom --role BDR --type recruiter_screen

It makes the same calls as saving a job does, one or two on Flash Lite, and touches no database.
"""

import argparse
import sys
from pathlib import Path

from app.config import load_settings
from app.memory.types import JobFields
from app.plan import plan_questions
from app.questions import TYPE_NAMES


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan interview questions from a job post.")
    parser.add_argument("post", type=Path, help="A text file with the job post in it.")
    parser.add_argument("--company", required=True)
    parser.add_argument("--role", required=True)
    parser.add_argument("--type", choices=list(TYPE_NAMES), default="recruiter_screen")
    args = parser.parse_args(argv)
    description = args.post.read_text(encoding="utf-8-sig", errors="replace")
    plan = plan_questions(JobFields(args.company, args.role, args.type, description), load_settings())
    if plan is None:
        print("No plan: the model didn't give four questions. The mock would ask the standard ones.")
        return 1
    print(f"Summary: {plan.summary or '(none)'}")
    for n, question in enumerate(plan.questions, 1):
        print(f"\n{n}. {question.text}\n   A complete answer: {question.shows}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
