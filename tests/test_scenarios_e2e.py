from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from factoring.adapters import (
    MockCreditBureauAdapter,
    MockCrossLenderHashRegistry,
    MockKybSanctionsAdapter,
)
from factoring.domain import (
    ZERO,
    AgingStage,
    ComplianceStatus,
    CoverageStatus,
    CreditNoteReason,
    Currency,
    DisputeCategory,
    DisputeStatus,
    DomainEventType,
    ExecutionForm,
    GoverningLaw,
    Invoice,
    InvoiceStatus,
    NoaStatus,
    NotEligibleForPugError,
    PartyRole,
    ReceivableStatus,
    SettlementStatus,
    SettlementType,
    ShippingDoc,
    SimulationClock,
)
from factoring.services import FactoringService
from factoring.storage import SqliteRepository


def _build_service(start_date: date = date(2026, 1, 2)):
    repo = SqliteRepository(":memory:")
    clock = SimulationClock(start_date)
    kyb = MockKybSanctionsAdapter()
    bureau = MockCreditBureauAdapter()
    registry = MockCrossLenderHashRegistry()
    svc = FactoringService(repo=repo, clock=clock, kyb_adapter=kyb, credit_bureau=bureau, hash_registry=registry)
    return svc, repo, clock, registry


def test_scenario_1_ch_corridor_waiver_gate_resubmission_and_remittance():
    svc, repo, clock, _ = _build_service()

    ef, _ = svc.register_party(PartyRole.EXPORT_FACTOR, "AsiaTrade Factor Ltd", "SG-EF-1", "SG")
    buyer, _ = svc.register_party(PartyRole.BUYER, "Helvetia Precision AG", "CHE-111.222.333", "CH")
    seller, _ = svc.register_party(PartyRole.SELLER, "Shenzhen Optics Co", "CN-SEL-1", "CN")

    agr = svc.create_agreement(ef.id, Currency.CHF, commission_bps=75, master_assignment_form=ExecutionForm.NONE)
    limit, report = svc.request_credit_limit(agr.id, buyer.id, seller.id, Decimal("200000.00"), auto_approve=True)
    assert report.rating == "AA-"

    # Attempt 1: ELECTRONIC + anti-assignment without waiver -> REJECTED under CH law
    inv1, rcv1, _ = svc.submit_invoice(
        agreement_id=agr.id,
        seller_id=seller.id,
        buyer_id=buyer.id,
        invoice_number="CH-2026-001",
        governing_law=GoverningLaw.CH,
        issue_date=clock.today(),
        due_date=date(2026, 2, 1),
        face_amount=Decimal("100000.00"),
        currency=Currency.CHF,
        anti_assignment_clause_present=True,
        buyer_waiver_verified=False,
        execution_form=ExecutionForm.ELECTRONIC,
    )
    assert inv1.status == InvoiceStatus.REJECTED
    assert rcv1 is None
    assert repo.get_limit(limit.id).utilized_amount == ZERO

    # Attempt 2: same invoice_number resubmitted cleanly with ZertES QES + buyer waiver -> FACTORED
    inv2, rcv2, noa2 = svc.submit_invoice(
        agreement_id=agr.id,
        seller_id=seller.id,
        buyer_id=buyer.id,
        invoice_number="CH-2026-001",
        governing_law=GoverningLaw.CH,
        issue_date=clock.today(),
        due_date=date(2026, 2, 1),
        face_amount=Decimal("100000.00"),
        currency=Currency.CHF,
        anti_assignment_clause_present=True,
        buyer_waiver_verified=True,
        execution_form=ExecutionForm.ZERTES_QES,
    )
    assert inv2.status == InvoiceStatus.FACTORED
    assert rcv2 is not None and rcv2.status == ReceivableStatus.OPEN
    assert noa2 is not None and noa2.status == NoaStatus.SENT

    # Acknowledge NOA, apply 20k credit note, receive 80k wire (idempotent check) and settle remittance
    noa_ack = svc.acknowledge_noa(rcv2.id)
    assert noa_ack.status == NoaStatus.ACKNOWLEDGED

    rcv2, _ = svc.apply_credit_note_to_receivable(rcv2.id, "CN-CH-1", Decimal("20000.00"), CreditNoteReason.REBATE)
    assert rcv2.open_balance == Decimal("80000.00")

    pay, created1 = svc.record_incoming_payment("SIC-1001", buyer.legal_name, Decimal("80000.00"), Currency.CHF)
    pay_dup, created2 = svc.record_incoming_payment("SIC-1001", buyer.legal_name, Decimal("80000.00"), Currency.CHF)
    assert created1 is True and created2 is False and pay.id == pay_dup.id

    alloc_res = svc.allocate_payment_to_receivable(pay.id, rcv2.id, Decimal("80000.00"))
    assert alloc_res.settlement is not None
    assert alloc_res.settlement.commission_amount == Decimal("600.00")
    assert alloc_res.settlement.net_amount == Decimal("79400.00")

    settled = svc.settle_payout(alloc_res.settlement.id)
    assert settled.status == SettlementStatus.SETTLED
    assert repo.get_receivable(rcv2.id).status == ReceivableStatus.CLOSED
    assert repo.get_limit(limit.id).utilized_amount == ZERO

    events = [evt.event_type for _, evt in repo.list_domain_events()]
    assert DomainEventType.INVOICE_FACTORED in events
    assert DomainEventType.RECEIVABLE_CREATED in events
    assert DomainEventType.CREDIT_NOTE_APPLIED in events
    assert DomainEventType.PAYMENT_ALLOCATED in events
    assert DomainEventType.REMITTANCE_SETTLED in events


