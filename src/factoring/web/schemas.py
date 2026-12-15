from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel

from factoring.domain import (
    ActorRole,
    ComplianceStatus,
    CreditNoteReason,
    Currency,
    DisputeCategory,
    DisputeStatus,
    ExecutionForm,
    GoverningLaw,
    NoaChannel,
    PartyRole,
    ShippingDoc,
)


class CreatePartyRequest(BaseModel):
    role: PartyRole
    legal_name: str
    reg_number: str
    country: str
    actor_role: ActorRole = ActorRole.COMPLIANCE


class PartyComplianceRequest(BaseModel):
    status: ComplianceStatus
    internal_note: str
    review_expires_at: Optional[date] = None
    actor_role: ActorRole = ActorRole.COMPLIANCE


class CreateAgreementRequest(BaseModel):
    export_factor_id: str
    currency: Currency
    commission_bps: int = 75
    pug_grace_days: int = 90
    max_tenor_days: int = 120
    dispute_sla_days: int = 180
    master_assignment_form: ExecutionForm = ExecutionForm.NONE
    actor_role: ActorRole = ActorRole.LEGAL


class CreateLimitRequest(BaseModel):
    agreement_id: str
    buyer_id: str
    seller_id: str
    requested_amount: Decimal
    expires_at: Optional[date] = None
    auto_approve: bool = False
    actor_role: ActorRole = ActorRole.CREDIT


class LimitActionRequest(BaseModel):
    action: str  # "approve" | "reduce" | "revoke"
    amount: Optional[Decimal] = None
    expires_at: Optional[date] = None
    actor_role: ActorRole = ActorRole.CREDIT


class SubmitInvoiceRequest(BaseModel):
    agreement_id: str
    seller_id: str
    buyer_id: str
    invoice_number: str
    governing_law: GoverningLaw
    issue_date: date
    due_date: date
    face_amount: Decimal
    currency: Currency
    anti_assignment_clause_present: bool = False
    buyer_waiver_verified: bool = False
    execution_form: ExecutionForm = ExecutionForm.ELECTRONIC
    shipping_doc: Optional[ShippingDoc] = None
    noa_channel: NoaChannel = NoaChannel.PORTAL
    actor_role: ActorRole = ActorRole.OPS


class KytDecisionRequest(BaseModel):
    approve: bool
    internal_note: str
    actor_role: ActorRole = ActorRole.COMPLIANCE


class ApplyCreditNoteRequest(BaseModel):
    credit_note_number: str
    amount: Decimal
    reason: CreditNoteReason = CreditNoteReason.REBATE
    actor_role: ActorRole = ActorRole.OPS


class OpenDisputeRequest(BaseModel):
    category: DisputeCategory
    description: str
    evidence_ref: Optional[str] = None
    actor_role: ActorRole = ActorRole.OPS


class ResolveDisputeRequest(BaseModel):
    resolution: DisputeStatus
    credit_note_number: Optional[str] = None
    credit_note_amount: Optional[Decimal] = None
    actor_role: ActorRole = ActorRole.OPS


class RecordPaymentRequest(BaseModel):
    bank_reference: str
    payer_name: str
    amount: Decimal
    currency: Currency
    value_date: Optional[date] = None
    remittance_ref: Optional[str] = None
    is_misdirected: bool = False
    actor_role: ActorRole = ActorRole.OPS


class AllocatePaymentRequest(BaseModel):
    receivable_id: str
    amount: Decimal
    force_ef_offset: bool = False
    actor_role: ActorRole = ActorRole.OPS


class AdvanceClockRequest(BaseModel):
    days: int
    actor_role: ActorRole = ActorRole.SYSTEM
