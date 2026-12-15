from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from factoring.domain import (
    BUYER_DOUBLE_PAYMENT_LIABILITY_FLAG,
    ZERO,
    AgingStage,
    AllocationType,
    CddTier,
    ComplianceStatus,
    CoverageStatus,
    CreditLimit,
    CreditLimitStatus,
    CreditNote,
    CreditNoteReason,
    Currency,
    Dispute,
    DisputeCategory,
    DisputeStatus,
    ExecutionForm,
    GateSeverity,
    GoverningLaw,
    IncomingPayment,
    InterfactorAgreement,
    InvariantViolationError,
    Invoice,
    NoaStatus,
    NotEligibleForPugError,
    NoticeOfAssignment,
    Party,
    PartyRole,
    PaymentProgress,
    Receivable,
    ReceivableStatus,
    SettlementStatus,
    SettlementType,
    SimulationClock,
    allocate_payment,
    apply_credit_note,
    calculate_commission,
    check_pug_eligibility,
    evaluate_legal_assignment,
    execute_pug,
    get_policy,
    resolve_dispute,
    settle_settlement,
    validate_open_dispute,
)


def _make_base_ch_fixture(clock: SimulationClock):
    ef = Party(
        role=PartyRole.EXPORT_FACTOR,
        legal_name="AsiaTrade Factor Ltd",
        reg_number="SG-EF-001",
        country="SG",
        compliance_status=ComplianceStatus.APPROVED,
        review_expires_at=date(2027, 1, 1),
    )
    buyer = Party(
        role=PartyRole.BUYER,
        legal_name="Helvetia Precision AG",
        reg_number="CHE-111.222.333",
        country="CH",
        compliance_status=ComplianceStatus.APPROVED,
        review_expires_at=date(2027, 1, 1),
    )
    seller = Party(
        role=PartyRole.SELLER,
        legal_name="Shenzhen Optics Co",
        reg_number="CN-SEL-009",
        country="CN",
        compliance_status=ComplianceStatus.APPROVED,
        review_expires_at=date(2027, 1, 1),
    )
    agreement = InterfactorAgreement(
        export_factor_id=ef.id,
        currency=Currency.CHF,
        commission_bps=75,
        pug_grace_days=90,
        master_assignment_form=ExecutionForm.ZERTES_QES,
    )
    limit = CreditLimit(
        agreement_id=agreement.id,
        buyer_id=buyer.id,
        seller_id=seller.id,
        currency=Currency.CHF,
        approved_amount=Decimal("200000.00"),
        status=CreditLimitStatus.ACTIVE,
        expires_at=date(2027, 1, 1),
    )
    invoice = Invoice(
        agreement_id=agreement.id,
        export_factor_id=ef.id,
        seller_id=seller.id,
        buyer_id=buyer.id,
        invoice_number="INV-2026-001",
        governing_law=GoverningLaw.CH,
        issue_date=clock.today(),
        due_date=date(2026, 2, 1),
        face_amount=Decimal("100000.00"),
        currency=Currency.CHF,
        execution_form=ExecutionForm.ZERTES_QES,
    )
    invoice.fingerprint_hash = Invoice.compute_fingerprint(
        seller.reg_number, buyer.reg_number, invoice.invoice_number, invoice.face_amount, invoice.currency
    )
    limit.reserve(invoice.face_amount, clock.today())
    receivable = Receivable(
        invoice_id=invoice.id,
        agreement_id=agreement.id,
        credit_limit_id=limit.id,
        buyer_id=buyer.id,
        seller_id=seller.id,
        export_factor_id=ef.id,
        governing_law=GoverningLaw.CH,
        due_date=invoice.due_date,
        original_amount=invoice.face_amount,
        open_balance=invoice.face_amount,
        currency=Currency.CHF,
    )
    noa = NoticeOfAssignment(
        receivable_id=receivable.id,
        sent_at=clock.now(),
        assignment_hash=invoice.fingerprint_hash,
    )
    return ef, buyer, seller, agreement, limit, invoice, receivable, noa


def test_money_rejects_floats_and_serializes_decimal_as_string():
    with pytest.raises(ValidationError):
        CreditLimit(
            agreement_id="agr_1",
            buyer_id="pty_b",
            seller_id="pty_s",
            currency=Currency.CHF,
            approved_amount=100000.0,  # type: ignore[arg-type]
            expires_at=date(2027, 1, 1),
        )

    limit = CreditLimit(
        agreement_id="agr_1",
        buyer_id="pty_b",
        seller_id="pty_s",
        currency=Currency.CHF,
        approved_amount=Decimal("100000.00"),
        expires_at=date(2027, 1, 1),
    )
    raw = json.loads(limit.model_dump_json())
    assert raw["approved_amount"] == "100000.00"
    assert isinstance(raw["approved_amount"], str)
    restored = CreditLimit.model_validate_json(limit.model_dump_json())
    assert restored.approved_amount == Decimal("100000.00")

    assert calculate_commission(Decimal("100000.00"), 75) == Decimal("750.00")
    assert calculate_commission(Decimal("333.33"), 75) == Decimal("2.50")


