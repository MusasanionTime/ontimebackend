"""PostgreSQL-only integration tests for purchase commissions.

Uses only the dedicated ONTIME SUBDATA Neon staging database.
Each test gets a separate temporary schema. The public schema and
production Railway database are not modified.
"""

from __future__ import annotations

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool


TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "").strip()

STAGING_DATABASE = "neondb"
STAGING_HOST = "ep-old-flower-bdj55qjk.c-8.us-east-2.aws.neon.tech"
LOCAL_TEST_DATABASE = "ontime_subdata_test"
LOCAL_TEST_HOSTS = {"localhost", "127.0.0.1", "::1"}
EXPECTED_REVISION = "d8174a6c2b91"

pytestmark = pytest.mark.postgresql


def _validated_url():
    if not TEST_DATABASE_URL:
        pytest.skip("PostgreSQL integration tests require TEST_DATABASE_URL.")

    try:
        url = make_url(TEST_DATABASE_URL)
    except Exception:
        pytest.fail(
            "TEST_DATABASE_URL must be a valid PostgreSQL URL (value suppressed)."
        )

    if url.get_backend_name() != "postgresql":
        pytest.fail("TEST_DATABASE_URL must target PostgreSQL.")

    if not url.host or any(
        marker in url.host.lower() for marker in ("railway", "rlwy")
    ):
        pytest.fail("Railway database connections are prohibited.")

    host = (url.host or "").lower()
    database = (url.database or "").lower()
    neon_staging = host == STAGING_HOST and database == STAGING_DATABASE
    local_test = host in LOCAL_TEST_HOSTS and database == LOCAL_TEST_DATABASE
    if not (neon_staging or local_test):
        pytest.fail(
            "TEST_DATABASE_URL must target the dedicated Neon staging database "
            "or local ontime_subdata_test database."
        )

    return url


@pytest.fixture(scope="module")
def pg():
    """Create and migrate a disposable PostgreSQL schema for one test."""

    url = _validated_url()

    root_engine = create_engine(
        url,
        poolclass=NullPool,
        connect_args={"connect_timeout": 10},
    )

    schema = f"commission_it_{uuid.uuid4().hex}"
    schema_created = False
    engine = None

    try:
        # Verify database identity and PostgreSQL version.
        with root_engine.begin() as connection:
            db_name, version_num = connection.execute(
                text(
                    "SELECT current_database(), "
                    "current_setting('server_version_num')::integer"
                )
            ).one()

            version_text = connection.exec_driver_sql(
                "SHOW server_version"
            ).scalar_one()

            if db_name != url.database:
                pytest.fail("Connected PostgreSQL database name did not match the approved test target.")

            if version_num < 140000:
                pytest.fail("PostgreSQL 14 or newer is required.")

            connection.execute(
                text(f'CREATE SCHEMA "{schema}"')
            )

        schema_created = True

        # Every physical connection, including concurrent workers,
        # uses the isolated schema.
        engine = create_engine(
            url,
            pool_size=10,
            max_overflow=10,
            pool_pre_ping=True,
            connect_args={
                "connect_timeout": 10,
                "options": f"-csearch_path={schema}",
            },
        )

        alembic_config = Config(
            str(Path(__file__).parents[1] / "alembic.ini")
        )

        # Commit migrations before tests start.
        with engine.begin() as connection:
            current_schema = connection.execute(
                text("SELECT current_schema()")
            ).scalar_one()

            if current_schema != schema:
                pytest.fail(
                    "PostgreSQL did not select the isolated test schema."
                )

            alembic_config.attributes["connection"] = connection
            command.upgrade(alembic_config, "head")

        # Verify the committed migration in the isolated schema.
        with engine.connect() as connection:
            revision = connection.execute(
                text(
                    f'SELECT version_num FROM "{schema}".alembic_version'
                )
            ).scalar_one()

            if revision != EXPECTED_REVISION:
                pytest.fail("Unexpected Alembic migration revision.")

        factory = sessionmaker(
            bind=engine,
            expire_on_commit=False,
            autoflush=False,
        )

        yield {
            "engine": engine,
            "sessions": factory,
            "schema": schema,
            "version": version_text,
        }

    finally:
        if engine is not None:
            engine.dispose()

        # Drop only the schema created by this fixture.
        if schema_created:
            with root_engine.begin() as connection:
                connection.execute(
                    text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                )

        root_engine.dispose()


