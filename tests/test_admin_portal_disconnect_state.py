from pathlib import Path


def test_admin_disconnect_empty_client_row_spans_all_columns():
    portal = (Path(__file__).resolve().parents[1] / "admin_portal.html").read_text(
        encoding="utf-8"
    )
    start = portal.index("function clearAdminData(")
    end = portal.index('$("createClientApiKey").addEventListener', start)
    clear_handler = portal[start:end]

    assert 'cell.colSpan=11;' in clear_handler
    assert 'td.colSpan=11;' in portal
