#!/usr/bin/env python3
"""Import data from an existing SQLite database into PostgreSQL.

Designed for future one-time (or dry-run) migration while keeping the exact
Django architecture intact.

Usage examples:
    # 1. Preview what would be imported (no writes to PostgreSQL):
    .venv/bin/python scripts/import_sqlite_to_postgres.py --sqlite /path/to/db.sqlite3 --dry-run

    # 2. Import into an empty migrated PostgreSQL database:
    .venv/bin/python scripts/import_sqlite_to_postgres.py --sqlite /path/to/db.sqlite3

    # 3. Replace existing PostgreSQL data (runs flush first):
    .venv/bin/python scripts/import_sqlite_to_postgres.py --sqlite /path/to/db.sqlite3 --flush --yes

    # 4. Split export and import across two machines:
    .venv/bin/python scripts/import_sqlite_to_postgres.py --sqlite /path/to/db.sqlite3 --dump-only /tmp/mom_dump.json
    .venv/bin/python scripts/import_sqlite_to_postgres.py --from-dump /tmp/mom_dump.json
"""

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
MANAGE_PY = BASE_DIR / "manage.py"

DEFAULT_EXCLUDES = [
    "contenttypes",
    "auth.permission",
    "sessions",
]

SEQUENCE_RESET_APPS = [
    "auth",
    "admin",
    "auditlog",
    "companies",
    "applications",
    "roles",
]

DATA_CHECK_MODELS = [
    ("companies", "Company"),
    ("companies", "Agreement"),
    ("applications", "ApplicationType"),
    ("applications", "Application"),
    ("roles", "StaffProfile"),
]


def parse_args():
    parser = argparse.ArgumentParser(
        description="Import data from a SQLite database into PostgreSQL."
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--sqlite",
        type=Path,
        help="Path to the source SQLite database file (e.g. db.sqlite3).",
    )
    source.add_argument(
        "--from-dump",
        type=Path,
        help="Import from an already exported Django JSON dump file.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Export and validate counts without writing to PostgreSQL.",
    )
    parser.add_argument(
        "--dump-only",
        type=Path,
        help="Export SQLite data to the given JSON path and exit without importing.",
    )
    parser.add_argument(
        "--keep-dump",
        type=Path,
        help="Save a copy of the intermediate JSON dump at this path.",
    )
    parser.add_argument(
        "--flush",
        action="store_true",
        help="Flush PostgreSQL tables before importing (deletes existing data).",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip interactive confirmation prompt when using --flush.",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Additional app_label or app_label.ModelName to exclude (repeatable).",
    )
    return parser.parse_args()