@pytest.fixture
def db(pg):
    """Provide a clean database session within the module's isolated schema."""

    with pg["engine"].begin() as connection:
        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
        tables = connection.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = :schema"),
            {"schema": schema},
        ).scalars().all()
        truncatable = [name for name in tables if name != "alembic_version"]
        if truncatable:
            quoted = ", ".join(
                f'"{schema.replace(chr(34), chr(34) * 2)}"."{name.replace(chr(34), chr(34) * 2)}"'
                for name in truncatable
            )
            connection.exec_driver_sql(f"TRUNCATE TABLE {quoted} CASCADE")

    session = pg["sessions"]()
    from app.models.commission import CommissionConfiguration

    session.add(
        CommissionConfiguration(
            id=uuid.uuid4(), service_key="global", revision=1,
            is_enabled=False, calculation_type=None, commission_value=None,
            calculation_basis=None, effective_from=datetime.now(timezone.utc),
            reason="Fresh isolated PostgreSQL test state; commissions disabled.",
        )
    )
    session.commit()

    try:
        yield session
    finally:
        session.rollback()
        session.close()


def _seed_purchase(
    db,
    *,
    amount=Decimal("100.00"),
    category="data",
    purchase_amount: Decimal | None = None,
):
    from app.models.transaction import Transaction
    from app.models.user import User
    from app.models.wallet import Wallet

    user_id = uuid.uuid4()

    user = User(
        id=user_id,
        email=f"{user_id.hex}@integration.test",
        phone=None,
        password_hash="integration-test",
        referral_code=f"I{user_id.hex[:12]}",
        is_active=True,
    )

    db.add(user)
    db.flush()

    wallet = Wallet(
        id=uuid.uuid4(),
        user_id=user_id,
        wallet_number=f"IT-{user_id.hex[:20]}",
        currency="NGN",
        balance=Decimal("0.00"),
        status="active",
    )

    db.add(wallet)
    db.flush()

    tx = Transaction(
        id=uuid.uuid4(),
        wallet_id=wallet.id,
        reference=f"IT-{uuid.uuid4().hex}",
        transaction_type=f"{category}_purchase",
        direction="debit",
        amount=amount,
        balance_before=amount,
        balance_after=Decimal("0.00"),
        currency="NGN",
        status="pending",
        provider="bigisub",
        provider_metadata={
            "commission_purchase_amount": str(
                purchase_amount if purchase_amount is not None else amount
            )
        },
    )

    db.add(tx)
    db.commit()

    return user, wallet, tx


def _enable_commission(
    db,
    *,
    category="data",
    rate=Decimal("2.000000"),
):
    from app.models.commission import CommissionConfiguration

    now = datetime.now(timezone.utc)

    current_revision = db.scalar(
        select(func.max(CommissionConfiguration.revision)).where(
            CommissionConfiguration.service_key == "global"
        )
    ) or 0

    db.add(
        CommissionConfiguration(
            id=uuid.uuid4(),
            service_key="global",
            revision=current_revision + 1,
            is_enabled=True,
            effective_from=now,
            reason="Integration-test-only active policy in disposable schema.",
        )
    )

    current_revision = db.scalar(
        select(func.max(CommissionConfiguration.revision)).where(
            CommissionConfiguration.service_key == category
        )
    ) or 0

    db.add(
        CommissionConfiguration(
            id=uuid.uuid4(),
            service_key=category,
            revision=current_revision + 1,
            is_enabled=True,
            calculation_type="percentage",
            commission_value=rate,
            calculation_basis="customer_purchase_amount",
            effective_from=now,
            reason="Integration-test-only rate in disposable schema.",
        )
    )

    db.commit()


def _confirm(db, tx, category="data"):
    from app.commission.service import (
        finalize_confirmed_purchase,
        record_provider_success,
    )

    record_provider_success(
        db,
        purchase_transaction_id=tx.id,
        provider="bigisub",
        provider_reference=f"SYNTHETIC-{uuid.uuid4().hex}",
        service_category=category,
    )

    return finalize_confirmed_purchase(
        db,
        purchase_transaction_id=tx.id,
    )


# ---------------------------------------------------------------------
# Migration and configuration tests
# ---------------------------------------------------------------------


def test_postgres_migration_has_disabled_global_and_no_rates(pg, db):
    from app.models.commission import CommissionConfiguration

    global_row = db.scalar(
        select(CommissionConfiguration).where(
            CommissionConfiguration.service_key == "global"
        )
    )

    assert global_row is not None
    assert global_row.is_enabled is False
    assert global_row.commission_value is None

    assert db.scalar(
        select(func.count(CommissionConfiguration.id)).where(
            CommissionConfiguration.service_key != "global"
        )
    ) == 0

    assert pg["version"]


