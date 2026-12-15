from __future__ import annotations

from fastapi.testclient import TestClient

from factoring.web import create_app


def _make_client() -> TestClient:
    app = create_app(db_path=":memory:", seed_default=True)
    return TestClient(app)


def test_workbench_renders_seeded_scenarios_and_openapi_docs():
    client = _make_client()

    res = client.get("/")
    assert res.status_code == 200
    assert "Helvetia Import Factor" in res.text
    assert "CH-2026-001" in res.text
    assert "PUG-B-CLEAN" in res.text

    docs = client.get("/openapi.json")
    assert docs.status_code == 200
    paths = docs.json()["paths"]
    assert "/invoices" in paths
    assert "/receivables/{receivable_id}/execute-pug" in paths
    assert "/settlements/{settlement_id}/settle" in paths


def test_api_scenario_dispute_vs_pug_via_clock_advance():
    client = _make_client()

    # Load Scenario 5 cleanly
    r = client.post("/scenarios/dispute_vs_pug")
    assert r.status_code == 200

    # Advance clock +125d -> PUG-B becomes eligible, PUG-A stays frozen
    clk = client.post("/clock/advance", json={"days": 125})
    assert clk.status_code == 200
    assert clk.json()["today"] == "2026-05-07"

    runtime = client.app.state.runtime
    receivables = runtime.repo.list_receivables()
    by_inv_num = {runtime.repo.get_invoice(rc.invoice_id).invoice_number: rc for rc in receivables}
    rcv_a = by_inv_num["PUG-A-DISPUTED"]
    rcv_b = by_inv_num["PUG-B-CLEAN"]

    # PUG on disputed A fails with 409
    pug_a = client.post(f"/receivables/{rcv_a.id}/execute-pug")
    assert pug_a.status_code == 409

    # PUG on undisputed B succeeds even though limit is revoked
    pug_b = client.post(f"/receivables/{rcv_b.id}/execute-pug")
    assert pug_b.status_code == 200
    body = pug_b.json()
    assert body["receivable"]["status"] == "GUARANTEE_PAID"
    assert body["settlement"]["net_amount"] == "69440.00"

    # Settle the PUG payout
    stl_id = body["settlement"]["id"]
    settled = client.post(f"/settlements/{stl_id}/settle")
    assert settled.status_code == 200
    assert settled.json()["status"] == "SETTLED"


def test_api_external_inspector_masks_compliance_sar_note():
    client = _make_client()
    client.post("/scenarios/phantom_cargo")

    runtime = client.app.state.runtime
    inv = runtime.repo.list_invoices()[0]

    rej = client.post(
        f"/invoices/{inv.id}/kyt-decision",
        json={"approve": False, "internal_note": "MROS SAR #2026-99 filed"},
    )
    assert rej.status_code == 200
    assert rej.json()["invoice"]["status"] == "REJECTED"

    internal = client.get(f"/invoices/{inv.id}/inspector?external_view=false").json()
    external = client.get(f"/invoices/{inv.id}/inspector?external_view=true").json()

    assert any("MROS SAR" in f["message"] for f in internal["gate_findings"])
    assert not any("MROS SAR" in f["message"] for f in external["gate_findings"])
    assert external["audit_events"] == []

    # Verify Jinja2 inspector renders both internal and external-masked HTML cleanly
    html_int = client.get(f"/?inspect_kind=invoice&inspect_id={inv.id}&external_view=false")
    html_ext = client.get(f"/?inspect_kind=invoice&inspect_id={inv.id}&external_view=true")
    assert html_int.status_code == 200 and "MROS SAR" in html_int.text
    assert html_ext.status_code == 200 and "MROS SAR" not in html_ext.text


def test_ui_receivable_inspector_and_scenario_switch():
    client = _make_client()
    r = client.post("/ui/scenarios/dispute_vs_pug", follow_redirects=True)
    assert r.status_code == 200
    rcv = client.app.state.runtime.repo.list_receivables()[0]
    insp_html = client.get(f"/?inspect_kind=receivable&inspect_id={rcv.id}")
    assert insp_html.status_code == 200
    assert "Derived Risk" in insp_html.text