def dump_from_sqlite(sqlite_path: Path, dump_path: Path, excludes: list[str]) -> None:
    """Run manage.py dumpdata against the source SQLite file in an isolated subprocess."""
    if not sqlite_path.is_file():
        sys.exit(f"Error: SQLite file not found: {sqlite_path}")

    env = os.environ.copy()
    env["DB_ENGINE"] = "django.db.backends.sqlite3"
    env["DB_NAME"] = str(sqlite_path.resolve())
    env.pop("DB_SSLMODE", None)

    cmd = [
        sys.executable,
        str(MANAGE_PY),
        "dumpdata",
        "--natural-foreign",
        "--natural-primary",
        "--indent",
        "2",
        "--output",
        str(dump_path),
    ]
    for item in excludes:
        cmd.extend(["--exclude", item])

    print(f"[1/4] Exporting data from SQLite: {sqlite_path}")
    result = subprocess.run(cmd, cwd=str(BASE_DIR), env=env, capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(
            "Error: dumpdata from SQLite failed.\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )


def summarize_dump(dump_path: Path) -> Counter:
    """Load JSON dump and return record counts grouped by lowercase 'app.model'."""
    with dump_path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)
    if not isinstance(payload, list):
        sys.exit(f"Error: Expected JSON list in {dump_path}")
    counts = Counter(item.get("model", "").lower() for item in payload)
    print(f"Dump contains {len(payload)} records across {len(counts)} models:")
    for model_label, count in sorted(counts.items()):
        print(f"  - {model_label}: {count}")
    return counts


def setup_django_postgres():
    """Initialize Django pointing to PostgreSQL (reads .env via config.settings)."""
    if str(BASE_DIR) not in sys.path:
        sys.path.insert(0, str(BASE_DIR))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

    import django

    django.setup()

    from django.db import connection

    if connection.vendor != "postgresql":
        sys.exit(
            f"Error: Target database backend is '{connection.vendor}', expected 'postgresql'. "
            "Check DB_ENGINE/DB_NAME/DB_USER/DB_PASSWORD/DB_HOST/DB_PORT in .env or environment."
        )
    return connection


def ensure_target_ready(flush: bool, assume_yes: bool) -> None:
    """Ensure migrations are applied and refuse to overwrite populated DB unless --flush."""
    from django.apps import apps
    from django.core.management import call_command
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    executor = MigrationExecutor(connection)
    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    if plan:
        sys.exit(
            "Error: Target PostgreSQL database has unapplied migrations.\n"
            "Run `.venv/bin/python manage.py migrate` first."
        )

    existing = {}
    for app_label, model_name in DATA_CHECK_MODELS:
        model = apps.get_model(app_label, model_name)
        count = model._default_manager.count()
        if count:
            existing[f"{app_label}.{model_name}"] = count

    if existing and not flush:
        details = ", ".join(f"{k}={v}" for k, v in existing.items())
        sys.exit(
            f"Error: Target PostgreSQL database is not empty ({details}).\n"
            "Re-run with --flush if you intentionally want to wipe and replace existing data."
        )

    if flush:
        if not assume_yes:
            answer = input(
                "This will FLUSH all data in the target PostgreSQL database. "
                "Type 'yes' to continue: "
            ).strip()
            if answer != "yes":
                sys.exit("Aborted.")
        print("[2/4] Flushing target PostgreSQL database...")
        call_command("flush", interactive=False, verbosity=0)
    else:
        print("[2/4] Target PostgreSQL database is migrated and empty.")


def load_into_postgres(dump_path: Path) -> None:
    """Load JSON dump into PostgreSQL with auditlog suppressed."""
    from django.core.management import call_command

    from companies.audit_setup import suppress_auditlog

    print(f"[3/4] Loading {dump_path} into PostgreSQL (auditlog suppressed)...")
    with suppress_auditlog():
        call_command("loaddata", str(dump_path), verbosity=1)


def reset_postgres_sequences(connection) -> None:
    """Reset PostgreSQL primary-key sequences for all project and core apps."""
    from django.core.management import call_command

    print("[4/4] Resetting PostgreSQL sequences...")
    buf = io.StringIO()
    call_command("sqlsequencereset", *SEQUENCE_RESET_APPS, stdout=buf, no_color=True)
    sql = buf.getvalue().strip()
    if sql:
        with connection.cursor() as cursor:
            cursor.execute(sql)


def verify_counts(dump_counts: Counter) -> None:
    """Compare imported record counts in PostgreSQL against the source dump."""
    from django.apps import apps

    mismatches = []
    for model_label, expected in sorted(dump_counts.items()):
        app_label, model_name = model_label.split(".", 1)
        model = apps.get_model(app_label, model_name)
        actual = model._default_manager.count()
        if actual != expected:
            mismatches.append((model_label, expected, actual))

    if mismatches:
        print("Warning: Count mismatches detected:")
        for model_label, expected, actual in mismatches:
            print(f"  - {model_label}: dump={expected}, postgres={actual}")
    else:
        print("Verification passed: all model row counts match the source dump.")


def main():
    args = parse_args()
    excludes = DEFAULT_EXCLUDES + args.exclude

    temp_file = None
    try:
        if args.from_dump:
            if not args.from_dump.is_file():
                sys.exit(f"Error: Dump file not found: {args.from_dump}")
            dump_path = args.from_dump
            print(f"[1/4] Using existing dump file: {dump_path}")
        else:
            if args.dump_only:
                dump_path = args.dump_only
            elif args.keep_dump:
                dump_path = args.keep_dump
            else:
                fd, tmp_name = tempfile.mkstemp(prefix="mom_sqlite_dump_", suffix=".json")
                os.close(fd)
                temp_file = Path(tmp_name)
                dump_path = temp_file
            dump_from_sqlite(args.sqlite, dump_path, excludes)

        dump_counts = summarize_dump(dump_path)

        if args.dump_only:
            print(f"Dump saved to: {dump_path}")
            return

        if args.dry_run:
            print("Dry run complete: no changes were made to PostgreSQL.")
            return

        connection = setup_django_postgres()
        ensure_target_ready(flush=args.flush, assume_yes=args.yes)
        load_into_postgres(dump_path)
        reset_postgres_sequences(connection)
        verify_counts(dump_counts)
        print("SQLite -> PostgreSQL import completed successfully.")
    finally:
        if temp_file and temp_file.exists():
            temp_file.unlink()


if __name__ == "__main__":
    main()
