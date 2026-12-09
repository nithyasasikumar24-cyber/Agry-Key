from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text


def test_existing_accounts_migrate_unverified_and_otp_defaults_to_login():
    migration_path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "1a2b3c4d5e6f_phone_verification.py"
    )
    spec = spec_from_file_location("phone_verification_migration", migration_path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, phone_number VARCHAR(20) NOT NULL)"
                )
            )
            connection.execute(
                text("INSERT INTO users (id, phone_number) VALUES (1, '+919876500100')")
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE otp_records (
                        id INTEGER PRIMARY KEY,
                        phone_number VARCHAR(20) NOT NULL,
                        otp_code VARCHAR(64) NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        is_verified BOOLEAN NOT NULL DEFAULT 0,
                        expires_at DATETIME NOT NULL,
                        created_at DATETIME NOT NULL
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO otp_records
                        (id, phone_number, otp_code, expires_at, created_at)
                    VALUES (1, '+919876500100', 'hash', '2030-01-01', '2026-01-01')
                    """
                )
            )

            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

            assert connection.execute(
                text("SELECT phone_verified FROM users WHERE id = 1")
            ).scalar_one() == 0
            assert connection.execute(
                text("SELECT purpose FROM otp_records WHERE id = 1")
            ).scalar_one() == "login"
    finally:
        engine.dispose()
