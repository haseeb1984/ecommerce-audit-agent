"""Keep the Hostinger scan-batch migration aligned with its ORM contract."""

import ast
from pathlib import Path

from hostinger_models import ScanBatch


ROOT = Path(__file__).resolve().parents[1]


def test_scan_batch_sequence_constraint_is_declared_in_the_orm():
    constraints = {
        constraint.name: tuple(column.name for column in constraint.columns)
        for constraint in ScanBatch.__table__.constraints
        if constraint.name
    }
    assert constraints["uq_scan_batches_license_batch_number"] == (
        "license_key", "batch_number"
    )


def test_fresh_hostinger_schema_includes_per_license_batch_sequence_constraint():
    schema = (ROOT / "migrations" / "hostinger_operational_schema.sql").read_text()
    assert (
        "UNIQUE KEY uq_scan_batches_license_batch_number "
        "(license_key, batch_number)"
    ) in schema
    assert "uq_scan_batches_sequence" not in schema


def test_existing_hostinger_databases_upgrade_sequence_constraint_safely():
    migration = (
        ROOT / "migrations" / "20261107_scan_batch_sequence_constraint.sql"
    ).read_text()
    assert "information_schema.statistics" in migration
    assert "uq_scan_batches_license_batch_number" in migration
    assert "CREATE UNIQUE INDEX uq_scan_batches_license_batch_number" in migration
    assert "GROUP BY license_key, batch_number" in migration
    assert "HAVING COUNT(*) > 1" in migration
    assert migration.index("CREATE UNIQUE INDEX uq_scan_batches_license_batch_number") < migration.index(
        "DROP INDEX uq_scan_batches_sequence ON scan_batches"
    )

def test_agency_operational_tables_exist_in_fresh_schema_and_forward_migration():
    from hostinger_models import (
        AgencyAccount,
        AgencyClientWebsite,
        AgencyClientWorkspace,
        AgencyTeamLoginChallenge,
        AgencyTeamMember,
        AgencyTeamSession,
        AgencyUsageEvent,
        AgencyWebsiteConnectChallenge,
        AgencyWorkspaceAccess,
    )

    expected = {
        "agency_accounts": AgencyAccount,
        "agency_client_workspaces": AgencyClientWorkspace,
        "agency_client_websites": AgencyClientWebsite,
        "agency_website_connect_challenges": AgencyWebsiteConnectChallenge,
        "agency_team_members": AgencyTeamMember,
        "agency_team_login_challenges": AgencyTeamLoginChallenge,
        "agency_team_sessions": AgencyTeamSession,
        "agency_workspace_access": AgencyWorkspaceAccess,
        "agency_usage_events": AgencyUsageEvent,
    }
    baseline = (ROOT / "migrations" / "hostinger_operational_schema.sql").read_text()
    migration = (
        ROOT / "migrations" / "20261101_agency_operational_tables.sql"
    ).read_text()

    for table_name, model in expected.items():
        assert f"CREATE TABLE IF NOT EXISTS {table_name}" in baseline
        assert f"CREATE TABLE IF NOT EXISTS {table_name}" in migration
        assert table_name in model.__table__.metadata.tables
        assert model.__tablename__ == table_name

    assert "FOREIGN KEY (workspace_id) REFERENCES agency_client_workspaces(id)" in baseline
    assert "FOREIGN KEY (team_member_id) REFERENCES agency_team_members(id)" in baseline
    assert "uq_agency_team_normalized_email" in baseline
    assert "uq_agency_usage_source_reference" in baseline
    assert "uq_agency_workspace_site_host" in baseline

def test_fresh_hostinger_schema_covers_every_registered_operational_model():
    from hostinger_database import HostingerBase
    import hostinger_models  # noqa: F401 - register all operational model tables

    schema = (ROOT / "migrations" / "hostinger_operational_schema.sql").read_text()
    missing = [
        table_name
        for table_name in HostingerBase.metadata.tables
        if f"CREATE TABLE IF NOT EXISTS {table_name}" not in schema
    ]
    assert missing == []


