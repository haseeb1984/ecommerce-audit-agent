from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from main import _license_is_current


def test_current_business_license_is_accepted():
    license_obj = SimpleNamespace(is_active=True, expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    assert _license_is_current(license_obj) is True


def test_expired_business_license_is_rejected():
    license_obj = SimpleNamespace(is_active=True, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    assert _license_is_current(license_obj) is False


def test_inactive_business_license_is_rejected():
    license_obj = SimpleNamespace(is_active=False, expires_at=None)
    assert _license_is_current(license_obj) is False


def test_license_without_expiry_is_current_when_active():
    license_obj = SimpleNamespace(is_active=True, expires_at=None)
    assert _license_is_current(license_obj) is True


import pytest
from fastapi import Response
from types import SimpleNamespace


class AdminAgencySession:
    def __init__(self, agency, sessions=(), challenges=(), invitations=()):
        self.agency = agency
        self.rows = [list(sessions), list(challenges), list(invitations)]
        self.statements = []
        self.committed = False

    async def scalar(self, _statement):
        return self.agency

    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(rowcount=1)

    async def commit(self):
        self.committed = True


def test_admin_agency_status_payload_only_allows_active_or_suspended():
    import pytest
    from pydantic import ValidationError
    from main import AdminAgencyStatusUpdate

    assert AdminAgencyStatusUpdate(status="suspended").status == "suspended"
    assert AdminAgencyStatusUpdate(status="active").status == "active"
    with pytest.raises(ValidationError):
        AdminAgencyStatusUpdate(status="deleted")


@pytest.mark.asyncio
async def test_admin_suspension_revokes_existing_team_sessions_and_pending_codes(monkeypatch):
    import main
    from main import AdminAgencyStatusUpdate, admin_update_business_agency

    now = datetime.now(timezone.utc)
    agency = SimpleNamespace(id="agency-1", status="active", updated_at=None)
    sessions = [
        SimpleNamespace(agency_id="agency-1", revoked_at=None),
        SimpleNamespace(agency_id="agency-1", revoked_at=None),
    ]
    challenges = [
        SimpleNamespace(agency_id="agency-1", consumed_at=None),
    ]
    invitations = [
        SimpleNamespace(
            agency_id="agency-1", status="invited",
            invitation_token_hash="one-time-hash",
            invitation_expires_at=now + timedelta(hours=1),
        ),
    ]
    db = AdminAgencySession(agency, sessions, challenges, invitations)
    monkeypatch.setattr(main, "_require_admin_key", lambda _request: None)

    result = await admin_update_business_agency(
        "agency-1", AdminAgencyStatusUpdate(status="suspended"),
        SimpleNamespace(), Response(), operational_db=db,
    )

    assert result["status"] == "suspended"
    assert result["team_sessions_revoked"] is True
    from sqlalchemy.sql.dml import Update

    assert len(db.statements) == 5
    assert all(isinstance(statement, Update) for statement in db.statements)
    statement_sql = [str(statement) for statement in db.statements]
    assert any("agency_team_sessions" in sql and "revoked_at" in sql for sql in statement_sql)
    assert any("agency_team_login_challenges" in sql and "consumed_at" in sql for sql in statement_sql)
    assert any("agency_team_members" in sql and "invitation_token_hash" in sql for sql in statement_sql)
    assert any("agency_client_websites" in sql and "site_token_hash" in sql for sql in statement_sql)
    assert any("agency_website_connect_challenges" in sql and "consumed_at" in sql for sql in statement_sql)
    invitation_update = next(statement for statement in db.statements if "agency_team_members" in str(statement))
    invitation_values = invitation_update.compile().params
    assert "revoked" in invitation_values.values()
    assert None in invitation_values.values()
    assert agency.updated_at is not None and db.committed


class AgencyWorkspaceGrantSession:
    def __init__(self, agency, member, workspace, access):
        self.rows = [agency, member, workspace, access]
        self.deleted = []
        self.committed = False

    async def scalar(self, _statement):
        return self.rows.pop(0)

    async def delete(self, value):
        self.deleted.append(value)

    async def commit(self):
        self.committed = True


class AgencyScanScopeSession:
    def __init__(self, *rows):
        self.rows = list(rows)
        self.statements = []
        self.committed = False

    async def scalar(self, statement):
        self.statements.append(statement)
        return self.rows.pop(0)

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_agency_scan_scope_denies_missing_workspace_grant_before_loading_job():
    from fastapi import HTTPException
    from main import _agency_team_scan_job_scope

    identity = {
        "agency": SimpleNamespace(id="agency-1", owner_license_key="owner-license"),
        "member": SimpleNamespace(id="member-1"),
    }
    workspace = SimpleNamespace(id="workspace-1")
    db = AgencyScanScopeSession(workspace, None)

    with pytest.raises(HTTPException) as error:
        await _agency_team_scan_job_scope(
            db, identity, "workspace-1", "job-in-another-workspace",
        )

    assert error.value.status_code == 403
    assert len(db.statements) == 2
    assert "workspace-1" in db.statements[0].compile().params.values()
    assert "member-1" in db.statements[1].compile().params.values()


@pytest.mark.asyncio
async def test_agency_scan_scope_binds_job_to_owner_license_and_granted_workspace():
    from main import _agency_team_scan_job_scope

    identity = {
        "agency": SimpleNamespace(id="agency-1", owner_license_key="owner-license"),
        "member": SimpleNamespace(id="member-1"),
    }
    workspace = SimpleNamespace(id="workspace-1")
    grant = SimpleNamespace(id="grant-1")
    job = SimpleNamespace(id="job-1")
    result = SimpleNamespace(id="result-1")
    db = AgencyScanScopeSession(workspace, grant, job, result)

    scoped_workspace, scoped_job, scoped_result = await _agency_team_scan_job_scope(
        db, identity, "workspace-1", "job-1",
    )

    assert (scoped_workspace, scoped_job, scoped_result) == (workspace, job, result)
    assert len(db.statements) == 4
    job_query_params = db.statements[2].compile().params.values()
    assert {"owner-license", "workspace-1", "job-1"}.issubset(set(job_query_params))


@pytest.mark.asyncio
async def test_agency_screenshot_releases_authorization_locks_before_storage_io(monkeypatch):
    import main
    from fastapi import Response

    identity = {
        "agency": SimpleNamespace(id="agency-1", owner_license_key="owner-license"),
        "member": SimpleNamespace(id="member-1"),
    }
    workspace = SimpleNamespace(id="workspace-1")
    grant = SimpleNamespace(id="grant-1")
    job = SimpleNamespace(id="job-1")
    result = SimpleNamespace(id="result-1")
    evidence_id = "a" * 64
    evidence = SimpleNamespace(
        id=evidence_id,
        job_id=job.id,
        result_id=result.id,
        license_key="owner-license",
        storage_key=f"scan-evidence/{evidence_id}.jpg",
        sha256="b" * 64,
        mime_type="image/jpeg",
        byte_size=128,
        status="available",
        deleted_at=None,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db = AgencyScanScopeSession(workspace, grant, job, result, evidence)

    def fake_download(storage_key, _sha256):
        assert db.committed
        assert storage_key == evidence.storage_key
        return b"\xff\xd8\xffprivate"

    monkeypatch.setattr(main, "download_file", fake_download)
    response = Response()

    image = await main.download_agency_scan_screenshot(
        workspace.id,
        job.id,
        evidence_id,
        response,
        identity=identity,
        operational_db=db,
    )

    assert image.body == b"\xff\xd8\xffprivate"
    assert db.committed


@pytest.mark.asyncio
async def test_agency_pdf_uses_owner_license_and_releases_scope_locks(monkeypatch):
    import main
    from fastapi import Response

    identity = {
        "agency": SimpleNamespace(id="agency-1", owner_license_key="owner-license"),
        "member": SimpleNamespace(id="member-1"),
    }
    workspace = SimpleNamespace(id="workspace-1")
    grant = SimpleNamespace(id="grant-1")
    job = SimpleNamespace(id="job-1", status="completed")
    result = SimpleNamespace(
        id="result-1",
        status="completed",
        target_url="https://shop.example/",
        findings_json="[]",
        check_outcomes_json="[]",
        coverage_json="{}",
        summary_json="{}",
    )
    db = AgencyScanScopeSession(workspace, grant, job, result)
    rendered = {}

    async def fake_render(_db, **kwargs):
        assert db.committed
        rendered.update(kwargs)
        return b"%PDF-private"

    monkeypatch.setattr(main, "render_scan_result_pdf", fake_render)

    pdf = await main.download_agency_scan_report(
        workspace.id,
        job.id,
        Response(),
        identity=identity,
        operational_db=db,
    )

    assert pdf.body == b"%PDF-private"
    assert rendered["license_key"] == "owner-license"
    assert rendered["job_id"] == job.id
    assert rendered["result_id"] == result.id


@pytest.mark.asyncio
async def test_owner_can_remove_one_team_workspace_grant_without_revoking_member(monkeypatch):
    import main
    from main import remove_business_agency_team_workspace_access

    agency = SimpleNamespace(id="agency-1", owner_license_key="business-license", status="active")
    member = SimpleNamespace(id="member-1", agency_id="agency-1", status="active")
    workspace = SimpleNamespace(id="workspace-1", agency_id="agency-1", status="active")
    grant = SimpleNamespace(
        id="grant-1", agency_id="agency-1",
        team_member_id="member-1", workspace_id="workspace-1",
    )
    db = AgencyWorkspaceGrantSession(agency, member, workspace, grant)
    license_obj = SimpleNamespace(license_key="business-license", tier="business")
    monkeypatch.setattr(main, "plan_features", lambda _tier: {"agency_management": True})

    result = await remove_business_agency_team_workspace_access(
        "member-1", "workspace-1", Response(),
        license_obj=license_obj, operational_db=db,
    )

    assert result == {
        "status": "removed",
        "member_id": "member-1",
        "workspace_id": "workspace-1",
    }
    assert db.deleted == [grant]
    assert db.committed


@pytest.mark.asyncio
async def test_suspended_agency_cannot_list_client_workspaces(monkeypatch):
    import main
    from fastapi import HTTPException, Response
    from main import list_business_agency_clients

    agency = SimpleNamespace(
        id="agency-suspended", owner_license_key="business-license",
        status="suspended",
    )
    class SuspendedAgencySession:
        async def scalar(self, _statement):
            return agency

    monkeypatch.setattr(main, "plan_features", lambda _tier: {"agency_management": True})
    with pytest.raises(HTTPException) as error:
        await list_business_agency_clients(
            Response(),
            license_obj=SimpleNamespace(license_key="business-license", tier="business"),
            operational_db=SuspendedAgencySession(),
        )
    assert error.value.status_code == 404


class AgencyInvitationSession:
    def __init__(self, *rows):
        self.rows = list(rows)
        self.committed = False

    async def scalar(self, _statement):
        return self.rows.pop(0)

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_invitation_acceptance_rejects_suspended_agency():
    from fastapi import HTTPException, Response
    from main import AgencyInvitationAccept, accept_business_agency_invitation

    member = SimpleNamespace(
        id="member-1", agency_id="agency-1", status="invited",
        invitation_expires_at=datetime.utcnow() + timedelta(hours=1),
        accepted_at=None, invitation_token_hash="hash",
        invitation_expires_at_original=None, role="analyst", email="teammate@example.com",
    )
    operational = AgencyInvitationSession(member, None)
    with pytest.raises(HTTPException) as error:
        await accept_business_agency_invitation(
            AgencyInvitationAccept(token="t" * 40), Response(),
            db=AgencyInvitationSession(),
            operational_db=operational,
        )
    assert error.value.status_code == 403
    assert member.status == "invited"
    assert not operational.committed


@pytest.mark.asyncio
async def test_invitation_acceptance_handles_naive_mysql_expiry_timestamp():
    from fastapi import Response
    from main import AgencyInvitationAccept, accept_business_agency_invitation

    member = SimpleNamespace(
        id="member-2", agency_id="agency-2", status="invited",
        invitation_expires_at=datetime.utcnow() + timedelta(hours=1),
        accepted_at=None, invitation_token_hash="hash",
        role="viewer", email="viewer@example.com",
    )
    agency = SimpleNamespace(id="agency-2", owner_license_key="business-license", status="active")
    license_obj = SimpleNamespace(is_active=True, expires_at=None, tier="business")
    operational = AgencyInvitationSession(member, agency, member)
    result = await accept_business_agency_invitation(
        AgencyInvitationAccept(token="t" * 40), Response(),
        db=AgencyInvitationSession(license_obj),
        operational_db=operational,
    )
    assert result["status"] == "accepted"
    assert member.status == "active"
    assert member.invitation_token_hash is None
    assert operational.committed


@pytest.mark.parametrize(
    "email",
    [
        "owner@example.com",
        "first.last+agency@example.co.uk",
        "name@sub.example.org",
    ],
)
def test_agency_invitation_email_validation_accepts_normal_addresses(email):
    from main import _is_valid_agency_team_email

    assert _is_valid_agency_team_email(email)


@pytest.mark.parametrize(
    "email",
    [
        "has space@example.com",
        "missing-at.example.com",
        "missing-domain@",
        "name@domain",
        r"bad\sname@example.com",
    ],
)
def test_agency_invitation_email_validation_rejects_malformed_addresses(email):
    from main import _is_valid_agency_team_email

    assert not _is_valid_agency_team_email(email)


class AgencyTeamScanSession:
    def __init__(self, *rows):
        self.rows = list(rows)

    async def scalar(self, _statement):
        return self.rows.pop(0)


@pytest.mark.asyncio
async def test_agency_analyst_can_queue_connected_client_audits_under_shared_license(monkeypatch):
    import scan_queue
    from fastapi import Response
    from main import AgencyTeamScanSubmission, submit_agency_team_workspace_scans

    grant = SimpleNamespace(role="analyst")
    workspace = SimpleNamespace(id="workspace-1", display_name="Client One")
    site = SimpleNamespace(site_host="client.example")
    db = AgencyTeamScanSession(workspace, grant, site)
    owner_license = SimpleNamespace(license_key="business-owner-license", tier="business")
    identity = {
        "agency": SimpleNamespace(id="agency-1"),
        "member": SimpleNamespace(id="member-1", email="analyst@example.com"),
        "owner_license": owner_license,
    }
    captured = {}

    async def enqueue(_db, **kwargs):
        captured.update(kwargs)
        return {
            "request_id": kwargs["request_id"],
            "submitted_urls": len(kwargs["urls"]),
            "batch_count": 1,
            "new_jobs": len(kwargs["urls"]),
        }

    monkeypatch.setattr(scan_queue, "enqueue_scan_request", enqueue)
    response = Response()
    result = await submit_agency_team_workspace_scans(
        "workspace-1",
        AgencyTeamScanSubmission(
            urls=["https://client.example/", "https://client.example/products/item"],
            request_id="team-scan-request-001",
        ),
        SimpleNamespace(),
        response,
        identity=identity,
        operational_db=db,
    )

    assert result["status"] == "accepted"
    assert result["workspace_id"] == "workspace-1"
    assert captured["license_key"] == "business-owner-license"
    assert captured["package_tier"] == "business"
    assert captured["workspace_id"] == "workspace-1"
    assert captured["requested_by"] == "analyst@example.com"
    assert captured["batch_size"] == 10
    assert len(captured["urls"]) == 2
    assert response.headers["cache-control"] == "no-store, private"


@pytest.mark.asyncio
async def test_agency_viewer_cannot_queue_client_audits():
    from fastapi import HTTPException, Response
    from main import AgencyTeamScanSubmission, submit_agency_team_workspace_scans

    identity = {
        "agency": SimpleNamespace(id="agency-1"),
        "member": SimpleNamespace(id="member-1", email="viewer@example.com"),
        "owner_license": SimpleNamespace(license_key="business-owner-license", tier="business"),
    }
    with pytest.raises(HTTPException) as error:
        await submit_agency_team_workspace_scans(
            "workspace-1",
            AgencyTeamScanSubmission(
                urls=["https://client.example/"],
                request_id="team-scan-request-002",
            ),
            SimpleNamespace(),
            Response(),
            identity=identity,
            operational_db=AgencyTeamScanSession(
                SimpleNamespace(id="workspace-1", display_name="Client One"),
                SimpleNamespace(role="viewer"),
            ),
        )
    assert error.value.status_code == 403
    assert "read-only" in error.value.detail


@pytest.mark.asyncio
async def test_agency_team_audit_submission_rejects_urls_outside_connected_site():
    from fastapi import HTTPException, Response
    from main import AgencyTeamScanSubmission, submit_agency_team_workspace_scans

    identity = {
        "agency": SimpleNamespace(id="agency-1"),
        "member": SimpleNamespace(id="member-1", email="analyst@example.com"),
        "owner_license": SimpleNamespace(license_key="business-owner-license", tier="business"),
    }
    with pytest.raises(HTTPException) as error:
        await submit_agency_team_workspace_scans(
            "workspace-1",
            AgencyTeamScanSubmission(
                urls=["https://other.example/"],
                request_id="team-scan-request-003",
            ),
            SimpleNamespace(),
            Response(),
            identity=identity,
            operational_db=AgencyTeamScanSession(
                SimpleNamespace(id="workspace-1", display_name="Client One"),
                SimpleNamespace(role="analyst"),
                SimpleNamespace(site_host="client.example"),
            ),
        )
    assert error.value.status_code == 422
    assert "connected to this workspace" in error.value.detail


def test_agency_team_scan_submission_route_is_registered():
    import main

    assert "/api/v1/agency/team/workspaces/{workspace_id}/scan-batches" in main.app.openapi()["paths"]



@pytest.mark.asyncio
async def test_agency_team_login_request_locks_membership_before_cooldown_check(monkeypatch):
    import os
    import main
    from fastapi import Response
    from main import AgencyTeamLoginRequest, request_agency_team_login

    now = datetime.now(timezone.utc)
    member = SimpleNamespace(id="member-1", agency_id="agency-1", status="active")
    agency = SimpleNamespace(id="agency-1", owner_license_key="business-license", status="active")
    recent = SimpleNamespace(created_at=now - timedelta(seconds=10))

    class OperationalSession:
        def __init__(self):
            self.calls = []
            self.execute_calls = []
        async def scalar(self, statement):
            self.calls.append(statement)
            return [
                SimpleNamespace(email="teammate@example.com"),
                member,
                agency,
                member,
                recent,
            ][len(self.calls) - 1]
        async def execute(self, statement):
            self.execute_calls.append(statement)
            return SimpleNamespace(rowcount=1)
        async def commit(self):
            raise AssertionError("A cooldown response must not issue a new challenge.")

    class LicenseSession:
        async def scalar(self, _statement):
            return SimpleNamespace(license_key="business-license", is_active=True, tier="business")

    operational = OperationalSession()
    monkeypatch.setenv("ACCOUNT_AUTH_SECRET", "x" * 40)
    monkeypatch.setattr(main, "_license_is_current", lambda _license: True)
    monkeypatch.setattr(main, "plan_features", lambda _tier: {"agency_management": True})

    result = await request_agency_team_login(
        AgencyTeamLoginRequest(email="teammate@example.com"),
        Response(),
        db=LicenseSession(),
        operational_db=operational,
    )

    assert result["status"] == "accepted"
    assert len(operational.calls) == 5
    assert len(operational.execute_calls) == 1
    assert operational.calls[0]._for_update_arg is not None
    assert operational.calls[2]._for_update_arg is not None
    assert operational.calls[3]._for_update_arg is not None



def test_agency_invitation_mutations_follow_agency_first_lock_order():
    import inspect
    import main

    invite_source = inspect.getsource(main.invite_business_agency_team_member)
    accept_source = inspect.getsource(main.accept_business_agency_invitation)
    suspend_source = inspect.getsource(main.admin_update_business_agency)

    invite_agency_lock = invite_source.index("AgencyAccount.owner_license_key")
    invite_member_lock = invite_source.index("AgencyTeamMember.normalized_email")
    assert ".with_for_update()" in invite_source[invite_agency_lock:invite_member_lock]

    accept_candidate = accept_source.index("candidate = await operational_db.scalar")
    accept_agency_lock = accept_source.index("AgencyAccount.id == candidate.agency_id")
    accept_member_lock = accept_source.index("AgencyTeamMember.id == candidate.id")
    assert accept_candidate < accept_agency_lock < accept_member_lock
    assert ".with_for_update()" in accept_source[accept_agency_lock:accept_member_lock]

    suspend_agency_lock = suspend_source.index("AgencyAccount.id == agency_id")
    suspend_invite_revoke = suspend_source.index("AgencyTeamMember.status == \"invited\"")
    assert suspend_agency_lock < suspend_invite_revoke
    invitation_update = suspend_source[suspend_invite_revoke:]
    assert ".values(" in invitation_update
    assert "invitation_token_hash=None" in invitation_update



def test_agency_invitation_mutations_follow_agency_first_lock_order():
    import inspect
    import main

    invite_source = inspect.getsource(main.invite_business_agency_team_member)
    accept_source = inspect.getsource(main.accept_business_agency_invitation)
    suspend_source = inspect.getsource(main.admin_update_business_agency)

    invite_agency_lock = invite_source.index("AgencyAccount.owner_license_key")
    invite_member_lock = invite_source.index("AgencyTeamMember.normalized_email")
    assert ".with_for_update()" in invite_source[invite_agency_lock:invite_member_lock]

    accept_candidate = accept_source.index("candidate = await operational_db.scalar")
    accept_agency_lock = accept_source.index("AgencyAccount.id == candidate.agency_id")
    accept_member_lock = accept_source.index("AgencyTeamMember.id == candidate.id")
    assert accept_candidate < accept_agency_lock < accept_member_lock
    assert ".with_for_update()" in accept_source[accept_agency_lock:accept_member_lock]

    suspend_agency_lock = suspend_source.index("AgencyAccount.id == agency_id")
    suspend_invite_revoke = suspend_source.index('AgencyTeamMember.status == "invited"')
    assert suspend_agency_lock < suspend_invite_revoke
    invitation_revoke = suspend_source[suspend_invite_revoke:]
    assert ".values(" in invitation_revoke
    assert "invitation_token_hash=None" in invitation_revoke


def test_agency_wordpress_connection_mutations_share_tenant_lock_order():
    import inspect
    import main

    issue_token = inspect.getsource(main.create_agency_website_connection_token)
    register_site = inspect.getsource(main.register_agency_wordpress_site)

    issue_agency_lock = issue_token.index("AgencyAccount.owner_license_key")
    issue_workspace_lock = issue_token.index("AgencyClientWorkspace.id")
    assert ".with_for_update()" in issue_token[issue_agency_lock:issue_workspace_lock]
    assert ".with_for_update()" in issue_token[issue_workspace_lock:]

    candidate_lookup = register_site.index("candidate = await operational_db.scalar")
    register_agency_lock = register_site.index("AgencyAccount.id == candidate.agency_id")
    register_workspace_lock = register_site.index("AgencyClientWorkspace.id == candidate.workspace_id")
    challenge_lock = register_site.index("AgencyWebsiteConnectChallenge.id == candidate.id")
    assert candidate_lookup < register_agency_lock < register_workspace_lock < challenge_lock
    assert ".with_for_update()" in register_site[register_agency_lock:register_workspace_lock]
    assert ".with_for_update()" in register_site[register_workspace_lock:challenge_lock]
    assert ".with_for_update()" in register_site[challenge_lock:]


def test_agency_wordpress_site_registration_rechecks_single_active_workspace_after_lock():
    import inspect
    import main

    source = inspect.getsource(main.register_agency_wordpress_site)
    workspace_lock = source.index("AgencyClientWorkspace.id == candidate.workspace_id")
    active_site_check = source.index("active_site = await operational_db.scalar")
    assert workspace_lock < active_site_check
    assert "AgencyClientWebsite.status == \"active\"" in source[active_site_check:]


class BusinessAgencyTeamListSession:
    def __init__(self, agency, members, access_rows=()):
        self.agency = agency
        self.members = list(members)
        self.access_rows = list(access_rows)
        self.execute_calls = 0

    async def scalar(self, _statement):
        return self.agency

    async def execute(self, _statement):
        self.execute_calls += 1
        if self.execute_calls == 1:
            return SimpleNamespace(scalar_one=lambda: len(self.members))
        if self.execute_calls == 2:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.members))
        return SimpleNamespace(all=lambda: self.access_rows)


@pytest.mark.asyncio
async def test_agency_team_list_exposes_invitation_expiry_without_token_material(monkeypatch):
    import main
    from fastapi import Response
    from main import list_business_agency_team

    expires = datetime.now(timezone.utc) + timedelta(hours=12)
    member = SimpleNamespace(
        id="member-invited", email="invitee@example.com", role="analyst",
        status="invited", created_at=datetime.now(timezone.utc),
        accepted_at=None, invitation_expires_at=expires,
    )
    agency = SimpleNamespace(id="agency-1", status="active")
    db = BusinessAgencyTeamListSession(agency, [member])
    monkeypatch.setattr(main, "plan_features", lambda _tier: {"agency_management": True})

    result = await list_business_agency_team(
        Response(),
        limit=100,
        offset=0,
        workspace_ids=[],
        license_obj=SimpleNamespace(license_key="business-license", tier="business"),
        operational_db=db,
    )

    assert result["items"][0]["invitation_expires_at"] == expires.isoformat()
    assert "invitation_token_hash" not in result["items"][0]
    assert "token" not in result["items"][0]


class AgencyWebsiteStatusSession:
    def __init__(self, agency, workspace, site):
        self.rows = [agency, workspace, site]

    async def scalar(self, _statement):
        return self.rows.pop(0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("last_seen", "expected_health"),
    [
        (datetime.now(timezone.utc) - timedelta(days=1), "healthy"),
        (datetime.now(timezone.utc) - timedelta(days=8), "stale"),
        (None, "stale"),
        (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=2), "healthy"),
    ],
)
async def test_agency_client_website_status_reports_heartbeat_health(
    monkeypatch, last_seen, expected_health
):
    import main
    from fastapi import Response
    from main import get_agency_client_website

    agency = SimpleNamespace(id="agency-1", owner_license_key="business-license", status="active")
    workspace = SimpleNamespace(id="workspace-1")
    site = SimpleNamespace(
        id="site-1", site_url="https://client.example", site_host="client.example",
        admin_email="admin@client.example", plugin_version="1.2.3",
        connected_at=datetime.now(timezone.utc), last_seen_at=last_seen,
    )
    monkeypatch.setattr(main, "plan_features", lambda _tier: {"agency_management": True})
    response = Response()
    result = await get_agency_client_website(
        "workspace-1", response,
        license_obj=SimpleNamespace(license_key="business-license", tier="business"),
        operational_db=AgencyWebsiteStatusSession(agency, workspace, site),
    )

    assert result["connected"] is True
    assert result["connection_health"] == expected_health
    assert result["health_checked_at"]
    assert result["last_seen_at"] == last_seen.isoformat() if last_seen else result["last_seen_at"] is None
    assert response.headers["cache-control"] == "no-store, private"


