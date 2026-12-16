from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

OPENAI_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
OPENAI_AUTHORIZE_URL = "https://auth.openai.com/oauth/authorize"
OPENAI_TOKEN_URL = "https://auth.openai.com/oauth/token"
OPENAI_SCOPE = "openid profile email offline_access"

HttpPostFn = Callable[[str, dict[str, Any], str, float], tuple[int, dict[str, Any]]]


class OAuthError(RuntimeError):
    """Error raised during OAuth2 PKCE exchange or refresh."""


@dataclass(frozen=True)
class PKCEPair:
    code_verifier: str
    code_challenge: str
    state: str
    authorize_url: str
    redirect_uri: str


def _b64url_nopad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def create_pkce_request(port: int = 1455) -> PKCEPair:
    code_verifier = _b64url_nopad(secrets.token_bytes(32))
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = _b64url_nopad(digest)
    state = secrets.token_urlsafe(24)
    redirect_uri = f"http://localhost:{port}/auth/callback"
    params = {
        "response_type": "code",
        "client_id": OPENAI_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "scope": OPENAI_SCOPE,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
        "state": state,
        "originator": "codex_cli_rs",
    }
    authorize_url = f"{OPENAI_AUTHORIZE_URL}?{urlencode(params)}"
    return PKCEPair(
        code_verifier=code_verifier,
        code_challenge=code_challenge,
        state=state,
        authorize_url=authorize_url,
        redirect_uri=redirect_uri,
    )


class OAuthCallbackServer:
    def __init__(self, expected_state: str, port: int = 1455, host: str = "127.0.0.1") -> None:
        self.expected_state = expected_state
        self.host = host
        self._requested_port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._event = threading.Event()
        self._code: str | None = None
        self.error: str | None = None

    @property
    def port(self) -> int:
        if self._server is None:
            return self._requested_port
        return int(self._server.server_address[1])

    def start(self) -> "OAuthCallbackServer":
        parent = self

        class CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path != "/auth/callback":
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"Not found")
                    return

                qs = parse_qs(parsed.query)
                err = (qs.get("error") or [None])[0]
                code = (qs.get("code") or [None])[0]
                state = (qs.get("state") or [None])[0]

                if err:
                    parent.error = f"{err}: {(qs.get('error_description') or [''])[0]}"
                    parent._event.set()
                    self.send_response(400)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(b"<html><body><h3>OAuth error received.</h3></body></html>")
                    return

                if not code or state != parent.expected_state:
                    parent.error = "state_mismatch_or_missing_code"
                    self.send_response(400)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(b"<html><body><h3>Invalid OAuth state.</h3></body></html>")
                    return

                parent._code = code
                parent._event.set()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    "<html><body><h3>Codex OAuth завершён, вкладку можно закрыть.</h3></body></html>".encode("utf-8")
                )

        self._server = ThreadingHTTPServer((self.host, self._requested_port), CallbackHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def wait_for_code(self, timeout: float = 180.0) -> str | None:
        self._event.wait(timeout=timeout)
        return self._code

    def __enter__(self) -> "OAuthCallbackServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def _default_http_post(url: str, data: dict[str, Any], proxy_url: str, timeout: float) -> tuple[int, dict[str, Any]]:
    if not proxy_url or not proxy_url.strip():
        raise ValueError("Proxy URL is required for OAuth requests (fail-closed)")
    with httpx.Client(proxy=proxy_url, trust_env=False, timeout=timeout) as client:
        resp = client.post(
            url,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        )
        try:
            body = resp.json()
            if not isinstance(body, dict):
                body = {}
        except Exception:
            body = {"raw_text": resp.text[:300]}
        return int(resp.status_code), body


def decode_jwt_payload(token: str | None) -> dict[str, Any] | None:
    if not token or token.count(".") < 2:
        return None
    try:
        payload_b64 = token.split(".")[1]
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def decode_jwt_exp(access_token: str | None) -> datetime | None:
    payload = decode_jwt_payload(access_token)
    if not payload or "exp" not in payload:
        return None
    try:
        return datetime.fromtimestamp(int(payload["exp"]), tz=timezone.utc)
    except Exception:
        return None


def extract_account_id_from_jwt(token: str | None) -> str | None:
    payload = decode_jwt_payload(token)
    if not payload:
        return None
    auth_claim = payload.get("https://api.openai.com/auth")
    if isinstance(auth_claim, dict):
        acc_id = auth_claim.get("chatgpt_account_id")
        if acc_id:
            return str(acc_id)
    if payload.get("chatgpt_account_id"):
        return str(payload["chatgpt_account_id"])
    return None


def _enrich_tokens(body: dict[str, Any]) -> dict[str, Any]:
    tokens = dict(body)
    if not tokens.get("account_id"):
        acc_id = extract_account_id_from_jwt(tokens.get("id_token")) or extract_account_id_from_jwt(
            tokens.get("access_token")
        )
        if acc_id:
            tokens["account_id"] = acc_id
    return tokens


def exchange_code_for_tokens(
    code: str,
    code_verifier: str,
    proxy_url: str,
    redirect_uri: str = "http://localhost:1455/auth/callback",
    http_post: HttpPostFn | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    if not proxy_url or not proxy_url.strip():
        raise ValueError("Proxy URL is required for token exchange (fail-closed)")
    poster = http_post or _default_http_post
    payload = {
        "grant_type": "authorization_code",
        "client_id": OPENAI_CLIENT_ID,
        "code": code,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
    }
    status, body = poster(OPENAI_TOKEN_URL, payload, proxy_url, timeout)
    if status != 200 or not body.get("access_token"):
        err = body.get("error_description") or body.get("error") or f"http_{status}"
        raise OAuthError(f"OAuth token exchange failed ({status}): {err}")
    return _enrich_tokens(body)


def refresh_oauth_tokens(
    refresh_token: str,
    proxy_url: str,
    http_post: HttpPostFn | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    if not proxy_url or not proxy_url.strip():
        raise ValueError("Proxy URL is required for token refresh (fail-closed)")
    poster = http_post or _default_http_post
    payload = {
        "grant_type": "refresh_token",
        "client_id": OPENAI_CLIENT_ID,
        "refresh_token": refresh_token,
        "scope": OPENAI_SCOPE,
    }
    status, body = poster(OPENAI_TOKEN_URL, payload, proxy_url, timeout)
    if status != 200 or not body.get("access_token"):
        err = body.get("error_description") or body.get("error") or f"http_{status}"
        raise OAuthError(f"OAuth token refresh failed ({status}): {err}")
    if not body.get("refresh_token"):
        body["refresh_token"] = refresh_token
    return _enrich_tokens(body)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def save_codex_auth_files(account_dir: Path, tokens: dict[str, Any]) -> Path:
    account_dir = Path(account_dir)
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": tokens.get("id_token"),
            "access_token": tokens.get("access_token"),
            "refresh_token": tokens.get("refresh_token"),
            "account_id": tokens.get("account_id")
            or extract_account_id_from_jwt(tokens.get("id_token"))
            or extract_account_id_from_jwt(tokens.get("access_token")),
        },
        "last_refresh": now_iso,
    }
    auth_file = account_dir / "codex_auth.json"
    codex_home_auth = account_dir / "codex_home" / "auth.json"
    _atomic_write_json(auth_file, payload)
    _atomic_write_json(codex_home_auth, payload)
    return auth_file


def load_codex_auth_file(account_dir: Path) -> dict[str, Any] | None:
    auth_file = Path(account_dir) / "codex_auth.json"
    if not auth_file.exists():
        return None
    data = json.loads(auth_file.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None
