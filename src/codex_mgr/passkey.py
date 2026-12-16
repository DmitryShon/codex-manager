from __future__ import annotations

import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_AUTHENTICATOR_OPTIONS: dict[str, Any] = {
    "protocol": "ctap2",
    "transport": "internal",
    "hasResidentKey": True,
    "hasUserVerification": True,
    "isUserVerified": True,
    "automaticPresenceSimulation": True,
}


def passkey_file(account_path: Path) -> Path:
    return Path(account_path) / "passkey.json"


def has_passkey(account_path: Path) -> bool:
    bundle = load_passkey_bundle(account_path)
    return bool(bundle and bundle.get("credentials"))


def load_passkey_bundle(account_path: Path) -> dict[str, Any] | None:
    path = passkey_file(account_path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("credentials"), list):
            return data
    except Exception:
        return None
    return None


def save_passkey_bundle(
    account_path: Path,
    credentials: list[dict[str, Any]],
    *,
    options: dict[str, Any] | None = None,
) -> Path:
    dest = passkey_file(account_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "authenticator_options": dict(options or DEFAULT_AUTHENTICATOR_OPTIONS),
        "credentials": credentials,
    }
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)
    os.chmod(dest, 0o600)
    return dest


def sanitize_credentials_summary(credentials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return secret-free metadata about credentials (never includes privateKey)."""
    out: list[dict[str, Any]] = []
    for cred in credentials:
        cid = str(cred.get("credentialId") or "")
        out.append(
            {
                "credential_id_prefix": cid[:12] + ("..." if len(cid) > 12 else ""),
                "rp_id": cred.get("rpId"),
                "is_resident_key": bool(cred.get("isResidentCredential", cred.get("isResidentKey"))),
                "sign_count": cred.get("signCount", 0),
                "user_name": cred.get("userName"),
            }
        )
    return out


def attach_virtual_authenticator(
    page: Any,
    bundle: dict[str, Any] | None = None,
) -> tuple[Any, str]:
    """Attach a CDP WebAuthn virtual authenticator to `page` and preload stored credentials."""
    ctx = getattr(page, "context", None)
    if ctx is None or not hasattr(ctx, "new_cdp_session"):
        raise RuntimeError("Playwright page context does not support CDP sessions for WebAuthn.")

    try:
        if hasattr(page, "bring_to_front"):
            page.bring_to_front()
    except Exception:
        pass

    cdp = ctx.new_cdp_session(page)
    try:
        cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
    except Exception:
        pass
    cdp.send("WebAuthn.enable", {"enableUI": False})
    opts = dict(DEFAULT_AUTHENTICATOR_OPTIONS)
    if bundle and isinstance(bundle.get("authenticator_options"), dict):
        opts.update(bundle["authenticator_options"])
    opts["isUserVerified"] = True
    opts["automaticPresenceSimulation"] = True

    res = cdp.send("WebAuthn.addVirtualAuthenticator", {"options": opts})
    auth_id = str(res["authenticatorId"])

    if bundle and isinstance(bundle.get("credentials"), list):
        for cred in bundle["credentials"]:
            if not isinstance(cred, dict):
                continue
            if not cred.get("credentialId") or not cred.get("privateKey"):
                continue
            cdp.send(
                "WebAuthn.addCredential",
                {
                    "authenticatorId": auth_id,
                    "credential": cred,
                },
            )
    return cdp, auth_id


def export_credentials(cdp: Any, authenticator_id: str) -> list[dict[str, Any]]:
    res = cdp.send("WebAuthn.getCredentials", {"authenticatorId": authenticator_id})
    creds = res.get("credentials") if isinstance(res, dict) else None
    return list(creds) if isinstance(creds, list) else []


def detach_virtual_authenticator(cdp: Any | None, authenticator_id: str | None) -> None:
    if cdp is None:
        return
    try:
        if authenticator_id:
            cdp.send("WebAuthn.removeVirtualAuthenticator", {"authenticatorId": authenticator_id})
    except Exception:
        pass
    try:
        cdp.detach()
    except Exception:
        pass


@contextmanager
def virtual_passkey_context(page: Any, account_path: Path | None) -> Iterator[bool]:
    """If account_path has a saved passkey.json, attach a CDP virtual authenticator for this flow.

    Yields True if a passkey was attached, False otherwise. Persists updated signCount on exit.
    """
    if account_path is None:
        yield False
        return
    bundle = load_passkey_bundle(account_path)
    if not bundle or not bundle.get("credentials"):
        yield False
        return

    cdp = None
    auth_id: str | None = None
    try:
        cdp, auth_id = attach_virtual_authenticator(page, bundle)
    except Exception:
        yield False
        return

    try:
        yield True
    finally:
        try:
            updated = export_credentials(cdp, auth_id)
            if updated:
                save_passkey_bundle(
                    account_path,
                    updated,
                    options=bundle.get("authenticator_options"),
                )
        except Exception:
            pass
        detach_virtual_authenticator(cdp, auth_id)