def test_customer_report_storage_key_uses_mysql_safe_fixed_width_uniqueness():
    from hostinger_models import CustomerReportFile

    columns = CustomerReportFile.__table__.columns
    assert columns["storage_key"].type.length == 1024
    assert columns["storage_key"].unique is not True
    assert columns["storage_key_hash"].type.length == 64
    assert columns["storage_key_hash"].unique is True


def test_fresh_hostinger_schema_and_forward_migration_cover_storage_key_hash():
    schema = (ROOT / "migrations" / "hostinger_operational_schema.sql").read_text()
    migration = (
        ROOT / "migrations" / "hostinger"
        / "20261103_customer_report_storage_key_hash.sql"
    ).read_text()
    assert "storage_key VARCHAR(1024) NOT NULL," in schema
    assert "storage_key_hash CHAR(64) NOT NULL UNIQUE" in schema
    assert "SHA2(storage_key, 256)" in migration
    assert "information_schema.columns" in migration
    assert "information_schema.statistics" in migration
    assert "DROP INDEX storage_key" in migration
    assert "uq_customer_report_files_storage_key_hash" in migration
    assert "SELECT 1" in migration



def test_fresh_hostinger_schema_preserves_operational_index_and_unique_constraint_coverage():
    import re

    from sqlalchemy import UniqueConstraint
    from hostinger_database import HostingerBase
    import hostinger_models  # noqa: F401 - register all operational model tables

    schema = (ROOT / "migrations" / "hostinger_operational_schema.sql").read_text()
    table_blocks = {
        name: body
        for name, body in re.findall(
            r"CREATE TABLE IF NOT EXISTS\s+(\w+)\s*\((.*?)\)\s*ENGINE=",
            schema,
            flags=re.IGNORECASE | re.DOTALL,
        )
    }

    def declared_indexes(table_name):
        body = table_blocks[table_name]
        found = []
        for unique, columns in re.findall(
            r"\b(UNIQUE\s+)?(?:KEY|INDEX)\s+\w+\s*\(([^)]*)\)",
            body,
            flags=re.IGNORECASE,
        ):
            names = tuple(
                part.strip().strip("`").split()[0].split("(")[0]
                for part in columns.split(",")
            )
            found.append((bool(unique), names))
        # Column-level UNIQUE also creates a unique MySQL index.
        for column_name, definition in re.findall(
            r"^\s*(\w+)\s+([^,\n]+)",
            body,
            flags=re.MULTILINE,
        ):
            if re.search(r"\bUNIQUE\b", definition, flags=re.IGNORECASE):
                found.append((True, (column_name,)))
        return found

    missing = []
    for table in HostingerBase.metadata.tables.values():
        if table.name not in table_blocks:
            continue
        sql_indexes = declared_indexes(table.name)
        for index in table.indexes:
            expected = tuple(column.name for column in index.columns)
            covered = any(
                sql_columns[: len(expected)] == expected
                and (not index.unique or sql_unique)
                for sql_unique, sql_columns in sql_indexes
            )
            if not covered:
                missing.append(f"{table.name}.{index.name}{expected}")
        for constraint in table.constraints:
            if not isinstance(constraint, UniqueConstraint) or not constraint.name:
                continue
            expected = tuple(column.name for column in constraint.columns)
            covered = any(
                sql_unique and sql_columns == expected
                for sql_unique, sql_columns in sql_indexes
            )
            if not covered:
                missing.append(f"{table.name}.{constraint.name}{expected}")

    assert missing == [], (
        "Fresh Hostinger schema is missing ORM index/unique coverage: "
        f"{missing}"
    )