def test_role_tiered_cdd_and_no_tipping_off():
    ef = Party(role=PartyRole.EXPORT_FACTOR, legal_name="EF", reg_number="EF1", country="SG")
    buyer = Party(
        role=PartyRole.BUYER,
        legal_name="Buyer",
        reg_number="CH1",
        country="CH",
        compliance_status=ComplianceStatus.BLOCKED,
        internal_compliance_note="MROS SAR #2026-88 filed on UBO",
    )
    seller = Party(role=PartyRole.SELLER, legal_name="Seller", reg_number="VG1", country="VG")

    assert ef.cdd_tier == CddTier.CORRESPONDENT
    assert buyer.cdd_tier == CddTier.SOURCE_OF_FUNDS
    assert seller.cdd_tier == CddTier.SANCTIONS_ONLY

    external = buyer.to_external_dict()
    assert "internal_compliance_note" not in external
    assert external["compliance_status"] == "UNDER_REVIEW"


def test_ch_vs_de_jurisdiction_legal_policies():
    agreement_no_master = InterfactorAgreement(
        export_factor_id="ef_1",
        currency=Currency.CHF,
        master_assignment_form=ExecutionForm.NONE,
    )
    inv_ch = Invoice(
        agreement_id=agreement_no_master.id,
        export_factor_id="ef_1",
        seller_id="sel_1",
        buyer_id="buy_ch",
        invoice_number="CH-1",
        governing_law=GoverningLaw.CH,
        issue_date=date(2026, 1, 1),
        due_date=date(2026, 2, 1),
        face_amount=Decimal("50000.00"),
        currency=Currency.CHF,
        execution_form=ExecutionForm.ELECTRONIC,
        anti_assignment_clause_present=True,
        buyer_waiver_verified=False,
    )
    findings, flags = evaluate_legal_assignment(
        get_policy(GoverningLaw.CH), agreement_no_master, inv_ch
    )
    assert [f.severity for f in findings] == [GateSeverity.BLOCK, GateSeverity.BLOCK]
    assert flags == []

    # Satisfy CH written form via master ZertES QES + buyer waiver
    agreement_qes = agreement_no_master.model_copy(
        update={"master_assignment_form": ExecutionForm.ZERTES_QES}
    )
    inv_ch_waived = inv_ch.model_copy(update={"buyer_waiver_verified": True})
    findings_ok, _ = evaluate_legal_assignment(
        get_policy(GoverningLaw.CH), agreement_qes, inv_ch_waived
    )
    assert all(f.severity == GateSeverity.PASS for f in findings_ok)

    # DE law: ELECTRONIC valid without QES; conservative anti-assignment default still requires waiver until Legal TODO resolved
    inv_de_clean = inv_ch.model_copy(
        update={
            "governing_law": GoverningLaw.DE,
            "currency": Currency.EUR,
            "anti_assignment_clause_present": False,
        }
    )
    findings_de, _ = evaluate_legal_assignment(
        get_policy(GoverningLaw.DE), agreement_no_master, inv_de_clean
    )
    assert all(f.severity == GateSeverity.PASS for f in findings_de)

    inv_de_unwaived = inv_de_clean.model_copy(update={"anti_assignment_clause_present": True})
    findings_de_blk, _ = evaluate_legal_assignment(
        get_policy(GoverningLaw.DE), agreement_no_master, inv_de_unwaived
    )
    assert [f.severity for f in findings_de_blk] == [GateSeverity.PASS, GateSeverity.BLOCK]


def test_non_retroactive_limit_reduction_and_revocation():
    clock = SimulationClock(date(2026, 1, 2))
    _, _, _, agreement, limit, _, receivable, noa = _make_base_ch_fixture(clock)

    assert limit.utilized_amount == Decimal("100000.00")
    assert limit.available_amount == Decimal("100000.00")

    # Reduce below utilized -> allowed, available becomes 0, blocks new assignment
    limit.reduce(Decimal("50000.00"))
    assert limit.status == CreditLimitStatus.REDUCED
    assert limit.available_amount == ZERO
    with pytest.raises(InvariantViolationError):
        limit.reserve(Decimal("1.00"), clock.today())

    # Revoke limit -> blocks new assignments, but existing receivable remains PUG-eligible at +90d
    limit.revoke()
    assert limit.status == CreditLimitStatus.REVOKED
    clock.set_date(date(2026, 5, 2))  # 90 days after Feb 1
    eligible, failures = check_pug_eligibility(receivable, noa, agreement, False, clock.today())
    assert eligible, failures


