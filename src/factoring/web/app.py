from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote_plus

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from factoring.adapters import (
    MockCreditBureauAdapter,
    MockCrossLenderHashRegistry,
    MockKybSanctionsAdapter,
)
from factoring.domain import (
    ActorRole,
    ComplianceStatus,
    CreditNoteReason,
    Currency,
    DisputeCategory,
    DisputeStatus,
    DomainError,
    DuplicateResourceError,
    ExecutionForm,
    GoverningLaw,
    NotEligibleForPugError,
    PartyRole,
    ShippingDoc,
    SimulationClock,
    check_pug_eligibility,
    get_policy,
)
from factoring.services import FactoringService
from factoring.services.scenarios import SCENARIO_CATALOG, load_scenario
from factoring.storage import SqliteRepository

from .schemas import (
    AdvanceClockRequest,
    AllocatePaymentRequest,
    ApplyCreditNoteRequest,
    CreateAgreementRequest,
    CreateLimitRequest,
    CreatePartyRequest,
    KytDecisionRequest,
    LimitActionRequest,
    OpenDisputeRequest,
    PartyComplianceRequest,
    RecordPaymentRequest,
    ResolveDisputeRequest,
    SubmitInvoiceRequest,
)

TEMPLATES_DIR = Path(__file__).parent / "templates"


class AppRuntime:
    def __init__(self, db_path: str = "data/factoring.db", seed_default: bool = True) -> None:
        self.repo = SqliteRepository(db_path)
        self.clock = SimulationClock(date(2026, 1, 2))
        self.kyb = MockKybSanctionsAdapter()
        self.bureau = MockCreditBureauAdapter()
        self.registry = MockCrossLenderHashRegistry()
        self.service = FactoringService(
            repo=self.repo,
            clock=self.clock,
            kyb_adapter=self.kyb,
            credit_bureau=self.bureau,
            hash_registry=self.registry,
        )
        self.active_scenario = "all"
        if seed_default:
            load_scenario("all", self.repo, self.clock, self.registry, self.kyb, self.bureau)