def test_proposed_rates_can_be_saved_disabled_in_staging(db):
    from app.models.commission import CommissionConfiguration

    rates = {
        "airtime": "2",
        "data": "2",
        "electricity": "1",
        "result_checker": "2",
    }

    for revision, (service, rate) in enumerate(rates.items(), start=1):
        db.add(
            CommissionConfiguration(
                id=uuid.uuid4(),
                service_key=service,
                revision=revision,
                is_enabled=False,
                calculation_type="percentage",
                commission_value=Decimal(rate),
                calculation_basis="customer_purchase_amount",
                effective_from=datetime.now(timezone.utc),
                reason="Proposed integration staging rate; keep disabled.",
            )
        )

    db.commit()

    service_configs = db.scalars(
        select(CommissionConfiguration).where(
            CommissionConfiguration.service_key != "global"
        )
    ).all()

    assert {
        row.service_key: row.commission_value for row in service_configs
    } == {
        key: Decimal(rate) for key, rate in rates.items()
    }

    assert all(not row.is_enabled for row in service_configs)

    assert db.scalar(
        select(CommissionConfiguration.is_enabled).where(
            CommissionConfiguration.service_key == "global"
        )
    ) is False


# ---------------------------------------------------------------------
# Commission calculation tests
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "category,purchase_amount,wallet_debit,rate,expected",
    [
        ("airtime", "1000.00", "1000.00", "2", "20.00"),
        ("data", "2000.00", "2000.00", "2", "40.00"),
        ("electricity", "5000.00", "5050.00", "1", "50.00"),
        ("result_checker", "1500.00", "1500.00", "2", "30.00"),
    ],
)
def test_postgres_proposed_rates_use_recorded_purchase_amount(
    db,
    category,
    purchase_amount,
    wallet_debit,
    rate,
    expected,
):
    from app.models.commission import PurchaseCommission

    _, _, tx = _seed_purchase(
        db,
        category=category,
        amount=Decimal(wallet_debit),
        purchase_amount=Decimal(purchase_amount),
    )

    _enable_commission(
        db,
        category=category,
        rate=Decimal(rate),
    )

    commission = _confirm(db, tx, category)

    assert commission.purchase_amount == Decimal(purchase_amount)
    assert commission.commission_amount == Decimal(expected)

    assert db.scalar(
        select(func.count(PurchaseCommission.id)).where(
            PurchaseCommission.source_transaction_id == tx.id
        )
    ) == 1


def test_postgres_unconfirmed_pending_and_failed_purchases_do_not_post(db):
    from fastapi import HTTPException
    from app.commission.service import finalize_confirmed_purchase
    from app.models.commission import PurchaseCommission
    from app.models.transaction import Transaction

    _, _, tx = _seed_purchase(db, category="data")

    _enable_commission(db, category="data")

    with pytest.raises(HTTPException) as error:
        finalize_confirmed_purchase(
            db,
            purchase_transaction_id=tx.id,
        )

    assert error.value.status_code == 409
    db.rollback()

    failed = db.get(Transaction, tx.id)
    failed.status = "failed"
    failed.provider_metadata = {
        "provider_success_confirmed": True
    }
    db.commit()

    with pytest.raises(HTTPException) as error:
        finalize_confirmed_purchase(
            db,
            purchase_transaction_id=tx.id,
        )

    assert error.value.status_code == 409
    db.rollback()

    assert db.scalar(
        select(func.count(PurchaseCommission.id)).where(
            PurchaseCommission.source_transaction_id == tx.id
        )
    ) == 0


# ---------------------------------------------------------------------
# Concurrent purchase callback test
# ---------------------------------------------------------------------


def test_postgres_concurrent_duplicate_purchase_callbacks_post_once(pg, db):
    from app.models.commission import PurchaseCommission
    from app.models.platform_wallet import (
        PlatformTransaction,
        PlatformWallet,
    )

    _, _, tx = _seed_purchase(
        db,
        amount=Decimal("2000.00"),
        category="data",
    )

    _enable_commission(
        db,
        category="data",
        rate=Decimal("2"),
    )

    tx_id = tx.id
    barrier = threading.Barrier(2)

    def callback():
        session = pg["sessions"]()

        try:
            barrier.wait(timeout=10)

            from app.commission.service import (
                finalize_confirmed_purchase,
                record_provider_success,
            )

            record_provider_success(
                session,
                purchase_transaction_id=tx_id,
                provider="bigisub",
                provider_reference=f"SYNTHETIC-{uuid.uuid4().hex}",
                service_category="data",
            )

            commission = finalize_confirmed_purchase(
                session,
                purchase_transaction_id=tx_id,
            )

            return commission.id

        finally:
            session.rollback()
            session.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        ids = list(
            executor.map(lambda _: callback(), range(2))
        )

    assert ids[0] == ids[1]

    assert db.scalar(
        select(func.count(PurchaseCommission.id)).where(
            PurchaseCommission.source_transaction_id == tx_id
        )
    ) == 1

    assert db.scalar(
        select(func.count(PlatformTransaction.id)).where(
            PlatformTransaction.reference == f"PCOM-{tx_id.hex.upper()}"
        )
    ) == 1

    assert db.scalar(
        select(PlatformWallet.balance)
    ) == Decimal("40.00")


