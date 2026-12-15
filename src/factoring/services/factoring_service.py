from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from factoring.adapters import (
    OFFSHORE_HIGH_RISK_COUNTRIES,
    CreditBureauAdapter,
    CreditBureauReport,
    CrossLenderHashRegistry,
    KybSanctionsAdapter,
    ScreeningResult,
)
from factoring.domain import (
    ZERO,
    ActorRole,
    AgreementStatus,
    AllocationResult,
    AuditEvent,
    Clock,
    ComplianceStatus,
    CreditLimit,
    CreditLimitStatus,
    CreditNote,
    CreditNoteReason,
    Currency,
    Dispute,
    DisputeCategory,
    DisputeStatus,
    DomainError,
    DomainEvent,
    DomainEventType,
    ExecutionForm,
    GateFinding,
    GateSeverity,
    GoverningLaw,
    IncomingPayment,
    InterfactorAgreement,
    InvalidStateTransitionError,
    InvariantViolationError,
    Invoice,
    InvoiceStatus,
    NoaChannel,
    NoaStatus,
    NoticeOfAssignment,
    Party,
    PartyRole,
    Receivable,
    ReceivableStatus,
    Settlement,
    ShippingDoc,
    SimulationClock,
    allocate_payment,
    apply_credit_note,
    check_pug_eligibility,
    evaluate_legal_assignment,
    execute_pug,
    get_policy,
    quantize_money,
    resolve_dispute,
    settle_settlement,
    validate_open_dispute,
)
from factoring.storage import SqliteRepository

SHIPPING_WEIGHT_TOLERANCE = Decimal("0.05")
HIGH_DILUTION_RATIO = Decimal("0.10")
LIMIT_CONCENTRATION_RATIO = Decimal("0.80")


