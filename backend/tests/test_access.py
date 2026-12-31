"""Only the app's own page, or a client without an Origin, can use the API."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app import conversations as conv
from app import data_loader as dl

FOREIGN_ORIGINS = ["https://evil.example", "http://localhost:5173.evil.example", "http://localhost:3000", "null"]


@pytest.fixture
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


def _assert_rejected(resp):
    assert resp.status_code == 403, resp.text
    assert "access-control-allow-origin" not in resp.headers


@pytest.mark.parametrize("origin", FOREIGN_ORIGINS)
def test_foreign_origin_cannot_read_or_preflight(client, origin):
    _assert_rejected(client.get("/api/conversations", headers={"Origin": origin}))
    _assert_rejected(client.options("/api/setup", headers={
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    }))


def test_foreign_origin_cannot_delete_a_conversation(client):
    conv_id = conv.create_conversation()["id"]

    _assert_rejected(client.delete(f"/api/conversations/{conv_id}", headers={"Origin": "https://evil.example"}))

    assert conv.get_conversation(conv_id) is not None


def test_foreign_origin_cannot_upload(client, monkeypatch):
    monkeypatch.setattr(dl, "_sessions", {})
    files = {"file": ("planets.csv", b"name,size\nMars,1\n")}

    _assert_rejected(client.post("/api/upload", files=files, headers={"Origin": "https://evil.example"}))
    assert dl._sessions == {}

    assert client.post("/api/upload", files=files).status_code == 200
    assert len(dl._sessions) == 1


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8000", "localhost.evil.example:8000"])
@pytest.mark.parametrize("path", ["/health", "/api/conversations"])
def test_foreign_host_is_rejected(client, host, path):
    assert client.get(path, headers={"Host": host}).status_code == 400


# The last origin and the "testserver" host come from the variables set in conftest.py.
@pytest.mark.parametrize("origin", ["http://localhost:5173", "http://127.0.0.1:5173", "http://192.168.1.20:5173"])
def test_allowed_origin_can_read_and_preflight(client, origin):
    resp = client.get("/api/conversations", headers={"Origin": origin})
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == origin

    preflight = client.options("/api/setup", headers={
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    })
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == origin


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "testserver"])
@pytest.mark.parametrize("path", ["/health", "/api/conversations"])
def test_requests_without_origin_work(client, host, path):
    assert client.get(path, headers={"Host": host}).status_code == 200


def test_docker_publishes_ports_only_on_this_machine():
    compose = yaml.safe_load((Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text(encoding="utf-8"))
    ports = [port for service in compose["services"].values() for port in service.get("ports", [])]
    assert sorted(ports) == ["127.0.0.1:5173:5173", "127.0.0.1:8000:8000"]