@pytest.mark.asyncio
async def test_agency_client_website_status_distinguishes_unconnected_workspace(monkeypatch):
    import main
    from fastapi import Response
    from main import get_agency_client_website

    agency = SimpleNamespace(id="agency-1", owner_license_key="business-license", status="active")
    workspace = SimpleNamespace(id="workspace-1")
    monkeypatch.setattr(main, "plan_features", lambda _tier: {"agency_management": True})
    result = await get_agency_client_website(
        "workspace-1", Response(),
        license_obj=SimpleNamespace(license_key="business-license", tier="business"),
        operational_db=AgencyWebsiteStatusSession(agency, workspace, None),
    )

    assert result["connected"] is False
    assert result["connection_health"] == "not_connected"
    assert result["health_checked_at"]


def test_agency_workspace_grant_mutations_follow_agency_member_workspace_lock_order():
    import inspect
    import main

    grant_source = inspect.getsource(main.set_business_agency_team_workspace_access)
    remove_source = inspect.getsource(main.remove_business_agency_team_workspace_access)

    grant_agency = grant_source.index("AgencyAccount.owner_license_key")
    grant_member = grant_source.index("AgencyTeamMember.id == member_id")
    grant_workspace = grant_source.index("AgencyClientWorkspace.id == workspace_id")
    grant_access = grant_source.index("AgencyWorkspaceAccess.agency_id == agency.id")
    assert grant_agency < grant_member < grant_workspace < grant_access
    assert ".with_for_update()" in grant_source[grant_agency:grant_member]
    assert ".with_for_update()" in grant_source[grant_member:grant_workspace]
    assert ".with_for_update()" in grant_source[grant_workspace:grant_access]

    remove_agency = remove_source.index("AgencyAccount.owner_license_key")
    remove_member = remove_source.index("AgencyTeamMember.id == member_id")
    remove_access = remove_source.index("AgencyWorkspaceAccess.agency_id == agency.id")
    assert remove_agency < remove_member < remove_access
    assert ".with_for_update()" in remove_source[remove_agency:remove_member]
    assert ".with_for_update()" in remove_source[remove_member:remove_access]
    assert 'AgencyTeamMember.status == "active"' in remove_source[remove_member:remove_access]


