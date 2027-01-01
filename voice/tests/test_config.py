import os
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values

from app import config

REPO = Path(__file__).resolve().parents[2]
LOCAL = "postgresql://postgres:postgres@127.0.0.1:54322/postgres"
PRODUCTION = "postgresql://someone:hunter2@db.example.com/postgres"
NAMES = [
    "GEMINI_API_KEY",
    "GEMINI_FLASH_MODEL",
    "GEMINI_EMBED_MODEL",
    "GROQ_API_KEY",
    "GROQ_REWRITE_MODEL",
    "DATABASE_URL",
    "SUPABASE_URL",
    "SUPABASE_SECRET_KEY",
]


@pytest.fixture
def no_env_file(monkeypatch):
    monkeypatch.setattr(config, "ENV_FILE", Path("does-not-exist.env"))


def test_loads_all_settings(monkeypatch, no_env_file):
    for name in NAMES:
        monkeypatch.setenv(name, f"value-of-{name}")
    settings = config.load_settings()
    assert settings.database_url == "value-of-DATABASE_URL"
    assert settings.gemini_embed_model == "value-of-GEMINI_EMBED_MODEL"
    assert settings.groq_rewrite_model == "value-of-GROQ_REWRITE_MODEL"


def test_missing_setting_names_the_variable(monkeypatch, no_env_file):
    for name in NAMES:
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("DATABASE_URL", "  ")
    with pytest.raises(config.MissingSetting, match="DATABASE_URL"):
        config.load_settings()


@pytest.mark.parametrize(("url", "local"), [
    ("postgresql://postgres:postgres@127.0.0.1:54322/postgres", True),
    ("postgresql://p@localhost/postgres", True),
    ("postgresql://p@[::1]:54322/postgres", True),
    ("host=127.0.0.1 dbname=postgres", True),
    ("postgresql://u:p@db.example.com:5432/postgres", False),
    ("postgresql://u:p@127.0.0.1,db.example.com/postgres", False),
    ("postgresql://u:p@localhost/postgres?hostaddr=203.0.113.7", False),
    ("postgresql://u:p@localhost.example.com/postgres", False),
    ("postgresql:///postgres", False),  # no host: PGHOST could send it anywhere
    ("not a url", False),
    ("", False),
])
def test_only_an_address_wholly_on_this_machine_is_local(url, local):
    assert config.is_local_database(url) is local


def test_a_remote_database_is_refused_unless_the_override_is_1(monkeypatch):
    url = "postgresql://someone:hunter2@db.example.com/postgres"
    for value in (None, "", "0", "yes"):
        monkeypatch.delenv("WREN_ALLOW_REMOTE_DB", raising=False)
        if value is not None:
            monkeypatch.setenv("WREN_ALLOW_REMOTE_DB", value)
        with pytest.raises(config.RemoteDatabase, match="The database tests") as refused:
            config.require_local_database(url, "The database tests")
        assert "hunter2" not in str(refused.value) and "db.example.com" not in str(refused.value)
    monkeypatch.setenv("WREN_ALLOW_REMOTE_DB", "1")
    config.require_local_database(url, "The database tests")


def test_a_local_database_is_never_refused(monkeypatch):
    monkeypatch.delenv("WREN_ALLOW_REMOTE_DB", raising=False)
    config.require_local_database("postgresql://postgres:postgres@127.0.0.1:54322/postgres", "Evals")


def test_refused_database_tests_never_print_the_address():
    # pytest shows the arguments of the functions in a traceback, so a refusal must not have one.
    env = {**os.environ, "WREN_DB_TESTS": "1", "DATABASE_URL": "postgresql://someone:hunter2@db.example.com/postgres"}
    env.pop("WREN_ALLOW_REMOTE_DB", None)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_store_db.py", "-k", "statement_timeout"],
        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True, timeout=60,
    )
    assert run.returncode == 1 and "The database tests only run on a database on this machine" in run.stdout
    assert "hunter2" not in run.stdout + run.stderr
    assert "During handling of the above exception" not in run.stdout  # the reason once, not wrapped in its cause


def test_the_database_url_loads_with_no_other_key_set(monkeypatch, no_env_file):
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", " postgresql://p@localhost/postgres ")
    assert config.load_database_url() == "postgresql://p@localhost/postgres"
    monkeypatch.setenv("DATABASE_URL", "  ")
    with pytest.raises(config.MissingSetting, match="DATABASE_URL"):
        config.load_database_url()


@pytest.fixture
def two_env_files(monkeypatch, tmp_path):
    """voice/.env with the local address, a path for .env.production, and an environment with neither name set."""
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(config, "PRODUCTION_ENV_FILE", tmp_path / ".env.production")
    (tmp_path / ".env").write_text(f"DATABASE_URL={LOCAL}\n", encoding="utf-8")
    for name in ("DATABASE_URL", "GROQ_API_KEY"):  # set first, so monkeypatch clears what the code sets
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    return tmp_path


