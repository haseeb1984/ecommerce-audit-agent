from pathlib import Path


def test_customer_report_filter_shows_matching_empty_state():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(
        encoding="utf-8"
    )
    start = portal.index("function renderReports()")
    end = portal.index("async function loadEvidencePage()", start)
    renderer = portal[start:end]

    assert '$("reportFilter").value.trim()' in renderer
    assert '"No saved reports match this website filter."' in renderer
    assert '"No saved reports yet."' in renderer