def test_agency_workspace_create_and_update_lock_agency_before_workspace():
    import inspect
    import main

    create_source = inspect.getsource(main.create_business_agency_client)
    update_source = inspect.getsource(main.update_business_agency_client)
    suspend_source = inspect.getsource(main.admin_update_business_agency)

    create_agency_lock = create_source.index("AgencyAccount.owner_license_key")
    create_insert = create_source.index("operational_db.add(item)")
    assert create_agency_lock < create_insert
    assert ".with_for_update()" in create_source[create_agency_lock:create_insert]
    assert 'agency.status != "active"' in create_source[create_agency_lock:create_insert]

    update_agency_lock = update_source.index("AgencyAccount.owner_license_key")
    update_workspace_lock = update_source.index("AgencyClientWorkspace.id == workspace_id")
    update_commit = update_source.index("await operational_db.commit()")
    assert update_agency_lock < update_workspace_lock < update_commit
    assert ".with_for_update()" in update_source[update_agency_lock:update_workspace_lock]
    assert ".with_for_update()" in update_source[update_workspace_lock:update_commit]
    assert 'agency.status != "active"' in update_source[update_agency_lock:update_workspace_lock]

    suspend_agency_lock = suspend_source.index("AgencyAccount.id == agency_id")
    assert ".with_for_update()" in suspend_source[suspend_agency_lock:]


