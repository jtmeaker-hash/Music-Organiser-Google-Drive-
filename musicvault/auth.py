"""
Google OAuth2 Authentication Manager for Termux, PRoot, and standalone environments.
Reuses existing ~/.config/musicvault/token.json (0600) without forcing re-authentication,
retains compatible Drive/Sheets scopes, and handles headless/mobile browser fallback cleanly.

Headless rule (v2.2.6): the loopback callback flow must never depend on a browser launching. In
Android Termux and Debian PRoot a browser helper is often absent, and the old code raised before it
printed the authorization URL. The flow now always prints the exact authorization URL it uses, and
retries without a browser on a free port when the browser helper or port 8080 is unavailable.

The out-of-band (OOB) copy/paste flow is deliberately not used: Google no longer supports it for new
OAuth clients. The callback stays on the loopback interface.
"""
import logging
import os
import stat
import sys
import webbrowser
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import google.auth
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from .config import Config, ensure_secure_dir, redact_secrets

logger = logging.getLogger("musicvault.auth")

# Retained unchanged from v2.0.0 so existing user token.json remains valid without re-consent
SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]

# A browser value that only echoes the URL is a print-only placeholder, not a real browser.
PRINT_ONLY_BROWSERS = {"echo", "true", "cat"}
DEFAULT_OAUTH_TIMEOUT_SECONDS = 300

# The prompt run_local_server prints before it waits for the callback. It carries the exact URL that
# the same call generated, so the operator copies the URL that is actually in use.
AUTHORIZATION_PROMPT = (
    "\n[i] Open this authorization URL in a browser on this device or another device:\n\n"
    "    {url}\n\n"
    "[i] If the browser shows a 127.0.0.1 / localhost connection error, copy the address from the\n"
    "    browser back into this device, or use a device that can reach this machine's loopback.\n"
    "[i] Keep this terminal open until Google reports that the flow has completed.\n"
)
SUCCESS_MESSAGE = "The authentication flow has completed. You may close this window."


