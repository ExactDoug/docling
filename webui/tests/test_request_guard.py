"""The guard against DNS rebinding and cross-site uploads (review of PR #1).

These tests need no models: the client is used without its lifespan, so no
converter is built, and the uploads that pass the guard are rejected by the
handler's ``%PDF-`` check before a job is queued.
"""

from collections.abc import Iterator
from pathlib import Path

import app as webui
import pytest
from fastapi.testclient import TestClient

ORIGIN = "http://127.0.0.1:8766"
NOT_A_PDF = {"file": ("x.pdf", b"hello", "application/pdf")}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    # A job store with no warm-up, so no models load.
    store = webui.JobStore(tmp_path)
    monkeypatch.setattr(webui, "_store", store)
    yield TestClient(webui.app, base_url=ORIGIN)
    store.shutdown()


@pytest.mark.parametrize(
    "host", ["127.0.0.1:8766", "localhost:8766", "LOCALHOST", "[::1]:8766"]
)
def test_loopback_host_is_served(client: TestClient, host: str) -> None:
    assert client.get("/", headers={"host": host}).status_code == 200


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8766", "127.0.0.2"])
def test_other_host_is_refused(client: TestClient, host: str) -> None:
    # A page that rebinds its own name to 127.0.0.1 sends its own name here.
    assert client.get("/", headers={"host": host}).status_code == 400


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "https://evil.example"},
        {"origin": "null"},
        # Another port on localhost is the same site but not the same origin.
        {"origin": "http://localhost:3000"},
        {"sec-fetch-site": "cross-site"},
        {"sec-fetch-site": "same-site"},
        {"origin": ORIGIN, "sec-fetch-site": "cross-site"},
    ],
)
def test_cross_origin_upload_is_refused(client: TestClient, headers: dict) -> None:
    response = client.post("/api/jobs", headers=headers, files=NOT_A_PDF)
    assert response.status_code == 403


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": ORIGIN, "sec-fetch-site": "same-origin"},
        {"origin": "http://localhost:8766", "host": "localhost:8766"},
        {"sec-fetch-site": "none"},
        {},  # curl and other non-browser clients send neither header
    ],
)
def test_same_origin_upload_reaches_the_handler(
    client: TestClient, headers: dict
) -> None:
    response = client.post("/api/jobs", headers=headers, files=NOT_A_PDF)
    assert response.status_code == 415  # the handler's own %PDF- check


def test_cross_site_get_is_not_blocked(client: TestClient) -> None:
    # Reads are protected by the Host check and the browser's same-origin
    # policy; only requests that change state need the origin check.
    headers = {"sec-fetch-site": "cross-site"}
    assert client.get("/", headers=headers).status_code == 200


def test_allowed_hosts_from_env() -> None:
    hosts = webui._allowed_hosts(" box.lan, [FE80::1] ,,192.168.1.5:8766")
    assert hosts == frozenset(
        {"127.0.0.1", "localhost", "::1", "box.lan", "fe80::1", "192.168.1.5"}
    )
    assert webui._allowed_hosts("") == frozenset({"127.0.0.1", "localhost", "::1"})
    assert webui._allowed_hosts("box.lan,*") is None  # "*" turns the check off