# ---------------------------------------------------------------------
# Concurrent refund callback test
# ---------------------------------------------------------------------


def test_postgres_concurrent_refund_callbacks_reverse_once(pg, db):
    from app.models.commission import CommissionReversal
    from app.models.platform_wallet import (
        PlatformTransaction,
        PlatformWallet,
    )
    from app.models.transaction import Transaction
    from app.wallet.service import WalletService

    _, wallet, tx = _seed_purchase(
        db,
        amount=Decimal("100.00"),
        category="data",
    )

    _enable_commission(
        db,
        category="data",
        rate=Decimal("2"),
    )

    commission = _confirm(db, tx, category="data")

    tx_id = tx.id
    wallet_id = wallet.id
    refund_ref = f"{tx.reference}-REFUND"

    db.execute(
        update(Transaction)
        .where(Transaction.id == tx_id)
        .values(status="failed")
    )
    db.commit()

    barrier = threading.Barrier(2)

    def refund_callback():
        session = pg["sessions"]()

        try:
            barrier.wait(timeout=10)

            row = WalletService.credit(
                session,
                wallet_id=wallet_id,
                amount=Decimal("100.00"),
                reference=refund_ref,
                transaction_type="data_purchase_refund",
            )

            session.commit()
            return row.id

        finally:
            session.rollback()
            session.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        refund_ids = list(
            executor.map(lambda _: refund_callback(), range(2))
        )

    assert refund_ids[0] == refund_ids[1]

    assert db.scalar(
        select(func.count(CommissionReversal.id)).where(
            CommissionReversal.commission_id == commission.id
        )
    ) == 1

    assert db.scalar(
        select(func.count(PlatformTransaction.id)).where(
            PlatformTransaction.reference == f"{commission.reference}-REV"
        )
    ) == 1

    assert db.scalar(
        select(PlatformWallet.balance)
    ) == Decimal("0.00")


# ---------------------------------------------------------------------
# Unique reference and ledger tests
# ---------------------------------------------------------------------


def test_postgres_unique_commission_and_platform_ledger_references(db):
    from app.models.commission import (
        CommissionConfiguration,
        PurchaseCommission,
    )
    from app.models.platform_wallet import (
        PlatformTransaction,
        PlatformWallet,
    )
    from app.platform_wallet.service import (
        credit_platform_wallet_system,
        get_or_create_platform_wallet,
    )

    _, _, tx1 = _seed_purchase(db, category="data")
    user2, wallet2, tx2 = _seed_purchase(db, category="airtime")

    _enable_commission(db, category="data")

    config_id = db.scalar(
        select(CommissionConfiguration.id)
        .where(CommissionConfiguration.service_key == "data")
        .order_by(CommissionConfiguration.revision.desc())
    )

    wallet = get_or_create_platform_wallet(db)
    db.commit()

    first = PurchaseCommission(
        id=uuid.uuid4(),
        reference="UNIQUE-COMMISSION-REFERENCE",
        customer_id=wallet2.user_id,
        source_transaction_id=tx2.id,
        configuration_id=config_id,
        platform_transaction_id=None,
        provider="bigisub",
        service_category="airtime",
        purchase_amount=Decimal("100.00"),
        calculation_type="percentage",
        calculation_value=Decimal("2"),
        calculation_basis="customer_purchase_amount",
        commission_amount=Decimal("2.00"),
        currency="NGN",
        status="posted",
    )

    db.add(first)
    db.commit()

    duplicate = PurchaseCommission(
        id=uuid.uuid4(),
        reference="UNIQUE-COMMISSION-REFERENCE",
        customer_id=user2.id,
        source_transaction_id=tx1.id,
        configuration_id=config_id,
        platform_transaction_id=None,
        provider="bigisub",
        service_category="data",
        purchase_amount=Decimal("100.00"),
        calculation_type="percentage",
        calculation_value=Decimal("2"),
        calculation_basis="customer_purchase_amount",
        commission_amount=Decimal("2.00"),
        currency="NGN",
        status="posted",
    )

    db.add(duplicate)

    with pytest.raises(IntegrityError):
        db.flush()

    db.rollback()

    credit_platform_wallet_system(
        db,
        amount=Decimal("1.00"),
        reference="UNIQUE-PLATFORM-LEDGER-REFERENCE",
        transaction_type="test_credit",
        description="Synthetic uniqueness test.",
    )

    db.commit()

    ledger = db.scalar(
        select(PlatformTransaction).where(
            PlatformTransaction.reference
            == "UNIQUE-PLATFORM-LEDGER-REFERENCE"
        )
    )

    duplicate_ledger = PlatformTransaction(
        id=uuid.uuid4(),
        platform_wallet_id=ledger.platform_wallet_id,
        admin_id=None,
        reference=ledger.reference,
        transaction_type="test_credit",
        direction="credit",
        amount=Decimal("1.00"),
        balance_before=ledger.balance_before,
        balance_after=ledger.balance_after,
        currency="NGN",
        status="completed",
    )

    db.add(duplicate_ledger)

    with pytest.raises(IntegrityError):
        db.flush()

    db.rollback()

    assert db.get(PlatformWallet, wallet.id) is not None