def test_support_note_migration_refuses_ambiguous_email_to_license_mapping():
    import ast

    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    tree = ast.parse(source)
    migrate = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "migrate"
    )
    segment = ast.get_source_segment(source, migrate)

    assert "if license_count > 1:" in segment
    assert "note_ambiguous += 1" in segment
    assert "continue" in segment
    assert "if license_count is None or license_count == 0:" in segment
    assert "note_unmapped += 1" in segment
    assert "AdminCustomerNote(**expected_note)" in segment



def test_legacy_customer_account_id_is_stable_and_tenant_scoped():
    from scripts.migrate_operational_data_to_hostinger import _legacy_account_id

    first = _legacy_account_id("LICENSE-A", "Customer@Example.com")
    repeated = _legacy_account_id("license-a", "customer@example.com")
    another_license = _legacy_account_id("license-b", "customer@example.com")

    assert first == repeated
    assert first.startswith("legacy-")
    assert len(first) == len("legacy-") + 48
    assert first != another_license


def test_operational_migration_defaults_to_rollback_and_only_commits_on_apply():
    import ast

    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    tree = ast.parse(source)
    migrate_function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "migrate"
    )
    commit_calls = [
        node for node in ast.walk(migrate_function)
        if isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "commit"
    ]
    rollback_calls = [
        node for node in ast.walk(migrate_function)
        if isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "rollback"
    ]

    assert len(commit_calls) == 3  # account batches, note batches, and final flush
    assert len(rollback_calls) == 1
    apply_guards = [
        node for node in ast.walk(migrate_function)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "apply_changes"
    ]
    assert all(
        any(call in ast.walk(guard) for guard in apply_guards)
        for call in commit_calls
    )
    assert all(
        rollback_calls[0] not in ast.walk(guard)
        for guard in apply_guards
    )



def test_operational_migration_verification_counts_only_missing_mapped_rows():
    from scripts.migrate_operational_data_to_hostinger import _verification_gaps

    reports = {
        "customer_accounts": {"source_candidates": 4, "to_copy": 2, "already_present": 2},
        "customer_sessions": {"source": 5, "to_copy": 0, "already_present_or_unmapped": 5},
        "admin_customer_notes": {
            "source": 3,
            "to_copy": 0,
            "already_present": 1,
            "ambiguous_license_mapping": 1,
            "unmapped_email": 1,
        },
    }

    assert _verification_gaps(reports) == {
        "customer_accounts": {"missing": 2, "field_mismatches": 0}
    }


def test_operational_migration_verification_fails_on_existing_field_divergence():
    from scripts.migrate_operational_data_to_hostinger import (
        _mismatched_fields,
        _verification_gaps,
    )
    from types import SimpleNamespace
    from datetime import datetime, timezone

    existing = SimpleNamespace(
        license_key="license-a",
        email="customer@example.com",
        display_name="Old name",
        created_at=datetime(2026, 1, 1),
    )
    expected = {
        "license_key": "license-a",
        "email": "customer@example.com",
        "display_name": "New name",
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }

    assert _mismatched_fields(existing, expected) == ["display_name"]
    assert _verification_gaps({
        "customer_accounts": {
            "to_copy": 0,
            "field_mismatches": 1,
            "mismatched_fields": ["display_name"],
        }
    }) == {
        "customer_accounts": {"missing": 0, "field_mismatches": 1}
    }


def test_operational_migration_verification_normalizes_timezone_equivalent_datetimes():
    from scripts.migrate_operational_data_to_hostinger import _mismatched_fields
    from types import SimpleNamespace
    from datetime import datetime, timezone, timedelta

    expected = datetime(2026, 1, 1, 12, tzinfo=timezone(timedelta(hours=5)))
    existing = SimpleNamespace(created_at=datetime(2026, 1, 1, 7, tzinfo=timezone.utc))

    assert _mismatched_fields(existing, {"created_at": expected}) == []