@pytest.mark.asyncio
async def test_agency_workspace_creation_rejects_suspended_agency_before_insert(monkeypatch):
    import main
    from fastapi import HTTPException, Response
    from main import AgencyClientWorkspaceCreate, create_business_agency_client

    class OperationalSession:
        def __init__(self):
            self.added = []
            self.committed = False
            self.statement = None

        async def scalar(self, statement):
            self.statement = statement
            return SimpleNamespace(id="agency-1", status="suspended")

        def add(self, item):
            self.added.append(item)

        async def commit(self):
            self.committed = True

    operational = OperationalSession()
    monkeypatch.setattr(main, "plan_features", lambda _tier: {"agency_management": True})

    with pytest.raises(HTTPException) as error:
        await create_business_agency_client(
            AgencyClientWorkspaceCreate(display_name="New Client"),
            Response(),
            license_obj=SimpleNamespace(license_key="business-license", tier="business"),
            operational_db=operational,
        )

    assert error.value.status_code == 409
    assert operational.added == []
    assert operational.committed is False
    assert operational.statement._for_update_arg is not None


class AgencyArchiveSession:
    def __init__(self, agency, workspace, site, challenges):
        self.rows = [agency, workspace, site]
        self.challenges = challenges
        self.committed = False

    async def scalar(self, _statement):
        return self.rows.pop(0)

    async def execute(self, statement):
        self.statement = statement
        return SimpleNamespace(rowcount=len(self.challenges))

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_archiving_agency_workspace_revokes_plugin_credential_and_pending_tokens(monkeypatch):
    import main
    from fastapi import Response
    from main import AgencyClientWorkspaceUpdate, update_business_agency_client

    agency = SimpleNamespace(id="agency-archive", status="active", owner_license_key="business-license")
    workspace = SimpleNamespace(
        id="workspace-archive", agency_id=agency.id, display_name="Client",
        external_reference=None, status="active", updated_at=None,
    )
    site = SimpleNamespace(
        agency_id=agency.id, workspace_id=workspace.id, status="active",
        site_token_hash="hashed-live-site-token", disconnected_at=None,
    )
    challenges = [
        SimpleNamespace(agency_id=agency.id, workspace_id=workspace.id, consumed_at=None),
        SimpleNamespace(agency_id=agency.id, workspace_id=workspace.id, consumed_at=None),
    ]
    db = AgencyArchiveSession(agency, workspace, site, challenges)
    monkeypatch.setattr(main, "plan_features", lambda _tier: {"agency_management": True})

    result = await update_business_agency_client(
        workspace.id, AgencyClientWorkspaceUpdate(status="archived"), Response(),
        license_obj=SimpleNamespace(license_key="business-license", tier="business"),
        operational_db=db,
    )

    assert result["status"] == "archived"
    assert result["connection_revoked"] is True
    assert site.status == "disconnected"
    assert site.site_token_hash is None
    assert site.disconnected_at is not None
    assert "UPDATE AGENCY_WEBSITE_CONNECT_CHALLENGES" in str(db.statement).upper()
    assert "consumed_at" in str(db.statement).lower()
    assert db.committed


