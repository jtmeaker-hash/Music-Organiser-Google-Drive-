"""v2.2.6: the Google OAuth flow must work when no browser can be opened.

Device evidence (v2.2.5): an expired token inside Android Termux / Debian PRoot started the OAuth
flow, the browser helper failed, and the operator saw no authorization URL. The workaround was
``BROWSER=/bin/echo``. These tests pin the fixed behaviour:

* the authorization URL is printed even when the browser launch fails;
* ``BROWSER`` is honoured, and a print-only placeholder never opens a browser;
* a cancelled callback or a timeout returns ``None`` and keeps the stored token byte-identical;
* an ``invalid_grant`` refresh, missing client secrets and denied consent each print one clear line.

No network and no Google client is used: the flow and the credentials loader are faked.
"""
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.auth.exceptions import RefreshError
try:
    from google_auth_oauthlib.flow import WSGITimeoutError
except ImportError:
    class WSGITimeoutError(TimeoutError):
        """Compatibility shim for google-auth-oauthlib 1.2.1 (Debian/Termux)."""

from musicvault.auth import GoogleAuthManager
from musicvault.config import Config

URL = "https://accounts.google.com/o/oauth2/auth?client_id=test.apps.googleusercontent.com&state=fixed"


class FakeCredentials:
    """The minimum a saved token needs."""

    valid = True
    expired = False
    refresh_token = "refresh-token-value"

    def to_json(self) -> str:
        return '{"token": "new-token", "refresh_token": "refresh-token-value"}'


class FakeFlow:
    """Stand-in for InstalledAppFlow that follows the real library's print contract.

    ``run_local_server`` in google-auth-oauthlib prints the prompt message with the URL that the
    same call generated. This fake does the same, so a test can assert what the operator would see.
    """

    def __init__(self, *, fail_browser_first: bool = False, raises: BaseException | None = None):
        self.calls = []
        self.fail_browser_first = fail_browser_first
        self.raises = raises

    def authorization_url(self, **kwargs):
        self.calls.append(("authorization_url", dict(kwargs)))
        return URL, "fixed"

    def run_local_server(self, **kwargs):
        self.calls.append(("run_local_server", dict(kwargs)))
        if self.fail_browser_first and kwargs.get("open_browser") and len(self.calls) == 1:
            import webbrowser

            raise webbrowser.Error("could not locate runnable browser")
        print((kwargs.get("authorization_prompt_message") or "{url}").format(url=URL))
        if self.raises is not None:
            raise self.raises
        return FakeCredentials()


@pytest.fixture()
def manager(monkeypatch: pytest.MonkeyPatch) -> GoogleAuthManager:
    """A manager with a valid-looking client secrets file and no inherited browser settings."""
    for name in ("BROWSER", "DISPLAY", "WAYLAND_DISPLAY", "TERMUX_VERSION", "PREFIX"):
        monkeypatch.delenv(name, raising=False)
    config = Config()
    config.client_secrets_path.write_text(
        '{"installed": {"client_id": "not-a-real-id", "client_secret": "not-a-real-secret"}}',
        encoding="utf-8",
    )
    return GoogleAuthManager(config)


def _install_flow(monkeypatch: pytest.MonkeyPatch, flow: FakeFlow) -> None:
    class _Factory:
        @staticmethod
        def from_client_secrets_file(*args, **kwargs):
            return flow

    monkeypatch.setattr("musicvault.auth.InstalledAppFlow", _Factory)