def test_operational_migration_cli_offers_mutually_exclusive_apply_and_verify_modes():
    import ast

    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    tree = ast.parse(source)
    main_function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    source_segment = ast.get_source_segment(source, main_function)

    assert "add_mutually_exclusive_group()" in source_segment
    assert '"--apply"' in source_segment
    assert '"--verify"' in source_segment
    assert "verify_only=args.verify" in source_segment
    assert "raise SystemExit(1)" in source_segment



def test_dry_run_and_verify_never_stage_target_inserts():
    import ast

    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    tree = ast.parse(source)
    guarded_models = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "apply_changes"
        ):
            continue
        for child in ast.walk(node):
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "add"
                and child.args
                and isinstance(child.args[0], ast.Call)
                and isinstance(child.args[0].func, ast.Name)
            ):
                guarded_models.add(child.args[0].func.id)
    assert {"CustomerAccount", "AdminCustomerNote"} <= guarded_models
    assert "if stage_missing:" in source
    assert source.count("stage_missing=apply_changes") == 8


def test_operational_row_migration_streams_and_reconciles_in_bounded_batches():
    import ast

    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    tree = ast.parse(source)
    copy_rows = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_copy_rows"
    )
    source_segment = ast.get_source_segment(source, copy_rows)

    assert "MIGRATION_BATCH_SIZE = 500" in source
    assert "source.stream_scalars(statement)" in source_segment
    assert "async for row in result" in source_segment
    assert "key_column.in_(list(expected_by_key))" in source_segment
    assert "target.scalar(" not in source_segment
    assert "await result.close()" in source_segment


def test_account_and_support_note_migration_streams_source_and_batches_target_lookups():
    import ast

    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    tree = ast.parse(source)
    migrate_function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "migrate"
    )
    migrate_segment = ast.get_source_segment(source, migrate_function)

    assert "source.stream(_account_candidate_statement())" in migrate_segment
    assert "_stream_rows(source, AccountSession)" not in migrate_segment
    assert "_stream_rows(source, WordPressSite)" not in migrate_segment
    assert "account_candidates = {}" not in migrate_segment
    assert '"source_candidates": account_candidate_count' in migrate_segment
    assert "source.stream(_support_note_migration_statement())" in migrate_segment
    assert "_stream_rows(source, SaaSAdminCustomerNote)" not in migrate_segment
    assert "tuple_(CustomerAccount.license_key, CustomerAccount.email).in_(identity_keys)" in migrate_segment
    assert "AdminCustomerNote.id.in_(list(expected_by_id))" in migrate_segment
    assert '"source": note_source_count' in migrate_segment


def test_operational_license_identity_lookup_is_batched_per_source_page():
    import ast

    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    tree = ast.parse(source)
    copy_rows = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_copy_rows"
    )
    segment = ast.get_source_segment(source, copy_rows)

    assert "license_ids = {" in segment
    assert "row.license_id for row in rows" in segment
    assert "SoftwareLicense.id.in_(license_ids)" in segment
    assert "license_key_by_id = {" in segment
    assert "source.stream_scalars(statement)" in segment
    assert "async for row in result" in segment
    assert "await result.close()" in segment


def test_generic_operational_copy_commits_each_apply_batch_but_not_dry_run():
    import ast

    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    tree = ast.parse(source)
    copy_rows = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_copy_rows"
    )
    reconcile = next(
        node for node in copy_rows.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "reconcile_batch"
    )
    apply_guard = next(
        node for node in reconcile.body
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "stage_missing"
    )
    commits = [
        node for node in ast.walk(reconcile)
        if isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "commit"
    ]

    assert len(commits) == 1
    assert commits[0] in ast.walk(apply_guard)