# ---------------------------------------------------------------------
# PostgreSQL row-locking and isolation test
# ---------------------------------------------------------------------


def test_postgres_for_update_locking_and_read_committed_isolation(pg, db):
    from app.models.wallet import Wallet

    _, wallet, _ = _seed_purchase(db)
    wallet_id = wallet.id

    locker = pg["sessions"]()
    contender = pg["sessions"]()

    try:
        assert db.execute(
            text("SHOW transaction_isolation")
        ).scalar_one() == "read committed"

        locked_wallet = locker.scalar(
            select(Wallet)
            .where(Wallet.id == wallet_id)
            .with_for_update()
        )

        assert locked_wallet is not None

        with pytest.raises(OperationalError):
            contender.scalar(
                select(Wallet)
                .where(Wallet.id == wallet_id)
                .with_for_update(nowait=True)
            )

        contender.rollback()

        locked_wallet.balance = Decimal("9.00")
        locker.commit()

        assert contender.scalar(
            select(Wallet.balance).where(Wallet.id == wallet_id)
        ) == Decimal("9.00")

    finally:
        locker.rollback()
        contender.rollback()
        locker.close()
        contender.close()


# ---------------------------------------------------------------------
# Ledger failure rollback test
# ---------------------------------------------------------------------


def test_postgres_ledger_failure_rolls_back_purchase_finalization(
    db,
    monkeypatch,
):
    from app.commission import service as commission_service
    from app.commission.service import (
        finalize_confirmed_purchase,
        record_provider_success,
    )
    from app.models.commission import PurchaseCommission
    from app.models.platform_wallet import (
        PlatformTransaction,
        PlatformWallet,
    )
    from app.models.transaction import Transaction

    _, _, tx = _seed_purchase(
        db,
        amount=Decimal("2000.00"),
        category="data",
    )

    _enable_commission(db, category="data")

    def fail_credit(*_args, **_kwargs):
        raise RuntimeError("synthetic ledger posting failure")

    monkeypatch.setattr(
        commission_service,
        "credit_platform_wallet_system",
        fail_credit,
    )

    record_provider_success(
        db,
        purchase_transaction_id=tx.id,
        provider="bigisub",
        provider_reference="SYNTHETIC-PROVIDER-OK",
        service_category="data",
    )

    with pytest.raises(
        RuntimeError,
        match="synthetic ledger posting failure",
    ):
        finalize_confirmed_purchase(
            db,
            purchase_transaction_id=tx.id,
        )

    db.rollback()

    assert db.get(Transaction, tx.id).status == "pending"
    assert db.scalar(
        select(func.count(PurchaseCommission.id))
    ) == 0
    assert db.scalar(
        select(func.count(PlatformTransaction.id))
    ) == 0

    # Wallet initialization is part of the same atomic posting transaction.
    # A failed commission posting must not leave a partially-created ledger.
    platform_wallet = db.scalar(select(PlatformWallet))

    assert platform_wallet is None


# ---------------------------------------------------------------------
# Insufficient platform funds / refund review test
# ---------------------------------------------------------------------


def test_postgres_insufficient_platform_funds_leave_reversal_for_review(db):
    from app.models.commission import CommissionReversal
    from app.models.platform_wallet import PlatformWallet
    from app.models.transaction import Transaction
    from app.wallet.service import WalletService

    _, wallet, tx = _seed_purchase(
        db,
        amount=Decimal("100.00"),
        category="data",
    )

    _enable_commission(db, category="data")

    commission = _confirm(db, tx, category="data")

    platform = db.scalar(select(PlatformWallet))
    platform.balance = Decimal("0.00")

    db.get(Transaction, tx.id).status = "failed"
    db.commit()

    WalletService.credit(
        db,
        wallet_id=wallet.id,
        amount=Decimal("100.00"),
        reference=f"{tx.reference}-REFUND",
        transaction_type="data_purchase_refund",
    )

    db.commit()

    reversal = db.scalar(
        select(CommissionReversal).where(
            CommissionReversal.commission_id == commission.id
        )
    )

    assert reversal.status == "pending_review"
    assert reversal.platform_transaction_id is None

    assert db.scalar(
        select(PlatformWallet.balance)
    ) == Decimal("0.00")


