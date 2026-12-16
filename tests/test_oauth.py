import base64
import json
import urllib.request
from pathlib import Path

from codex_mgr.oauth import (
    OAuthCallbackServer,
    create_pkce_request,
    decode_jwt_exp,
    exchange_code_for_tokens,
    extract_account_id_from_jwt,
    refresh_oauth_tokens,
    save_codex_auth_files,
)


def _make_jwt(payload: dict) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{hdr}.{body}.sig"


def test_pkce_url_and_callback_server():
    pkce = create_pkce_request(port=1455)
    assert "client_id=app_EMoamEEZ73f0CkXaXp7hrann" in pkce.authorize_url
    assert pkce.code_challenge in pkce.authorize_url
    assert pkce.state in pkce.authorize_url

    with OAuthCallbackServer(expected_state=pkce.state, port=0) as srv:
        url = f"http://127.0.0.1:{srv.port}/auth/callback?code=abc123&state={pkce.state}"
        with urllib.request.urlopen(url, timeout=3) as resp:
            assert resp.status == 200
        assert srv.wait_for_code(timeout=2.0) == "abc123"


def test_exchange_refresh_and_save_auth_files(tmp_path: Path):
    acc_dir = tmp_path / "acc01"
    (acc_dir / "codex_home").mkdir(parents=True)
    fake_tok = _make_jwt({"exp": 1893456000})
    fake_id_tok = _make_jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct_from_jwt"}})

    def fake_post(url, data, proxy_url, timeout):
        assert proxy_url == "http://u:p@1.2.3.4:8080"
        if data["grant_type"] == "authorization_code":
            return 200, {
                "id_token": fake_id_tok,
                "access_token": fake_tok,
                "refresh_token": "ref_tok_1",
            }
        assert data["grant_type"] == "refresh_token"
        assert data["refresh_token"] == "ref_tok_1"
        return 200, {
            "id_token": fake_id_tok,
            "access_token": fake_tok,
            "refresh_token": "ref_tok_2",
        }

    tokens = exchange_code_for_tokens("code1", "verifier1", "http://u:p@1.2.3.4:8080", http_post=fake_post)
    assert decode_jwt_exp(tokens["access_token"]).year == 2030
    assert extract_account_id_from_jwt(fake_id_tok) == "acct_from_jwt"
    assert tokens["account_id"] == "acct_from_jwt"

    refreshed = refresh_oauth_tokens("ref_tok_1", "http://u:p@1.2.3.4:8080", http_post=fake_post)
    assert refreshed["refresh_token"] == "ref_tok_2"

    auth_file = save_codex_auth_files(acc_dir, refreshed)
    saved = json.loads(auth_file.read_text())
    assert saved["tokens"]["refresh_token"] == "ref_tok_2"
    assert saved["tokens"]["account_id"] == "acct_from_jwt"
    assert (acc_dir / "codex_home" / "auth.json").exists()
    assert json.loads((acc_dir / "codex_home" / "auth.json").read_text()) == saved
