import html
import logging
import secrets
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from game_box.core.base.auth import BaseAuth
from game_box.core.utils import read_json, write_json
from game_box.sources.xbox.helpers import HTTP_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)

OPENXBOX_CLIENT_ID = "388ea51c-0b25-4029-aae2-17df49d23905"
OPENXBOX_SCOPES = "Xboxlive.signin Xboxlive.offline_access"

LIVE_AUTH_URL = "https://login.live.com/oauth20_authorize.srf"
LIVE_TOKEN_URL = "https://login.live.com/oauth20_token.srf"
XBOX_USER_AUTH_URL = "https://user.auth.xboxlive.com/user/authenticate"
XSTS_AUTH_URL = "https://xsts.auth.xboxlive.com/xsts/authorize"
XBOX_RELYING_PARTY = "http://xboxlive.com"

_TOKEN_EXPIRY_BUFFER_SECONDS = 300


class _ReusableHTTPServer(HTTPServer):
    """HTTPServer subclass allowing immediate local port reuse across auth retries."""

    allow_reuse_address = True


def _parse_utc_timestamp(value: str) -> float | None:
    """Parse an ISO-8601 UTC timestamp string into Unix epoch seconds."""
    cleaned = str(value or "").strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _extract_code_from_input(raw_input: str, expected_state: str) -> str | None:
    """Extract an OAuth authorization code from a redirect URL or raw code string."""
    cleaned = str(raw_input or "").strip()
    if not cleaned:
        return None
    if "://" in cleaned or "?" in cleaned or "code=" in cleaned:
        parsed = urlsplit(cleaned if "://" in cleaned else f"http://localhost/?{cleaned.lstrip('?')}")
        params = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
        if "error" in params:
            logger.error(f"Xbox OAuth error returned in URL: {params.get('error')}")
            return None
        state = params.get("state")
        if state and expected_state and state != expected_state:
            logger.warning("Xbox OAuth redirect state mismatch; ignoring input.")
            return None
        return params.get("code") or None
    return cleaned


