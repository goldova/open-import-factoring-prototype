from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Dict

from factoring.adapters import (
    MockCreditBureauAdapter,
    MockCrossLenderHashRegistry,
    MockKybSanctionsAdapter,
)
from factoring.domain import (
    ComplianceStatus,
    CreditNoteReason,
    Currency,
    DisputeCategory,
    ExecutionForm,
    GoverningLaw,
    Invoice,
    PartyRole,
    ShippingDoc,
    SimulationClock,
)
from factoring.services.factoring_service import FactoringService
from factoring.storage import SqliteRepository

SCENARIO_CATALOG = {
    "all": {
        "title": "All 5 Scenarios (Overview)",
        "summary": "Pre-loads CH waiver/remittance, DE misdirected offset, double-pledge fraud block, phantom cargo KYT review, and dispute-freeze vs. 90d PUG.",
    },
    "ch_corridor": {
        "title": "1. Clean Swiss Corridor (CH)",
        "summary": "CH Art. 165 CO blocks plain electronic without QES/waiver; resubmission with ZertES QES + waiver succeeds and awaits collection.",
    },
    "de_misdirected": {
        "title": "2. DE Corridor & Misdirected Payment",
        "summary": "Electronic assignment passes under DE BGB § 398; buyer pays seller directly (NOA breached) -> ready for Export Factor commission offset.",
    },
    "double_pledge": {
        "title": "3. Double-Pledging Fraud (Block & Fuzzy)",
        "summary": "Exact SHA-256 hash match in cross-lender registry blocks immediately; slightly altered duplicate routes to Compliance KYT review.",
    },
    "phantom_cargo": {
        "title": "4. Phantom Cargo & BVI Shell (No Tipping-Off)",
        "summary": "Invoice-vs-BoL weight mismatch (>5%) + offshore VG seller triggers KYT review. Toggle External View in Inspector to verify AML masking.",
    },
    "dispute_vs_pug": {
        "title": "5. Dispute Freeze vs. 90d PUG + Limit Revoked",
        "summary": "Limit revoked non-retroactively; Receivable A disputed (stays frozen); Receivable B undisputed. Click +125d (PUG) on Clock to reach 95d past due and trigger PUG on B only.",
    },
}


