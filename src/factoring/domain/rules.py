from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional, Tuple

from .enums import (
    AllocationType,
    CoverageStatus,
    DisputeStatus,
    NoaStatus,
    ReceivableStatus,
    SettlementStatus,
    SettlementType,
)
from .errors import (
    InvalidStateTransitionError,
    InvariantViolationError,
    NotEligibleForPugError,
)
from .models import (
    CreditLimit,
    CreditNote,
    Dispute,
    IncomingPayment,
    InterfactorAgreement,
    NoticeOfAssignment,
    PaymentAllocation,
    Receivable,
    Settlement,
)
from .money import ZERO, calculate_commission, quantize_money
from .policies import (
    BUYER_DOUBLE_PAYMENT_LIABILITY_FLAG,
    does_misdirected_payment_discharge_debt,
    get_policy,
)


@dataclass
class AllocationResult:
    discharged_buyer_debt: bool
    buyer_liability_retained: bool
    allocation: Optional[PaymentAllocation]
    settlement: Optional[Settlement]
    note: str


def apply_credit_note(
    receivable: Receivable,
    limit: CreditLimit,
    credit_note: CreditNote,
) -> None:
    """Apply a dilution (credit note). Reduces open balance & limit; never triggers remittance/PUG."""
    if receivable.status != ReceivableStatus.OPEN:
        raise InvalidStateTransitionError(
            f"Cannot apply credit note to receivable in status {receivable.status.value}"
        )
    if credit_note.receivable_id != receivable.id:
        raise InvariantViolationError("CreditNote receivable_id mismatch")
    if credit_note.amount > receivable.open_balance:
        raise InvariantViolationError(
            f"CreditNote amount {credit_note.amount} exceeds open balance {receivable.open_balance}"
        )

    receivable.diluted_amount = quantize_money(receivable.diluted_amount + credit_note.amount)
    receivable.open_balance = quantize_money(receivable.open_balance - credit_note.amount)
    limit.release(credit_note.amount)

    if receivable.open_balance == ZERO:
        receivable.status = ReceivableStatus.CLOSED


def validate_open_dispute(receivable: Receivable, has_open_dispute: bool) -> None:
    if receivable.status != ReceivableStatus.OPEN:
        raise InvalidStateTransitionError(
            f"Cannot open dispute on receivable in status {receivable.status.value}"
        )
    if has_open_dispute:
        raise InvariantViolationError("Receivable already has an OPEN dispute")


def resolve_dispute(
    receivable: Receivable,
    dispute: Dispute,
    limit: CreditLimit,
    resolution: DisputeStatus,
    resolved_date: date,
    credit_note: Optional[CreditNote] = None,
) -> None:
    if dispute.status != DisputeStatus.OPEN:
        raise InvalidStateTransitionError(f"Dispute is already {dispute.status.value}")
    if dispute.receivable_id != receivable.id:
        raise InvariantViolationError("Dispute receivable_id mismatch")
    if resolution == DisputeStatus.OPEN:
        raise InvalidStateTransitionError("Resolution must be a terminal dispute status")

    paused = dispute.paused_days_overlap(receivable.due_date, resolved_date)
    dispute.resolved_date = resolved_date
    dispute.status = resolution

    if resolution == DisputeStatus.RESOLVED_SELLER:
        receivable.dispute_paused_days += paused
    elif resolution == DisputeStatus.RESOLVED_CREDIT_NOTE:
        if credit_note is None:
            raise InvariantViolationError(
                "RESOLVED_CREDIT_NOTE requires a linked CreditNote"
            )
        receivable.dispute_paused_days += paused
        apply_credit_note(receivable, limit, credit_note)
    elif resolution == DisputeStatus.REASSIGNED:
        remaining = receivable.open_balance
        receivable.status = ReceivableStatus.REASSIGNED
        limit.release(remaining)