@pytest.mark.asyncio
async def test_archiving_workspace_without_connections_is_safe(monkeypatch):
    import main
    from fastapi import Response
    from main import AgencyClientWorkspaceUpdate, update_business_agency_client

    agency = SimpleNamespace(id="agency-empty", status="active", owner_license_key="business-license")
    workspace = SimpleNamespace(
        id="workspace-empty", agency_id=agency.id, display_name="Empty",
        external_reference=None, status="active", updated_at=None,
    )
    db = AgencyArchiveSession(agency, workspace, None, [])
    monkeypatch.setattr(main, "plan_features", lambda _tier: {"agency_management": True})

    result = await update_business_agency_client(
        workspace.id, AgencyClientWorkspaceUpdate(status="archived"), Response(),
        license_obj=SimpleNamespace(license_key="business-license", tier="business"),
        operational_db=db,
    )

    assert result["status"] == "archived"
    assert result["connection_revoked"] is False
    assert db.committed


def test_customer_portal_explains_wordpress_revocation_after_archiving():
    from pathlib import Path

    portal = Path(__file__).resolve().parents[1] / "customer_portal.html"
    source = portal.read_text(encoding="utf-8")
    assert "updated.connection_revoked" in source
    assert "WordPress credential and unused connection codes were revoked" in source
    assert "reconnect the site after reactivation" in source

