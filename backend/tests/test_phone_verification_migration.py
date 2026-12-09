from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text


def _load_migration():
    migration_path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "1a2b3c4d5e6f_phone_verification.py"
    )
    spec = spec_from_file_location("phone_verification_migration", migration_path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def _create_legacy_tables(connection):
    connection.execute(
        text(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                phone_number VARCHAR(20) NOT NULL,
                full_name VARCHAR(100)
            )
            """
        )
    )
    connection.execute(
        text(
            """
            INSERT INTO users (id, phone_number, full_name)
            VALUES
                (1, '+919876500100', 'Verified after migration'),
                (2, '+919876500200', 'Unverified after migration')
            """
        )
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
                (id, phone_number, otp_code, attempts, is_verified, expires_at, created_at)
            VALUES
                (1, '+919876500100', 'verified-hash', 1, 1, '2030-01-01', '2026-01-01'),
                (2, '+919876500200', 'pending-hash', 2, 0, '2030-02-01', '2026-02-01')
            """
        )
    )


def test_upgrade_downgrade_preserves_legacy_data_and_reupgrade_defaults():
    migration = _load_migration()

    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            _create_legacy_tables(connection)
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

            assert connection.execute(
                text("SELECT id, phone_verified FROM users ORDER BY id")
            ).all() == [(1, 0), (2, 0)]
            assert connection.execute(
                text("SELECT id, purpose, is_verified FROM otp_records ORDER BY id")
            ).all() == [(1, "login", 1), (2, "login", 0)]

            connection.execute(
                text("UPDATE users SET phone_verified = 1 WHERE id = 1")
            )
            connection.execute(
                text("UPDATE otp_records SET purpose = 'registration' WHERE id = 1")
            )

            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()

            user_columns = {
                row[1] for row in connection.execute(text("PRAGMA table_info(users)"))
            }
            otp_columns = {
                row[1] for row in connection.execute(text("PRAGMA table_info(otp_records)"))
            }
            assert "phone_verified" not in user_columns
            assert "purpose" not in otp_columns
            assert connection.execute(
                text("SELECT id, phone_number, full_name FROM users ORDER BY id")
            ).all() == [
                (1, "+919876500100", "Verified after migration"),
                (2, "+919876500200", "Unverified after migration"),
            ]
            assert connection.execute(
                text(
                    "SELECT id, phone_number, otp_code, attempts, is_verified "
                    "FROM otp_records ORDER BY id"
                )
            ).all() == [
                (1, "+919876500100", "verified-hash", 1, 1),
                (2, "+919876500200", "pending-hash", 2, 0),
            ]

            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

            assert connection.execute(
                text("SELECT id, phone_verified FROM users ORDER BY id")
            ).all() == [(1, 0), (2, 0)]
            assert connection.execute(
                text("SELECT id, purpose, is_verified FROM otp_records ORDER BY id")
            ).all() == [(1, "login", 1), (2, "login", 0)]
    finally:
        engine.dispose()
