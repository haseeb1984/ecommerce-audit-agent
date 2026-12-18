from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Response


class QueryResult:
    def __init__(self, rows=(), count=0):
        self.rows = rows
        self.count = count

    def all(self):
        return self.rows

    def scalar_one(self):
        return self.count


class WorkspaceStatusSession:
    def __init__(self, workspaces, websites):
        self.results = [QueryResult(workspaces), QueryResult(count=len(workspaces)), QueryResult(websites)]
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        return self.results.pop(0)


@pytest.mark.asyncio
async def test_agency_team_workspace_page_reports_connection_health_without_unassigned_sites():
    import main

    now = datetime.now(timezone.utc)
    workspaces = [
        (SimpleNamespace(id="healthy", display_name="Alpha"), "analyst"),
        (SimpleNamespace(id="stale", display_name="Beta"), "admin"),
        (SimpleNamespace(id="disconnected", display_name="Gamma"), "viewer"),
    ]
    websites = [
        SimpleNamespace(
            workspace_id="healthy",
            site_host="alpha.example",
            plugin_version="1.2.3",
            last_seen_at=now,
        ),
        SimpleNamespace(
            workspace_id="stale",
            site_host="beta.example",
            plugin_version="1.2.2",
            last_seen_at=(now - timedelta(days=8)).replace(tzinfo=None),
        ),
    ]
    session = WorkspaceStatusSession(workspaces, websites)
    identity = {"agency": SimpleNamespace(id="agency-1"), "member": SimpleNamespace(id="member-1")}

    result = await main.list_agency_team_workspaces(
        Response(), limit=100, offset=0, identity=identity, operational_db=session,
    )

    by_id = {item["id"]: item for item in result["items"]}
    assert by_id["healthy"]["website"]["connection_health"] == "healthy"
    assert by_id["healthy"]["website"]["site_host"] == "alpha.example"
    assert by_id["stale"]["website"]["connection_health"] == "stale"
    assert by_id["stale"]["website"]["last_seen_at"].endswith("+00:00")
    assert by_id["disconnected"]["website"]["connected"] is False
    assert "site_host" not in by_id["disconnected"]["website"]
    assert result["page"]["total"] == 3
    website_query = str(session.statements[2])
    assert "agency_client_websites" in website_query
    assert "workspace_id IN" in website_query
    assert "agency_id" in website_query and "status" in website_query


def test_agency_team_portal_blocks_submission_until_client_site_is_connected():
    portal = (Path(__file__).resolve().parents[1] / "agency_portal.html").read_text(encoding="utf-8")

    assert 'website.connection_health==="healthy"?"healthy":"heartbeat stale"' in portal
    assert 'submitButton.disabled=!canSubmit||!website.connected;' in portal
    assert "Website not connected. Ask your agency owner to connect the client's WordPress site" in portal
    assert 'button.textContent=historyLoaded?"Refresh audit progress":"View audit history"' in portal
