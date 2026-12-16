from pathlib import Path
import pytest
from codex_mgr.totp import (
    extract_secret,
    generate_code,
    build_otpauth_uri,
    render_qr_ascii,
    save_qr_png,
)


def test_extract_secret_from_base32_and_uri(tmp_path: Path):
    raw_secret = "JBSWY3DPEHPK3PXP"
    assert extract_secret("jbsw y3dp ehpk 3pxp") == raw_secret
    assert extract_secret("jbsw-y3dp-ehpk-3pxp") == raw_secret
    uri = f"otpauth://totp/OpenAI:user%40example.com?secret={raw_secret}&issuer=OpenAI"
    assert extract_secret(uri) == raw_secret

    code, rem = generate_code(uri)
    assert len(code) == 6 and code.isdigit()
    assert 1 <= rem <= 30

    built = build_otpauth_uri(raw_secret, "user@example.com")
    assert raw_secret in built and "OpenAI" in built
    assert len(render_qr_ascii(built)) > 20

    png = save_qr_png(built, tmp_path / "qr.png")
    assert png.exists() and png.stat().st_size > 100

    with pytest.raises(ValueError):
        extract_secret("otpauth://totp/OpenAI:u?issuer=OpenAI")