class FactoringService:
    """Application workflow orchestrator for Two-Factor Open Import Factoring."""

    def __init__(
        self,
        repo: SqliteRepository,
        clock: Clock,
        kyb_adapter: KybSanctionsAdapter,
        credit_bureau: CreditBureauAdapter,
        hash_registry: CrossLenderHashRegistry,
        own_lender_name: str = "Helvetia Import Factor AG",
    ) -> None:
        self.repo = repo
        self.clock = clock
        self.kyb_adapter = kyb_adapter
        self.credit_bureau = credit_bureau
        self.hash_registry = hash_registry
        self.own_lender_name = own_lender_name

    # ------------------------------------------------------------------
    # 1. Parties & Compliance Gate (Role-Tiered CDD + No Tipping-Off)
    # ------------------------------------------------------------------
    def register_party(
        self,
        role: PartyRole,
        legal_name: str,
        reg_number: str,
        country: str,
        actor_role: ActorRole = ActorRole.COMPLIANCE,
    ) -> Tuple[Party, ScreeningResult]:
        party = Party(
            role=role,
            legal_name=legal_name,
            reg_number=reg_number,
            country=country.upper(),
        )
        screening = self.kyb_adapter.screen_party(party)
        party.compliance_status = screening.recommended_status
        party.internal_compliance_note = screening.internal_note
        if party.compliance_status == ComplianceStatus.APPROVED:
            party.review_expires_at = self.clock.today() + timedelta(days=365)

        self.repo.save_party(party, is_update=False)
        self._audit(
            actor_role=actor_role,
            action="REGISTER_PARTY",
            entity_type="Party",
            entity_id=party.id,
            from_state=None,
            to_state=party.compliance_status.value,
            metadata={"role": party.role.value, "cdd_tier": party.cdd_tier.value if party.cdd_tier else None, "flags": screening.risk_flags},
        )
        return party, screening

    def set_party_compliance(
        self,
        party_id: str,
        status: ComplianceStatus,
        internal_note: str,
        review_expires_at: Optional[date] = None,
        actor_role: ActorRole = ActorRole.COMPLIANCE,
    ) -> Party:
        party = self._require_party(party_id)
        prev = party.compliance_status.value
        party.compliance_status = status
        party.internal_compliance_note = internal_note
        if status == ComplianceStatus.APPROVED:
            party.review_expires_at = review_expires_at or (self.clock.today() + timedelta(days=365))
        elif review_expires_at is not None:
            party.review_expires_at = review_expires_at
        self.repo.save_party(party, is_update=True)
        self._audit(
            actor_role=actor_role,
            action="COMPLIANCE_DECISION",
            entity_type="Party",
            entity_id=party.id,
            from_state=prev,
            to_state=party.compliance_status.value,
            metadata={"internal_note": internal_note},
        )
        return party

    # ------------------------------------------------------------------
    # 2. Agreements & Credit Cover Underwriting
    # ------------------------------------------------------------------
    def create_agreement(
        self,
        export_factor_id: str,
        currency: Currency,
        commission_bps: int = 75,
        pug_grace_days: int = 90,
        max_tenor_days: int = 120,
        dispute_sla_days: int = 180,
        master_assignment_form: ExecutionForm = ExecutionForm.NONE,
        actor_role: ActorRole = ActorRole.LEGAL,
    ) -> InterfactorAgreement:
        ef = self._require_party(export_factor_id)
        if ef.role != PartyRole.EXPORT_FACTOR:
            raise InvariantViolationError("Agreement export_factor_id must belong to an EXPORT_FACTOR party")
        agreement = InterfactorAgreement(
            export_factor_id=export_factor_id,
            currency=currency,
            commission_bps=commission_bps,
            pug_grace_days=pug_grace_days,
            max_tenor_days=max_tenor_days,
            dispute_sla_days=dispute_sla_days,
            master_assignment_form=master_assignment_form,
        )
        self.repo.save_agreement(agreement, is_update=False)
        self._audit(
            actor_role=actor_role,
            action="CREATE_AGREEMENT",
            entity_type="InterfactorAgreement",
            entity_id=agreement.id,
            from_state=None,
            to_state=agreement.status.value,
            metadata={"currency": currency.value, "master_form": master_assignment_form.value},
        )
        return agreement

    def request_credit_limit(
        self,
        agreement_id: str,
        buyer_id: str,
        seller_id: str,
        requested_amount: Decimal,
        expires_at: Optional[date] = None,
        auto_approve: bool = False,
        actor_role: ActorRole = ActorRole.CREDIT,
    ) -> Tuple[CreditLimit, CreditBureauReport]:
        agreement = self._require_agreement(agreement_id)
        buyer = self._require_party(buyer_id)
        seller = self._require_party(seller_id)
        if buyer.role != PartyRole.BUYER or seller.role != PartyRole.SELLER:
            raise InvariantViolationError("CreditLimit requires valid BUYER and SELLER parties")

        report = self.credit_bureau.get_buyer_report(buyer)
        limit = CreditLimit(
            agreement_id=agreement.id,
            buyer_id=buyer.id,
            seller_id=seller.id,
            currency=agreement.currency,
            approved_amount=quantize_money(requested_amount),
            status=CreditLimitStatus.REQUESTED,
            expires_at=expires_at or (self.clock.today() + timedelta(days=365)),
        )
        self.repo.save_limit(limit, is_update=False)
        self._audit(
            actor_role=actor_role,
            action="REQUEST_CREDIT_LIMIT",
            entity_type="CreditLimit",
            entity_id=limit.id,
            from_state=None,
            to_state=limit.status.value,
            metadata={"bureau_rating": report.rating, "bureau_score": report.score},
        )
        if auto_approve:
            limit = self.approve_credit_limit(limit.id, requested_amount, limit.expires_at, actor_role=actor_role)
        return limit, report

    def approve_credit_limit(
        self,
        limit_id: str,
        approved_amount: Decimal,
        expires_at: Optional[date] = None,
        actor_role: ActorRole = ActorRole.CREDIT,
    ) -> CreditLimit:
        limit = self._require_limit(limit_id)
        agreement = self._require_agreement(limit.agreement_id)
        ef = self._require_party(agreement.export_factor_id)
        buyer = self._require_party(limit.buyer_id)
        seller = self._require_party(limit.seller_id)

        today = self.clock.today()
        for p in (ef, buyer, seller):
            if not p.is_compliance_cleared(today):
                raise InvariantViolationError("COMPLIANCE_HOLD: all parties must be compliance-cleared before limit approval")

        prev = limit.status.value
        limit.approve(approved_amount, expires_at)
        self.repo.save_limit(limit, is_update=True)
        self._audit(
            actor_role=actor_role,
            action="APPROVE_CREDIT_LIMIT",
            entity_type="CreditLimit",
            entity_id=limit.id,
            from_state=prev,
            to_state=limit.status.value,
            metadata={"approved_amount": str(limit.approved_amount)},
        )
        return limit

    def reduce_credit_limit(
        self, limit_id: str, new_approved_amount: Decimal, actor_role: ActorRole = ActorRole.CREDIT
    ) -> CreditLimit:
        limit = self._require_limit(limit_id)
        prev = limit.status.value
        limit.reduce(new_approved_amount)
        self.repo.save_limit(limit, is_update=True)
        self._audit(
            actor_role=actor_role,
            action="REDUCE_CREDIT_LIMIT",
            entity_type="CreditLimit",
            entity_id=limit.id,
            from_state=prev,
            to_state=limit.status.value,
            metadata={"new_approved_amount": str(limit.approved_amount), "utilized": str(limit.utilized_amount)},
        )
        return limit

    def revoke_credit_limit(self, limit_id: str, actor_role: ActorRole = ActorRole.CREDIT) -> CreditLimit:
        limit = self._require_limit(limit_id)
        prev = limit.status.value
        limit.revoke()
        self.repo.save_limit(limit, is_update=True)
        self._audit(
            actor_role=actor_role,
            action="REVOKE_CREDIT_LIMIT",
            entity_type="CreditLimit",
            entity_id=limit.id,
            from_state=prev,
            to_state=limit.status.value,
            metadata={"retained_utilized_cover": str(limit.utilized_amount)},
        )
        return limit

    # ------------------------------------------------------------------
    # 3. Invoice Intake: 7-Step Pre-Assignment Gate Pipeline
    # ------------------------------------------------------------------
    def submit_invoice(
        self,
        agreement_id: str,
        seller_id: str,
        buyer_id: str,
        invoice_number: str,
        governing_law: GoverningLaw,
        issue_date: date,
        due_date: date,
        face_amount: Decimal,
        currency: Currency,
        anti_assignment_clause_present: bool = False,
        buyer_waiver_verified: bool = False,
        execution_form: ExecutionForm = ExecutionForm.ELECTRONIC,
        shipping_doc: Optional[ShippingDoc] = None,
        noa_channel: NoaChannel = NoaChannel.PORTAL,
        actor_role: ActorRole = ActorRole.OPS,
    ) -> Tuple[Invoice, Optional[Receivable], Optional[NoticeOfAssignment]]:
        agreement = self._require_agreement(agreement_id)
        ef = self._require_party(agreement.export_factor_id)
        seller = self._require_party(seller_id)
        buyer = self._require_party(buyer_id)

        invoice = Invoice(
            agreement_id=agreement.id,
            export_factor_id=ef.id,
            seller_id=seller.id,
            buyer_id=buyer.id,
            invoice_number=invoice_number.strip(),
            governing_law=governing_law,
            issue_date=issue_date,
            due_date=due_date,
            face_amount=quantize_money(face_amount),
            currency=currency,
            anti_assignment_clause_present=anti_assignment_clause_present,
            buyer_waiver_verified=buyer_waiver_verified,
            execution_form=execution_form,
            shipping_doc=shipping_doc,
        )
        invoice.fingerprint_hash = Invoice.compute_fingerprint(
            seller.reg_number, buyer.reg_number, invoice.invoice_number, invoice.face_amount, invoice.currency
        )

        findings: List[GateFinding] = []
        today = self.clock.today()

        # Gate 1: Internal duplicate check
        if self.repo.has_active_invoice(seller.id, invoice.invoice_number):
            findings.append(
                GateFinding(
                    rule_code="INTERNAL_DUPLICATE_INVOICE",
                    severity=GateSeverity.BLOCK,
                    message=f"Active invoice {invoice.invoice_number} already exists for seller {seller.legal_name}",
                )
            )
        else:
            findings.append(
                GateFinding(
                    rule_code="INTERNAL_DUPLICATE_INVOICE",
                    severity=GateSeverity.PASS,
                    message="No duplicate active invoice in internal database",
                )
            )

        # Gate 2: Role-tiered Compliance gate (no tipping-off)
        uncleared = [p for p in (ef, buyer, seller) if not p.is_compliance_cleared(today)]
        if uncleared:
            internal_detail = "; ".join(
                f"{p.role.value} {p.legal_name}: {p.compliance_status.value} ({p.internal_compliance_note or 'expired/pending'})"
                for p in uncleared
            )
            findings.append(
                GateFinding(
                    rule_code="COMPLIANCE_GATE",
                    severity=GateSeverity.BLOCK,
                    message=internal_detail,
                    external_safe_message="COMPLIANCE_HOLD",
                )
            )
        else:
            findings.append(
                GateFinding(
                    rule_code="COMPLIANCE_GATE",
                    severity=GateSeverity.PASS,
                    message="ExportFactor, Buyer, and Seller cleared role-tiered CDD checks",
                )
            )

        # Gate 3: Agreement & Tenor
        tenor_days = (invoice.due_date - invoice.issue_date).days
        if agreement.status != AgreementStatus.ACTIVE:
            findings.append(
                GateFinding(
                    rule_code="AGREEMENT_AND_TENOR",
                    severity=GateSeverity.BLOCK,
                    message=f"Agreement {agreement.id} is {agreement.status.value}",
                )
            )
        elif invoice.currency != agreement.currency:
            findings.append(
                GateFinding(
                    rule_code="AGREEMENT_AND_TENOR",
                    severity=GateSeverity.BLOCK,
                    message=f"Invoice currency {invoice.currency.value} != agreement currency {agreement.currency.value}",
                )
            )
        elif invoice.due_date < today:
            findings.append(
                GateFinding(
                    rule_code="AGREEMENT_AND_TENOR",
                    severity=GateSeverity.BLOCK,
                    message="Invoice is already overdue at submission",
                )
            )
        elif tenor_days > agreement.max_tenor_days:
            findings.append(
                GateFinding(
                    rule_code="AGREEMENT_AND_TENOR",
                    severity=GateSeverity.BLOCK,
                    message=f"Tenor {tenor_days}d exceeds agreement maximum {agreement.max_tenor_days}d",
                )
            )
        else:
            findings.append(
                GateFinding(
                    rule_code="AGREEMENT_AND_TENOR",
                    severity=GateSeverity.PASS,
                    message=f"Currency {invoice.currency.value} and tenor {tenor_days}d within agreement terms",
                )
            )

        # Gate 4: Declarative Jurisdiction Legal Policy
        policy = get_policy(invoice.governing_law)
        legal_findings, legal_flags = evaluate_legal_assignment(policy, agreement, invoice)
        findings.extend(legal_findings)
        invoice.legal_flags = legal_flags

        # Gate 5: Fraud & KYT Checks
        hash_res = self.hash_registry.check_pledge(
            fingerprint_hash=invoice.fingerprint_hash,
            seller_reg=seller.reg_number,
            buyer_reg=buyer.reg_number,
            invoice_number=invoice.invoice_number,
            amount=invoice.face_amount,
            currency=invoice.currency,
        )
        if hash_res.exact_match:
            findings.append(
                GateFinding(
                    rule_code="DOUBLE_PLEDGE_EXACT",
                    severity=GateSeverity.BLOCK,
                    message=f"Exact SHA-256 fingerprint already pledged at {hash_res.matched_lender} ({hash_res.matched_invoice_number})",
                )
            )
        elif hash_res.fuzzy_match:
            findings.append(
                GateFinding(
                    rule_code="DOUBLE_PLEDGE_FUZZY",
                    severity=GateSeverity.WARN,
                    message=f"Near-duplicate invoice detected at {hash_res.matched_lender} ({hash_res.matched_invoice_number}); manual KYT review required",
                )
            )
        else:
            findings.append(
                GateFinding(
                    rule_code="DOUBLE_PLEDGE_CHECK",
                    severity=GateSeverity.PASS,
                    message="No double-pledging match in cross-lender hash registry",
                )
            )

        if invoice.shipping_doc is not None:
            sd = invoice.shipping_doc
            diff_ratio = abs(sd.invoice_weight_kg - sd.declared_weight_kg) / sd.declared_weight_kg
            if diff_ratio > SHIPPING_WEIGHT_TOLERANCE or sd.shipment_date > invoice.issue_date:
                findings.append(
                    GateFinding(
                        rule_code="SHIPPING_MISMATCH",
                        severity=GateSeverity.WARN,
                        message=(
                            f"BoL {sd.bol_number} mismatch: declared {sd.declared_weight_kg}kg vs "
                            f"invoice {sd.invoice_weight_kg}kg (diff {diff_ratio:.1%}), shipment {sd.shipment_date}"
                        ),
                    )
                )
            else:
                findings.append(
                    GateFinding(
                        rule_code="SHIPPING_DOC_CHECK",
                        severity=GateSeverity.PASS,
                        message=f"BoL {sd.bol_number} weight and shipment date verified",
                    )
                )

        if seller.country in OFFSHORE_HIGH_RISK_COUNTRIES or ef.country in OFFSHORE_HIGH_RISK_COUNTRIES:
            findings.append(
                GateFinding(
                    rule_code="OFFSHORE_SHELL_RISK",
                    severity=GateSeverity.WARN,
                    message=f"Offshore high-risk jurisdiction detected (seller={seller.country}, ef={ef.country})",
                    external_safe_message="KYT_MANUAL_REVIEW",
                )
            )

        # Historical seller dilution check
        seller_receivables = self.repo.list_receivables_by_seller(seller.id)
        if seller_receivables:
            total_orig = sum((r.original_amount for r in seller_receivables), ZERO)
            total_dil = sum((r.diluted_amount for r in seller_receivables), ZERO)
            if total_orig > ZERO and (total_dil / total_orig) > HIGH_DILUTION_RATIO:
                findings.append(
                    GateFinding(
                        rule_code="HIGH_SELLER_DILUTION",
                        severity=GateSeverity.WARN,
                        message=f"Seller historical dilution {(total_dil / total_orig):.1%} exceeds 10% threshold",
                    )
                )

        # Gate 6: Credit Limit Check
        limit = self.repo.find_limit(agreement.id, buyer.id, seller.id)
        if limit is None or not limit.is_active_on(today):
            findings.append(
                GateFinding(
                    rule_code="CREDIT_LIMIT_GATE",
                    severity=GateSeverity.BLOCK,
                    message="No active, non-expired credit limit for this buyer-seller line",
                )
            )
        elif invoice.face_amount > limit.available_amount:
            findings.append(
                GateFinding(
                    rule_code="CREDIT_LIMIT_EXCEEDED",
                    severity=GateSeverity.BLOCK,
                    message=f"Invoice {invoice.face_amount} exceeds available limit {limit.available_amount}",
                )
            )
        else:
            findings.append(
                GateFinding(
                    rule_code="CREDIT_LIMIT_GATE",
                    severity=GateSeverity.PASS,
                    message=f"Within active limit ({limit.available_amount} {limit.currency.value} available)",
                )
            )
            if limit.approved_amount > ZERO and (invoice.face_amount / limit.approved_amount) > LIMIT_CONCENTRATION_RATIO:
                findings.append(
                    GateFinding(
                        rule_code="LIMIT_CONCENTRATION",
                        severity=GateSeverity.WARN,
                        message=f"Single invoice uses {(invoice.face_amount / limit.approved_amount):.0%} of approved limit (>80%)",
                    )
                )

        invoice.kyt_findings = findings
        has_block = any(f.severity == GateSeverity.BLOCK for f in findings)
        has_warn = any(f.severity == GateSeverity.WARN for f in findings)

        # Gate 7: Decision & Binding
        if has_block:
            invoice.status = InvoiceStatus.REJECTED
            self.repo.save_invoice(invoice, is_update=False)
            self._audit(
                actor_role=actor_role,
                action="SUBMIT_INVOICE_REJECTED",
                entity_type="Invoice",
                entity_id=invoice.id,
                from_state=InvoiceStatus.SUBMITTED.value,
                to_state=InvoiceStatus.REJECTED.value,
                metadata={"blocked_rules": [f.rule_code for f in findings if f.severity == GateSeverity.BLOCK]},
            )
            return invoice, None, None

        if has_warn:
            invoice.status = InvoiceStatus.KYT_REVIEW
            self.repo.save_invoice(invoice, is_update=False)
            self._audit(
                actor_role=actor_role,
                action="SUBMIT_INVOICE_KYT_REVIEW",
                entity_type="Invoice",
                entity_id=invoice.id,
                from_state=InvoiceStatus.SUBMITTED.value,
                to_state=InvoiceStatus.KYT_REVIEW.value,
                metadata={"warn_rules": [f.rule_code for f in findings if f.severity == GateSeverity.WARN]},
            )
            return invoice, None, None

        assert limit is not None
        invoice.status = InvoiceStatus.FACTORED
        self.repo.save_invoice(invoice, is_update=False)
        receivable, noa = self._bind_receivable(invoice, limit, seller, buyer, noa_channel, actor_role)
        return invoice, receivable, noa

    def decide_kyt_review(
        self,
        invoice_id: str,
        approve: bool,
        internal_note: str,
        noa_channel: NoaChannel = NoaChannel.PORTAL,
        actor_role: ActorRole = ActorRole.COMPLIANCE,
    ) -> Tuple[Invoice, Optional[Receivable], Optional[NoticeOfAssignment]]:
        invoice = self._require_invoice(invoice_id)
        if invoice.status != InvoiceStatus.KYT_REVIEW:
            raise InvalidStateTransitionError(f"Invoice {invoice.id} is {invoice.status.value}, not KYT_REVIEW")

        if not approve:
            invoice.status = InvoiceStatus.REJECTED
            invoice.kyt_findings.append(
                GateFinding(
                    rule_code="COMPLIANCE_KYT_DECISION",
                    severity=GateSeverity.BLOCK,
                    message=internal_note,
                    external_safe_message="DECLINED_BY_RISK_POLICY",
                )
            )
            self.repo.save_invoice(invoice, is_update=True)
            self._audit(
                actor_role=actor_role,
                action="KYT_REJECT",
                entity_type="Invoice",
                entity_id=invoice.id,
                from_state=InvoiceStatus.KYT_REVIEW.value,
                to_state=InvoiceStatus.REJECTED.value,
                metadata={"internal_note": internal_note},
            )
            return invoice, None, None

        # Re-check compliance and limit before binding
        today = self.clock.today()
        agreement = self._require_agreement(invoice.agreement_id)
        ef = self._require_party(agreement.export_factor_id)
        buyer = self._require_party(invoice.buyer_id)
        seller = self._require_party(invoice.seller_id)
        for p in (ef, buyer, seller):
            if not p.is_compliance_cleared(today):
                raise InvariantViolationError("COMPLIANCE_HOLD: party compliance no longer cleared")

        limit = self.repo.find_limit(agreement.id, buyer.id, seller.id)
        if limit is None or not limit.is_active_on(today) or invoice.face_amount > limit.available_amount:
            raise InvariantViolationError("Active credit limit no longer sufficient to bind receivable")

        invoice.kyt_findings.append(
            GateFinding(
                rule_code="COMPLIANCE_KYT_DECISION",
                severity=GateSeverity.PASS,
                message=f"Compliance approved KYT review: {internal_note}",
            )
        )
        invoice.status = InvoiceStatus.FACTORED
        self.repo.save_invoice(invoice, is_update=True)
        receivable, noa = self._bind_receivable(invoice, limit, seller, buyer, noa_channel, actor_role)
        return invoice, receivable, noa

    def _bind_receivable(
        self,
        invoice: Invoice,
        limit: CreditLimit,
        seller: Party,
        buyer: Party,
        noa_channel: NoaChannel,
        actor_role: ActorRole,
    ) -> Tuple[Receivable, NoticeOfAssignment]:
        limit.reserve(invoice.face_amount, self.clock.today())
        self.repo.save_limit(limit, is_update=True)

        receivable = Receivable(
            invoice_id=invoice.id,
            agreement_id=invoice.agreement_id,
            credit_limit_id=limit.id,
            buyer_id=invoice.buyer_id,
            seller_id=invoice.seller_id,
            export_factor_id=invoice.export_factor_id,
            governing_law=invoice.governing_law,
            due_date=invoice.due_date,
            original_amount=invoice.face_amount,
            open_balance=invoice.face_amount,
            currency=invoice.currency,
            legal_flags=list(invoice.legal_flags),
        )
        self.repo.save_receivable(receivable, is_update=False)

        noa = NoticeOfAssignment(
            receivable_id=receivable.id,
            channel=noa_channel,
            status=NoaStatus.SENT,
            sent_at=self.clock.now(),
            assignment_hash=invoice.fingerprint_hash,
        )
        self.repo.save_noa(noa, is_update=False)

        self.hash_registry.register_pledge(
            fingerprint_hash=invoice.fingerprint_hash,
            lender_name=self.own_lender_name,
            seller_reg=seller.reg_number,
            buyer_reg=buyer.reg_number,
            invoice_number=invoice.invoice_number,
            amount=invoice.face_amount,
            currency=invoice.currency,
        )

        self._emit(
            DomainEventType.INVOICE_FACTORED,
            "Invoice",
            invoice.id,
            {
                "invoice_number": invoice.invoice_number,
                "amount": str(invoice.face_amount),
                "currency": invoice.currency.value,
                "governing_law": invoice.governing_law.value,
                "fingerprint_hash": invoice.fingerprint_hash,
            },
        )
        self._emit(
            DomainEventType.RECEIVABLE_CREATED,
            "Receivable",
            receivable.id,
            {
                "invoice_id": invoice.id,
                "credit_limit_id": limit.id,
                "amount": str(receivable.original_amount),
                "currency": receivable.currency.value,
                "due_date": receivable.due_date.isoformat(),
            },
        )
        self._audit(
            actor_role=actor_role,
            action="FACTOR_INVOICE",
            entity_type="Receivable",
            entity_id=receivable.id,
            from_state=None,
            to_state=ReceivableStatus.OPEN.value,
            metadata={"invoice_id": invoice.id, "noa_id": noa.id},
        )
        return receivable, noa

    # ------------------------------------------------------------------
    # 4. Post-Assignment: NOA, Credit Notes, Disputes, Payments, PUG
    # ------------------------------------------------------------------
    def acknowledge_noa(self, receivable_id: str, actor_role: ActorRole = ActorRole.OPS) -> NoticeOfAssignment:
        noa = self._require_noa(receivable_id)
        if noa.status != NoaStatus.SENT:
            raise InvalidStateTransitionError(f"NOA is {noa.status.value}, cannot acknowledge")
        prev = noa.status.value
        noa.status = NoaStatus.ACKNOWLEDGED
        noa.acknowledged_at = self.clock.now()
        self.repo.save_noa(noa, is_update=True)
        self._audit(
            actor_role=actor_role,
            action="ACKNOWLEDGE_NOA",
            entity_type="NoticeOfAssignment",
            entity_id=noa.id,
            from_state=prev,
            to_state=noa.status.value,
            metadata={"receivable_id": receivable_id},
        )
        return noa

    def apply_credit_note_to_receivable(
        self,
        receivable_id: str,
        credit_note_number: str,
        amount: Decimal,
        reason: CreditNoteReason,
        actor_role: ActorRole = ActorRole.OPS,
    ) -> Tuple[Receivable, CreditNote]:
        receivable = self._require_receivable(receivable_id)
        limit = self._require_limit(receivable.credit_limit_id)
        prev = receivable.status.value

        cn = CreditNote(
            receivable_id=receivable.id,
            credit_note_number=credit_note_number.strip(),
            amount=quantize_money(amount),
            reason=reason,
            created_at=self.clock.now(),
        )
        apply_credit_note(receivable, limit, cn)
        self.repo.save_credit_note(cn)
        self.repo.save_receivable(receivable, is_update=True)
        self.repo.save_limit(limit, is_update=True)

        self._emit(
            DomainEventType.CREDIT_NOTE_APPLIED,
            "Receivable",
            receivable.id,
            {
                "credit_note_id": cn.id,
                "credit_note_number": cn.credit_note_number,
                "amount": str(cn.amount),
                "currency": receivable.currency.value,
                "open_balance_after": str(receivable.open_balance),
            },
        )
        self._audit(
            actor_role=actor_role,
            action="APPLY_CREDIT_NOTE",
            entity_type="Receivable",
            entity_id=receivable.id,
            from_state=prev,
            to_state=receivable.status.value,
            metadata={"credit_note_number": cn.credit_note_number, "amount": str(cn.amount)},
        )
        return receivable, cn

    def open_dispute_on_receivable(
        self,
        receivable_id: str,
        category: DisputeCategory,
        description: str,
        evidence_ref: Optional[str] = None,
        actor_role: ActorRole = ActorRole.OPS,
    ) -> Dispute:
        receivable = self._require_receivable(receivable_id)
        has_open = self.repo.get_open_dispute(receivable.id) is not None
        validate_open_dispute(receivable, has_open)

        dispute = Dispute(
            receivable_id=receivable.id,
            category=category,
            description=description,
            evidence_ref=evidence_ref,
            opened_date=self.clock.today(),
        )
        self.repo.save_dispute(dispute, is_update=False)
        self._audit(
            actor_role=actor_role,
            action="OPEN_DISPUTE",
            entity_type="Dispute",
            entity_id=dispute.id,
            from_state=None,
            to_state=DisputeStatus.OPEN.value,
            metadata={"receivable_id": receivable.id, "category": category.value},
        )
        return dispute

    def resolve_dispute_on_receivable(
        self,
        dispute_id: str,
        resolution: DisputeStatus,
        credit_note_number: Optional[str] = None,
        credit_note_amount: Optional[Decimal] = None,
        actor_role: ActorRole = ActorRole.OPS,
    ) -> Tuple[Dispute, Receivable]:
        dispute = self.repo.get_dispute(dispute_id)
        if dispute is None:
            raise DomainError(f"Dispute {dispute_id} not found")
        receivable = self._require_receivable(dispute.receivable_id)
        limit = self._require_limit(receivable.credit_limit_id)
        prev_rcv = receivable.status.value

        cn: Optional[CreditNote] = None
        if resolution == DisputeStatus.RESOLVED_CREDIT_NOTE:
            if not credit_note_number or credit_note_amount is None:
                raise InvariantViolationError("Credit note number and amount required for RESOLVED_CREDIT_NOTE")
            cn = CreditNote(
                receivable_id=receivable.id,
                credit_note_number=credit_note_number.strip(),
                amount=quantize_money(credit_note_amount),
                reason=CreditNoteReason.DISPUTE_SETTLEMENT,
                created_at=self.clock.now(),
            )

        resolve_dispute(
            receivable=receivable,
            dispute=dispute,
            limit=limit,
            resolution=resolution,
            resolved_date=self.clock.today(),
            credit_note=cn,
        )
        if cn is not None:
            self.repo.save_credit_note(cn)
        self.repo.save_dispute(dispute, is_update=True)
        self.repo.save_receivable(receivable, is_update=True)
        self.repo.save_limit(limit, is_update=True)

        if cn is not None:
            self._emit(
                DomainEventType.CREDIT_NOTE_APPLIED,
                "Receivable",
                receivable.id,
                {
                    "credit_note_id": cn.id,
                    "amount": str(cn.amount),
                    "currency": receivable.currency.value,
                    "via_dispute_id": dispute.id,
                },
            )
        if resolution == DisputeStatus.REASSIGNED:
            self._emit(
                DomainEventType.RECEIVABLE_REASSIGNED,
                "Receivable",
                receivable.id,
                {"dispute_id": dispute.id, "uncollected_amount": str(receivable.open_balance)},
            )
        self._audit(
            actor_role=actor_role,
            action="RESOLVE_DISPUTE",
            entity_type="Dispute",
            entity_id=dispute.id,
            from_state=DisputeStatus.OPEN.value,
            to_state=dispute.status.value,
            metadata={
                "receivable_id": receivable.id,
                "receivable_transition": f"{prev_rcv}->{receivable.status.value}",
                "dispute_paused_days_total": receivable.dispute_paused_days,
            },
        )
        return dispute, receivable

    def record_incoming_payment(
        self,
        bank_reference: str,
        payer_name: str,
        amount: Decimal,
        currency: Currency,
        value_date: Optional[date] = None,
        remittance_ref: Optional[str] = None,
        is_misdirected: bool = False,
        actor_role: ActorRole = ActorRole.OPS,
    ) -> Tuple[IncomingPayment, bool]:
        """Idempotent payment ingestion by bank_reference. Returns (payment, created)."""
        existing = self.repo.get_payment_by_bank_ref(bank_reference.strip())
        if existing is not None:
            return existing, False

        payment = IncomingPayment(
            bank_reference=bank_reference.strip(),
            payer_name=payer_name,
            amount=quantize_money(amount),
            currency=currency,
            value_date=value_date or self.clock.today(),
            remittance_ref=remittance_ref,
            is_misdirected=is_misdirected,
        )
        self.repo.save_payment(payment, is_update=False)
        self._emit(
            DomainEventType.PAYMENT_RECEIVED,
            "IncomingPayment",
            payment.id,
            {
                "bank_reference": payment.bank_reference,
                "amount": str(payment.amount),
                "currency": payment.currency.value,
                "is_misdirected": payment.is_misdirected,
            },
        )
        self._audit(
            actor_role=actor_role,
            action="RECORD_PAYMENT",
            entity_type="IncomingPayment",
            entity_id=payment.id,
            from_state=None,
            to_state="RECEIVED",
            metadata={"bank_reference": payment.bank_reference, "is_misdirected": payment.is_misdirected},
        )
        return payment, True

    def allocate_payment_to_receivable(
        self,
        payment_id: str,
        receivable_id: str,
        amount: Decimal,
        force_ef_offset: bool = False,
        actor_role: ActorRole = ActorRole.OPS,
    ) -> AllocationResult:
        payment = self.repo.get_payment(payment_id)
        if payment is None:
            raise DomainError(f"Payment {payment_id} not found")
        receivable = self._require_receivable(receivable_id)
        limit = self._require_limit(receivable.credit_limit_id)
        noa = self._require_noa(receivable.id)
        agreement = self._require_agreement(receivable.agreement_id)
        prev_rcv = receivable.status.value

        result = allocate_payment(
            receivable=receivable,
            limit=limit,
            payment=payment,
            noa=noa,
            agreement=agreement,
            amount=amount,
            allocated_at=self.clock.now(),
            force_ef_offset=force_ef_offset,
        )
        self.repo.save_noa(noa, is_update=True)
        self.repo.save_receivable(receivable, is_update=True)

        if result.allocation is not None and result.settlement is not None:
            self.repo.save_payment(payment, is_update=True)
            self.repo.save_limit(limit, is_update=True)
            self.repo.save_allocation(result.allocation)
            self.repo.save_settlement(result.settlement, is_update=False)
            evt_type = (
                DomainEventType.MISDIRECTED_PAYMENT_RECORDED
                if payment.is_misdirected
                else DomainEventType.PAYMENT_ALLOCATED
            )
            self._emit(
                evt_type,
                "Receivable",
                receivable.id,
                {
                    "payment_id": payment.id,
                    "allocation_id": result.allocation.id,
                    "settlement_id": result.settlement.id,
                    "gross_amount": str(result.settlement.gross_amount),
                    "commission_amount": str(result.settlement.commission_amount),
                    "net_amount": str(result.settlement.net_amount),
                    "currency": receivable.currency.value,
                    "open_balance_after": str(receivable.open_balance),
                },
            )
        else:
            self._emit(
                DomainEventType.MISDIRECTED_PAYMENT_RECORDED,
                "Receivable",
                receivable.id,
                {
                    "payment_id": payment.id,
                    "discharged_buyer_debt": False,
                    "buyer_liability_retained": True,
                    "open_balance": str(receivable.open_balance),
                },
            )

        self._audit(
            actor_role=actor_role,
            action="ALLOCATE_PAYMENT",
            entity_type="Receivable",
            entity_id=receivable.id,
            from_state=prev_rcv,
            to_state=receivable.status.value,
            metadata={"payment_id": payment.id, "amount": str(quantize_money(amount)), "note": result.note},
        )
        return result

    def execute_pug_on_receivable(
        self, receivable_id: str, actor_role: ActorRole = ActorRole.OPS
    ) -> Tuple[Receivable, Settlement]:
        receivable = self._require_receivable(receivable_id)
        limit = self._require_limit(receivable.credit_limit_id)
        noa = self._require_noa(receivable.id)
        agreement = self._require_agreement(receivable.agreement_id)
        has_open_dispute = self.repo.get_open_dispute(receivable.id) is not None
        prev = receivable.status.value

        settlement = execute_pug(
            receivable=receivable,
            limit=limit,
            noa=noa,
            agreement=agreement,
            has_open_dispute=has_open_dispute,
            today=self.clock.today(),
        )
        self.repo.save_receivable(receivable, is_update=True)
        self.repo.save_limit(limit, is_update=True)
        self.repo.save_settlement(settlement, is_update=False)

        self._emit(
            DomainEventType.PUG_EXECUTED,
            "Receivable",
            receivable.id,
            {
                "settlement_id": settlement.id,
                "gross_amount": str(settlement.gross_amount),
                "commission_amount": str(settlement.commission_amount),
                "net_amount": str(settlement.net_amount),
                "currency": settlement.currency.value,
                "subrogation_claim_amount": str(settlement.gross_amount),
            },
        )
        self._audit(
            actor_role=actor_role,
            action="EXECUTE_PUG",
            entity_type="Receivable",
            entity_id=receivable.id,
            from_state=prev,
            to_state=receivable.status.value,
            metadata={"settlement_id": settlement.id, "net_payout": str(settlement.net_amount)},
        )
        return receivable, settlement

    def settle_payout(self, settlement_id: str, actor_role: ActorRole = ActorRole.OPS) -> Settlement:
        settlement = self.repo.get_settlement(settlement_id)
        if settlement is None:
            raise DomainError(f"Settlement {settlement_id} not found")
        prev = settlement.status.value
        settle_settlement(settlement, self.clock.today())
        self.repo.save_settlement(settlement, is_update=True)
        self._emit(
            DomainEventType.REMITTANCE_SETTLED,
            "Settlement",
            settlement.id,
            {
                "receivable_id": settlement.receivable_id,
                "settlement_type": settlement.settlement_type.value,
                "net_amount": str(settlement.net_amount),
                "currency": settlement.currency.value,
                "settled_date": settlement.settled_date.isoformat() if settlement.settled_date else None,
            },
        )
        self._audit(
            actor_role=actor_role,
            action="SETTLE_PAYOUT",
            entity_type="Settlement",
            entity_id=settlement.id,
            from_state=prev,
            to_state=settlement.status.value,
            metadata={"net_amount": str(settlement.net_amount)},
        )
        return settlement

    def advance_clock(self, days: int, actor_role: ActorRole = ActorRole.SYSTEM) -> date:
        if not isinstance(self.clock, SimulationClock):
            raise DomainError("Clock is not a SimulationClock")
        before = self.clock.today()
        after = self.clock.advance_days(days)
        self._audit(
            actor_role=actor_role,
            action="ADVANCE_SIMULATION_CLOCK",
            entity_type="Clock",
            entity_id="simulation_clock",
            from_state=before.isoformat(),
            to_state=after.isoformat(),
            metadata={"days_advanced": days},
        )
        return after

    # ------------------------------------------------------------------
    # 5. "Under the Hood" Inspector Queries
    # ------------------------------------------------------------------
    def inspect_invoice(self, invoice_id: str, external_view: bool = False) -> Dict[str, Any]:
        invoice = self._require_invoice(invoice_id)
        policy = get_policy(invoice.governing_law)
        severity_rank = {GateSeverity.BLOCK: 0, GateSeverity.WARN: 1, GateSeverity.PASS: 2}
        ordered_findings = sorted(invoice.kyt_findings, key=lambda f: severity_rank[f.severity])
        findings = []
        for f in ordered_findings:
            msg = f.external_safe_message if (external_view and f.external_safe_message) else f.message
            findings.append({"rule_code": f.rule_code, "severity": f.severity.value, "message": msg})
        receivables = self.repo.list_receivables_by_invoice(invoice.id)
        entity_ids = [invoice.id] + [r.id for r in receivables]
        return {
            "invoice": invoice.model_dump(mode="json", exclude={"kyt_findings"}),
            "gate_findings": findings,
            "policy_applied": policy.model_dump(mode="json"),
            "receivable_ids": [r.id for r in receivables],
            "domain_events": [
                {"seq": seq, **evt.model_dump(mode="json")}
                for seq, evt in self.repo.list_domain_events(entity_ids)
            ],
            "audit_events": []
            if external_view
            else [
                {"seq": seq, **evt.model_dump(mode="json")}
                for seq, evt in self.repo.list_audit_events(entity_ids)
            ],
        }

    def inspect_receivable(self, receivable_id: str) -> Dict[str, Any]:
        receivable = self._require_receivable(receivable_id)
        invoice = self._require_invoice(receivable.invoice_id)
        agreement = self._require_agreement(receivable.agreement_id)
        limit = self._require_limit(receivable.credit_limit_id)
        noa = self._require_noa(receivable.id)
        policy = get_policy(receivable.governing_law)
        disputes = self.repo.list_disputes(receivable.id)
        has_open_dispute = any(d.status == DisputeStatus.OPEN for d in disputes)
        today = self.clock.today()
        pug_ok, pug_failures = check_pug_eligibility(receivable, noa, agreement, has_open_dispute, today)
        credit_notes = self.repo.list_credit_notes(receivable.id)
        settlements = self.repo.list_settlements(receivable.id)
        allocations = self.repo.list_allocations(receivable.id)
        entity_ids = [invoice.id, receivable.id, noa.id] + [d.id for d in disputes] + [s.id for s in settlements]
        return {
            "as_of_date": today.isoformat(),
            "receivable": receivable.model_dump(mode="json"),
            "derived": {
                "aging_stage": receivable.aging_stage(today, has_open_dispute, agreement.pug_grace_days).value,
                "coverage_status": receivable.coverage_status(has_open_dispute).value,
                "payment_progress": receivable.payment_progress.value,
                "undisputed_days_past_due": receivable.undisputed_days_past_due(today, has_open_dispute),
                "pug_eligible": pug_ok,
                "pug_blocking_reasons": pug_failures,
            },
            "policy_applied": policy.model_dump(mode="json"),
            "invoice": invoice.model_dump(mode="json"),
            "noa": noa.model_dump(mode="json"),
            "credit_limit": {
                "id": limit.id,
                "status": limit.status.value,
                "approved_amount": str(limit.approved_amount),
                "utilized_amount": str(limit.utilized_amount),
                "available_amount": str(limit.available_amount),
            },
            "disputes": [d.model_dump(mode="json") for d in disputes],
            "credit_notes": [c.model_dump(mode="json") for c in credit_notes],
            "allocations": [a.model_dump(mode="json") for a in allocations],
            "settlements": [s.model_dump(mode="json") for s in settlements],
            "domain_events": [
                {"seq": seq, **evt.model_dump(mode="json")}
                for seq, evt in self.repo.list_domain_events(entity_ids)
            ],
            "audit_events": [
                {"seq": seq, **evt.model_dump(mode="json")}
                for seq, evt in self.repo.list_audit_events(entity_ids)
            ],
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _emit(self, event_type: DomainEventType, entity_type: str, entity_id: str, payload: Dict[str, Any]) -> None:
        self.repo.append_domain_event(
            DomainEvent(
                event_type=event_type,
                entity_type=entity_type,
                entity_id=entity_id,
                occurred_at=self.clock.now(),
                payload=payload,
            )
        )

    def _audit(
        self,
        actor_role: ActorRole,
        action: str,
        entity_type: str,
        entity_id: str,
        from_state: Optional[str],
        to_state: Optional[str],
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.repo.append_audit_event(
            AuditEvent(
                actor_role=actor_role,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                from_state=from_state,
                to_state=to_state,
                occurred_at=self.clock.now(),
                metadata=metadata or {},
            )
        )

    def _require_party(self, party_id: str) -> Party:
        party = self.repo.get_party(party_id)
        if party is None:
            raise DomainError(f"Party {party_id} not found")
        return party

    def _require_agreement(self, agreement_id: str) -> InterfactorAgreement:
        agr = self.repo.get_agreement(agreement_id)
        if agr is None:
            raise DomainError(f"Agreement {agreement_id} not found")
        return agr

    def _require_limit(self, limit_id: str) -> CreditLimit:
        lim = self.repo.get_limit(limit_id)
        if lim is None:
            raise DomainError(f"CreditLimit {limit_id} not found")
        return lim

    def _require_invoice(self, invoice_id: str) -> Invoice:
        inv = self.repo.get_invoice(invoice_id)
        if inv is None:
            raise DomainError(f"Invoice {invoice_id} not found")
        return inv

    def _require_receivable(self, receivable_id: str) -> Receivable:
        rcv = self.repo.get_receivable(receivable_id)
        if rcv is None:
            raise DomainError(f"Receivable {receivable_id} not found")
        return rcv

    def _require_noa(self, receivable_id: str) -> NoticeOfAssignment:
        noa = self.repo.get_noa_by_receivable(receivable_id)
        if noa is None:
            raise DomainError(f"NOA for receivable {receivable_id} not found")
        return noa