def test_printed_url_when_browser_launch_fails(
    manager: GoogleAuthManager, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    # A desktop session is claimed, so the first attempt really does try to open a browser.
    monkeypatch.setenv("DISPLAY", ":0")
    flow = FakeFlow(fail_browser_first=True)
    _install_flow(monkeypatch, flow)

    creds = manager.authenticate_interactive()
    out = capsys.readouterr().out

    assert creds is not None
    assert URL in out
    assert "Retrying on a free port with the URL printed." in out
    server_calls = [kwargs for kind, kwargs in flow.calls if kind == "run_local_server"]
    assert len(server_calls) == 2
    assert server_calls[0]["open_browser"] is True
    assert server_calls[0]["port"] == 8080
    assert server_calls[1]["open_browser"] is False
    assert server_calls[1]["port"] == 0
    assert manager.token_file.exists()
    assert "new-token" in manager.token_file.read_text(encoding="utf-8")


def test_browser_override_never_opens_a_browser(
    manager: GoogleAuthManager, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    monkeypatch.setenv("BROWSER", "/bin/echo")
    flow = FakeFlow()
    _install_flow(monkeypatch, flow)

    creds = manager.authenticate_interactive()
    out = capsys.readouterr().out

    assert creds is not None
    server_calls = [kwargs for kind, kwargs in flow.calls if kind == "run_local_server"]
    assert server_calls
    assert all(kwargs["open_browser"] is False for kwargs in server_calls)
    assert "print-only placeholder" in out
    assert URL in out


def test_callback_cancellation_keeps_the_stored_token(
    manager: GoogleAuthManager, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    manager.token_file.write_text('{"token": "keep-me"}', encoding="utf-8")
    before = manager.token_file.read_bytes()
    _install_flow(monkeypatch, FakeFlow(raises=KeyboardInterrupt()))

    assert manager.authenticate_interactive() is None
    out = capsys.readouterr().out
    assert "OAuth login cancelled. The stored token was not changed." in out
    assert manager.token_file.read_bytes() == before


def test_callback_timeout_keeps_the_stored_token(
    manager: GoogleAuthManager, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    manager.token_file.write_text('{"token": "keep-me"}', encoding="utf-8")
    before = manager.token_file.read_bytes()
    _install_flow(monkeypatch, FakeFlow(raises=WSGITimeoutError("Timed out waiting for response")))

    assert manager.authenticate_interactive() is None
    out = capsys.readouterr().out
    assert "did not arrive before the timeout" in out
    assert manager.token_file.read_bytes() == before


def test_plain_timeout_error_keeps_the_stored_token(
    manager: GoogleAuthManager, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    """google-auth-oauthlib 1.2.1 raises plain TimeoutError without WSGITimeoutError."""
    manager.token_file.write_text('{"token": "keep-me"}', encoding="utf-8")
    before = manager.token_file.read_bytes()
    _install_flow(monkeypatch, FakeFlow(raises=TimeoutError("Timed out waiting for response")))

    assert manager.authenticate_interactive() is None
    out = capsys.readouterr().out
    assert "did not arrive before the timeout" in out
    assert manager.token_file.read_bytes() == before


def test_denied_consent_is_named(
    manager: GoogleAuthManager, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    class AccessDeniedError(Exception):
        pass

    _install_flow(monkeypatch, FakeFlow(raises=AccessDeniedError("access_denied")))

    assert manager.authenticate_interactive() is None
    assert "consent screen was closed or access was denied" in capsys.readouterr().out


def test_invalid_grant_refresh_keeps_the_token_and_explains(
    manager: GoogleAuthManager, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    manager.token_file.write_text('{"token": "old"}', encoding="utf-8")
    before = manager.token_file.read_bytes()

    class RevokedCredentials:
        valid = False
        expired = True
        refresh_token = "r"

        def refresh(self, request):
            raise RefreshError("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr(
        "musicvault.auth.Credentials.from_authorized_user_file",
        lambda *args, **kwargs: RevokedCredentials(),
    )
    monkeypatch.setattr(
        manager,
        "authenticate_interactive",
        lambda: (_ for _ in ()).throw(AssertionError("Must not re-authorise when interactive is off")),
    )

    assert manager.get_credentials(allow_interactive=False) is None
    out = capsys.readouterr().out
    assert "expired or was revoked" in out
    assert "Testing" in out
    assert manager.token_file.read_bytes() == before


def test_missing_client_secrets_prints_configuration_guidance(
    manager: GoogleAuthManager, capsys: pytest.CaptureFixture
):
    manager.client_secrets_file.unlink()

    assert manager.authenticate_interactive() is None
    out = capsys.readouterr().out
    assert "client_secrets.json not found" in out
    assert "chmod 600" in out


def test_refresh_success_reuses_the_token_without_a_login(
    manager: GoogleAuthManager, monkeypatch: pytest.MonkeyPatch
):
    manager.token_file.write_text('{"token": "old"}', encoding="utf-8")

    class RefreshableCredentials:
        valid = False
        expired = True
        refresh_token = "r"

        def to_json(self) -> str:
            return '{"token": "refreshed"}'

        def refresh(self, request):
            self.valid = True

    creds = RefreshableCredentials()
    monkeypatch.setattr(
        "musicvault.auth.Credentials.from_authorized_user_file", lambda *args, **kwargs: creds
    )
    monkeypatch.setattr(
        manager,
        "authenticate_interactive",
        lambda: (_ for _ in ()).throw(AssertionError("Must not re-authorise after a refresh")),
    )

    assert manager.get_credentials(allow_interactive=True) is creds
    assert "refreshed" in manager.token_file.read_text(encoding="utf-8")
