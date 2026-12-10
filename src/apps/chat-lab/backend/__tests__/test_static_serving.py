"""
Static file serving must never read a file outside the built frontend (dist/).

In Dec 2026 `GET /fidu-chat-lab/%2Fetc%2Fhostname` returned the host's /etc/hostname:
the decoded path "/etc/hostname" was joined onto DIST_DIR, and pathlib discards the base
when the right-hand side is absolute. These tests pin that shut.
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

backend_dir = Path(__file__).parent.parent
sys.path.insert(0, str(backend_dir))

import server  # type: ignore[import-not-found]  # pylint: disable=wrong-import-position


@pytest.fixture
def dist(tmp_path, monkeypatch):
    """A fake dist/ with an index, one asset, and a secret file beside it."""
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("<!doctype html>INDEX")
    (dist_dir / "assets" / "app.js").write_text("console.log('app')")
    (tmp_path / "secret.token").write_text("TOP-SECRET")
    # A symlink inside dist/ that points outside it.
    (dist_dir / "assets" / "link.token").symlink_to(tmp_path / "secret.token")
    monkeypatch.setattr(server, "DIST_DIR", dist_dir)
    return dist_dir


@pytest.fixture
def client():
    return TestClient(server.app)


def test_serves_asset_inside_dist(dist, client):
    resp = client.get("/fidu-chat-lab/assets/app.js")
    assert resp.status_code == 200
    assert resp.text == "console.log('app')"


def test_unknown_route_falls_back_to_index(dist, client):
    resp = client.get("/fidu-chat-lab/conversations/123")
    assert resp.status_code == 200
    assert "INDEX" in resp.text


@pytest.mark.parametrize(
    "raw_path",
    [
        "/fidu-chat-lab/%2Fetc%2Fhostname",
        "/fidu-chat-lab//etc/hostname",
        "/fidu-chat-lab/%2fetc/passwd",
        "/fidu-chat-lab/..%2Fsecret.token",
        "/fidu-chat-lab/assets/..%2F..%2Fsecret.token",
        "/fidu-chat-lab/assets/%2E%2E/%2E%2E/secret.token",
        "/fidu-chat-lab/assets/link.token",
    ],
)
def test_never_reads_outside_dist(dist, client, raw_path):
    resp = client.get(raw_path)
    assert "TOP-SECRET" not in resp.text
    assert "root:" not in resp.text
    # Anything that is not a real asset gets the SPA index, never another file.
    if resp.status_code == 200:
        assert "INDEX" in resp.text


@pytest.mark.parametrize(
    "path",
    [
        "/etc/hostname",
        "../secret.token",
        "assets/../../secret.token",
        "a\x00b",
        "",
        "assets\\..\\x",
    ],
)
def test_resolve_static_file_rejects(dist, path):
    assert server.resolve_static_file(path) is None


def test_resolve_static_file_accepts_asset(dist):
    assert (
        server.resolve_static_file("assets/app.js")
        == (dist / "assets" / "app.js").resolve()
    )


@pytest.mark.parametrize(
    "endpoint", ["/fidu-chat-lab/api/metrics", "/fidu-chat-lab/api/logs"]
)
def test_internal_endpoints_hidden_from_proxied_requests(client, endpoint):
    # nginx always sets these headers on public traffic.
    resp = client.get(
        endpoint, headers={"X-Forwarded-For": "203.0.113.7", "X-Real-IP": "203.0.113.7"}
    )
    assert resp.status_code == 404