def load_scenario(
    scenario_key: str,
    repo: SqliteRepository,
    clock: SimulationClock,
    hash_registry: MockCrossLenderHashRegistry,
    kyb_adapter: MockKybSanctionsAdapter,
    credit_bureau: MockCreditBureauAdapter,
) -> Dict[str, Any]:
    """Reset workspace state and seed the requested scenario deterministically."""
    if scenario_key not in SCENARIO_CATALOG:
        raise ValueError(f"Unknown scenario '{scenario_key}'")

    repo.reset()
    hash_registry._by_hash.clear()
    hash_registry._records.clear()
    clock.set_date(date(2026, 1, 2))

    svc = FactoringService(
        repo=repo,
        clock=clock,
        kyb_adapter=kyb_adapter,
        credit_bureau=credit_bureau,
        hash_registry=hash_registry,
    )

    seeded: Dict[str, Any] = {"scenario": scenario_key, "notes": []}

    def seed_ch() -> None:
        ef, _ = svc.register_party(PartyRole.EXPORT_FACTOR, "AsiaTrade Factor Ltd", "SG-EF-01", "SG")
        buyer, _ = svc.register_party(PartyRole.BUYER, "Helvetia Precision AG", "CHE-111.222.333", "CH")
        seller, _ = svc.register_party(PartyRole.SELLER, "Shenzhen Optics Co", "CN-SEL-01", "CN")
        agr = svc.create_agreement(ef.id, Currency.CHF, commission_bps=75, master_assignment_form=ExecutionForm.NONE)
        svc.request_credit_limit(agr.id, buyer.id, seller.id, Decimal("250000.00"), auto_approve=True)

        # Rejected attempt (no QES, unwaived anti-assignment clause)
        svc.submit_invoice(
            agr.id, seller.id, buyer.id, "CH-2026-001", GoverningLaw.CH,
            clock.today(), date(2026, 2, 1), Decimal("100000.00"), Currency.CHF,
            anti_assignment_clause_present=True, buyer_waiver_verified=False,
            execution_form=ExecutionForm.ELECTRONIC,
        )
        # Valid resubmission with ZertES QES + buyer waiver
        _, rcv, _ = svc.submit_invoice(
            agr.id, seller.id, buyer.id, "CH-2026-001", GoverningLaw.CH,
            clock.today(), date(2026, 2, 1), Decimal("100000.00"), Currency.CHF,
            anti_assignment_clause_present=True, buyer_waiver_verified=True,
            execution_form=ExecutionForm.ZERTES_QES,
            shipping_doc=ShippingDoc(
                bol_number="BOL-CH-100", declared_weight_kg=Decimal("4200"),
                invoice_weight_kg=Decimal("4250"), shipment_date=date(2026, 1, 1),
            ),
        )
        if rcv:
            svc.acknowledge_noa(rcv.id)
            svc.apply_credit_note_to_receivable(rcv.id, "CN-CH-01", Decimal("15000.00"), CreditNoteReason.REBATE)
            pay, _ = svc.record_incoming_payment("SIC-2026-1001", buyer.legal_name, Decimal("40000.00"), Currency.CHF)
            svc.allocate_payment_to_receivable(pay.id, rcv.id, Decimal("40000.00"))
        seeded["notes"].append("CH Corridor: rejected unwaived electronic attempt + factored ZertES QES resubmission (CHF 45k open).")

    def seed_de() -> None:
        ef, _ = svc.register_party(PartyRole.EXPORT_FACTOR, "Milano Factor SpA", "IT-EF-02", "IT")
        buyer, _ = svc.register_party(PartyRole.BUYER, "Rhein Maschinen GmbH", "DE-HRB-200", "DE")
        seller, _ = svc.register_party(PartyRole.SELLER, "Torino Components Srl", "IT-SEL-02", "IT")
        agr = svc.create_agreement(ef.id, Currency.EUR, commission_bps=75, master_assignment_form=ExecutionForm.NONE)
        svc.request_credit_limit(agr.id, buyer.id, seller.id, Decimal("180000.00"), auto_approve=True)
        _, rcv, _ = svc.submit_invoice(
            agr.id, seller.id, buyer.id, "DE-2026-100", GoverningLaw.DE,
            clock.today(), date(2026, 2, 15), Decimal("60000.00"), Currency.EUR,
            execution_form=ExecutionForm.ELECTRONIC,
        )
        if rcv:
            pay, _ = svc.record_incoming_payment(
                "SEPA-MIS-200", buyer.legal_name, Decimal("60000.00"), Currency.EUR, is_misdirected=True
            )
            svc.allocate_payment_to_receivable(pay.id, rcv.id, Decimal("60000.00"), force_ef_offset=False)
        seeded["notes"].append("DE Corridor: ELECTRONIC passed (no QES); misdirected payment breached NOA -> ready for explicit EF Offset.")

    def seed_double_pledge() -> None:
        ef, _ = svc.register_party(PartyRole.EXPORT_FACTOR, "Global Factor Pte", "SG-EF-03", "SG")
        buyer, _ = svc.register_party(PartyRole.BUYER, "Zurich Motors AG", "CHE-300.400.500", "CH")
        seller, _ = svc.register_party(PartyRole.SELLER, "FirstParts Global", "US-SEL-03", "US")
        agr = svc.create_agreement(ef.id, Currency.CHF, master_assignment_form=ExecutionForm.ZERTES_QES)
        svc.request_credit_limit(agr.id, buyer.id, seller.id, Decimal("500000.00"), auto_approve=True)

        ext_hash = Invoice.compute_fingerprint(
            seller.reg_number, buyer.reg_number, "FP-2026-777", Decimal("120000.00"), Currency.CHF
        )
        hash_registry.register_pledge(
            ext_hash, "External Competitor Bank AG", seller.reg_number, buyer.reg_number,
            "FP-2026-777", Decimal("120000.00"), Currency.CHF,
        )
        # Exact match -> BLOCKED
        svc.submit_invoice(
            agr.id, seller.id, buyer.id, "FP-2026-777", GoverningLaw.CH,
            clock.today(), date(2026, 3, 1), Decimal("120000.00"), Currency.CHF,
        )
        # Fuzzy match -> KYT_REVIEW
        svc.submit_invoice(
            agr.id, seller.id, buyer.id, "FP-2026-777A", GoverningLaw.CH,
            clock.today(), date(2026, 3, 1), Decimal("120000.00"), Currency.CHF,
        )
        seeded["notes"].append("Double-Pledge: FP-2026-777 blocked (exact hash); FP-2026-777A queued in KYT_REVIEW (fuzzy).")

    def seed_phantom_cargo() -> None:
        ef, _ = svc.register_party(PartyRole.EXPORT_FACTOR, "EuroFactor NV", "NL-EF-04", "NL")
        buyer, _ = svc.register_party(PartyRole.BUYER, "Basel Pharma AG", "CHE-400.500.600", "CH")
        seller, _ = svc.register_party(PartyRole.SELLER, "Harbor Shell Holdings", "VG-BVI-44", "VG")
        svc.set_party_compliance(seller.id, ComplianceStatus.APPROVED, "Conditional UBO clearance; heightened monitoring")
        agr = svc.create_agreement(ef.id, Currency.CHF, master_assignment_form=ExecutionForm.ZERTES_QES)
        svc.request_credit_limit(agr.id, buyer.id, seller.id, Decimal("300000.00"), auto_approve=True)
        svc.submit_invoice(
            agr.id, seller.id, buyer.id, "BVI-9001", GoverningLaw.CH,
            clock.today(), date(2026, 3, 1), Decimal("85000.00"), Currency.CHF,
            shipping_doc=ShippingDoc(
                bol_number="BOL-SCRAP-01", declared_weight_kg=Decimal("12000"),
                invoice_weight_kg=Decimal("18500"), shipment_date=date(2026, 1, 1),
            ),
        )
        seeded["notes"].append("Phantom Cargo: BVI-9001 flagged in KYT_REVIEW (BoL weight mismatch + VG offshore shell).")

    def seed_dispute_vs_pug() -> None:
        ef, _ = svc.register_party(PartyRole.EXPORT_FACTOR, "Nordic Export Factor AB", "SE-EF-05", "SE")
        buyer, _ = svc.register_party(PartyRole.BUYER, "Geneva Industrial SA", "CHE-500.600.700", "CH")
        seller, _ = svc.register_party(PartyRole.SELLER, "Gothenburg Steel AB", "SE-SEL-05", "SE")
        agr = svc.create_agreement(ef.id, Currency.CHF, commission_bps=80, master_assignment_form=ExecutionForm.ZERTES_QES)
        limit, _ = svc.request_credit_limit(agr.id, buyer.id, seller.id, Decimal("300000.00"), auto_approve=True)
        _, rcv_a, _ = svc.submit_invoice(
            agr.id, seller.id, buyer.id, "PUG-A-DISPUTED", GoverningLaw.CH,
            clock.today(), date(2026, 2, 1), Decimal("80000.00"), Currency.CHF,
        )
        _, rcv_b, _ = svc.submit_invoice(
            agr.id, seller.id, buyer.id, "PUG-B-CLEAN", GoverningLaw.CH,
            clock.today(), date(2026, 2, 1), Decimal("70000.00"), Currency.CHF,
        )
        svc.revoke_credit_limit(limit.id)
        if rcv_a:
            svc.open_dispute_on_receivable(
                rcv_a.id, DisputeCategory.DAMAGED_GOODS, "Water damage on arrival", "CLM-2026-09"
            )
        seeded["notes"].append("Dispute vs PUG: Limit revoked; PUG-A disputed (frozen), PUG-B clean. Advance clock +125d to test PUG.")

    if scenario_key == "all":
        seed_ch()
        seed_de()
        seed_double_pledge()
        seed_phantom_cargo()
        seed_dispute_vs_pug()
    elif scenario_key == "ch_corridor":
        seed_ch()
    elif scenario_key == "de_misdirected":
        seed_de()
    elif scenario_key == "double_pledge":
        seed_double_pledge()
    elif scenario_key == "phantom_cargo":
        seed_phantom_cargo()
    elif scenario_key == "dispute_vs_pug":
        seed_dispute_vs_pug()

    return seeded
