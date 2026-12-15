from __future__ import annotations

import hashlib
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import (
    ActorRole,
    AgingStage,
    AgreementStatus,
    AllocationType,
    CddTier,
    ComplianceStatus,
    CoverageStatus,
    CreditLimitStatus,
    CreditNoteReason,
    Currency,
    DisputeCategory,
    DisputeStatus,
    DomainEventType,
    ExecutionForm,
    GateSeverity,
    GoverningLaw,
    InvoiceStatus,
    NoaChannel,
    NoaStatus,
    PartyRole,
    PaymentProgress,
    ReceivableStatus,
    SettlementStatus,
    SettlementType,
)
from .errors import InvariantViolationError, InvalidStateTransitionError
from .money import ZERO, Money, quantize_money


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:10]}"


def default_cdd_tier_for_role(role: PartyRole) -> CddTier:
    if role == PartyRole.EXPORT_FACTOR:
        return CddTier.CORRESPONDENT
    if role == PartyRole.BUYER:
        return CddTier.SOURCE_OF_FUNDS
    return CddTier.SANCTIONS_ONLY


class GateFinding(BaseModel):
    rule_code: str
    severity: GateSeverity
    message: str
    external_safe_message: Optional[str] = None


class ShippingDoc(BaseModel):
    bol_number: str
    declared_weight_kg: Decimal
    invoice_weight_kg: Decimal
    shipment_date: date

    @model_validator(mode="after")
    def _validate_weights(self) -> ShippingDoc:
        if self.declared_weight_kg <= 0 or self.invoice_weight_kg <= 0:
            raise ValueError("Shipping weights must be positive")
        return self


class Party(BaseModel):
    id: str = Field(default_factory=lambda: _new_id("pty"))
    role: PartyRole
    legal_name: str
    reg_number: str
    country: str
    cdd_tier: Optional[CddTier] = None
    compliance_status: ComplianceStatus = ComplianceStatus.PENDING
    internal_compliance_note: Optional[str] = None
    review_expires_at: Optional[date] = None
    version: int = 1

    @model_validator(mode="after")
    def _default_tier(self) -> Party:
        if self.cdd_tier is None:
            self.cdd_tier = default_cdd_tier_for_role(self.role)
        return self

    def is_compliance_cleared(self, today: date) -> bool:
        return (
            self.compliance_status == ComplianceStatus.APPROVED
            and self.review_expires_at is not None
            and self.review_expires_at >= today
        )

    def to_external_dict(self) -> Dict[str, Any]:
        """Strips internal compliance/SAR notes to enforce no tipping-off."""
        data = self.model_dump(mode="json")
        data.pop("internal_compliance_note", None)
        if self.compliance_status in (ComplianceStatus.BLOCKED, ComplianceStatus.MANUAL_REVIEW):
            data["compliance_status"] = "UNDER_REVIEW"
        return data


class InterfactorAgreement(BaseModel):
    id: str = Field(default_factory=lambda: _new_id("agr"))
    export_factor_id: str
    currency: Currency
    commission_bps: int = 75
    pug_grace_days: int = 90
    max_tenor_days: int = 120
    dispute_sla_days: int = 180
    master_assignment_form: ExecutionForm = ExecutionForm.NONE
    status: AgreementStatus = AgreementStatus.ACTIVE
    version: int = 1

    @model_validator(mode="after")
    def _validate_terms(self) -> InterfactorAgreement:
        if self.commission_bps < 0 or self.commission_bps > 10000:
            raise ValueError("commission_bps must be between 0 and 10000")
        if self.pug_grace_days <= 0 or self.max_tenor_days <= 0 or self.dispute_sla_days <= 0:
            raise ValueError("Day parameters must be positive")
        return self