def _seed_priced_data_purchase(db, *, amount=Decimal("1000.00"), supplier_cost=Decimal("900.00")):
    from app.models.data_pricing import DataPlanPrice

    _, wallet, transaction = _seed_purchase(
        db, amount=amount, category="data", purchase_amount=amount
    )
    price = DataPlanPrice(
        id=uuid.uuid4(), provider="bigisub", network_id=1, plan_id=23,
        network_name="MTN", plan_name="5GB", approved_supplier_cost=supplier_cost,
        observed_supplier_cost=supplier_cost, selling_price=amount, is_active=True,
    )
    db.add(price)
    transaction.provider_reference = f"PROVIDER-{transaction.reference}"
    transaction.provider_metadata = {
        **(transaction.provider_metadata or {}),
        "data_revenue_accounting_required": True,
        "data_pricing": {
            "data_plan_price_id": str(price.id), "network_id": 1, "plan_id": 23,
            "supplier_cost": str(supplier_cost), "selling_price": str(amount),
            "applicable_fees": "0.00",
        },
    }
    db.commit()
    return wallet, transaction, price


def test_postgres_concurrent_duplicate_data_success_callbacks_post_one_sale(pg, db):
    from app.bigisub.reconciliation import apply_confirmed_data_status
    from app.models.data_pricing import DataSaleAccounting
    from app.models.commission import PurchaseCommission
    from app.models.platform_wallet import PlatformTransaction, PlatformWallet

    _, transaction, _ = _seed_priced_data_purchase(db)
    transaction_id = transaction.id
    _enable_commission(db, category="data", rate=Decimal("2"))
    provider_reference = transaction.provider_reference
    barrier = threading.Barrier(2)

    def finalize():
        session = pg["sessions"]()
        try:
            barrier.wait(timeout=10)
            return apply_confirmed_data_status(
                session,
                transaction_id=transaction_id,
                provider_reference=provider_reference,
                final_status="successful",
                source="postgres_concurrency_test",
            )
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: finalize(), range(2)))

    db.expire_all()
    assert sorted(results) == ["already_final", "processed_success"]
    assert db.scalar(select(func.count(DataSaleAccounting.id))) == 1
    assert db.scalar(select(func.count(PlatformTransaction.id))) == 3
    assert db.scalar(select(func.count(PlatformTransaction.id)).where(
        PlatformTransaction.transaction_type == "data_sales_revenue"
    )) == 1
    assert db.scalar(select(func.count(PlatformTransaction.id)).where(
        PlatformTransaction.transaction_type == "data_supplier_cost"
    )) == 1
    assert db.scalar(select(func.count(PurchaseCommission.id)).where(
        PurchaseCommission.source_transaction_id == transaction_id
    )) == 1
    assert db.scalar(select(func.count(PlatformTransaction.id)).where(
        PlatformTransaction.reference == f"PCOM-{transaction_id.hex.upper()}"
    )) == 1
    assert db.scalar(select(PlatformWallet.balance)) == Decimal("120.00")


def test_postgres_concurrent_duplicate_data_failure_refunds_once(pg, db):
    from app.bigisub.reconciliation import apply_confirmed_data_status
    from app.models.data_pricing import DataSaleAccounting
    from app.models.transaction import Transaction
    from app.models.wallet import Wallet

    wallet, transaction, _ = _seed_priced_data_purchase(db)
    transaction_id = transaction.id
    provider_reference = transaction.provider_reference
    wallet_id = wallet.id
    barrier = threading.Barrier(2)

    def fail():
        session = pg["sessions"]()
        try:
            barrier.wait(timeout=10)
            return apply_confirmed_data_status(
                session,
                transaction_id=transaction_id,
                provider_reference=provider_reference,
                final_status="failed",
                source="postgres_concurrency_test",
            )
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: fail(), range(2)))

    db.expire_all()
    assert sorted(results) == ["already_final", "processed_failure"]
    assert db.get(Transaction, transaction_id).status == "refunded"
    assert db.get(Wallet, wallet_id).balance == Decimal("1000.00")
    refunds = db.scalars(select(Transaction).where(
        Transaction.wallet_id == wallet_id,
        Transaction.reference == f"{transaction.reference}-REFUND",
    )).all()
    assert len(refunds) == 1
    assert refunds[0].transaction_type == "data_purchase_refund"
    assert refunds[0].direction == "credit"
    assert refunds[0].amount == transaction.amount
    assert refunds[0].status == "completed"
    assert db.scalar(select(func.count(DataSaleAccounting.id))) == 0


