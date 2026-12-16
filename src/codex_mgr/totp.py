from __future__ import annotations

import io
import os
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import pyotp
import qrcode


def extract_secret(raw: str) -> str:
    value = raw.strip()
    if not value:
        raise ValueError("Empty TOTP secret or otpauth URI")

    if value.lower().startswith("otpauth://"):
        parsed = urlparse(value)
        params = parse_qs(parsed.query)
        secrets = params.get("secret")
        if not secrets or not secrets[0].strip():
            raise ValueError("otpauth URI does not contain a 'secret' parameter")
        value = secrets[0]

    cleaned = re.sub(r"[\s\-]+", "", value).upper()
    if not cleaned:
        raise ValueError("Normalized TOTP secret is empty")
    return cleaned


def generate_code(secret_or_uri: str, *, now: float | None = None) -> tuple[str, int]:
    secret = extract_secret(secret_or_uri)
    totp = pyotp.TOTP(secret)
    ts = time.time() if now is None else now
    code = totp.at(int(ts))
    interval = totp.interval
    remaining = interval - (int(ts) % interval)
    return code, remaining


def build_otpauth_uri(secret: str, email: str, issuer: str = "OpenAI") -> str:
    cleaned = extract_secret(secret)
    label = quote(f"{issuer}:{email}", safe=":")
    return f"otpauth://totp/{label}?secret={cleaned}&issuer={quote(issuer)}"


def render_qr_ascii(uri: str) -> str:
    qr = qrcode.QRCode(border=1)
    qr.add_data(uri)
    qr.make(fit=True)
    buf = io.StringIO()
    qr.print_ascii(out=buf, invert=True)
    return buf.getvalue()


def save_qr_png(uri: str, dest: Path) -> Path:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    img = qrcode.make(uri)
    tmp_path = dest.with_suffix(dest.suffix + ".tmp")
    img.save(str(tmp_path))
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, dest)
    os.chmod(dest, 0o600)
    return dest