class CreditLimit(BaseModel):
    id: str = Field(default_factory=lambda: _new_id("lim"))
    agreement_id: str
    buyer_id: str
    seller_id: str
    currency: Currency
    approved_amount: Money
    utilized_amount: Money = ZERO
    status: CreditLimitStatus = CreditLimitStatus.REQUESTED
    expires_at: date
    version: int = 1

    @model_validator(mode="after")
    def _validate_amounts(self) -> CreditLimit:
        if self.approved_amount < ZERO:
            raise ValueError("approved_amount cannot be negative")
        if self.utilized_amount < ZERO:
            raise ValueError("utilized_amount cannot be negative")
        return self

    @property
    def available_amount(self) -> Decimal:
        diff = self.approved_amount - self.utilized_amount
        return quantize_money(diff) if diff > ZERO else ZERO

    def is_active_on(self, today: date) -> bool:
        return (
            self.status in (CreditLimitStatus.ACTIVE, CreditLimitStatus.REDUCED)
            and self.expires_at >= today
        )

    def approve(self, approved_amount: Decimal, expires_at: Optional[date] = None) -> None:
        amt = quantize_money(approved_amount)
        if amt <= ZERO:
            raise InvariantViolationError("Approved credit limit must be positive")
        if self.status == CreditLimitStatus.REVOKED:
            raise InvalidStateTransitionError("Cannot approve a revoked credit limit")
        self.approved_amount = amt
        if expires_at is not None:
            self.expires_at = expires_at
        self.status = CreditLimitStatus.ACTIVE

    def reduce(self, new_approved_amount: Decimal) -> None:
        """Non-retroactive reduction: existing covered receivables keep cover."""
        amt = quantize_money(new_approved_amount)
        if amt < ZERO:
            raise InvariantViolationError("Reduced limit cannot be negative")
        if self.status not in (CreditLimitStatus.ACTIVE, CreditLimitStatus.REDUCED):
            raise InvalidStateTransitionError(f"Cannot reduce limit in status {self.status.value}")
        self.approved_amount = amt
        self.status = CreditLimitStatus.REDUCED

    def revoke(self) -> None:
        """Non-retroactive revocation: blocks new assignments only."""
        if self.status == CreditLimitStatus.REVOKED:
            return
        self.status = CreditLimitStatus.REVOKED

    def reserve(self, amount: Decimal, today: date) -> None:
        amt = quantize_money(amount)
        if amt <= ZERO:
            raise InvariantViolationError("Reservation amount must be positive")
        if not self.is_active_on(today):
            raise InvariantViolationError("Credit limit is not active or has expired")
        if amt > self.available_amount:
            raise InvariantViolationError(
                f"Amount {amt} exceeds available credit limit {self.available_amount}"
            )
        self.utilized_amount = quantize_money(self.utilized_amount + amt)

    def release(self, amount: Decimal) -> None:
        amt = quantize_money(amount)
        if amt < ZERO:
            raise InvariantViolationError("Release amount cannot be negative")
        new_utilized = quantize_money(self.utilized_amount - amt)
        self.utilized_amount = new_utilized if new_utilized > ZERO else ZERO