def test_agency_team_workspace_audit_access_uses_workspace_grant_lock_order_and_tenant_scope():
    import inspect
    import main

    results_source = inspect.getsource(main.list_agency_team_workspace_audit_results)
    audits_source = inspect.getsource(main.list_agency_team_workspace_audits)
    submit_source = inspect.getsource(main.submit_agency_team_workspace_scans)

    for source in (results_source, audits_source, submit_source):
        workspace_lock = source.index("AgencyClientWorkspace.id == workspace_id")
        grant_lock = source.index("AgencyWorkspaceAccess.agency_id == identity[\"agency\"].id")
        assert workspace_lock < grant_lock
        assert ".with_for_update()" in source[workspace_lock:grant_lock]
        assert ".with_for_update()" in source[grant_lock:]

    assert 'ScanBatch.license_key == identity["agency"].owner_license_key' in audits_source
    assert 'ScanBatch.license_key == identity["agency"].owner_license_key' in results_source
    site_lock = submit_source.index("AgencyClientWebsite.agency_id == identity[\"agency\"].id")
    assert grant_lock < site_lock
    assert ".with_for_update()" in submit_source[site_lock:]



def test_agency_owner_audit_results_support_bounded_pagination():
    import inspect
    import main

    source = inspect.getsource(main.list_business_agency_client_audit_results)
    assert "limit: int = Query(25, ge=1, le=100)" in source
    assert "offset: int = Query(0, ge=0, le=1000000)" in source
    assert ".offset(offset).limit(limit)" in source