def _oauth_timeout() -> int:
    """Callback timeout in seconds. ``MUSICVAULT_OAUTH_TIMEOUT`` overrides the 300 s default."""
    raw = str(os.environ.get("MUSICVAULT_OAUTH_TIMEOUT", "") or "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_OAUTH_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_OAUTH_TIMEOUT_SECONDS


def _browser_plan() -> Dict[str, Any]:
    """Decide whether a browser can be opened, and explain the decision.

    ``BROWSER`` always wins. A print-only placeholder (``/bin/echo``) and a real browser both end in
    ``open_browser=False`` because the URL is printed anyway and an automatic launch cannot be
    trusted inside Termux/PRoot. On Linux without a display the flow is headless by default.
    """
    browser = str(os.environ.get("BROWSER", "") or "").strip()
    if browser:
        base = Path(browser).name.lower()
        if base in PRINT_ONLY_BROWSERS:
            return {
                "open_browser": False,
                "browser": None,
                "headless": True,
                "reason": (
                    f"BROWSER={browser} is a print-only placeholder. "
                    "The authorization URL is printed below; copy it into your device browser."
                ),
            }
        return {
            "open_browser": False,
            "browser": browser,
            "headless": False,
            "reason": (
                f"BROWSER={browser} is set. The authorization URL is printed below; "
                "open it in that browser."
            ),
        }
    termux = bool(os.environ.get("TERMUX_VERSION") or os.environ.get("PREFIX", "").startswith("/data/data/com.termux"))
    no_display = not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY")
    headless = bool(termux or (sys.platform.startswith("linux") and no_display))
    if headless:
        return {
            "open_browser": False,
            "browser": None,
            "headless": True,
            "reason": (
                "No graphical display or browser helper was detected (Termux/PRoot). "
                "The authorization URL is printed below; copy it into a browser."
            ),
        }
    return {
        "open_browser": True,
        "browser": None,
        "headless": False,
        "reason": "A browser opens automatically. The authorization URL is also printed below.",
    }


def _classify_oauth_error(exc: BaseException) -> Tuple[str, str]:
    """Name a failure precisely, so the operator gets one actionable line and not a traceback."""
    name = type(exc).__name__.lower()
    text = f"{type(exc).__name__}: {exc}".lower()
    if "wsgitimeout" in name or isinstance(exc, TimeoutError) or "timed out" in text:
        return (
            "timeout",
            "The Google callback did not arrive before the timeout. The flow was stopped and the "
            "stored token was not changed.",
        )
    if "accessdenied" in name or "access_denied" in text or "user denied" in text:
        return (
            "denied",
            "The Google consent screen was closed or access was denied. No token was stored.",
        )
    if "mismatchingstate" in name or ("state" in text and "mismatch" in text):
        return (
            "state",
            "The callback state did not match this login attempt. Start the login again and open "
            "only the URL printed by that attempt.",
        )
    if "invalid_client" in text or "invalid client" in text or "unauthorized_client" in text:
        return (
            "misconfiguration",
            "Google rejected the OAuth client. Check that client_secrets.json is a Desktop app "
            "client from the intended Google Cloud project.",
        )
    if "invalid_grant" in text:
        return (
            "expired_or_revoked",
            "Google rejected the stored authorization (invalid_grant). The refresh token expired or "
            "was revoked. Note: External OAuth apps in 'Testing' mode expire refresh tokens after "
            "7 days.",
        )
    if (
        isinstance(exc, TransportError)
        or "transport" in name
        or "connection" in text
        or "network" in text
        or "temporary failure" in text
        or "ssl" in name
    ):
        return (
            "network",
            "A network error stopped the Google request. Check the connection and start the login "
            "again. The stored token was not changed.",
        )
    return ("unknown", f"{type(exc).__name__}: {exc}")


class GoogleAuthManager:
    """Manages Google OAuth2 credentials and persistent token reuse."""

    def __init__(self, config: Config):
        self.config = config
        self.token_file = config.token_path
        self.client_secrets_file = config.client_secrets_path

    def _clean(self, exc: BaseException) -> str:
        return redact_secrets(exc, self.config.known_secrets())

    def get_credentials(self, allow_interactive: bool = True, persist_refresh: bool = True) -> Optional[Credentials]:
        """
        Retrieve valid Google credentials, reusing or refreshing existing token.json first.
        Never deletes or overwrites token.json or client_secrets.json on transient errors.
        """
        creds: Optional[Credentials] = None

        if self.token_file.exists():
            try:
                creds = Credentials.from_authorized_user_file(str(self.token_file), SCOPES)
            except Exception as exc:
                logger.warning("Failed to parse existing token file (%s)", self._clean(exc))
                print(
                    "[!] The stored token file could not be read and will not be used. "
                    "A new login is needed. The old file is kept."
                )
                creds = None

        if creds and creds.valid:
            return creds

        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                if persist_refresh:
                    self._save_token(creds)
                return creds
            except RefreshError as ref_exc:
                kind, message = _classify_oauth_error(ref_exc)
                logger.warning("OAuth token refresh rejected (%s)", self._clean(ref_exc))
                if kind == "expired_or_revoked":
                    print(
                        "\n[!] Stored Google OAuth refresh token expired or was revoked "
                        "(invalid_grant). The file is kept until a new login succeeds."
                    )
                    print(
                        "[i] Note: External OAuth apps in 'Testing' mode expire refresh tokens after "
                        "7 days. Publish the app or re-authorise when needed."
                    )
                elif kind == "network":
                    print(f"\n[i] {message}")
                    if not allow_interactive:
                        return None
                else:
                    print(f"\n[!] Google OAuth refresh failed: {message}")
                creds = None
            except (TransportError, OSError, TimeoutError) as exc:
                # Transient network failure during refresh -> do NOT force interactive overwrite if non-interactive
                kind, message = _classify_oauth_error(exc)
                logger.warning("Transient error refreshing Google OAuth token: %s", self._clean(exc))
                print(f"\n[i] {message}")
                if not allow_interactive:
                    return None
                creds = None
            except Exception as exc:
                kind, message = _classify_oauth_error(exc)
                logger.warning("Error refreshing Google OAuth token: %s", self._clean(exc))
                print(f"\n[!] Google OAuth refresh failed: {message}")
                if not allow_interactive:
                    return None
                creds = None

        if not allow_interactive:
            return None

        return self.authenticate_interactive()

    def authenticate_interactive(self) -> Optional[Credentials]:
        """Run the loopback OAuth flow without depending on a browser launch.

        Print first, then wait. If the browser helper or port 8080 is unavailable, retry on a free
        port with the URL printed again. A cancel, timeout or error returns ``None`` and leaves any
        existing token file untouched.
        """
        if not self.client_secrets_file.exists():
            print("\n[!] Google OAuth client_secrets.json not found at:")
            print(f"    {self.client_secrets_file}")
            print("\nTo configure Google Drive & Sheets access:")
            print("1. Open Google Cloud Console -> APIs & Services -> Credentials")
            print("2. Download your OAuth 2.0 Desktop Client JSON")
            print(f"3. Save it to: {self.client_secrets_file} (chmod 600)")
            return None

        try:
            flow = InstalledAppFlow.from_client_secrets_file(
                str(self.client_secrets_file),
                scopes=SCOPES,
            )
        except Exception as exc:
            kind, message = _classify_oauth_error(exc)
            print(f"\n[✗] Google OAuth configuration is not usable: {message}")
            print(f"    Check {self.client_secrets_file} (Desktop app client JSON, chmod 600).")
            logger.error("OAuth configuration error (%s): %s", kind, self._clean(exc))
            return None

        plan = _browser_plan()
        print("\nInitiating Google OAuth localhost authorization...")
        print(f"[i] {plan['reason']}")
        print("[i] No browser is required. The authorization URL appears below before the callback wait.")
        print("[i] Keep this terminal open until Google reports that the flow has completed.")

        timeout = _oauth_timeout()
        attempts = [
            (8080, bool(plan["open_browser"]), plan.get("browser")),
            (0, False, None),
        ]
        for index, (port, open_browser, browser) in enumerate(attempts):
            try:
                kwargs: Dict[str, Any] = {
                    "port": port,
                    "open_browser": open_browser,
                    "authorization_prompt_message": AUTHORIZATION_PROMPT,
                    "success_message": SUCCESS_MESSAGE,
                    "timeout_seconds": timeout,
                }
                if browser:
                    kwargs["browser"] = browser
                creds = flow.run_local_server(**kwargs)
                self._save_token(creds)
                print("[✓] Google OAuth token saved securely (0600).\n")
                return creds
            except KeyboardInterrupt:
                print("\n[!] OAuth login cancelled. The stored token was not changed.\n")
                return None
            except TimeoutError as exc:
                # TimeoutError subclasses OSError in Python 3; classify timeouts BEFORE
                # browser/port bind retries so google-auth-oauthlib 1.2.1 and 1.2.2+ both
                # report a clean callback timeout without retrying on port 0.
                kind, message = _classify_oauth_error(exc)
                print(f"\n[!] {message} Raise MUSICVAULT_OAUTH_TIMEOUT if you need more time.\n")
                logger.error("OAuth error (%s): %s", kind, self._clean(exc))
                return None
            except (webbrowser.Error, OSError) as exc:
                # A missing browser helper and an occupied port both arrive here. The first attempt
                # may have failed before it printed anything, so retry once on a free port with the
                # browser disabled and the URL printed.
                detail = self._clean(exc)
                logger.warning("OAuth browser/port failure on attempt %s: %s", index + 1, detail)
                if index + 1 < len(attempts):
                    print(
                        f"\n[i] Could not open a browser or use port {port} ({detail}). "
                        "Retrying on a free port with the URL printed."
                    )
                    continue
                print(
                    "\n[✗] Google OAuth could not start the loopback callback server. "
                    "Close the program that uses port 8080 and try again."
                )
                return None
            except Exception as exc:
                kind, message = _classify_oauth_error(exc)
                if kind == "denied":
                    print(f"\n[!] {message}\n")
                elif kind == "timeout":
                    print(f"\n[!] {message} Raise MUSICVAULT_OAUTH_TIMEOUT if you need more time.\n")
                elif kind == "expired_or_revoked":
                    print(f"\n[!] {message}\n")
                else:
                    print(f"\n[✗] Google OAuth flow failed ({kind}): {message}\n")
                logger.error("OAuth error (%s): %s", kind, self._clean(exc))
                return None
        return None

    def _save_token(self, creds: Credentials) -> None:
        """Save authorized token atomically with 0600 permissions."""
        ensure_secure_dir(self.token_file.parent)
        temp_file = self.token_file.with_suffix(".tmp")
        with temp_file.open("w", encoding="utf-8") as fh:
            fh.write(creds.to_json())
        try:
            os.chmod(temp_file, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        temp_file.replace(self.token_file)
        try:
            os.chmod(self.token_file, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