def test_scenario_2_de_corridor_electronic_and_misdirected_ef_offset():
    svc, repo, clock, _ = _build_service()

    ef, _ = svc.register_party(PartyRole.EXPORT_FACTOR, "Milano Factor SpA", "IT-EF-2", "IT")
    buyer, _ = svc.register_party(PartyRole.BUYER, "Rhein Maschinen GmbH", "DE-HRB-200", "DE")
    seller, _ = svc.register_party(PartyRole.SELLER, "Torino Components Srl", "IT-SEL-2", "IT")

    agr = svc.create_agreement(ef.id, Currency.EUR, commission_bps=75, master_assignment_form=ExecutionForm.NONE)
    limit, _ = svc.request_credit_limit(agr.id, buyer.id, seller.id, Decimal("150000.00"), auto_approve=True)

    # DE law allows ELECTRONIC without QES
    inv, rcv, _ = svc.submit_invoice(
        agreement_id=agr.id,
        seller_id=seller.id,
        buyer_id=buyer.id,
        invoice_number="DE-2026-100",
        governing_law=GoverningLaw.DE,
        issue_date=clock.today(),
        due_date=date(2026, 2, 15),
        face_amount=Decimal("60000.00"),
        currency=Currency.EUR,
        execution_form=ExecutionForm.ELECTRONIC,
    )
    assert inv.status == InvoiceStatus.FACTORED
    assert rcv is not None

    # Buyer ignores NOA and pays Seller directly
    pay, _ = svc.record_incoming_payment(
        "SEPA-MIS-1", buyer.legal_name, Decimal("60000.00"), Currency.EUR, is_misdirected=True
    )
    res_default = svc.allocate_payment_to_receivable(pay.id, rcv.id, Decimal("60000.00"), force_ef_offset=False)
    assert res_default.discharged_buyer_debt is False
    assert repo.get_noa_by_receivable(rcv.id).status == NoaStatus.BREACHED
    assert repo.get_receivable(rcv.id).open_balance == Decimal("60000.00")

    # Ops explicitly elects Export Factor offset -> IF owes 0 remittance, EF owes 450 commission (-450.00)
    res_offset = svc.allocate_payment_to_receivable(pay.id, rcv.id, Decimal("60000.00"), force_ef_offset=True)
    assert res_offset.settlement is not None
    assert res_offset.settlement.settlement_type == SettlementType.MISDIRECTED_OFFSET
    assert res_offset.settlement.net_amount == Decimal("-450.00")
    assert repo.get_receivable(rcv.id).status == ReceivableStatus.CLOSED
    assert repo.get_limit(limit.id).utilized_amount == ZERO