def test_credit_note_dilutions_and_full_dilution_closes_without_settlement():
    clock = SimulationClock(date(2026, 1, 2))
    _, _, _, _, limit, _, receivable, _ = _make_base_ch_fixture(clock)

    cn1 = CreditNote(
        receivable_id=receivable.id,
        credit_note_number="CN-1",
        amount=Decimal("25000.00"),
        reason=CreditNoteReason.RETURN,
        created_at=clock.now(),
    )
    apply_credit_note(receivable, limit, cn1)
    assert receivable.status == ReceivableStatus.OPEN
    assert receivable.open_balance == Decimal("75000.00")
    assert receivable.diluted_amount == Decimal("25000.00")
    assert receivable.payment_progress == PaymentProgress.PARTIAL
    assert limit.utilized_amount == Decimal("75000.00")

    # Over-dilution rejected
    cn_bad = CreditNote(
        receivable_id=receivable.id,
        credit_note_number="CN-BAD",
        amount=Decimal("80000.00"),
        reason=CreditNoteReason.REBATE,
        created_at=clock.now(),
    )
    with pytest.raises(InvariantViolationError):
        apply_credit_note(receivable, limit, cn_bad)

    # Remaining 75k diluted -> CLOSED cleanly (zero remittance required)
    cn2 = CreditNote(
        receivable_id=receivable.id,
        credit_note_number="CN-2",
        amount=Decimal("75000.00"),
        reason=CreditNoteReason.RETURN,
        created_at=clock.now(),
    )
    apply_credit_note(receivable, limit, cn2)
    assert receivable.status == ReceivableStatus.CLOSED
    assert receivable.open_balance == ZERO
    assert limit.utilized_amount == ZERO


def test_dispute_freezes_cover_and_pauses_pug_clock_accurately():
    clock = SimulationClock(date(2026, 1, 2))
    _, _, _, agreement, limit, _, receivable, noa = _make_base_ch_fixture(clock)
    # Due date is 2026-02-01.

    # Dispute opened before due date and resolved before due date -> 0 paused days
    d0 = Dispute(
        receivable_id=receivable.id,
        category=DisputeCategory.BILLING_ERROR,
        description="Minor typo",
        opened_date=date(2026, 1, 10),
    )
    resolve_dispute(receivable, d0, limit, DisputeStatus.RESOLVED_SELLER, date(2026, 1, 20))
    assert receivable.dispute_paused_days == 0

    # Advance to day 40 overdue (2026-03-13) and open quality dispute
    clock.set_date(date(2026, 3, 13))
    assert receivable.undisputed_days_past_due(clock.today(), False) == 40
    validate_open_dispute(receivable, has_open_dispute=False)
    d1 = Dispute(
        receivable_id=receivable.id,
        category=DisputeCategory.QUALITY,
        description="Spec mismatch",
        opened_date=clock.today(),
    )

    # Cannot open a second concurrent dispute
    with pytest.raises(InvariantViolationError):
        validate_open_dispute(receivable, has_open_dispute=True)

    # Even at +120 calendar days past due, open dispute blocks PUG completely
    clock.set_date(date(2026, 6, 1))
    assert receivable.coverage_status(has_open_dispute=True) == CoverageStatus.FROZEN_DISPUTE
    assert receivable.aging_stage(clock.today(), has_open_dispute=True) == AgingStage.FROZEN_DISPUTE
    with pytest.raises(NotEligibleForPugError):
        execute_pug(receivable, limit, noa, agreement, has_open_dispute=True, today=clock.today())

    # Resolve dispute on 2026-04-12 (30 days after 2026-03-13) in seller's favor
    resolve_dispute(receivable, d1, limit, DisputeStatus.RESOLVED_SELLER, date(2026, 4, 12))
    assert receivable.dispute_paused_days == 30

    # On 2026-05-02 (90 calendar days past due, but 30 paused -> 60 undisputed): NOT PUG eligible yet
    assert receivable.undisputed_days_past_due(date(2026, 5, 2), False) == 60
    assert receivable.aging_stage(date(2026, 5, 2), False) == AgingStage.OVERDUE

    # On 2026-06-01 (120 calendar days past due - 30 paused = 90 undisputed): PUG eligible!
    assert receivable.undisputed_days_past_due(date(2026, 6, 1), False) == 90
    assert receivable.aging_stage(date(2026, 6, 1), False) == AgingStage.PUG_ELIGIBLE