def test_production_is_read_only_when_asked(two_env_files):
    (two_env_files / ".env.production").write_text(f"DATABASE_URL={PRODUCTION}\nGROQ_API_KEY=other\n", encoding="utf-8")
    assert config.load_database_url() == LOCAL
    config.use_production_database()  # over the address that's already in the environment
    assert config.load_database_url() == PRODUCTION
    assert "GROQ_API_KEY" not in os.environ


# The last one is voice/.env.example copied to .env.production: it holds the local address.
@pytest.mark.parametrize("text", [None, "GROQ_API_KEY=other\n", "DATABASE_URL=\n", f"DATABASE_URL={LOCAL}\n"])
def test_a_missing_production_address_never_falls_back(two_env_files, text):
    if text is not None:
        (two_env_files / ".env.production").write_text(text, encoding="utf-8")
    assert config.load_database_url() == LOCAL
    with pytest.raises(config.MissingSetting, match=r"\.env\.production"):
        config.use_production_database()
    assert os.environ["DATABASE_URL"] == LOCAL


def test_describe_database_never_shows_the_address():
    assert config.describe_database(LOCAL) == "database: this machine"
    assert config.describe_database(PRODUCTION) == "database: remote"


def test_the_example_env_is_ready_for_local_use():
    example = dotenv_values(REPO / "voice" / ".env.example")
    assert config.is_local_database(example["DATABASE_URL"])
    user = example["WREN_DEV_USER_ID"]
    assert user and f"values ('{user}'" in (REPO / "supabase" / "seed.sql").read_text(encoding="utf-8")


def test_summary_model_is_optional(monkeypatch, no_env_file):
    for name in NAMES:
        monkeypatch.setenv(name, "x")
    monkeypatch.delenv("GEMINI_SUMMARY_MODEL", raising=False)
    assert config.load_settings().gemini_summary_model == ""
    monkeypatch.setenv("GEMINI_SUMMARY_MODEL", " lite-model ")
    assert config.load_settings().gemini_summary_model == "lite-model"
    # Settings built without it, as tests and tools do, still work.
    assert config.Settings("k", "flash", "embed", "groq", "rewrite", "db", "url", "secret").gemini_summary_model == ""


def test_session_end_extraction_is_opt_in(monkeypatch, no_env_file):
    # A local server would spend the live app's Flash calls: it extracts only when asked to (WREN_EXTRACT_SESSIONS=1).
    for name in NAMES:
        monkeypatch.setenv(name, "x")
    monkeypatch.delenv("WREN_EXTRACT_SESSIONS", raising=False)
    assert config.load_settings().extract_sessions is False
    for value, on in (("1", True), (" 1 ", True), ("0", False), ("yes", False), ("", False)):
        monkeypatch.setenv("WREN_EXTRACT_SESSIONS", value)
        assert config.load_settings().extract_sessions is on, value


def test_job_settings_need_only_the_gemini_and_database_keys(monkeypatch, no_env_file):
    # The nightly compaction job runs on GitHub Actions with two secrets: it never needs Groq or Supabase Auth keys.
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    for name in ("GEMINI_API_KEY", "GEMINI_FLASH_MODEL", "GEMINI_EMBED_MODEL", "DATABASE_URL"):
        monkeypatch.setenv(name, f"value-of-{name}")
    settings = config.load_job_settings()
    assert settings.database_url == "value-of-DATABASE_URL" and settings.gemini_flash_model == "value-of-GEMINI_FLASH_MODEL"
    assert settings.groq_api_key == "" and settings.supabase_secret_key == ""
    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(config.MissingSetting, match="GEMINI_API_KEY"):
        config.load_job_settings()


def test_compact_model_is_read_and_defaults_to_empty(monkeypatch, no_env_file):
    for name in NAMES:
        monkeypatch.setenv(name, "x")
    monkeypatch.delenv("GEMINI_COMPACT_MODEL", raising=False)
    assert config.load_settings().gemini_compact_model == ""
    monkeypatch.setenv("GEMINI_COMPACT_MODEL", " flash-x ")
    assert config.load_settings().gemini_compact_model == "flash-x"
    assert config.load_job_settings().gemini_compact_model == "flash-x"


def test_the_planner_has_its_own_model_and_never_falls_back_to_flash(monkeypatch, no_env_file):
    for name in NAMES:
        monkeypatch.setenv(name, "x")
    for value, model in ((None, "gemini-3.5-flash-lite"), ("  ", "gemini-3.5-flash-lite"), (" lite-x ", "lite-x")):
        monkeypatch.delenv("GEMINI_PLAN_MODEL", raising=False)
        if value is not None:
            monkeypatch.setenv("GEMINI_PLAN_MODEL", value)
        assert config.load_settings().gemini_plan_model == model