def test_postgres_concurrent_duplicate_purchase_requests_charge_and_submit_once(pg, db, monkeypatch):
    from app.api.v1.routes import bigisub as bigisub_routes
    from app.api.v1.routes.bigisub import DataPurchaseRequest, purchase_data
    from app.models.data_pricing import DataPlanPrice
    from app.models.transaction import Transaction
    from app.models.user import User
    from app.models.wallet import Wallet

    user_id = uuid.uuid4()
    user = User(
        id=user_id, email=f"{user_id.hex}@request.test", phone=None,
        password_hash="integration-test", referral_code=f"R{user_id.hex[:12]}", is_active=True,
    )
    wallet = Wallet(
        id=uuid.uuid4(), user_id=user_id, wallet_number=f"REQ-{user_id.hex[:20]}",
        currency="NGN", balance=Decimal("2000.00"), status="active",
    )
    price = DataPlanPrice(
        id=uuid.uuid4(), provider="bigisub", network_id=1, plan_id=23,
        network_name="MTN", plan_name="5GB", approved_supplier_cost=Decimal("900.00"),
        observed_supplier_cost=Decimal("900.00"), selling_price=Decimal("1000.00"), is_active=True,
    )
    db.add_all([user, wallet, price])
    db.commit()

    monkeypatch.setattr(bigisub_routes, "_verify_transaction_pin", lambda *_args: None)
    monkeypatch.setattr(bigisub_routes.settings, "BIGISUB_PROVIDER_PIN", "test-only")
    monkeypatch.setattr(bigisub_routes.settings, "BIGISUB_DATA_PURCHASE_PATH", "/configured/test/path")
    call_lock = threading.Lock()

    class PendingFakeBigiSub:
        def __init__(self):
            self.purchase_calls = 0

        def get_data_plans(self):
            return {"data": [{"id": 23, "network": 1, "plan_amount": "900.00"}]}

        def purchase_data(self, **_kwargs):
            with call_lock:
                self.purchase_calls += 1
            return {"success": True, "data": {"status": "processing", "transaction_id": "PG-PENDING-001"}}

    provider = PendingFakeBigiSub()
    request = DataPurchaseRequest(
        network=1, plan=23, phone_number="08012345678", transaction_pin="1234",
        idempotency_key="pg-concurrent-key-000001",
    )
    barrier = threading.Barrier(2)

    def submit():
        session = pg["sessions"]()
        try:
            current_user = session.get(User, user_id)
            barrier.wait(timeout=10)
            return purchase_data(request, current_user, session, provider)
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: submit(), range(2)))

    db.expire_all()
    assert provider.purchase_calls == 1
    assert results[0]["reference"] == results[1]["reference"]
    assert {result["status"] for result in results} == {"pending"}
    assert db.get(Wallet, wallet.id).balance == Decimal("1000.00")
    assert db.scalar(select(func.count(Transaction.id)).where(Transaction.transaction_type == "data_purchase")) == 1


def test_postgres_failed_data_finalization_rolls_back_all_revenue_entries(db, monkeypatch):
    from app.bigisub.reconciliation import apply_confirmed_data_status
    from app.commission import service as commission_service
    from app.models.data_pricing import DataSaleAccounting
    from app.models.platform_wallet import PlatformTransaction
    from app.models.transaction import Transaction

    _, transaction, _ = _seed_priced_data_purchase(db)

    def fail_ledger(*_args, **_kwargs):
        raise RuntimeError("synthetic data ledger failure")

    monkeypatch.setattr(commission_service, "record_confirmed_data_sale", fail_ledger)
    with pytest.raises(RuntimeError, match="synthetic data ledger failure"):
        apply_confirmed_data_status(
            db,
            transaction_id=transaction.id,
            provider_reference=transaction.provider_reference,
            final_status="successful",
            source="postgres_rollback_test",
        )

    db.expire_all()
    current = db.get(Transaction, transaction.id)
    assert current.status == "pending"
    # Provider confirmation and all sale postings share one transaction; a
    # ledger failure rolls back the confirmation marker as well.
    assert (current.provider_metadata or {}).get("provider_success_confirmed") is None
    assert db.scalar(select(func.count(DataSaleAccounting.id))) == 0
    assert db.scalar(select(func.count(PlatformTransaction.id))) == 0


