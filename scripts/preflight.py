"""Preflight check: tells you exactly what is missing before you run the smoke scripts.

Run from the repo root:  python scripts/preflight.py
Prints only OK / PROBLEM lines. Never prints secret values.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
GUID = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
problems: list[str] = []


def ok(msg: str) -> None:
    print(f"  OK       {msg}")


def bad(msg: str, fix: str) -> None:
    problems.append(msg)
    print(f"  PROBLEM  {msg}\n           -> {fix}")


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def main() -> int:
    problems.clear()

    print("\n1. Python")
    v = sys.version_info
    if (3, 11) <= (v.major, v.minor) <= (3, 13):
        ok(f"Python {v.major}.{v.minor}")
    else:
        bad(
            f"Python {v.major}.{v.minor} (project targets 3.11-3.13)",
            "Install Python 3.12; pyarrow/pandas often lack wheels for the newest Python.",
        )

    print("\n2. Dependencies")
    for mod in ("fastapi", "sqlalchemy", "greenlet", "jwt", "pyarrow", "pandas", "minio", "httpx"):
        try:
            __import__(mod)
            ok(mod)
        except Exception as exc:  # noqa: BLE001
            bad(
                f"cannot import {mod} ({type(exc).__name__})",
                "python -m pip install -r requirements.txt",
            )

    print("\n3. .env file")
    env_path = ROOT / ".env"
    if not env_path.exists():
        bad(".env not found", "Copy-Item .env.example .env   (then edit it)")
        env: dict[str, str] = {}
    else:
        ok(".env exists")
        env = load_env(env_path)

    def val(name: str) -> str:
        return env.get(name) or os.environ.get(name, "")

    print("\n4. Required values (placeholders count as missing)")
    for name in (
        "DOCUSIGN_INTEGRATION_KEY",
        "DOCUSIGN_USER_ID",
        "HMAC_SECRET_KEY_CORE",
        "HMAC_SECRET_KEY_ENGINEER",
        "MINIO_ACCESS_KEY",
        "MINIO_SECRET_KEY",
    ):
        x = val(name)
        if not x or x.startswith("replace-with"):
            bad(f"{name} is not set", f"Edit .env and set {name}")
        else:
            ok(f"{name} is set")

    for name in ("DOCUSIGN_INTEGRATION_KEY", "DOCUSIGN_USER_ID"):
        x = val(name)
        if x and not x.startswith("replace-with"):
            if GUID.match(x):
                ok(f"{name} looks like a valid GUID")
            else:
                bad(
                    f"{name} is not a GUID",
                    "Copy it exactly from DocuSign > Settings > Apps and Keys",
                )

    for name in ("HMAC_SECRET_KEY_CORE", "HMAC_SECRET_KEY_ENGINEER"):
        x = val(name)
        if x and not x.startswith("replace-with") and len(x) < 32:
            bad(
                f"{name} is too short ({len(x)} chars)",
                'python -c "import secrets; print(secrets.token_hex(32))"',
            )

    print("\n5. DocuSign private key")
    inline = val("DOCUSIGN_PRIVATE_KEY")
    key_path = val("DOCUSIGN_PRIVATE_KEY_PATH")
    pem = ""
    if inline:
        pem = inline.replace("\\n", "\n")
        ok("using inline DOCUSIGN_PRIVATE_KEY")
    elif key_path:
        p = (ROOT / key_path).resolve() if not Path(key_path).is_absolute() else Path(key_path)
        if p.exists():
            pem = p.read_text(encoding="utf-8")
            ok(f"key file found: {p.name}")
        else:
            bad(
                f"key file not found: {key_path}",
                "Save your RSA private key there (keys\\docusign_private.pem)",
            )
    else:
        bad("no private key configured", "Set DOCUSIGN_PRIVATE_KEY_PATH in .env")
    if pem:
        try:
            from cryptography.hazmat.primitives import serialization

            serialization.load_pem_private_key(pem.encode(), password=None)
            ok("private key parses as a valid PEM key")
        except Exception:  # noqa: BLE001
            bad(
                "private key is not a valid unencrypted PEM",
                "Re-copy the whole key including the BEGIN/END lines. DocuSign shows it only once; "
                "if lost, generate a new RSA keypair in your app.",
            )

    print("\n6. Auth server")
    server = val("DOCUSIGN_AUTH_SERVER")
    if server == "account-d.docusign.com":
        ok("sandbox auth server")
    elif server == "account.docusign.com":
        bad(
            "production auth server selected",
            "Use account-d.docusign.com for the developer sandbox",
        )
    else:
        bad(f"unexpected DOCUSIGN_AUTH_SERVER '{server}'", "Set account-d.docusign.com")

    print("\n7. Keys are not committed")
    gi = ROOT / ".gitignore"
    text = gi.read_text(encoding="utf-8") if gi.exists() else ""
    for pat in (".env", "keys/", "*.pem"):
        if pat in text:
            ok(f".gitignore covers {pat}")
        else:
            bad(f".gitignore missing {pat}", f"Add '{pat}' to .gitignore")

    integ = val("DOCUSIGN_INTEGRATION_KEY")
    if integ and GUID.match(integ):
        print("\nOne-time consent URL (open in browser, click Allow; add https://www.docusign.com")
        print("as a redirect URI on your DocuSign app first):\n")
        print(
            f"https://{server or 'account-d.docusign.com'}/oauth/auth?response_type=code"
            f"&scope={quote('signature impersonation')}&client_id={integ}"
            f"&redirect_uri={quote('https://www.docusign.com', safe='')}"
        )

    print()
    if problems:
        print(f"RESULT: {len(problems)} problem(s). Fix them, then run this again.")
        return 1
    print("RESULT: ready. Next: python scripts/smoke_phase2.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
