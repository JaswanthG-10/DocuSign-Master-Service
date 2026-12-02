"""Tests for scripts/preflight.py using tmp_path and monkeypatch (no network)."""

from __future__ import annotations

import builtins
import sys
import types
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from scripts import preflight


def _generate_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def _write_gitignore(root: Path, content: str = ".env\nkeys/\n*.pem\n") -> None:
    (root / ".gitignore").write_text(content, encoding="utf-8")


def _patch_env_ok(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setattr(preflight, "ROOT", root)
    monkeypatch.setattr(sys, "version_info", types.SimpleNamespace(major=3, minor=12))
    # Clear process env vars that might leak from outside
    for var in (
        "DOCUSIGN_INTEGRATION_KEY",
        "DOCUSIGN_USER_ID",
        "DOCUSIGN_PRIVATE_KEY",
        "DOCUSIGN_PRIVATE_KEY_PATH",
        "DOCUSIGN_AUTH_SERVER",
        "HMAC_SECRET_KEY_CORE",
        "HMAC_SECRET_KEY_ENGINEER",
        "MINIO_ACCESS_KEY",
        "MINIO_SECRET_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    # Ensure `import minio` succeeds even on Windows hosts blocking pycryptodome DLLs
    real_import = builtins.__import__

    def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "minio":
            return types.ModuleType("minio")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _safe_import)


def test_preflight_all_ok_with_generated_rsa_key_and_no_secret_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Valid .env + RSA key passes with exit 0, prints consent URL, and leaks no secrets."""
    _patch_env_ok(monkeypatch, tmp_path)
    _write_gitignore(tmp_path)

    keys_dir = tmp_path / "keys"
    keys_dir.mkdir()
    pem = _generate_pem()
    (keys_dir / "docusign_private.pem").write_text(pem, encoding="utf-8")

    core_secret = "a" * 64
    eng_secret = "b" * 64
    minio_access = "super-secret-minio-access"
    minio_secret = "super-secret-minio-secret"
    integ_guid = "11111111-2222-3333-4444-555555555555"
    user_guid = "66666666-7777-8888-9999-000000000000"

    (tmp_path / ".env").write_text(
        "\n".join(
            [
                f"DOCUSIGN_INTEGRATION_KEY={integ_guid}",
                f"DOCUSIGN_USER_ID={user_guid}",
                "DOCUSIGN_PRIVATE_KEY_PATH=./keys/docusign_private.pem",
                "DOCUSIGN_AUTH_SERVER=account-d.docusign.com",
                f"HMAC_SECRET_KEY_CORE={core_secret}",
                f"HMAC_SECRET_KEY_ENGINEER={eng_secret}",
                f"MINIO_ACCESS_KEY={minio_access}",
                f"MINIO_SECRET_KEY={minio_secret}",
            ]
        ),
        encoding="utf-8",
    )

    rc = preflight.main()
    out = capsys.readouterr().out

    assert rc == 0
    assert "RESULT: ready. Next: python scripts/smoke_phase2.py" in out
    assert f"client_id={integ_guid}" in out
    assert "https://www.docusign.com" in out
    for secret_val in (core_secret, eng_secret, minio_access, minio_secret, "BEGIN PRIVATE KEY"):
        assert secret_val not in out


def test_preflight_flags_placeholders_bad_guid_and_omits_consent_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Placeholders and non-GUID integration/user IDs are flagged; consent URL is omitted."""
    _patch_env_ok(monkeypatch, tmp_path)
    _write_gitignore(tmp_path)

    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "DOCUSIGN_INTEGRATION_KEY=not-a-valid-guid",
                "DOCUSIGN_USER_ID=also-not-a-guid",
                "DOCUSIGN_PRIVATE_KEY_PATH=./keys/missing.pem",
                "DOCUSIGN_AUTH_SERVER=account.docusign.com",
                "HMAC_SECRET_KEY_CORE=replace-with-core",
                "HMAC_SECRET_KEY_ENGINEER=short-secret",
                "MINIO_ACCESS_KEY=replace-with-minio-access",
                "MINIO_SECRET_KEY=",
            ]
        ),
        encoding="utf-8",
    )

    rc = preflight.main()
    out = capsys.readouterr().out

    assert rc == 1
    assert "DOCUSIGN_INTEGRATION_KEY is not a GUID" in out
    assert "DOCUSIGN_USER_ID is not a GUID" in out
    assert "HMAC_SECRET_KEY_CORE is not set" in out
    assert "HMAC_SECRET_KEY_ENGINEER is too short" in out
    assert "MINIO_ACCESS_KEY is not set" in out
    assert "MINIO_SECRET_KEY is not set" in out
    assert "production auth server selected" in out
    assert "One-time consent URL" not in out
    assert "short-secret" not in out


def test_preflight_flags_garbage_private_key_and_missing_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Garbage inline private key and missing .env are clearly flagged without leaking key text."""
    _patch_env_ok(monkeypatch, tmp_path)
    _write_gitignore(tmp_path, content=".env\n")

    # 1. Missing .env
    rc_missing = preflight.main()
    out_missing = capsys.readouterr().out
    assert rc_missing == 1
    assert ".env not found" in out_missing
    assert ".gitignore missing keys/" in out_missing
    assert ".gitignore missing *.pem" in out_missing

    # 2. Garbage private key
    _write_gitignore(tmp_path)
    garbage_key = "not-a-real-pem-blob-xyz"
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "DOCUSIGN_INTEGRATION_KEY=11111111-2222-3333-4444-555555555555",
                "DOCUSIGN_USER_ID=66666666-7777-8888-9999-000000000000",
                f"DOCUSIGN_PRIVATE_KEY={garbage_key}",
                "DOCUSIGN_AUTH_SERVER=account-d.docusign.com",
                f"HMAC_SECRET_KEY_CORE={'c' * 64}",
                f"HMAC_SECRET_KEY_ENGINEER={'d' * 64}",
                "MINIO_ACCESS_KEY=minio-access-ok",
                "MINIO_SECRET_KEY=minio-secret-ok",
            ]
        ),
        encoding="utf-8",
    )

    rc_bad_key = preflight.main()
    out_bad_key = capsys.readouterr().out
    assert rc_bad_key == 1
    assert "private key is not a valid unencrypted PEM" in out_bad_key
    assert garbage_key not in out_bad_key
    assert "One-time consent URL" in out_bad_key
