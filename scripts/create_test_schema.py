"""Verify migrations inside a temporary schema on the allowlisted Neon branch."""

from __future__ import annotations

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from dotenv import dotenv_values
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool


ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env.staging"
ALEMBIC_FILE = ROOT / "alembic.ini"
EXPECTED_DATABASE = "neondb"
EXPECTED_HOST = "ep-old-flower-bdj55qjk.c-8.us-east-2.aws.neon.tech"
EXPECTED_BRANCH = "staging"
EXPECTED_BRANCH_ID = "br-solitary-bread-bdmj0u9l"
EXPECTED_HEAD = "b6d40ce79d12"
PRE_PRICING_REVISION = "e2f471c39a60"


def _verify_objects(connection, schema: str, should_exist: bool) -> None:
    tables = connection.execute(
        text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = :schema"
        ),
        {"schema": schema},
    ).scalars().all()
    table_set = set(tables)
    expected_tables = {"data_plan_prices", "data_plan_price_history", "data_sale_accounting", "bigisub_webhook_events"}
    if (expected_tables <= table_set) != should_exist:
        raise RuntimeError("Migration table verification failed.")

    idempotency_column = connection.execute(
        text(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_schema = :schema AND table_name = 'transactions' "
            "AND column_name = 'client_idempotency_key'"
        ),
        {"schema": schema},
    ).scalar_one()
    if bool(idempotency_column) != should_exist:
        raise RuntimeError("Migration column verification failed.")


def main() -> int:
    if not ENV_FILE.is_file() or not ALEMBIC_FILE.is_file():
        raise RuntimeError("Required staging configuration is unavailable.")

    values = dotenv_values(ENV_FILE)
    direct_url = values.get("DATABASE_URL_UNPOOLED")
    if not direct_url or values.get("NEON_BRANCH") != EXPECTED_BRANCH or values.get("NEON_BRANCH_ID") != EXPECTED_BRANCH_ID:
        raise RuntimeError("Staging branch identity validation failed.")

    url = make_url(direct_url)
    if url.get_backend_name() != "postgresql" or (url.host or "").lower() != EXPECTED_HOST or (url.database or "").lower() != EXPECTED_DATABASE:
        raise RuntimeError("Staging database identity validation failed.")
    if any(marker in (url.host or "").lower() for marker in ("railway", "rlwy")):
        raise RuntimeError("Production database targets are prohibited.")

    root_engine = create_engine(url, poolclass=NullPool, connect_args={"connect_timeout": 10})
    schema = f"ontime_tmp_{uuid.uuid4().hex}"
    schema_created = False
    test_engine = None
    try:
        with root_engine.begin() as connection:
            database, version_num = connection.execute(
                text("SELECT current_database(), current_setting('server_version_num')::integer")
            ).one()
            if database.lower() != EXPECTED_DATABASE or version_num < 140000:
                raise RuntimeError("Staging database identity or version check failed.")
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        schema_created = True

        options = f"-csearch_path={schema}"
        test_engine = create_engine(
            url,
            poolclass=NullPool,
            connect_args={"connect_timeout": 10, "options": options},
        )
        alembic_config = Config(str(ALEMBIC_FILE))

        with test_engine.begin() as connection:
            if connection.execute(text("SELECT current_schema()")).scalar_one() != schema:
                raise RuntimeError("Isolated schema was not selected.")
            alembic_config.attributes["connection"] = connection
            command.upgrade(alembic_config, "head")

        with test_engine.connect() as connection:
            revision = connection.execute(
                text(f'SELECT version_num FROM "{schema}".alembic_version')
            ).scalar_one()
            if revision != EXPECTED_HEAD:
                raise RuntimeError("Unexpected migration head in the temporary schema.")
            _verify_objects(connection, schema, should_exist=True)
            commission_config = connection.execute(
                text(
                    f'''SELECT is_enabled, commission_value FROM "{schema}".commission_configurations
                        WHERE service_key = 'global' '''
                )
            ).first()
            if commission_config is None or commission_config.is_enabled or commission_config.commission_value is not None:
                raise RuntimeError("Commission configuration is not safely disabled.")

        with test_engine.begin() as connection:
            alembic_config.attributes["connection"] = connection
            command.downgrade(alembic_config, PRE_PRICING_REVISION)
        with test_engine.connect() as connection:
            revision = connection.execute(
                text(f'SELECT version_num FROM "{schema}".alembic_version')
            ).scalar_one()
            if revision != PRE_PRICING_REVISION:
                raise RuntimeError("Migration downgrade verification failed.")
            _verify_objects(connection, schema, should_exist=False)

        with test_engine.begin() as connection:
            alembic_config.attributes["connection"] = connection
            command.upgrade(alembic_config, "head")
        with test_engine.connect() as connection:
            revision = connection.execute(
                text(f'SELECT version_num FROM "{schema}".alembic_version')
            ).scalar_one()
            if revision != EXPECTED_HEAD:
                raise RuntimeError("Migration re-upgrade verification failed.")
            _verify_objects(connection, schema, should_exist=True)

        print("Temporary Neon staging schema migration upgrade: passed")
        print("Temporary schema downgrade and re-upgrade: passed")
        print("Global commission setting: disabled with no rate")
        return 0
    finally:
        if test_engine is not None:
            test_engine.dispose()
        if schema_created:
            with root_engine.begin() as connection:
                connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        root_engine.dispose()
        print("Temporary schema cleanup: completed")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        # Never print SQLAlchemy exception details; they can contain connection data.
        print("Neon staging migration verification failed; sensitive connection details suppressed.")
        raise SystemExit(1)