def test_dispute_reassignment_releases_limit():
    clock = SimulationClock(date(2026, 1, 2))
    _, _, _, _, limit, _, receivable, _ = _make_base_ch_fixture(clock)
    dispute = Dispute(
        receivable_id=receivable.id,
        category=DisputeCategory.DAMAGED_GOODS,
        description="Unresolved past 180d SLA",
        opened_date=date(2026, 2, 10),
    )
    resolve_dispute(receivable, dispute, limit, DisputeStatus.REASSIGNED, date(2026, 8, 15))
    assert receivable.status == ReceivableStatus.REASSIGNED
    assert receivable.coverage_status(False) == CoverageStatus.RELEASED
    assert limit.utilized_amount == ZERO


def test_misdirected_payment_breaches_noa_and_supports_explicit_ef_offset():
    clock = SimulationClock(date(2026, 1, 20))
    _, _, _, agreement, limit, _, rcv_ch, noa_ch = _make_base_ch_fixture(clock)

    # Conservative default: post-NOA misdirected payment does NOT discharge buyer debt automatically
    pay_ch = IncomingPayment(
        bank_reference="MIS-CH-1",
        payer_name="Helvetia Precision AG",
        amount=Decimal("100000.00"),
        currency=Currency.CHF,
        value_date=clock.today(),
        is_misdirected=True,
    )
    res_ch = allocate_payment(rcv_ch, limit, pay_ch, noa_ch, agreement, Decimal("100000.00"), clock.now())
    assert noa_ch.status == NoaStatus.BREACHED
    assert res_ch.discharged_buyer_debt is False
    assert res_ch.buyer_liability_retained is True
    assert rcv_ch.open_balance == Decimal("100000.00")
    assert BUYER_DOUBLE_PAYMENT_LIABILITY_FLAG in rcv_ch.legal_flags

    # Ops can explicitly elect Export Factor offset
    res_offset = allocate_payment(
        rcv_ch, limit, pay_ch, noa_ch, agreement, Decimal("100000.00"), clock.now(), force_ef_offset=True
    )
    assert rcv_ch.status == ReceivableStatus.CLOSED
    assert rcv_ch.open_balance == ZERO
    assert res_offset.allocation is not None and res_offset.allocation.allocation_type == AllocationType.MISDIRECTED_OFFSET
    assert res_offset.settlement is not None and res_offset.settlement.settlement_type == SettlementType.MISDIRECTED_OFFSET
    assert res_offset.settlement.commission_amount == Decimal("750.00")
    assert res_offset.settlement.net_amount == Decimal("-750.00")


def test_partial_payment_dilution_and_remaining_pug_execution():
    clock = SimulationClock(date(2026, 1, 20))
    _, _, _, agreement, limit, _, receivable, noa = _make_base_ch_fixture(clock)

    # 40k partial payment (from a 45k wire -> 5k stays in suspense)
    pay = IncomingPayment(
        bank_reference="SIC-2026-991",
        payer_name="Helvetia Precision AG",
        amount=Decimal("45000.00"),
        currency=Currency.CHF,
        value_date=clock.today(),
    )
    res = allocate_payment(receivable, limit, pay, noa, agreement, Decimal("40000.00"), clock.now())
    assert pay.unallocated_amount == Decimal("5000.00")
    assert receivable.open_balance == Decimal("60000.00")
    assert res.settlement is not None
    assert res.settlement.gross_amount == Decimal("40000.00")
    assert res.settlement.commission_amount == Decimal("300.00")
    assert res.settlement.net_amount == Decimal("39700.00")
    settle_settlement(res.settlement, date(2026, 1, 21))
    assert res.settlement.status == SettlementStatus.SETTLED

    # 10k credit note dilution -> excluded from guarantee
    cn = CreditNote(
        receivable_id=receivable.id,
        credit_note_number="CN-10",
        amount=Decimal("10000.00"),
        reason=CreditNoteReason.REBATE,
        created_at=clock.now(),
    )
    apply_credit_note(receivable, limit, cn)
    assert receivable.open_balance == Decimal("50000.00")
    assert limit.utilized_amount == Decimal("50000.00")

    # Fast-forward +90 days past due -> PUG executes on remaining 50k ONLY
    clock.set_date(date(2026, 5, 2))
    pug_settlement = execute_pug(receivable, limit, noa, agreement, has_open_dispute=False, today=clock.today())
    assert receivable.status == ReceivableStatus.GUARANTEE_PAID
    assert limit.utilized_amount == ZERO
    assert pug_settlement.settlement_type == SettlementType.PAYMENT_UNDER_GUARANTEE
    assert pug_settlement.gross_amount == Decimal("50000.00")
    assert pug_settlement.commission_amount == Decimal("375.00")
    assert pug_settlement.net_amount == Decimal("49625.00")
