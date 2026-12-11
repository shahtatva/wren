from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_health() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_the_api_docs_are_not_served() -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path
    assert client.get("/health").status_code == 200


def test_the_app_starts_and_stops_with_no_runtime(monkeypatch, caplog):
    # The lifespan starts the session-end sweep. With no runtime yet, as before the first request, it does nothing.
    monkeypatch.delattr(app.state, "runtime", raising=False)
    with TestClient(app) as started:
        assert started.get("/health").status_code == 200
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
