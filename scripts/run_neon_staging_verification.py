"""Run isolated Neon migration checks and PostgreSQL-only integration tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy.engine import make_url


ROOT = Path(__file__).resolve().parents[1]
EXPECTED_HOST = "ep-old-flower-bdj55qjk.c-8.us-east-2.aws.neon.tech"
EXPECTED_DATABASE = "neondb"
EXPECTED_BRANCH = "staging"
EXPECTED_BRANCH_ID = "br-solitary-bread-bdmj0u9l"


def _staging_url():
    values = dotenv_values(ROOT / ".env.staging")
    raw_url = values.get("DATABASE_URL_UNPOOLED")
    if not raw_url or values.get("NEON_BRANCH") != EXPECTED_BRANCH or values.get("NEON_BRANCH_ID") != EXPECTED_BRANCH_ID:
        raise RuntimeError("The dedicated Neon staging branch is not configured.")
    url = make_url(raw_url)
    if url.get_backend_name() != "postgresql" or (url.host or "").lower() != EXPECTED_HOST or (url.database or "").lower() != EXPECTED_DATABASE:
        raise RuntimeError("The staging database target is not allowlisted.")
    if any(marker in (url.host or "").lower() for marker in ("railway", "rlwy")):
        raise RuntimeError("Production database targets are prohibited.")
    return url


def _redact(output: str, url) -> str:
    rendered = url.render_as_string(hide_password=False)
    safe_rendered = url.render_as_string(hide_password=True)
    output = output.replace(rendered, safe_rendered)
    if url.password:
        output = output.replace(url.password, "<redacted>")
    return output


def _run(label: str, command: list[str], env: dict[str, str], url) -> int:
    print(label, flush=True)
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    assert process.stdout is not None
    for line in process.stdout:
        print(_redact(line, url), end="", flush=True)
    return process.wait()


def main() -> int:
    try:
        url = _staging_url()
    except Exception:
        print("Neon staging target verification failed; no database command was run.")
        return 2

    env = os.environ.copy()
    staging_url = url.render_as_string(hide_password=False)
    env["DATABASE_URL"] = staging_url
    env["TEST_DATABASE_URL"] = staging_url
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    migration = [sys.executable, "scripts/create_test_schema.py"]
    if _run("Verifying migration in a disposable schema...", migration, env, url) != 0:
        return 1

    tests = [
        sys.executable,
        "-m",
        "pytest",
        "-vv",
        "tests/test_commissions_postgresql.py",
        *sys.argv[1:],
    ]
    return _run("Running PostgreSQL integration tests...", tests, env, url)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("Neon staging verification stopped; sensitive connection details suppressed.")
        raise SystemExit(1)