def test_scenario_3_double_pledging_exact_block_and_fuzzy_kyt_review():
    svc, repo, clock, registry = _build_service()

    ef, _ = svc.register_party(PartyRole.EXPORT_FACTOR, "Global Factor Pte", "SG-EF-3", "SG")
    buyer, _ = svc.register_party(PartyRole.BUYER, "Zurich Motors AG", "CHE-300.400.500", "CH")
    seller, _ = svc.register_party(PartyRole.SELLER, "FirstParts Global", "US-SEL-3", "US")

    agr = svc.create_agreement(ef.id, Currency.CHF, master_assignment_form=ExecutionForm.ZERTES_QES)
    limit, _ = svc.request_credit_limit(agr.id, buyer.id, seller.id, Decimal("500000.00"), auto_approve=True)

    # Pre-seed external competing lender pledge in shared registry
    ext_hash = Invoice.compute_fingerprint(
        seller.reg_number, buyer.reg_number, "FP-2026-777", Decimal("120000.00"), Currency.CHF
    )
    registry.register_pledge(
        fingerprint_hash=ext_hash,
        lender_name="External Competitor Bank AG",
        seller_reg=seller.reg_number,
        buyer_reg=buyer.reg_number,
        invoice_number="FP-2026-777",
        amount=Decimal("120000.00"),
        currency=Currency.CHF,
    )

    # Exact duplicate -> BLOCKED immediately, no Receivable, no limit reserved
    inv_exact, rcv_exact, _ = svc.submit_invoice(
        agreement_id=agr.id,
        seller_id=seller.id,
        buyer_id=buyer.id,
        invoice_number="FP-2026-777",
        governing_law=GoverningLaw.CH,
        issue_date=clock.today(),
        due_date=date(2026, 3, 1),
        face_amount=Decimal("120000.00"),
        currency=Currency.CHF,
    )
    assert inv_exact.status == InvoiceStatus.REJECTED
    assert rcv_exact is None
    assert any(f.rule_code == "DOUBLE_PLEDGE_EXACT" for f in inv_exact.kyt_findings)
    assert repo.get_limit(limit.id).utilized_amount == ZERO

    # Slightly altered invoice number (FP-2026-777A) -> FUZZY WARN -> KYT_REVIEW
    inv_fuzzy, rcv_fuzzy, _ = svc.submit_invoice(
        agreement_id=agr.id,
        seller_id=seller.id,
        buyer_id=buyer.id,
        invoice_number="FP-2026-777A",
        governing_law=GoverningLaw.CH,
        issue_date=clock.today(),
        due_date=date(2026, 3, 1),
        face_amount=Decimal("120000.00"),
        currency=Currency.CHF,
    )
    assert inv_fuzzy.status == InvoiceStatus.KYT_REVIEW
    assert rcv_fuzzy is None
    assert any(f.rule_code == "DOUBLE_PLEDGE_FUZZY" for f in inv_fuzzy.kyt_findings)


def test_scenario_4_phantom_cargo_offshore_shell_and_no_tipping_off():
    svc, _, clock, _ = _build_service()

    ef, _ = svc.register_party(PartyRole.EXPORT_FACTOR, "EuroFactor NV", "NL-EF-4", "NL")
    buyer, _ = svc.register_party(PartyRole.BUYER, "Basel Pharma AG", "CHE-400.500.600", "CH")
    # Offshore BVI seller triggers MANUAL_REVIEW on onboarding
    seller, screening = svc.register_party(PartyRole.SELLER, "Harbor Shell Holdings", "VG-BVI-44", "VG")
    assert seller.compliance_status == ComplianceStatus.MANUAL_REVIEW
    assert "OFFSHORE_HIGH_RISK_JURISDICTION" in screening.risk_flags

    # Compliance temporarily approves seller after UBO check so invoice reaches KYT gate
    svc.set_party_compliance(seller.id, ComplianceStatus.APPROVED, "Conditional UBO clearance")
    agr = svc.create_agreement(ef.id, Currency.CHF, master_assignment_form=ExecutionForm.ZERTES_QES)
    svc.request_credit_limit(agr.id, buyer.id, seller.id, Decimal("300000.00"), auto_approve=True)

    # BoL weight mismatch (>5%) + VG offshore shell -> KYT_REVIEW
    inv, rcv, _ = svc.submit_invoice(
        agreement_id=agr.id,
        seller_id=seller.id,
        buyer_id=buyer.id,
        invoice_number="BVI-9001",
        governing_law=GoverningLaw.CH,
        issue_date=clock.today(),
        due_date=date(2026, 3, 1),
        face_amount=Decimal("85000.00"),
        currency=Currency.CHF,
        shipping_doc=ShippingDoc(
            bol_number="BOL-SCRAP-01",
            declared_weight_kg=Decimal("12000"),
            invoice_weight_kg=Decimal("18500"),
            shipment_date=date(2026, 1, 1),
        ),
    )
    assert inv.status == InvoiceStatus.KYT_REVIEW
    assert rcv is None
    rule_codes = {f.rule_code for f in inv.kyt_findings}
    assert "SHIPPING_MISMATCH" in rule_codes
    assert "OFFSHORE_SHELL_RISK" in rule_codes

    # Compliance rejects with sensitive SAR note -> external inspector MUST hide it (no tipping-off)
    inv_rej, _, _ = svc.decide_kyt_review(
        inv.id, approve=False, internal_note="Suspected phantom cargo; MROS SAR #2026-14 drafted"
    )
    assert inv_rej.status == InvoiceStatus.REJECTED

    internal_view = svc.inspect_invoice(inv.id, external_view=False)
    external_view = svc.inspect_invoice(inv.id, external_view=True)
    assert any("MROS SAR" in f["message"] for f in internal_view["gate_findings"])
    assert not any("MROS SAR" in f["message"] for f in external_view["gate_findings"])
    assert any(f["message"] == "DECLINED_BY_RISK_POLICY" for f in external_view["gate_findings"])
    assert external_view["audit_events"] == []


