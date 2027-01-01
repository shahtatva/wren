"""The GitHub workflows, compaction.yml and tests.yml, read as text: there's no YAML parser in the requirements, and
these checks only need a few lines."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "compaction.yml"
TESTS = REPO / ".github" / "workflows" / "tests.yml"
ENV_EXAMPLE = REPO / "voice" / ".env.example"


def _value(text: str, name: str) -> str:
    match = re.search(rf"^\s*{name}:\s*(.+?)\s*$", text, re.MULTILINE)
    assert match, f"{name} not found"
    return match.group(1).strip().strip('"')


def _example(name: str) -> str:
    match = re.search(rf"^{name}=(.*)$", ENV_EXAMPLE.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, f"{name} not in .env.example"
    return match.group(1).strip()


def test_the_workflow_uses_the_same_models_as_the_app():
    text = WORKFLOW.read_text(encoding="utf-8")
    for name in ("GEMINI_FLASH_MODEL", "GEMINI_EMBED_MODEL"):
        assert _value(text, name) == _example(name), name


def test_the_workflow_runs_twice_a_week_and_by_hand_reading_only():
    # Monday and Thursday nights, so runs are three or four nights apart (the owner's call, 2026-12-12).
    text = WORKFLOW.read_text(encoding="utf-8")
    assert re.search(r"""cron:\s*["']17 8 \* \* 1,4["']""", text)
    assert "workflow_dispatch:" in text
    assert re.search(r"permissions:\s*\n\s*contents:\s*read", text)
    assert "${{ secrets.DATABASE_URL }}" in text and "${{ secrets.GEMINI_API_KEY }}" in text


def test_the_workflow_never_shows_memory_text_and_applies_only_when_switched_on():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "--show" not in text
    assert "--production" not in text  # it has no .env.production: the address comes in as a secret
    assert "github.event_name == 'schedule' && vars.COMPACTION_APPLY == '1'" in text
    assert "github.event_name == 'workflow_dispatch' && inputs.apply" in text
    assert "python -m app.tools.compact" in text


def test_every_push_and_pull_request_runs_all_four_jobs_with_no_secrets():
    # Render deploys a commit only once its checks pass, and never one with no checks, so no filter may skip a push.
    text = TESTS.read_text(encoding="utf-8")
    assert re.search(r"^on:\n  push:\n  pull_request:\n\n", text, re.MULTILINE)  # no branch or path filter
    assert re.search(r"permissions:\s*\n\s*contents:\s*read", text)
    assert "secrets." not in text
    assert re.findall(r"^  ([a-z-]+):$", text.split("\njobs:\n")[1], re.MULTILINE) == ["voice", "voice-db", "evals", "web"]


def test_the_database_job_uses_a_local_database_and_the_documented_cli():
    text, cli = TESTS.read_text(encoding="utf-8"), re.compile(r"supabase@(\d+\.\d+\.\d+)")
    assert "DATABASE_URL: postgresql://postgres:postgres@127.0.0.1:54322/postgres" in text
    assert set(cli.findall(text)) == set(cli.findall((REPO / "CLAUDE.md").read_text(encoding="utf-8")))