class Invoice(BaseModel):
    id: str = Field(default_factory=lambda: _new_id("inv"))
    agreement_id: str
    export_factor_id: str
    seller_id: str
    buyer_id: str
    invoice_number: str
    governing_law: GoverningLaw
    issue_date: date
    due_date: date
    face_amount: Money
    currency: Currency
    anti_assignment_clause_present: bool = False
    buyer_waiver_verified: bool = False
    execution_form: ExecutionForm = ExecutionForm.ELECTRONIC
    shipping_doc: Optional[ShippingDoc] = None
    fingerprint_hash: str = ""
    status: InvoiceStatus = InvoiceStatus.SUBMITTED
    legal_flags: List[str] = Field(default_factory=list)
    kyt_findings: List[GateFinding] = Field(default_factory=list)
    version: int = 1

    @model_validator(mode="after")
    def _validate_invoice(self) -> Invoice:
        if self.face_amount <= ZERO:
            raise ValueError("face_amount must be positive")
        if self.due_date <= self.issue_date:
            raise ValueError("due_date must be after issue_date")
        return self

    @staticmethod
    def compute_fingerprint(
        seller_reg: str,
        buyer_reg: str,
        invoice_number: str,
        face_amount: Decimal,
        currency: Currency,
    ) -> str:
        canonical = (
            f"{seller_reg.strip().upper()}|"
            f"{buyer_reg.strip().upper()}|"
            f"{invoice_number.strip().upper()}|"
            f"{quantize_money(face_amount):.2f}|"
            f"{currency.value}"
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class Receivable(BaseModel):
    id: str = Field(default_factory=lambda: _new_id("rcv"))
    invoice_id: str
    agreement_id: str
    credit_limit_id: str
    buyer_id: str
    seller_id: str
    export_factor_id: str
    governing_law: GoverningLaw
    due_date: date
    original_amount: Money
    open_balance: Money
    collected_amount: Money = ZERO
    diluted_amount: Money = ZERO
    currency: Currency
    status: ReceivableStatus = ReceivableStatus.OPEN
    legal_flags: List[str] = Field(default_factory=list)
    dispute_paused_days: int = 0
    version: int = 1

    @model_validator(mode="after")
    def _validate_balances(self) -> Receivable:
        if self.original_amount <= ZERO:
            raise ValueError("original_amount must be positive")
        if self.open_balance < ZERO or self.collected_amount < ZERO or self.diluted_amount < ZERO:
            raise ValueError("Balances cannot be negative")
        expected_open = quantize_money(
            self.original_amount - self.collected_amount - self.diluted_amount
        )
        if self.open_balance != expected_open:
            raise ValueError(
                f"Balance invariant broken: open_balance ({self.open_balance}) != "
                f"original ({self.original_amount}) - collected ({self.collected_amount}) "
                f"- diluted ({self.diluted_amount})"
            )
        if self.dispute_paused_days < 0:
            raise ValueError("dispute_paused_days cannot be negative")
        return self

    @property
    def payment_progress(self) -> PaymentProgress:
        if self.open_balance == ZERO:
            return PaymentProgress.FULL
        if self.open_balance < self.original_amount:
            return PaymentProgress.PARTIAL
        return PaymentProgress.UNPAID

    def coverage_status(self, has_open_dispute: bool) -> CoverageStatus:
        if self.status != ReceivableStatus.OPEN:
            return CoverageStatus.RELEASED
        if has_open_dispute:
            return CoverageStatus.FROZEN_DISPUTE
        return CoverageStatus.COVERED

    def undisputed_days_past_due(self, today: date, has_open_dispute: bool) -> int:
        if self.status != ReceivableStatus.OPEN or has_open_dispute:
            return 0
        raw_overdue = (today - self.due_date).days
        if raw_overdue <= 0:
            return 0
        return max(0, raw_overdue - self.dispute_paused_days)

    def aging_stage(
        self, today: date, has_open_dispute: bool, pug_grace_days: int = 90
    ) -> AgingStage:
        if self.status != ReceivableStatus.OPEN:
            return AgingStage.TERMINAL
        if has_open_dispute:
            return AgingStage.FROZEN_DISPUTE
        if today <= self.due_date:
            return AgingStage.CURRENT
        if self.undisputed_days_past_due(today, has_open_dispute) >= pug_grace_days:
            return AgingStage.PUG_ELIGIBLE
        return AgingStage.OVERDUE


class NoticeOfAssignment(BaseModel):
    id: str = Field(default_factory=lambda: _new_id("noa"))
    receivable_id: str
    channel: NoaChannel = NoaChannel.PORTAL
    status: NoaStatus = NoaStatus.SENT
    sent_at: datetime
    acknowledged_at: Optional[datetime] = None
    assignment_hash: str
    version: int = 1


class CreditNote(BaseModel):
    id: str = Field(default_factory=lambda: _new_id("cn"))
    receivable_id: str
    credit_note_number: str
    amount: Money
    reason: CreditNoteReason
    created_at: datetime

    @model_validator(mode="after")
    def _validate_amount(self) -> CreditNote:
        if self.amount <= ZERO:
            raise ValueError("CreditNote amount must be positive")
        return self


class Dispute(BaseModel):
    id: str = Field(default_factory=lambda: _new_id("dsp"))
    receivable_id: str
    category: DisputeCategory
    description: str
    evidence_ref: Optional[str] = None
    status: DisputeStatus = DisputeStatus.OPEN
    opened_date: date
    resolved_date: Optional[date] = None
    version: int = 1

    def paused_days_overlap(self, due_date: date, resolved_date: date) -> int:
        if resolved_date < self.opened_date:
            raise InvariantViolationError("resolved_date cannot precede opened_date")
        effective_start = max(self.opened_date, due_date)
        return max(0, (resolved_date - effective_start).days)


class IncomingPayment(BaseModel):
    id: str = Field(default_factory=lambda: _new_id("pay"))
    bank_reference: str
    payer_name: str
    amount: Money
    unallocated_amount: Optional[Money] = None
    currency: Currency
    value_date: date
    remittance_ref: Optional[str] = None
    is_misdirected: bool = False
    version: int = 1

    @model_validator(mode="after")
    def _validate_payment(self) -> IncomingPayment:
        if self.amount <= ZERO:
            raise ValueError("IncomingPayment amount must be positive")
        if self.unallocated_amount is None:
            self.unallocated_amount = self.amount
        if self.unallocated_amount < ZERO or self.unallocated_amount > self.amount:
            raise ValueError("unallocated_amount must be between 0 and amount")
        return self


class PaymentAllocation(BaseModel):
    id: str = Field(default_factory=lambda: _new_id("alc"))
    payment_id: str
    receivable_id: str
    amount: Money
    allocation_type: AllocationType
    allocated_at: datetime

    @model_validator(mode="after")
    def _validate_amount(self) -> PaymentAllocation:
        if self.amount <= ZERO:
            raise ValueError("Allocation amount must be positive")
        return self


class Settlement(BaseModel):
    id: str = Field(default_factory=lambda: _new_id("stl"))
    export_factor_id: str
    receivable_id: str
    settlement_type: SettlementType
    gross_amount: Money
    commission_amount: Money
    net_amount: Money
    currency: Currency
    status: SettlementStatus = SettlementStatus.PENDING
    settled_date: Optional[date] = None
    version: int = 1

    @model_validator(mode="after")
    def _validate_math(self) -> Settlement:
        if self.settlement_type == SettlementType.MISDIRECTED_OFFSET:
            expected_net = quantize_money(-self.commission_amount)
            if self.net_amount != expected_net:
                raise ValueError(
                    "MISDIRECTED_OFFSET settlement net_amount must equal -commission_amount "
                    "(EF owes IF commission; IF pays 0 remittance)"
                )
        else:
            expected_net = quantize_money(self.gross_amount - self.commission_amount)
            if self.net_amount != expected_net:
                raise ValueError("Settlement net_amount must equal gross_amount - commission_amount")
        return self


class DomainEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_type: DomainEventType
    entity_type: str
    entity_id: str
    occurred_at: datetime
    payload: Dict[str, Any]


class AuditEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    actor_role: ActorRole
    action: str
    entity_type: str
    entity_id: str
    from_state: Optional[str] = None
    to_state: Optional[str] = None
    occurred_at: datetime
    metadata: Dict[str, Any] = Field(default_factory=dict)