def test_agency_owner_portal_loads_all_saved_findings_in_pages():
    from pathlib import Path

    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index("async function loadAgencyClientAuditResults(")
    end = portal.index("async function loadAgencyClientAudits(", start)
    source = portal[start:end]
    assert "const pageSize = 25;" in source
    assert '"&limit=" + pageSize + "&offset=" + offset' in source
    assert "Load more saved findings" in source
    assert "loadPage(true)" in source
    assert "offset += items.length;" in source



def test_agency_website_disconnect_is_idempotent_and_uses_latest_tenant_site():
    import inspect
    import main

    source = inspect.getsource(main.disconnect_agency_client_website)
    agency_lock = source.index("AgencyAccount.owner_license_key")
    workspace_lock = source.index("AgencyClientWorkspace.id == workspace_id")
    site_lookup = source.index("site = await operational_db.scalar")
    challenge_lock = source.index("AgencyWebsiteConnectChallenge.agency_id")
    assert agency_lock < workspace_lock < site_lookup < challenge_lock
    site_query = source[site_lookup:challenge_lock]
    assert "AgencyClientWebsite.agency_id == agency.id" in site_query
    assert "AgencyClientWebsite.workspace_id == workspace.id" in site_query
    assert "AgencyClientWebsite.connected_at.desc()" in site_query
    assert "AgencyClientWebsite.id.desc()" in site_query
    assert ".limit(1).with_for_update()" in site_query
    assert 'if site.status == "disconnected":' in source
    already_branch = source[source.index('if site.status == "disconnected":'):source.index('if site.status != "active":')]
    assert '"status": "already_disconnected"' in already_branch
    assert "await operational_db.commit()" not in already_branch
    assert "site.disconnected_at = now" in source
    assert 'response.headers["Pragma"] = "no-cache"' in source


def test_admin_agency_detail_caps_website_connections_per_workspace_and_reports_full_counts():
    import inspect

    from main import admin_get_business_agency_detail

    source = inspect.getsource(admin_get_business_agency_detail)
    assert "func.row_number().over(" in source
    assert "partition_by=AgencyClientWebsite.workspace_id" in source
    assert "ranked_website_ids.c.site_rank <= website_offset + website_limit" in source
    assert "website_count_rows" in source
    assert '"website_connection_count": website_counts.get(item.id, 0)' in source
    assert '"website_connections_truncated": website_offset + len(websites_by_workspace.get(item.id, [])) < website_counts.get(item.id, 0)' in source


def test_admin_agency_detail_ui_displays_website_counts_and_per_workspace_truncation():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "admin_portal.html").read_text(encoding="utf-8")
    assert "workspace.website_connection_count" in source
    assert "workspace.website_connections_truncated" in source
    assert '"Showing latest "+workspace.website_connections.length+" of "+workspace.website_connection_count' in source



def test_agency_workspace_archive_and_disconnect_bulk_revoke_pending_connection_challenges():
    import inspect
    import main

    archive_source = inspect.getsource(main.update_business_agency_client)
    disconnect_source = inspect.getsource(main.disconnect_agency_client_website)

    for source in (archive_source, disconnect_source):
        assert "update(AgencyWebsiteConnectChallenge)" in source
        assert "AgencyWebsiteConnectChallenge.consumed_at.is_(None)" in source
        assert ".values(consumed_at=now)" in source
        assert ".scalars().all()" not in source



