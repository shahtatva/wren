"""Shared by the database tests, which run only with WREN_DB_TESTS=1."""

import psycopg
import pytest

from app import config
from app.memory.store import connect


@pytest.fixture(scope="session")
def database_url() -> str:
    """The database on this machine. Checked once: if it's remote or nothing answers, every test that needs it fails
    at once with the reason."""
    url = config.load_database_url()
    try:
        config.require_local_database(url, "The database tests")
    except config.RemoteDatabase as e:
        pytest.fail(str(e), pytrace=False)  # a traceback would print the address, password and all
    try:
        connect(url).close()
    except psycopg.OperationalError:
        pytest.fail(f"No database answered on this machine. {config.START_LOCAL_DATABASE}", pytrace=False)
    return url
