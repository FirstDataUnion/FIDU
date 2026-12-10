"""The Google refresh endpoint only refreshes the signed-in user's own token."""

# pylint: disable=redefined-outer-name

import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # type: ignore[import-not-found]  # pylint: disable=wrong-import-position

app = server.app

URL = "/fidu-chat-lab/api/oauth/refresh-token"


def _resp(status, payload=None, text=""):
    r = Mock()
    r.status_code = status
    r.is_success = 200 <= status < 300
    r.json.return_value = payload or {}
    r.text = text
    return r


VAULT_OK = _resp(
    200,
    {
        "token": {
            "provider": "google",
            "refresh_token": "vault_refresh_token",
            "provider_email": "user@example.com",
            "scopes": "https://www.googleapis.com/auth/drive.file",
        }
    },
)
GOOGLE_OK = _resp(200, {"access_token": "new_access", "expires_in": 3600})


@pytest.fixture
def secrets():
    """Pretend OpenBao secrets are loaded."""
    mock = Mock(google_client_id="cid", google_client_secret="csecret")
    with patch.object(server, "chatlab_secrets", mock):
        yield mock


@pytest.fixture
def http():
    """Patch httpx.AsyncClient; returns the inner client mock."""
    with patch("server.httpx.AsyncClient") as cls:
        inner = cls.return_value.__aenter__.return_value
        inner.get = AsyncMock()
        inner.post = AsyncMock()
        inner.put = AsyncMock(return_value=_resp(200))
        yield inner


def test_requires_fidu_auth(secrets, http):
    """No bearer token: rejected before anything is fetched or exchanged."""
    _ = secrets
    resp = TestClient(app).post(URL, json={"refresh_token": "stolen"})
    assert resp.status_code == 401
    http.get.assert_not_called()
    http.post.assert_not_called()


def test_ignores_refresh_token_in_body(secrets, http):
    """The body token is never sent to Google; the vault token is."""
    _ = secrets
    http.get.return_value = VAULT_OK
    http.post.return_value = GOOGLE_OK
    resp = TestClient(app).post(
        URL,
        headers={"Authorization": "Bearer fidu"},
        json={"refresh_token": "stolen"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"access_token": "new_access", "expires_in": 3600}
    http.get.assert_awaited_once()
    assert http.get.await_args.kwargs["headers"]["Authorization"] == "Bearer fidu"
    sent = http.post.await_args.kwargs["data"]
    assert sent["refresh_token"] == "vault_refresh_token"
    http.put.assert_not_called()


def test_identity_rejects_fidu_token(secrets, http):
    """An invalid FIDU token gives 401 and nothing is sent to Google."""
    _ = secrets
    http.get.return_value = _resp(401)
    resp = TestClient(app).post(URL, headers={"Authorization": "Bearer bad"})
    assert resp.status_code == 401
    http.post.assert_not_called()


def test_not_connected(secrets, http):
    """A user without a Google integration gets 404."""
    _ = secrets
    http.get.return_value = _resp(404)
    resp = TestClient(app).post(URL, headers={"Authorization": "Bearer fidu"})
    assert resp.status_code == 404
    http.post.assert_not_called()


def test_revoked_grant(secrets, http):
    """Google's invalid_grant maps to 401."""
    _ = secrets
    http.get.return_value = VAULT_OK
    http.post.return_value = _resp(400, text='{"error": "invalid_grant"}')
    resp = TestClient(app).post(URL, headers={"Authorization": "Bearer fidu"})
    assert resp.status_code == 401
    assert resp.json()["error"] == "Refresh token expired or revoked"


def test_rotated_token_goes_to_vault_not_browser(secrets, http):
    """A rotated refresh token is stored server-side and not returned."""
    _ = secrets
    http.get.return_value = VAULT_OK
    http.post.return_value = _resp(
        200,
        {"access_token": "a", "expires_in": 3600, "refresh_token": "rotated"},
    )
    resp = TestClient(app).post(URL, headers={"Authorization": "Bearer fidu"})
    assert resp.status_code == 200
    assert "refresh_token" not in resp.json()
    http.put.assert_awaited_once()
    assert http.put.await_args.kwargs["json"]["refresh_token"] == "rotated"
    assert http.put.await_args.kwargs["json"]["provider_email"] == "user@example.com"


def test_secrets_missing(http):
    """Without the client secret the endpoint returns 503."""
    with patch.object(server, "chatlab_secrets", None):
        resp = TestClient(app).post(URL, headers={"Authorization": "Bearer fidu"})
    assert resp.status_code == 503
    http.get.assert_not_called()