class XboxAuth(BaseAuth):
    """AuthProvider for Xbox Live using OpenXbox OAuth + User Token + XSTS exchange."""

    def __init__(
        self,
        token_path: str | Path | None = None,
        client_id: str | None = None,
        redirect_port: int = 8080,
        callback_timeout_seconds: float = 300.0,
    ) -> None:
        self.token_path: Path | None = Path(token_path) if token_path else None
        self.client_id: str = str(client_id or OPENXBOX_CLIENT_ID).strip() or OPENXBOX_CLIENT_ID
        self.redirect_port: int = int(redirect_port)
        self.callback_timeout_seconds: float = float(callback_timeout_seconds)
        self.session: requests.Session = requests.Session()
        self.token_data: dict[str, Any] = self._load_tokens()

    @property
    def xuid(self) -> str:
        """Return the authenticated Xbox user ID (XUID) if available."""
        return str(self.token_data.get("xuid") or "")

    @property
    def gamertag(self) -> str:
        """Return the authenticated Xbox gamertag if available."""
        return str(self.token_data.get("gamertag") or "")

    def is_authorized(self) -> bool:
        """Return True when cached XSTS token, UHS, and XUID are present and unexpired."""
        self.token_data = self._load_tokens()
        if not self.token_data:
            return False

        uhs = str(self.token_data.get("uhs") or "").strip()
        xuid = str(self.token_data.get("xuid") or "").strip()
        xsts = self.token_data.get("xsts") or {}
        xsts_token = str(xsts.get("token") or "").strip()
        if not (uhs and xuid and xsts_token):
            return False

        now_ts = datetime.now(UTC).timestamp()
        expiry_ts = _parse_utc_timestamp(str(xsts.get("not_after") or ""))
        if expiry_ts is not None:
            return now_ts < (expiry_ts - _TOKEN_EXPIRY_BUFFER_SECONDS)

        obtained_at = float(xsts.get("obtained_at") or 0.0)
        return bool(obtained_at and now_ts < (obtained_at + 3600 - _TOKEN_EXPIRY_BUFFER_SECONDS))

    def refresh(self) -> bool:
        """Silently refresh XSTS (and MSA tokens via refresh_token if expired)."""
        self.token_data = self._load_tokens()
        if not self.token_data:
            return False

        msa = dict(self.token_data.get("msa") or {})
        msa_access = str(msa.get("access_token") or "").strip()
        refresh_token = str(msa.get("refresh_token") or "").strip()
        obtained_at = float(msa.get("obtained_at") or 0.0)
        expires_in = float(msa.get("expires_in") or 0.0)
        now_ts = datetime.now(UTC).timestamp()

        if (
            msa_access
            and obtained_at
            and expires_in
            and now_ts < (obtained_at + expires_in - 120)
            and self._exchange_xbl_and_xsts(msa)
        ):
            return True

        if not refresh_token:
            logger.warning("Xbox refresh token is missing; interactive login required.")
            return False

        new_msa = self._refresh_msa_token(refresh_token)
        if not new_msa:
            return False

        return self._exchange_xbl_and_xsts(new_msa)

    def get_session(self) -> requests.Session:
        """Return the HTTP session after ensuring tokens are valid or refreshed."""
        if not self.is_authorized():
            self.refresh()
        return self.session

    def login(self, prompt_func: Callable[[str], str]) -> bool:
        """Run interactive localhost OAuth sign-in with manual redirect URL fallback."""
        expected_state = secrets.token_urlsafe(16)
        captured: dict[str, Any] = {}
        callback_event = threading.Event()
        stop_event = threading.Event()

        server, bound_port = self._start_callback_server(
            expected_state=expected_state,
            captured=captured,
            callback_event=callback_event,
            stop_event=stop_event,
        )
        redirect_uri = f"http://localhost:{bound_port}/auth/callback"
        authorize_url = self._build_authorize_url(redirect_uri=redirect_uri, state=expected_state)

        try:
            prompt_msg = (
                f"Open this URL in your browser to sign in to Xbox Live:\n\n{authorize_url}\n\n"
                "After the browser displays 'Xbox authorization received!', press Enter/Submit "
                "(or paste the callback URL/code if localhost redirect did not complete):"
            )
            user_input = str(prompt_func(prompt_msg) or "").strip()

            code = _extract_code_from_input(user_input, expected_state)
            if not code:
                if not callback_event.is_set() and server is not None:
                    callback_event.wait(timeout=self.callback_timeout_seconds)
                if "error" in captured:
                    logger.error(f"Xbox OAuth callback error: {captured['error']} ({captured.get('description', '')})")
                    return False
                code = str(captured.get("code") or "").strip() or None

            if not code:
                logger.error("Xbox sign-in did not yield an authorization code.")
                return False

            msa_payload = self._exchange_authorization_code(code, redirect_uri=redirect_uri)
            if not msa_payload:
                return False

            return self._exchange_xbl_and_xsts(msa_payload)
        finally:
            stop_event.set()
            if server is not None:
                server.server_close()

    def get_auth_headers(self, contract_version: str = "2") -> dict[str, str]:
        """Return standard XBL3.0 authorization headers after ensuring valid credentials."""
        if not self.is_authorized() and not self.refresh():
            return {}

        uhs = str(self.token_data.get("uhs") or "")
        xsts_token = str((self.token_data.get("xsts") or {}).get("token") or "")
        if not (uhs and xsts_token):
            return {}

        return {
            "Authorization": f"XBL3.0 x={uhs};{xsts_token}",
            "x-xbl-contract-version": contract_version,
            "Accept": "application/json",
            "Accept-Language": "en-US",
        }

    # -- Private Helpers --

    def _load_tokens(self) -> dict[str, Any]:
        """Load persisted Xbox OAuth/XSTS tokens from token_path when available."""
        if not self.token_path or not self.token_path.is_file():
            return self.token_data if hasattr(self, "token_data") and not self.token_path else {}
        data = read_json(self.token_path, default={})
        return data if isinstance(data, dict) else {}

    def _save_tokens(self, payload: dict[str, Any]) -> None:
        """Persist updated Xbox token state atomically to token_path."""
        self.token_data = payload
        if self.token_path:
            write_json(self.token_path, payload, indent=2)

    def _build_authorize_url(self, *, redirect_uri: str, state: str) -> str:
        """Construct the Microsoft Live OAuth authorization URL."""
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "approval_prompt": "auto",
            "scope": OPENXBOX_SCOPES,
            "redirect_uri": redirect_uri,
            "state": state,
        }
        return f"{LIVE_AUTH_URL}?{urlencode(params)}"

    def _start_callback_server(
        self,
        *,
        expected_state: str,
        captured: dict[str, Any],
        callback_event: threading.Event,
        stop_event: threading.Event,
    ) -> tuple[_ReusableHTTPServer | None, int]:
        """Bind a local HTTP callback listener in a daemon thread when available."""

        class _CallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                if parsed.path != "/auth/callback":
                    self.send_response(204)
                    self.end_headers()
                    return

                params = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
                if "error" in params:
                    escaped_error = html.escape(params.get("error", ""), quote=True)
                    escaped_description = html.escape(params.get("error_description", ""), quote=True)
                    html_body = (
                        "<html><body><h2>Xbox authorization failed</h2>"
                        f"<p>{escaped_error}: {escaped_description}</p>"
                        "</body></html>"
                    )
                    captured["error"] = params.get("error")
                    captured["description"] = params.get("error_description", "")
                    callback_event.set()
                elif params.get("state") != expected_state:
                    html_body = (
                        "<html><body><h2>Xbox authorization ignored</h2>"
                        "<p>State mismatch from an older login tab. Please use the latest login URL.</p>"
                        "</body></html>"
                    )
                elif "code" not in params:
                    html_body = "<html><body><h2>Missing authorization code</h2></body></html>"
                    captured["error"] = "missing_code"
                    captured["description"] = "No authorization code returned on callback."
                    callback_event.set()
                else:
                    html_body = (
                        "<html><body><h2>Xbox authorization received!</h2>"
                        "<p>You can close this window and return to GameBox.</p></body></html>"
                    )
                    captured["code"] = params["code"]
                    callback_event.set()

                body = html_body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        try:
            server = _ReusableHTTPServer(("127.0.0.1", self.redirect_port), _CallbackHandler)
            server.timeout = 0.5
        except OSError as e:
            logger.warning(f"Could not bind Xbox OAuth callback port {self.redirect_port}: {e}")
            return None, self.redirect_port

        bound_port = int(server.server_address[1])

        def _serve_until_done() -> None:
            while not stop_event.is_set() and not callback_event.is_set():
                try:
                    server.handle_request()
                except OSError:
                    break

        threading.Thread(target=_serve_until_done, daemon=True).start()
        return server, bound_port

    def _post_live_token_request(self, form_data: dict[str, str]) -> dict[str, Any] | None:
        """Exchange an authorization code or refresh token at login.live.com."""
        try:
            resp = self.session.post(LIVE_TOKEN_URL, data=form_data, timeout=HTTP_TIMEOUT_SECONDS)
            if not resp.ok:
                logger.error(f"Live OAuth token request failed ({resp.status_code}): {resp.text[:250]}")
                return None
            payload = resp.json()
        except Exception as e:
            logger.error(f"Live OAuth token request error: {e}")
            return None

        access_token = str(payload.get("access_token") or "").strip()
        if not access_token:
            logger.error("Live OAuth response missing access_token.")
            return None

        return {
            "access_token": access_token,
            "refresh_token": str(payload.get("refresh_token") or form_data.get("refresh_token") or "").strip(),
            "expires_in": int(payload.get("expires_in") or 3600),
            "obtained_at": datetime.now(UTC).timestamp(),
        }

    def _exchange_authorization_code(self, code: str, *, redirect_uri: str) -> dict[str, Any] | None:
        """Trade an interactive OAuth authorization code for MSA access + refresh tokens."""
        return self._post_live_token_request(
            {
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "code": code,
                "scope": OPENXBOX_SCOPES,
                "redirect_uri": redirect_uri,
            }
        )

    def _refresh_msa_token(self, refresh_token: str) -> dict[str, Any] | None:
        """Refresh MSA tokens silently using a persisted OAuth refresh_token."""
        return self._post_live_token_request(
            {
                "grant_type": "refresh_token",
                "client_id": self.client_id,
                "refresh_token": refresh_token,
                "scope": OPENXBOX_SCOPES,
            }
        )

    def _authenticate_xbox_user(self, msa_access_token: str) -> str | None:
        """Exchange an MSA access token for an Xbox Live User Token."""
        for prefix in ("d=", "t=", ""):
            body = {
                "Properties": {
                    "AuthMethod": "RPS",
                    "SiteName": "user.auth.xboxlive.com",
                    "RpsTicket": f"{prefix}{msa_access_token}",
                },
                "RelyingParty": "http://auth.xboxlive.com",
                "TokenType": "JWT",
            }
            try:
                resp = self.session.post(
                    XBOX_USER_AUTH_URL,
                    json=body,
                    headers={"Accept": "application/json", "x-xbl-contract-version": "1"},
                    timeout=HTTP_TIMEOUT_SECONDS,
                )
            except Exception as e:
                logger.warning(f"Xbox user auth error (prefix={prefix!r}): {e}")
                continue
            if resp.ok:
                token = str(resp.json().get("Token") or "").strip()
                if token:
                    return token
            logger.debug(f"Xbox user auth attempt failed (prefix={prefix!r}, status={resp.status_code})")

        logger.error("Xbox Live user authentication failed across all RpsTicket prefixes.")
        return None

    def _authorize_xsts(self, user_token: str, relying_party: str = XBOX_RELYING_PARTY) -> dict[str, Any] | None:
        """Exchange an Xbox User Token for an XSTS token scoped to relying_party."""
        body = {
            "Properties": {
                "SandboxId": "RETAIL",
                "UserTokens": [user_token],
            },
            "RelyingParty": relying_party,
            "TokenType": "JWT",
        }
        try:
            resp = self.session.post(
                XSTS_AUTH_URL,
                json=body,
                headers={"Accept": "application/json", "x-xbl-contract-version": "1"},
                timeout=HTTP_TIMEOUT_SECONDS,
            )
            if not resp.ok:
                logger.error(f"XSTS authorization failed ({resp.status_code}) for {relying_party}: {resp.text[:250]}")
                return None
            return resp.json()
        except Exception as e:
            logger.error(f"XSTS authorization error for {relying_party}: {e}")
            return None

    def _exchange_xbl_and_xsts(self, msa_block: dict[str, Any]) -> bool:
        """Complete User Token + XSTS exchange from an MSA block and persist cache."""
        user_token = self._authenticate_xbox_user(str(msa_block.get("access_token") or ""))
        if not user_token:
            return False

        xsts_resp = self._authorize_xsts(user_token, XBOX_RELYING_PARTY)
        if not xsts_resp:
            return False

        xsts_token = str(xsts_resp.get("Token") or "").strip()
        xui_list = (xsts_resp.get("DisplayClaims") or {}).get("xui") or []
        claims = xui_list[0] if xui_list and isinstance(xui_list[0], dict) else {}
        uhs = str(claims.get("uhs") or "").strip()
        xuid = str(claims.get("xid") or "").strip()
        gamertag = str(claims.get("gtg") or "").strip()

        if not (xsts_token and uhs and xuid):
            logger.error("XSTS response missing required token or identity claims (uhs/xid).")
            return False

        payload: dict[str, Any] = {
            "client_id": self.client_id,
            "gamertag": gamertag,
            "xuid": xuid,
            "uhs": uhs,
            "msa": msa_block,
            "xsts": {
                "token": xsts_token,
                "not_after": str(xsts_resp.get("NotAfter") or ""),
                "obtained_at": datetime.now(UTC).timestamp(),
            },
        }
        self._save_tokens(payload)
        return True