def allocate_payment(
    receivable: Receivable,
    limit: CreditLimit,
    payment: IncomingPayment,
    noa: NoticeOfAssignment,
    agreement: InterfactorAgreement,
    amount: Decimal,
    allocated_at: datetime,
    force_ef_offset: bool = False,
) -> AllocationResult:
    amt = quantize_money(amount)
    if receivable.status != ReceivableStatus.OPEN:
        raise InvalidStateTransitionError(
            f"Cannot allocate payment to receivable in status {receivable.status.value}"
        )
    if payment.currency != receivable.currency:
        raise InvariantViolationError(
            f"Payment currency {payment.currency.value} does not match receivable {receivable.currency.value}"
        )
    if amt <= ZERO:
        raise InvariantViolationError("Allocation amount must be positive")
    if payment.unallocated_amount is None or amt > payment.unallocated_amount:
        raise InvariantViolationError(
            f"Allocation {amt} exceeds payment unallocated amount {payment.unallocated_amount}"
        )
    if amt > receivable.open_balance:
        raise InvariantViolationError(
            f"Allocation {amt} exceeds receivable open balance {receivable.open_balance}"
        )

    policy = get_policy(receivable.governing_law)

    if payment.is_misdirected:
        noa.status = NoaStatus.BREACHED
        discharges = does_misdirected_payment_discharge_debt(policy)

        if not discharges and not force_ef_offset:
            if BUYER_DOUBLE_PAYMENT_LIABILITY_FLAG not in receivable.legal_flags:
                receivable.legal_flags.append(BUYER_DOUBLE_PAYMENT_LIABILITY_FLAG)
            return AllocationResult(
                discharged_buyer_debt=False,
                buyer_liability_retained=True,
                allocation=None,
                settlement=None,
                note=(
                    f"Under {policy.legal_basis}, post-NOA payment to seller does NOT discharge "
                    "buyer debt. Receivable balance remains open; pursue buyer or elect explicit EF offset."
                ),
            )

        payment.unallocated_amount = quantize_money(payment.unallocated_amount - amt)
        receivable.collected_amount = quantize_money(receivable.collected_amount + amt)
        receivable.open_balance = quantize_money(receivable.open_balance - amt)
        limit.release(amt)
        if receivable.open_balance == ZERO:
            receivable.status = ReceivableStatus.CLOSED

        commission = calculate_commission(amt, agreement.commission_bps)
        allocation = PaymentAllocation(
            payment_id=payment.id,
            receivable_id=receivable.id,
            amount=amt,
            allocation_type=AllocationType.MISDIRECTED_OFFSET,
            allocated_at=allocated_at,
        )
        settlement = Settlement(
            export_factor_id=receivable.export_factor_id,
            receivable_id=receivable.id,
            settlement_type=SettlementType.MISDIRECTED_OFFSET,
            gross_amount=amt,
            commission_amount=commission,
            net_amount=quantize_money(-commission),
            currency=receivable.currency,
        )
        reason = (
            "Buyer discharged debt under applicable jurisdiction policy; routed to Export Factor offset."
            if discharges
            else "Ops elected Export Factor offset for misdirected payment."
        )
        return AllocationResult(
            discharged_buyer_debt=discharges,
            buyer_liability_retained=not discharges,
            allocation=allocation,
            settlement=settlement,
            note=reason,
        )

    # Standard collection allocation
    payment.unallocated_amount = quantize_money(payment.unallocated_amount - amt)
    receivable.collected_amount = quantize_money(receivable.collected_amount + amt)
    receivable.open_balance = quantize_money(receivable.open_balance - amt)
    limit.release(amt)
    if receivable.open_balance == ZERO:
        receivable.status = ReceivableStatus.CLOSED

    commission = calculate_commission(amt, agreement.commission_bps)
    allocation = PaymentAllocation(
        payment_id=payment.id,
        receivable_id=receivable.id,
        amount=amt,
        allocation_type=AllocationType.STANDARD,
        allocated_at=allocated_at,
    )
    settlement = Settlement(
        export_factor_id=receivable.export_factor_id,
        receivable_id=receivable.id,
        settlement_type=SettlementType.COLLECTION_REMITTANCE,
        gross_amount=amt,
        commission_amount=commission,
        net_amount=quantize_money(amt - commission),
        currency=receivable.currency,
    )
    return AllocationResult(
        discharged_buyer_debt=True,
        buyer_liability_retained=False,
        allocation=allocation,
        settlement=settlement,
        note="Standard collection allocated; remittance settlement created.",
    )


def check_pug_eligibility(
    receivable: Receivable,
    noa: NoticeOfAssignment,
    agreement: InterfactorAgreement,
    has_open_dispute: bool,
    today: date,
) -> Tuple[bool, List[str]]:
    """Evaluate all 5 mandatory Payment Under Guarantee conditions."""
    failures: List[str] = []

    if receivable.status != ReceivableStatus.OPEN:
        failures.append(f"Receivable status is {receivable.status.value}, must be OPEN")
    if has_open_dispute or receivable.coverage_status(has_open_dispute) != CoverageStatus.COVERED:
        failures.append("Receivable has an OPEN dispute (credit cover frozen)")
    if noa.status not in (NoaStatus.SENT, NoaStatus.ACKNOWLEDGED):
        failures.append(f"NOA status is {noa.status.value}, must be SENT or ACKNOWLEDGED")
    undisputed_days = receivable.undisputed_days_past_due(today, has_open_dispute)
    if undisputed_days < agreement.pug_grace_days:
        failures.append(
            f"Undisputed overdue days ({undisputed_days}) < PUG grace period ({agreement.pug_grace_days})"
        )
    if receivable.open_balance <= ZERO:
        failures.append("Receivable open_balance must be positive")

    return (len(failures) == 0), failures


def execute_pug(
    receivable: Receivable,
    limit: CreditLimit,
    noa: NoticeOfAssignment,
    agreement: InterfactorAgreement,
    has_open_dispute: bool,
    today: date,
) -> Settlement:
    eligible, failures = check_pug_eligibility(
        receivable=receivable,
        noa=noa,
        agreement=agreement,
        has_open_dispute=has_open_dispute,
        today=today,
    )
    if not eligible:
        raise NotEligibleForPugError("; ".join(failures))

    gross = receivable.open_balance
    commission = calculate_commission(gross, agreement.commission_bps)
    settlement = Settlement(
        export_factor_id=receivable.export_factor_id,
        receivable_id=receivable.id,
        settlement_type=SettlementType.PAYMENT_UNDER_GUARANTEE,
        gross_amount=gross,
        commission_amount=commission,
        net_amount=quantize_money(gross - commission),
        currency=receivable.currency,
    )

    receivable.status = ReceivableStatus.GUARANTEE_PAID
    limit.release(gross)
    return settlement


def settle_settlement(settlement: Settlement, settled_date: date) -> None:
    if settlement.status != SettlementStatus.PENDING:
        raise InvalidStateTransitionError(
            f"Settlement is already {settlement.status.value}"
        )
    settlement.status = SettlementStatus.SETTLED
    settlement.settled_date = settled_date