def test_support_note_ownership_is_joined_and_aggregated_in_postgres():
    import ast

    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    tree = ast.parse(source)
    statement_builder = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_support_note_migration_statement"
    )
    segment = ast.get_source_segment(source, statement_builder)

    assert "func.count(func.distinct(SoftwareLicense.license_key))" in segment
    assert ".group_by(normalized_billing_email)" in segment
    assert ".outerjoin(billing_ownership" in segment
    assert "billing_ownership.c.license_count" in segment
    assert "billing_ownership.c.license_key" in segment
    assert "source.stream" not in segment

    migrate = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "migrate"
    )
    migrate_segment = ast.get_source_segment(source, migrate)
    assert "source.stream(_support_note_migration_statement())" in migrate_segment
    assert "billing_by_email" not in migrate_segment
    assert "ambiguous_billing_emails" not in migrate_segment
    assert "await note_result.close()" in migrate_segment


def test_account_candidate_deduplication_is_database_side_and_streamed():
    import ast

    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    tree = ast.parse(source)
    query = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_account_candidate_statement"
    )
    segment = ast.get_source_segment(source, query)

    assert "union_all(sessions, sites, billing)" in segment
    assert "func.row_number().over" in segment
    assert "partition_by=(candidates.c.license_key, candidates.c.email)" in segment
    assert "candidates.c.source_priority.asc()" in segment
    assert "candidates.c.candidate_updated_at.desc()" in segment
    assert ".execution_options(yield_per=MIGRATION_BATCH_SIZE)" in segment

    migrate = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "migrate"
    )
    migrate_segment = ast.get_source_segment(source, migrate)
    assert "source.stream(_account_candidate_statement())" in migrate_segment
    assert "account_candidates" not in migrate_segment
    assert "account_batch.append(row)" in migrate_segment
    assert "await candidate_result.close()" in migrate_segment


def test_license_keys_are_resolved_per_bounded_migration_batch():
    import ast

    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    tree = ast.parse(source)
    assert not any(
        isinstance(node, ast.AsyncFunctionDef) and node.name == "_license_map"
        for node in tree.body
    )
    copy_rows = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_copy_rows"
    )
    segment = ast.get_source_segment(source, copy_rows)

    assert "resolve_license_keys: bool = False" in segment
    assert "license_ids = {" in segment
    assert "row.license_id for row in rows" in segment
    assert "SoftwareLicense.id.in_(license_ids)" in segment
    assert "transform(row, license_key_by_id) if resolve_license_keys else transform(row)" in segment
    assert "MIGRATION_BATCH_SIZE" in segment

    migrate = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "migrate"
    )
    migrate_segment = ast.get_source_segment(source, migrate)
    assert "licenses = await _license_map(source)" not in migrate_segment
    assert migrate_segment.count("resolve_license_keys=True") == 7


def test_admin_action_log_migration_does_not_request_license_id_resolution():
    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text(encoding="utf-8")
    start = source.index('reports["admin_action_logs"]')
    end = source.index('reports["operational_diagnostic_events"]', start)
    call = source[start:end]

    # Admin action logs have no license_id mapping requirement. Passing
    # resolve_license_keys=True changes the transform call arity and crashes
    # the migration with TypeError.
    assert "resolve_license_keys=True" not in call
    assert '"id"' in call


def test_account_migration_preserves_source_updated_at_timestamp():
    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)
    query = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_account_candidate_statement"
    )
    query_source = ast.get_source_segment(source, query)
    migrate = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "migrate"
    )
    migrate_source = ast.get_source_segment(source, migrate)

    assert "candidates.c.candidate_updated_at" in query_source
    assert "ranked.c.candidate_updated_at" in query_source
    assert 'SoftwareLicense.is_active.label("license_is_active")' in query_source
    assert 'SoftwareLicense.expires_at.label("license_expires_at")' in query_source
    assert "ranked.c.license_is_active" in query_source
    assert "ranked.c.license_expires_at" in query_source
    assert '"status": _customer_account_status(' in migrate_source
    assert "row.license_is_active, row.license_expires_at, account_migration_now" in migrate_source
    assert '"updated_at": row.candidate_updated_at' in migrate_source