def test_agency_client_inventory_includes_latest_website_status_in_one_page_scoped_query():
    import inspect
    import main

    source = inspect.getsource(main.list_business_agency_clients)
    assert "AgencyClientWebsite.workspace_id.in_(workspace_ids)" in source
    assert "AgencyClientWebsite.agency_id == agency.id" in source
    assert "AgencyClientWebsite.status == \"active\"" in source
    assert "sql_func.row_number().over(" in source
    assert "partition_by=AgencyClientWebsite.workspace_id" in source
    assert "ranked_websites.c.site_rank == 1" in source
    assert '"website": website_by_workspace.get(item.id' in source
    assert ".scalars().all()" not in source[source.index("ranked_websites ="):source.index("response.headers")]


def test_agency_client_portal_uses_batched_website_status_and_keeps_manual_refresh():
    from pathlib import Path

    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index("async function loadAgencyDashboard(")
    end = portal.index("async function loadAgencyClientAuditResults(", start)
    source = portal[start:end]
    assert "refreshWebsiteStatus(item.website || {connected: false})" in source
    assert "async function refreshWebsiteStatus(initialData = null)" in source
    assert "if (!website) {" in source
    assert '"/website"' in source
    assert 'refreshWebsite.addEventListener("click", () => refreshWebsiteStatus())' in source



def test_agency_team_workspace_access_save_preserves_grants_for_unloaded_client_pages():
    from pathlib import Path

    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index('saveAccess.addEventListener("click"')
    end = portal.index('accessEditor.append(accessLabel, accessSelect, roleLabel, accessRole, saveAccess);', start)
    source = portal[start:end]

    assert 'const visibleWorkspaceIds = new Set(' in source
    assert 'visibleWorkspaceIds.has(workspace.workspace_id) && !selected.has(workspace.workspace_id)' in source
    assert 'if (!selected.has(workspace.workspace_id))' not in source
    assert 'for (const workspaceId of selected)' in source



def test_agency_team_inventory_is_paginated_and_grants_are_scoped_to_loaded_workspaces():
    import inspect
    import main

    source = inspect.getsource(main.list_business_agency_team)
    assert "limit: int = Query(default=100, ge=1, le=100)" in source
    assert "offset: int = Query(default=0, ge=0, le=1000000)" in source
    assert "func.count(AgencyTeamMember.id)" in source
    assert ".offset(offset).limit(limit)" in source
    assert "workspace_ids: list[str] = Query(default=[], max_length=100)" in source
    assert "AgencyWorkspaceAccess.workspace_id.in_(workspace_ids)" in source
    assert "AgencyClientWorkspace.agency_id == agency.id" in source
    assert "if member_ids and workspace_ids:" in source
    assert '"has_more": offset + len(members) < total' in source
    assert ".limit(500)" not in source


def test_agency_team_portal_loads_member_pages_with_only_visible_workspace_grants():
    from pathlib import Path

    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index("async function loadAgencyTeam(")
    end = portal.index("async function inviteAgencyTeam(", start)
    source = portal[start:end]
    assert "async function loadAgencyTeam(append = false)" in source
    assert 'query.set("limit", "100")' in source
    assert 'query.set("offset", String(agencyTeamOffset))' in source
    assert 'query.append("workspace_ids", option.value)' in source
    assert "agencyTeamRequestVersion" in source
    assert "accountSessionVersion" in source
    assert "if (!append) container.replaceChildren();" in source
    assert "data.page?.has_more" in source
    assert 'id="loadMoreAgencyTeam"' in portal
    assert "loadAgencyTeam(true)" in portal


def test_account_clear_invalidates_pending_agency_team_page_requests():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index("function clearAccountView()")
    end = portal.index('$("requestLoginCode")', start)
    source = portal[start:end]
    assert "agencyTeamRequestVersion += 1;" in source
    assert '$("loadMoreAgencyTeam").hidden = true;' in source


def test_agency_team_workspace_listing_locks_current_grants_in_stable_order():
    import inspect
    import main

    source = inspect.getsource(main.list_agency_team_workspaces)
    order_by = source.index("order_by(AgencyClientWorkspace.id.asc())")
    lock = source.index(".with_for_update()", order_by)
    sort_for_display = source.index("rows.sort(", lock)

    assert order_by < lock < sort_for_display
    assert "AgencyWorkspaceAccess.team_member_id == identity[\"member\"].id" in source
    assert "AgencyClientWorkspace.agency_id == identity[\"agency\"].id" in source
    assert "AgencyClientWorkspace.status == \"active\"" in source

def test_admin_agency_detail_pagination_errors_are_session_guarded():
    portal = (Path(__file__).resolve().parents[1] / "admin_portal.html").read_text(encoding="utf-8")
    start = portal.index("async function showAgencyDetail(")
    end = portal.index("async function refreshAgencies()", start)
    source = portal[start:end]

    assert 'if(requestVersion===agencyDetailRequestVersion&&sessionVersion===adminSessionVersion){moreSites.disabled=false;status(error.message,"error")}' in source
    assert source.count('if(requestVersion===agencyDetailRequestVersion&&sessionVersion===adminSessionVersion){more.disabled=false;status(error.message,"error")}') == 2


def test_agency_wordpress_connection_token_expiry_is_checked_after_locks():
    import inspect
    import main

    source = inspect.getsource(main.register_agency_wordpress_site)
    candidate_lookup = source.index("candidate = await operational_db.scalar")
    agency_lock = source.index("AgencyAccount.id == candidate.agency_id")
    workspace_lock = source.index("AgencyClientWorkspace.id == candidate.workspace_id")
    challenge_lock = source.index("AgencyWebsiteConnectChallenge.id == candidate.id")
    entitlement_lookup = source.index("owner_license = await db.scalar")
    expiry_clock = source.index("now = datetime.now(timezone.utc)")
    expiry_check = source.index("if expires <= now")

    assert candidate_lookup < agency_lock < workspace_lock < challenge_lock
    assert challenge_lock < entitlement_lookup < expiry_clock < expiry_check
