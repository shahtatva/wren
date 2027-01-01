"""Shared by the database tests, which run only with WREN_DB_TESTS=1."""

import psycopg
import pytest

from app import config
from app.memory.store import connect


@pytest.fixture(scope="session")
def database_url() -> str:
    """The database on this machine. Checked once: if it's remote or nothing answers, every test that needs it fails
    at once with the reason."""
    url, problem = config.load_database_url(), None
    try:
        config.require_local_database(url, "The database tests")
        connect(url).close()
    except config.RemoteDatabase as e:
        problem = str(e)
    except psycopg.OperationalError:
        problem = f"No database answered on this machine. {config.START_LOCAL_DATABASE}"
    if problem:  # outside the except and with no traceback, which would print the address, password and all
        pytest.fail(problem, pytrace=False)
    return url