def create_app(db_path: Optional[str] = None, seed_default: bool = True) -> FastAPI:
    resolved_db = db_path or os.environ.get("FACTORING_DB_PATH", "data/factoring.db")
    runtime = AppRuntime(db_path=resolved_db, seed_default=seed_default)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    app = FastAPI(
        title="Open Import Factoring Workflow Prototype",
        description="Two-Factor Open (Disclosed) Import Factoring Engine (CH / DE) — Workflow, Fraud/KYT, Legal Policy, Disputes & 90d PUG.",
        version="0.1.0",
    )
    app.state.runtime = runtime

    @app.exception_handler(DomainError)
    async def domain_error_handler(_request: Request, exc: DomainError) -> JSONResponse:
        status_code = 409 if isinstance(exc, (DuplicateResourceError, NotEligibleForPugError)) else 400
        return JSONResponse(status_code=status_code, content={"error": exc.__class__.__name__, "detail": str(exc)})

    def _build_dashboard_context(
        request: Request,
        flash: Optional[str] = None,
        flash_kind: str = "info",
        inspect_kind: Optional[str] = None,
        inspect_id: Optional[str] = None,
        external_view: bool = False,
        actor_role: str = "OPS",
    ) -> Dict[str, Any]:
        svc = runtime.service
        repo = runtime.repo
        today = runtime.clock.today()

        parties = repo.list_parties()
        party_map = {p.id: p for p in parties}
        agreements = repo.list_agreements()
        limits = repo.list_limits()
        invoices = repo.list_invoices()
        receivables = repo.list_receivables()
        payments = repo.list_payments()
        settlements = repo.list_settlements()
        disputes = repo.list_disputes()
        domain_events = repo.list_domain_events()[:30]

        receivable_rows = []
        for r in receivables:
            agr = repo.get_agreement(r.agreement_id)
            noa = repo.get_noa_by_receivable(r.id)
            open_disp = repo.get_open_dispute(r.id)
            has_open_disp = open_disp is not None
            grace = agr.pug_grace_days if agr else 90
            pug_ok, pug_reasons = (
                check_pug_eligibility(r, noa, agr, has_open_disp, today) if (agr and noa) else (False, ["Missing agreement/NOA"])
            )
            receivable_rows.append(
                {
                    "r": r,
                    "buyer_name": party_map[r.buyer_id].legal_name if r.buyer_id in party_map else r.buyer_id,
                    "seller_name": party_map[r.seller_id].legal_name if r.seller_id in party_map else r.seller_id,
                    "noa": noa,
                    "open_dispute": open_disp,
                    "aging_stage": r.aging_stage(today, has_open_disp, grace).value,
                    "coverage_status": r.coverage_status(has_open_disp).value,
                    "payment_progress": r.payment_progress.value,
                    "undisputed_days": r.undisputed_days_past_due(today, has_open_disp),
                    "pug_eligible": pug_ok,
                    "pug_reasons": pug_reasons,
                    "policy": get_policy(r.governing_law),
                }
            )

        inspector_payload = None
        if inspect_kind == "invoice" and inspect_id:
            try:
                inspector_payload = svc.inspect_invoice(inspect_id, external_view=external_view)
            except DomainError:
                inspector_payload = None
        elif inspect_kind == "receivable" and inspect_id:
            try:
                inspector_payload = svc.inspect_receivable(inspect_id)
            except DomainError:
                inspector_payload = None

        return {
            "request": request,
            "today": today.isoformat(),
            "active_scenario": runtime.active_scenario,
            "scenarios": SCENARIO_CATALOG,
            "actor_role": actor_role,
            "flash": flash,
            "flash_kind": flash_kind,
            "parties": parties,
            "party_map": party_map,
            "agreements": agreements,
            "limits": limits,
            "invoices": invoices,
            "receivable_rows": receivable_rows,
            "payments": payments,
            "settlements": settlements,
            "disputes": disputes,
            "domain_events": domain_events,
            "inspect_kind": inspect_kind,
            "inspect_id": inspect_id,
            "external_view": external_view,
            "inspector_payload": inspector_payload,
            "stats": {
                "invoices_total": len(invoices),
                "kyt_pending": sum(1 for i in invoices if i.status.value == "KYT_REVIEW"),
                "receivables_open": sum(1 for r in receivables if r.status.value == "OPEN"),
                "pug_ready": sum(1 for row in receivable_rows if row["pug_eligible"]),
                "events_count": len(repo.list_domain_events()),
            },
        }

    # ------------------------------------------------------------------
    # Interactive Operator Workbench (HTML / HTMX)
    # ------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def workbench(
        request: Request,
        flash: Optional[str] = None,
        flash_kind: str = "info",
        inspect_kind: Optional[str] = None,
        inspect_id: Optional[str] = None,
        external_view: bool = False,
        actor_role: str = "OPS",
    ) -> HTMLResponse:
        ctx = _build_dashboard_context(
            request,
            flash=flash,
            flash_kind=flash_kind,
            inspect_kind=inspect_kind,
            inspect_id=inspect_id,
            external_view=external_view,
            actor_role=actor_role,
        )
        return templates.TemplateResponse(request=request, name="index.html", context=ctx)

    @app.post("/ui/scenarios/{scenario_key}", include_in_schema=False)
    def ui_load_scenario(scenario_key: str) -> RedirectResponse:
        load_scenario(scenario_key, runtime.repo, runtime.clock, runtime.registry, runtime.kyb, runtime.bureau)
        runtime.active_scenario = scenario_key
        title = SCENARIO_CATALOG[scenario_key]["title"]
        return RedirectResponse(url=f"/?flash={quote_plus('Loaded ' + title)}&flash_kind=ok", status_code=303)

    @app.post("/ui/clock/advance", include_in_schema=False)
    def ui_advance_clock(days: int = Form(...)) -> RedirectResponse:
        new_date = runtime.service.advance_clock(days)
        return RedirectResponse(
            url=f"/?flash=Clock+advanced+{days}d+to+{new_date.isoformat()}&flash_kind=ok",
            status_code=303,
        )

    @app.post("/ui/invoices/{invoice_id}/kyt", include_in_schema=False)
    def ui_kyt_decision(
        invoice_id: str,
        approve: str = Form(...),
        internal_note: str = Form("Reviewed by Compliance"),
    ) -> RedirectResponse:
        try:
            inv, _, _ = runtime.service.decide_kyt_review(
                invoice_id=invoice_id,
                approve=(approve.lower() == "true"),
                internal_note=internal_note,
                actor_role=ActorRole.COMPLIANCE,
            )
            return RedirectResponse(
                url=f"/?inspect_kind=invoice&inspect_id={inv.id}&flash=Invoice+{inv.invoice_number}+->{inv.status.value}&flash_kind=ok",
                status_code=303,
            )
        except DomainError as exc:
            return RedirectResponse(url=f"/?flash={str(exc)}&flash_kind=err", status_code=303)

    @app.post("/ui/receivables/{receivable_id}/noa-ack", include_in_schema=False)
    def ui_noa_ack(receivable_id: str) -> RedirectResponse:
        try:
            runtime.service.acknowledge_noa(receivable_id)
            return RedirectResponse(
                url=f"/?inspect_kind=receivable&inspect_id={receivable_id}&flash=NOA+acknowledged&flash_kind=ok",
                status_code=303,
            )
        except DomainError as exc:
            return RedirectResponse(url=f"/?flash={str(exc)}&flash_kind=err", status_code=303)

    @app.post("/ui/receivables/{receivable_id}/credit-note", include_in_schema=False)
    def ui_credit_note(
        receivable_id: str,
        credit_note_number: str = Form(...),
        amount: str = Form(...),
        reason: str = Form("REBATE"),
    ) -> RedirectResponse:
        try:
            runtime.service.apply_credit_note_to_receivable(
                receivable_id, credit_note_number, Decimal(amount), CreditNoteReason(reason)
            )
            return RedirectResponse(
                url=f"/?inspect_kind=receivable&inspect_id={receivable_id}&flash=Credit+note+applied&flash_kind=ok",
                status_code=303,
            )
        except (DomainError, ValueError) as exc:
            return RedirectResponse(url=f"/?flash={str(exc)}&flash_kind=err", status_code=303)

    @app.post("/ui/receivables/{receivable_id}/dispute", include_in_schema=False)
    def ui_open_dispute(
        receivable_id: str,
        category: str = Form("QUALITY"),
        description: str = Form("Commercial dispute raised by buyer"),
    ) -> RedirectResponse:
        try:
            runtime.service.open_dispute_on_receivable(
                receivable_id, DisputeCategory(category), description, evidence_ref="UI-DOC"
            )
            return RedirectResponse(
                url=f"/?inspect_kind=receivable&inspect_id={receivable_id}&flash=Dispute+opened+(cover+FROZEN)&flash_kind=ok",
                status_code=303,
            )
        except DomainError as exc:
            return RedirectResponse(url=f"/?flash={str(exc)}&flash_kind=err", status_code=303)

    @app.post("/ui/disputes/{dispute_id}/resolve", include_in_schema=False)
    def ui_resolve_dispute(
        dispute_id: str,
        resolution: str = Form(...),
    ) -> RedirectResponse:
        try:
            _, rcv = runtime.service.resolve_dispute_on_receivable(dispute_id, DisputeStatus(resolution))
            return RedirectResponse(
                url=f"/?inspect_kind=receivable&inspect_id={rcv.id}&flash=Dispute+resolved+({resolution})&flash_kind=ok",
                status_code=303,
            )
        except DomainError as exc:
            return RedirectResponse(url=f"/?flash={str(exc)}&flash_kind=err", status_code=303)

    @app.post("/ui/receivables/{receivable_id}/pay", include_in_schema=False)
    def ui_quick_pay(
        receivable_id: str,
        amount: str = Form(...),
        is_misdirected: Optional[str] = Form(None),
        force_ef_offset: Optional[str] = Form(None),
    ) -> RedirectResponse:
        try:
            rcv = runtime.repo.get_receivable(receivable_id)
            if rcv is None:
                raise DomainError("Receivable not found")
            buyer = runtime.repo.get_party(rcv.buyer_id)
            mis = is_misdirected == "true"
            offset = force_ef_offset == "true"
            # Reuse existing unallocated misdirected payment if offset is requested
            existing_mis = next(
                (p for p in runtime.repo.list_payments() if p.is_misdirected and p.currency == rcv.currency and (p.unallocated_amount or Decimal("0")) >= Decimal(amount)),
                None,
            )
            if offset and existing_mis is not None:
                pay = existing_mis
            else:
                ref = f"WIRE-{receivable_id[-5:]}-{len(runtime.repo.list_payments()) + 1}"
                pay, _ = runtime.service.record_incoming_payment(
                    bank_reference=ref,
                    payer_name=buyer.legal_name if buyer else "Buyer",
                    amount=Decimal(amount),
                    currency=rcv.currency,
                    is_misdirected=mis or offset,
                )
            res = runtime.service.allocate_payment_to_receivable(
                pay.id, receivable_id, Decimal(amount), force_ef_offset=offset
            )
            return RedirectResponse(
                url=f"/?inspect_kind=receivable&inspect_id={receivable_id}&flash={res.note}&flash_kind=ok",
                status_code=303,
            )
        except (DomainError, ValueError) as exc:
            return RedirectResponse(url=f"/?flash={str(exc)}&flash_kind=err", status_code=303)

    @app.post("/ui/receivables/{receivable_id}/pug", include_in_schema=False)
    def ui_execute_pug(receivable_id: str) -> RedirectResponse:
        try:
            _, stl = runtime.service.execute_pug_on_receivable(receivable_id)
            return RedirectResponse(
                url=f"/?inspect_kind=receivable&inspect_id={receivable_id}&flash=PUG+executed+(net+{stl.net_amount}+{stl.currency.value})&flash_kind=ok",
                status_code=303,
            )
        except DomainError as exc:
            return RedirectResponse(url=f"/?inspect_kind=receivable&inspect_id={receivable_id}&flash={str(exc)}&flash_kind=err", status_code=303)

    @app.post("/ui/settlements/{settlement_id}/settle", include_in_schema=False)
    def ui_settle(settlement_id: str) -> RedirectResponse:
        try:
            stl = runtime.service.settle_payout(settlement_id)
            return RedirectResponse(
                url=f"/?inspect_kind=receivable&inspect_id={stl.receivable_id}&flash=Settlement+{stl.id}+SETTLED&flash_kind=ok",
                status_code=303,
            )
        except DomainError as exc:
            return RedirectResponse(url=f"/?flash={str(exc)}&flash_kind=err", status_code=303)

    @app.post("/ui/limits/{limit_id}/revoke", include_in_schema=False)
    def ui_revoke_limit(limit_id: str) -> RedirectResponse:
        try:
            runtime.service.revoke_credit_limit(limit_id)
            return RedirectResponse(url="/?flash=Credit+limit+revoked+(non-retroactive)&flash_kind=ok", status_code=303)
        except DomainError as exc:
            return RedirectResponse(url=f"/?flash={str(exc)}&flash_kind=err", status_code=303)

    @app.post("/ui/invoices/submit", include_in_schema=False)
    def ui_submit_invoice(
        agreement_id: str = Form(...),
        seller_id: str = Form(...),
        buyer_id: str = Form(...),
        invoice_number: str = Form(...),
        governing_law: str = Form("CH"),
        due_days: int = Form(30),
        face_amount: str = Form(...),
        execution_form: str = Form("ELECTRONIC"),
        anti_assignment: Optional[str] = Form(None),
        buyer_waiver: Optional[str] = Form(None),
    ) -> RedirectResponse:
        try:
            agr = runtime.repo.get_agreement(agreement_id)
            if agr is None:
                raise DomainError("Agreement not found")
            today = runtime.clock.today()
            from datetime import timedelta

            inv, rcv, _ = runtime.service.submit_invoice(
                agreement_id=agreement_id,
                seller_id=seller_id,
                buyer_id=buyer_id,
                invoice_number=invoice_number,
                governing_law=GoverningLaw(governing_law),
                issue_date=today,
                due_date=today + timedelta(days=due_days),
                face_amount=Decimal(face_amount),
                currency=agr.currency,
                anti_assignment_clause_present=(anti_assignment == "true"),
                buyer_waiver_verified=(buyer_waiver == "true"),
                execution_form=ExecutionForm(execution_form),
            )
            if rcv:
                return RedirectResponse(
                    url=f"/?inspect_kind=receivable&inspect_id={rcv.id}&flash=Invoice+{inv.invoice_number}+FACTORED&flash_kind=ok",
                    status_code=303,
                )
            return RedirectResponse(
                url=f"/?inspect_kind=invoice&inspect_id={inv.id}&flash=Invoice+{inv.invoice_number}+->{inv.status.value}&flash_kind=info",
                status_code=303,
            )
        except (DomainError, ValueError) as exc:
            return RedirectResponse(url=f"/?flash={str(exc)}&flash_kind=err", status_code=303)

    # ------------------------------------------------------------------
    # REST API (OpenAPI /docs)
    # ------------------------------------------------------------------
    @app.post("/scenarios/{scenario_key}", tags=["Demo Scenarios"])
    def api_load_scenario(scenario_key: str) -> Dict[str, Any]:
        if scenario_key not in SCENARIO_CATALOG:
            raise HTTPException(status_code=404, detail="Unknown scenario")
        res = load_scenario(scenario_key, runtime.repo, runtime.clock, runtime.registry, runtime.kyb, runtime.bureau)
        runtime.active_scenario = scenario_key
        return res

    @app.post("/parties", tags=["Parties & Compliance"])
    def api_create_party(req: CreatePartyRequest) -> Dict[str, Any]:
        party, screening = runtime.service.register_party(
            role=req.role, legal_name=req.legal_name, reg_number=req.reg_number, country=req.country, actor_role=req.actor_role
        )
        return {"party": party.model_dump(mode="json"), "screening": screening.__dict__}

    @app.get("/parties", tags=["Parties & Compliance"])
    def api_list_parties(external_view: bool = Query(False)) -> Dict[str, Any]:
        parties = runtime.repo.list_parties()
        return {
            "parties": [p.to_external_dict() if external_view else p.model_dump(mode="json") for p in parties]
        }

    @app.post("/parties/{party_id}/compliance", tags=["Parties & Compliance"])
    def api_set_compliance(party_id: str, req: PartyComplianceRequest) -> Dict[str, Any]:
        party = runtime.service.set_party_compliance(
            party_id=party_id,
            status=req.status,
            internal_note=req.internal_note,
            review_expires_at=req.review_expires_at,
            actor_role=req.actor_role,
        )
        return party.model_dump(mode="json")

    @app.post("/agreements", tags=["Agreements & Limits"])
    def api_create_agreement(req: CreateAgreementRequest) -> Dict[str, Any]:
        agr = runtime.service.create_agreement(
            export_factor_id=req.export_factor_id,
            currency=req.currency,
            commission_bps=req.commission_bps,
            pug_grace_days=req.pug_grace_days,
            max_tenor_days=req.max_tenor_days,
            dispute_sla_days=req.dispute_sla_days,
            master_assignment_form=req.master_assignment_form,
            actor_role=req.actor_role,
        )
        return agr.model_dump(mode="json")

    @app.post("/limits", tags=["Agreements & Limits"])
    def api_request_limit(req: CreateLimitRequest) -> Dict[str, Any]:
        limit, report = runtime.service.request_credit_limit(
            agreement_id=req.agreement_id,
            buyer_id=req.buyer_id,
            seller_id=req.seller_id,
            requested_amount=req.requested_amount,
            expires_at=req.expires_at,
            auto_approve=req.auto_approve,
            actor_role=req.actor_role,
        )
        return {"limit": limit.model_dump(mode="json"), "bureau_report": report.__dict__}

    @app.post("/limits/{limit_id}/action", tags=["Agreements & Limits"])
    def api_limit_action(limit_id: str, req: LimitActionRequest) -> Dict[str, Any]:
        action = req.action.lower()
        if action == "approve":
            if req.amount is None:
                raise HTTPException(status_code=400, detail="amount is required for approve")
            lim = runtime.service.approve_credit_limit(limit_id, req.amount, req.expires_at, actor_role=req.actor_role)
        elif action == "reduce":
            if req.amount is None:
                raise HTTPException(status_code=400, detail="amount is required for reduce")
            lim = runtime.service.reduce_credit_limit(limit_id, req.amount, actor_role=req.actor_role)
        elif action == "revoke":
            lim = runtime.service.revoke_credit_limit(limit_id, actor_role=req.actor_role)
        else:
            raise HTTPException(status_code=400, detail="action must be approve, reduce, or revoke")
        return lim.model_dump(mode="json")

    @app.post("/invoices", tags=["Invoices & Intake"])
    def api_submit_invoice(req: SubmitInvoiceRequest) -> Dict[str, Any]:
        inv, rcv, noa = runtime.service.submit_invoice(
            agreement_id=req.agreement_id,
            seller_id=req.seller_id,
            buyer_id=req.buyer_id,
            invoice_number=req.invoice_number,
            governing_law=req.governing_law,
            issue_date=req.issue_date,
            due_date=req.due_date,
            face_amount=req.face_amount,
            currency=req.currency,
            anti_assignment_clause_present=req.anti_assignment_clause_present,
            buyer_waiver_verified=req.buyer_waiver_verified,
            execution_form=req.execution_form,
            shipping_doc=req.shipping_doc,
            noa_channel=req.noa_channel,
            actor_role=req.actor_role,
        )
        return {
            "invoice": inv.model_dump(mode="json"),
            "receivable": rcv.model_dump(mode="json") if rcv else None,
            "noa": noa.model_dump(mode="json") if noa else None,
        }

    @app.post("/invoices/{invoice_id}/kyt-decision", tags=["Invoices & Intake"])
    def api_kyt_decision(invoice_id: str, req: KytDecisionRequest) -> Dict[str, Any]:
        inv, rcv, noa = runtime.service.decide_kyt_review(
            invoice_id=invoice_id, approve=req.approve, internal_note=req.internal_note, actor_role=req.actor_role
        )
        return {
            "invoice": inv.model_dump(mode="json"),
            "receivable": rcv.model_dump(mode="json") if rcv else None,
            "noa": noa.model_dump(mode="json") if noa else None,
        }

    @app.get("/invoices/{invoice_id}/inspector", tags=["Inspector & Events"])
    def api_inspect_invoice(invoice_id: str, external_view: bool = Query(False)) -> Dict[str, Any]:
        return runtime.service.inspect_invoice(invoice_id, external_view=external_view)

    @app.get("/receivables/{receivable_id}/inspector", tags=["Inspector & Events"])
    def api_inspect_receivable(receivable_id: str) -> Dict[str, Any]:
        return runtime.service.inspect_receivable(receivable_id)

    @app.post("/receivables/{receivable_id}/noa-ack", tags=["Receivables & Collections"])
    def api_ack_noa(receivable_id: str) -> Dict[str, Any]:
        return runtime.service.acknowledge_noa(receivable_id).model_dump(mode="json")

    @app.post("/receivables/{receivable_id}/credit-notes", tags=["Receivables & Collections"])
    def api_apply_credit_note(receivable_id: str, req: ApplyCreditNoteRequest) -> Dict[str, Any]:
        rcv, cn = runtime.service.apply_credit_note_to_receivable(
            receivable_id=receivable_id,
            credit_note_number=req.credit_note_number,
            amount=req.amount,
            reason=req.reason,
            actor_role=req.actor_role,
        )
        return {"receivable": rcv.model_dump(mode="json"), "credit_note": cn.model_dump(mode="json")}

    @app.post("/receivables/{receivable_id}/disputes", tags=["Receivables & Collections"])
    def api_open_dispute(receivable_id: str, req: OpenDisputeRequest) -> Dict[str, Any]:
        disp = runtime.service.open_dispute_on_receivable(
            receivable_id=receivable_id,
            category=req.category,
            description=req.description,
            evidence_ref=req.evidence_ref,
            actor_role=req.actor_role,
        )
        return disp.model_dump(mode="json")

    @app.post("/disputes/{dispute_id}/resolve", tags=["Receivables & Collections"])
    def api_resolve_dispute(dispute_id: str, req: ResolveDisputeRequest) -> Dict[str, Any]:
        disp, rcv = runtime.service.resolve_dispute_on_receivable(
            dispute_id=dispute_id,
            resolution=req.resolution,
            credit_note_number=req.credit_note_number,
            credit_note_amount=req.credit_note_amount,
            actor_role=req.actor_role,
        )
        return {"dispute": disp.model_dump(mode="json"), "receivable": rcv.model_dump(mode="json")}

    @app.post("/payments", tags=["Payments & Settlement"])
    def api_record_payment(req: RecordPaymentRequest) -> Dict[str, Any]:
        pay, created = runtime.service.record_incoming_payment(
            bank_reference=req.bank_reference,
            payer_name=req.payer_name,
            amount=req.amount,
            currency=req.currency,
            value_date=req.value_date,
            remittance_ref=req.remittance_ref,
            is_misdirected=req.is_misdirected,
            actor_role=req.actor_role,
        )
        return {"payment": pay.model_dump(mode="json"), "created": created}

    @app.post("/payments/{payment_id}/allocate", tags=["Payments & Settlement"])
    def api_allocate_payment(payment_id: str, req: AllocatePaymentRequest) -> Dict[str, Any]:
        res = runtime.service.allocate_payment_to_receivable(
            payment_id=payment_id,
            receivable_id=req.receivable_id,
            amount=req.amount,
            force_ef_offset=req.force_ef_offset,
            actor_role=req.actor_role,
        )
        return {
            "discharged_buyer_debt": res.discharged_buyer_debt,
            "buyer_liability_retained": res.buyer_liability_retained,
            "note": res.note,
            "allocation": res.allocation.model_dump(mode="json") if res.allocation else None,
            "settlement": res.settlement.model_dump(mode="json") if res.settlement else None,
        }

    @app.post("/receivables/{receivable_id}/execute-pug", tags=["Payments & Settlement"])
    def api_execute_pug(receivable_id: str) -> Dict[str, Any]:
        rcv, stl = runtime.service.execute_pug_on_receivable(receivable_id)
        return {"receivable": rcv.model_dump(mode="json"), "settlement": stl.model_dump(mode="json")}

    @app.post("/settlements/{settlement_id}/settle", tags=["Payments & Settlement"])
    def api_settle_payout(settlement_id: str) -> Dict[str, Any]:
        return runtime.service.settle_payout(settlement_id).model_dump(mode="json")

    @app.post("/clock/advance", tags=["Simulation Clock"])
    def api_advance_clock(req: AdvanceClockRequest) -> Dict[str, Any]:
        new_date = runtime.service.advance_clock(req.days, actor_role=req.actor_role)
        return {"today": new_date.isoformat()}

    @app.get("/events/domain", tags=["Inspector & Events"])
    def api_domain_events() -> Dict[str, Any]:
        return {
            "events": [
                {"seq": seq, **evt.model_dump(mode="json")}
                for seq, evt in runtime.repo.list_domain_events()
            ]
        }

    return app


app = create_app()