def test_postgres_webhook_and_worker_failure_race_credits_one_refund(pg, db, monkeypatch):
    """A signed callback and real worker entrypoint can race safely."""
    import hashlib
    import hmac
    import json
    import time

    from starlette.requests import Request

    from app.api.v1.routes import bigisub_webhooks
    from app.bigisub import reconciliation_worker
    from app.core.config import settings
    from app.models.transaction import Transaction
    from app.models.user import User
    from app.models.wallet import Wallet

    user_id = uuid.uuid4()
    wallet_id = uuid.uuid4()
    transaction_id = uuid.uuid4()
    provider_reference = f"PG-REFUND-{uuid.uuid4().hex[:18]}"
    internal_reference = f"ONTIME-AIRTIME-{uuid.uuid4().hex[:18]}"
    db.add(User(
        id=user_id,
        email=f"{uuid.uuid4().hex}@example.test",
        phone=f"08{uuid.uuid4().int % 10**9:09d}",
        password_hash="test-only",
        referral_code=f"T{uuid.uuid4().hex[:10]}",
        first_name="Integration",
        last_name="Test",
        is_active=True,
    ))
    # These models do not have ORM relationships to order the unit of work;
    # persist each foreign-key parent before adding its dependent row.
    db.flush()
    db.add(Wallet(
        id=wallet_id,
        user_id=user_id,
        wallet_number=f"PG{uuid.uuid4().hex[:20]}",
        currency="NGN",
        balance=Decimal("0.00"),
        status="active",
    ))
    db.flush()
    payload = {
        "event": "transaction.settled",
        "event_id": f"evt_{uuid.uuid4().hex}",
        "occurred_at": "2026-12-05T12:00:00Z",
        "source": "bigisub",
        "data": {
            "reference": provider_reference,
            "request_id": internal_reference,
            "service": "airtime",
            "status": "failed",
            "amount": "100.00",
            "channel": "partner_api",
        },
    }
    webhook_secret = "whsec_postgresql_race_test_only"
    monkeypatch.setattr(settings, "BIGISUB_WEBHOOK_SECRET", webhook_secret)
    raw_body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(
        webhook_secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256
    ).hexdigest()
    request_scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/api/v1/webhooks/bigisub/settled",
        "raw_path": b"/api/v1/webhooks/bigisub/settled",
        "query_string": b"",
        "headers": [
            (b"x-timestamp", timestamp.encode()),
            (b"x-signature", signature.encode()),
            (b"x-rif-event", b"transaction.settled"),
            (b"idempotency-key", payload["event_id"].encode()),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 443),
    }

    async def receive():
        return {"type": "http.request", "body": raw_body, "more_body": False}

    webhook_request = Request(request_scope, receive)
    db.add(Transaction(
        id=transaction_id,
        wallet_id=wallet_id,
        reference=internal_reference,
        transaction_type="airtime_purchase",
        direction="debit",
        amount=Decimal("100.00"),
        balance_before=Decimal("100.00"),
        balance_after=Decimal("0.00"),
        currency="NGN",
        status="pending",
        provider="bigisub",
        provider_reference=provider_reference,
        provider_metadata={"bigisub_reconciliation_amount": "100.00"},
    ))
    db.commit()
    start_race = threading.Barrier(2)

    def call_webhook() -> dict:
        session = pg["sessions"]()
        try:
            start_race.wait(timeout=10)
            coroutine = bigisub_webhooks.bigisub_settled_webhook(webhook_request, session)
            iterator = coroutine.__await__()
            try:
                iterator.send(None)
            except StopIteration as completed:
                return completed.value
            raise AssertionError("The in-memory webhook unexpectedly performed asynchronous I/O")
        finally:
            session.close()

    class ConfirmedFailureProvider:
        def __init__(self):
            self.calls = 0
            self.lock = threading.Lock()

        def requery_transaction_status(self, reference: str) -> dict:
            with self.lock:
                self.calls += 1
            assert reference == provider_reference
            return {
                "success": True,
                "data": {
                    "tranx_id": provider_reference,
                    "service_type": "airtime",
                    "amount": "100.00",
                    "status": "failed",
                },
            }

    provider = ConfirmedFailureProvider()
    monkeypatch.setattr(reconciliation_worker, "SessionLocal", pg["sessions"])

    def run_worker() -> int:
        start_race.wait(timeout=10)
        return reconciliation_worker.reconcile_once(service=provider, limit=10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        webhook_future = pool.submit(call_webhook)
        worker_future = pool.submit(run_worker)
        webhook_result = webhook_future.result(timeout=30)
        worker_count = worker_future.result(timeout=30)

    db.expire_all()
    assert webhook_result["status"] in {"already_final", "processed_failure"}
    assert provider.calls in {0, 1}
    assert worker_count in {0, 1}
    assert db.get(Wallet, wallet_id).balance == Decimal("100.00")
    original = db.get(Transaction, transaction_id)
    assert original.status == "refunded"
    refunds = db.scalars(select(Transaction).where(
        Transaction.wallet_id == wallet_id,
        Transaction.reference == f"{internal_reference}-REFUND",
    )).all()
    assert len(refunds) == 1
    assert refunds[0].amount == Decimal("100.00")
