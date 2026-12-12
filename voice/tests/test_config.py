from pathlib import Path

import pytest

from app import config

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
    # A local server shares the production database: it extracts only when asked to (WREN_EXTRACT_SESSIONS=1).
    for name in NAMES:
        monkeypatch.setenv(name, "x")
    monkeypatch.delenv("WREN_EXTRACT_SESSIONS", raising=False)
    assert config.load_settings().extract_sessions is False
    for value, on in (("1", True), (" 1 ", True), ("0", False), ("yes", False), ("", False)):
        monkeypatch.setenv("WREN_EXTRACT_SESSIONS", value)
        assert config.load_settings().extract_sessions is on, value