def test_customer_account_migration_projects_effective_license_access():
    from datetime import datetime, timedelta, timezone
    from scripts.migrate_operational_data_to_hostinger import _customer_account_status

    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    assert _customer_account_status(True, None, now) == "active"
    assert _customer_account_status(True, now + timedelta(seconds=1), now) == "active"
    assert _customer_account_status(True, now - timedelta(seconds=1), now) == "suspended"
    assert _customer_account_status(False, now + timedelta(days=1), now) == "suspended"
    assert _customer_account_status(True, datetime(2026, 12, 8, 13, 0), now) == "active"

def test_migration_email_normalization_never_truncates_destination_values():
    from scripts.migrate_operational_data_to_hostinger import _migration_email

    assert _migration_email(" Customer@Example.com ") == "customer@example.com"
    assert _migration_email("x" * 254 + "@a.co") is None
    assert _migration_email("   ") is None
    assert _migration_email(None) is None


def test_operational_migration_does_not_truncate_billing_email_or_status():
    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()

    assert '"recipient_email": _migration_email(row.recipient_email)' in source
    assert '"status": row.status' in source
    assert 'row.recipient_email or "").strip().lower()[:254]' not in source
    assert '"status": row.status[:40]' not in source


def test_customer_account_migration_reports_unrepresentable_email_candidates():
    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()

    assert '"overlength_or_empty_email": account_overlength_email_count' in source
    assert 'normalized_email = _migration_email(row.email)' in source
    assert 'if normalized_email is None:' in source


def test_streamed_operational_copy_reports_existing_and_unmapped_rows_separately():
    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    start = source.index("async def _copy_rows(")
    end = source.index("\n\nasync def migrate(", start)
    segment = source[start:end]

    assert "already_present = 0" in segment
    assert "unmapped = 0" in segment
    assert "unmapped += 1" in segment
    assert "already_present += 1" in segment
    assert '"already_present": already_present' in segment
    assert '"unmapped": unmapped' in segment
    assert '"already_present_or_unmapped": skipped' in segment


def test_streamed_operational_copy_counters_are_mutated_in_batch_scope():
    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    start = source.index("async def reconcile_batch(rows):")
    end = source.index("\n\n    statement = select(source_model)", start)
    segment = source[start:end]

    assert "nonlocal copied, skipped, already_present, unmapped, mismatch_count" in segment


def test_operational_apply_blocks_cutover_on_unmapped_or_divergent_rows():
    from scripts.migrate_operational_data_to_hostinger import _apply_blockers

    reports = {
        "customer_accounts": {
            "to_copy": 3,
            "overlength_or_empty_email": 1,
            "field_mismatches": 0,
        },
        "customer_billing_events": {
            "to_copy": 0,
            "unmapped": 2,
            "field_mismatches": 1,
        },
        "admin_customer_notes": {
            "ambiguous_license_mapping": 1,
            "unmapped_email": 2,
            "field_mismatches": 0,
        },
        "customer_sessions": {
            "to_copy": 5,
            "unmapped": 0,
            "field_mismatches": 0,
        },
    }

    assert _apply_blockers(reports) == {
        "customer_accounts": {
            "unresolved": {"overlength_or_empty_email": 1},
            "field_mismatches": 0,
        },
        "customer_billing_events": {
            "unresolved": {"unmapped": 2},
            "field_mismatches": 1,
        },
        "admin_customer_notes": {
            "unresolved": {"ambiguous_license_mapping": 1, "unmapped_email": 2},
            "field_mismatches": 0,
        },
    }


def test_operational_apply_returns_nonzero_when_reconciliation_blockers_remain():
    source = (
        ROOT / "scripts" / "migrate_operational_data_to_hostinger.py"
    ).read_text()
    assert "blockers = _apply_blockers(reports)" in source
    assert "if (args.apply or args.verify) and not verified:" in source
    assert "Operational migration applied partially." in source