def test_scenario_5_dispute_freeze_vs_90d_pug_and_non_retroactive_revocation():
    svc, repo, clock, _ = _build_service(date(2026, 1, 2))

    ef, _ = svc.register_party(PartyRole.EXPORT_FACTOR, "Nordic Export Factor AB", "SE-EF-5", "SE")
    buyer, _ = svc.register_party(PartyRole.BUYER, "Geneva Industrial SA", "CHE-500.600.700", "CH")
    seller, _ = svc.register_party(PartyRole.SELLER, "Gothenburg Steel AB", "SE-SEL-5", "SE")

    agr = svc.create_agreement(ef.id, Currency.CHF, commission_bps=80, master_assignment_form=ExecutionForm.ZERTES_QES)
    limit, _ = svc.request_credit_limit(agr.id, buyer.id, seller.id, Decimal("300000.00"), auto_approve=True)

    # Factor two invoices (A and B) due 2026-02-01
    _, rcv_a, _ = svc.submit_invoice(
        agr.id, seller.id, buyer.id, "INV-A", GoverningLaw.CH, clock.today(), date(2026, 2, 1), Decimal("80000.00"), Currency.CHF
    )
    _, rcv_b, _ = svc.submit_invoice(
        agr.id, seller.id, buyer.id, "INV-B", GoverningLaw.CH, clock.today(), date(2026, 2, 1), Decimal("70000.00"), Currency.CHF
    )
    assert rcv_a is not None and rcv_b is not None

    # Revoke credit limit -> blocks new Invoice C, but A and B retain cover!
    svc.revoke_credit_limit(limit.id)
    inv_c, rcv_c, _ = svc.submit_invoice(
        agr.id, seller.id, buyer.id, "INV-C", GoverningLaw.CH, clock.today(), date(2026, 2, 1), Decimal("10000.00"), Currency.CHF
    )
    assert inv_c.status == InvoiceStatus.REJECTED
    assert rcv_c is None

    # Open dispute on Receivable A before maturity
    svc.open_dispute_on_receivable(rcv_a.id, DisputeCategory.DAMAGED_GOODS, "Water damage on arrival", "EVID-A1")

    # Fast-forward +125 days (to 2026-05-07 -> 95 days past Feb 1 due date)
    svc.advance_clock(125)
    assert clock.today() == date(2026, 5, 7)

    # Receivable A is STILL frozen and cannot execute PUG
    insp_a = svc.inspect_receivable(rcv_a.id)
    assert insp_a["derived"]["coverage_status"] == CoverageStatus.FROZEN_DISPUTE.value
    assert insp_a["derived"]["aging_stage"] == AgingStage.FROZEN_DISPUTE.value
    assert insp_a["derived"]["pug_eligible"] is False
    with pytest.raises(NotEligibleForPugError):
        svc.execute_pug_on_receivable(rcv_a.id)

    # Receivable B is undisputed >= 90d -> PUG_ELIGIBLE -> execute PUG despite revoked limit!
    insp_b = svc.inspect_receivable(rcv_b.id)
    assert insp_b["derived"]["aging_stage"] == AgingStage.PUG_ELIGIBLE.value
    assert insp_b["derived"]["pug_eligible"] is True

    rcv_b_after, pug_stl = svc.execute_pug_on_receivable(rcv_b.id)
    assert rcv_b_after.status == ReceivableStatus.GUARANTEE_PAID
    assert pug_stl.settlement_type == SettlementType.PAYMENT_UNDER_GUARANTEE
    assert pug_stl.gross_amount == Decimal("70000.00")
    assert pug_stl.commission_amount == Decimal("560.00")
    assert pug_stl.net_amount == Decimal("69440.00")
    # Limit utilization reduced by B (70k), leaving only A (80k) still covered
    assert repo.get_limit(limit.id).utilized_amount == Decimal("80000.00")