def test_hostinger_customer_report_file_model_and_schema_cover_pdf_lifecycle_metadata():
    from hostinger_models import CustomerReportFile

    columns = set(CustomerReportFile.__table__.columns.keys())
    assert {
        "report_id", "license_key", "report_name", "domain", "finding_count",
        "storage_key", "storage_key_hash", "pdf_sha256", "mime_type", "byte_size",
        "created_at", "expires_at", "deleted_at",
    } <= columns

    baseline = (ROOT / "migrations" / "hostinger_operational_schema.sql").read_text()
    table_start = baseline.index("CREATE TABLE IF NOT EXISTS customer_report_files")
    table_end = baseline.index(") ENGINE=InnoDB", table_start)
    report_ddl = baseline[table_start:table_end]
    for field in ("report_id", "domain", "finding_count", "expires_at", "deleted_at", "pdf_sha256"):
        assert field in report_ddl

    migration = (
        ROOT / "migrations" / "20261122_hostinger_report_metadata.mysql.sql"
    ).read_text()
    for field in ("report_id", "domain", "finding_count", "expires_at", "deleted_at", "pdf_sha256"):
        assert f"ADD COLUMN {field}" in migration
    assert "uq_customer_report_files_report_id" in migration
    assert "ix_customer_report_files_expiry" in migration

def test_support_note_migration_blocks_ambiguous_email_to_license_ownership():
    from scripts.migrate_operational_data_to_hostinger import _apply_blockers

    blockers = _apply_blockers({
        "admin_customer_notes": {
            "to_copy": 0,
            "ambiguous_license_mapping": 1,
            "field_mismatches": 0,
        }
    })

    assert blockers == {
        "admin_customer_notes": {
            "unresolved": {"ambiguous_license_mapping": 1},
            "field_mismatches": 0,
        }
    }

def test_storage_readme_skips_branding_upgrade_after_fresh_hostinger_baseline():
    baseline = (ROOT / "migrations" / "hostinger_operational_schema.sql").read_text()
    migration = (
        ROOT / "migrations" / "20261121_hostinger_branding_storage.mysql.sql"
    ).read_text()
    readme = (ROOT / "hostinger-storage" / "README.md").read_text()

    branding_start = baseline.index("CREATE TABLE IF NOT EXISTS customer_branding")
    branding_end = baseline.index(") ENGINE=InnoDB", branding_start)
    branding_ddl = baseline[branding_start:branding_end]
    for column in ("logo_storage_key", "logo_sha256", "logo_mime_type", "logo_byte_size"):
        assert column in branding_ddl
        assert f"ADD COLUMN {column}" in migration

    assert "fresh baseline already includes all four logo-storage columns" in readme
    assert "**skip**" in readme
    assert "information_schema.columns" in readme



def test_wordpress_installation_migration_rejects_unrepresentable_required_admin_email():
    from types import SimpleNamespace
    from scripts.migrate_operational_data_to_hostinger import (
        _wordpress_installation_payload,
    )

    row = SimpleNamespace(
        id="wp-1",
        license_id=7,
        site_url="https://shop.example.com",
        site_host="shop.example.com",
        admin_email=" Admin@Example.com ",
        customer_email=" Customer@Example.com ",
        wordpress_version="6.8",
        woocommerce_version="10.0",
        plugin_version="1.2.3",
        status="active",
        created_at=None,
        last_seen_at=None,
        disconnected_at=None,
    )

    payload = _wordpress_installation_payload(row, {7: "license-key"})
    assert payload["admin_email"] == "admin@example.com"
    assert payload["customer_email"] == "customer@example.com"

    row.admin_email = " " * 2
    assert _wordpress_installation_payload(row, {7: "license-key"}) is None

    row.admin_email = "x" * 250 + "@example.com"
    assert _wordpress_installation_payload(row, {7: "license-key"}) is None

    row.admin_email = "admin@example.com"
    row.customer_email = "x" * 250 + "@example.com"
    payload = _wordpress_installation_payload(row, {7: "license-key"})
    assert payload["customer_email"] is None
