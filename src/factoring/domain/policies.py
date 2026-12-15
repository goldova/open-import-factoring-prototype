from __future__ import annotations

from typing import Dict, List, Tuple

from pydantic import BaseModel, ConfigDict

from .enums import Currency, ExecutionForm, GateSeverity, GoverningLaw
from .models import GateFinding, InterfactorAgreement, Invoice

BUYER_DOUBLE_PAYMENT_LIABILITY_FLAG = "BUYER_DOUBLE_PAYMENT_LIABILITY"


class JurisdictionPolicy(BaseModel):
    model_config = ConfigDict(frozen=True)

    governing_law: GoverningLaw
    legal_basis: str
    required_execution_forms: Tuple[ExecutionForm, ...]
    # TODO(Legal): specify jurisdiction-specific anti-assignment statutory overrides
    # and post-NOA misdirected-payment discharge rules (e.g. DE HGB § 354a).
    misdirected_payment_discharges_debt: bool = False
    supervisory_regime: str
    retention_years: int
    sar_authority: str
    default_currency: Currency
    payment_rail: str


JURISDICTION_POLICIES: Dict[GoverningLaw, JurisdictionPolicy] = {
    GoverningLaw.CH: JurisdictionPolicy(
        governing_law=GoverningLaw.CH,
        legal_basis="Swiss Code of Obligations (CO Art. 164-167)",
        required_execution_forms=(
            ExecutionForm.WET_INK_VERIFIED,
            ExecutionForm.ZERTES_QES,
        ),
        misdirected_payment_discharges_debt=False,
        supervisory_regime="CH_AMLA_SRO",
        retention_years=10,
        sar_authority="MROS",
        default_currency=Currency.CHF,
        payment_rail="SIC",
    ),
    GoverningLaw.DE: JurisdictionPolicy(
        governing_law=GoverningLaw.DE,
        legal_basis="German BGB § 398, § 407; HGB § 354a",
        required_execution_forms=(
            ExecutionForm.ELECTRONIC,
            ExecutionForm.WET_INK_VERIFIED,
            ExecutionForm.ZERTES_QES,
        ),
        misdirected_payment_discharges_debt=False,
        supervisory_regime="EU_AMLR_DE_BAFIN",
        retention_years=5,
        sar_authority="FIU_DE",
        default_currency=Currency.EUR,
        payment_rail="SEPA",
    ),
}


def get_policy(governing_law: GoverningLaw) -> JurisdictionPolicy:
    return JURISDICTION_POLICIES[governing_law]


def evaluate_legal_assignment(
    policy: JurisdictionPolicy,
    agreement: InterfactorAgreement,
    invoice: Invoice,
) -> Tuple[List[GateFinding], List[str]]:
    """Evaluate governing-law perfection and conservative anti-assignment gate."""
    findings: List[GateFinding] = []
    legal_flags: List[str] = []

    form_satisfied = (
        agreement.master_assignment_form in policy.required_execution_forms
        or invoice.execution_form in policy.required_execution_forms
    )
    if form_satisfied:
        findings.append(
            GateFinding(
                rule_code="LEGAL_EXECUTION_FORM",
                severity=GateSeverity.PASS,
                message=f"Assignment form satisfies {policy.legal_basis}",
            )
        )
    else:
        allowed = ", ".join(f.value for f in policy.required_execution_forms)
        findings.append(
            GateFinding(
                rule_code="LEGAL_EXECUTION_FORM",
                severity=GateSeverity.BLOCK,
                message=(
                    f"{policy.governing_law.value} law ({policy.legal_basis}) requires "
                    f"one of [{allowed}] on master agreement or invoice"
                ),
            )
        )

    # TODO(Legal): replace conservative waiver-only gate with Legal-confirmed
    # jurisdiction policy for statutory anti-assignment overrides.
    if not invoice.anti_assignment_clause_present:
        findings.append(
            GateFinding(
                rule_code="ANTI_ASSIGNMENT_CLAUSE",
                severity=GateSeverity.PASS,
                message="No anti-assignment clause present",
            )
        )
    elif invoice.buyer_waiver_verified:
        findings.append(
            GateFinding(
                rule_code="ANTI_ASSIGNMENT_CLAUSE",
                severity=GateSeverity.PASS,
                message="Anti-assignment clause cleared by verified buyer waiver",
            )
        )
    else:
        findings.append(
            GateFinding(
                rule_code="ANTI_ASSIGNMENT_CLAUSE",
                severity=GateSeverity.BLOCK,
                message=(
                    "Anti-assignment clause present without verified buyer waiver "
                    "(conservative v1 policy; statutory overrides pending Legal sign-off)"
                ),
            )
        )

    return findings, legal_flags


def does_misdirected_payment_discharge_debt(policy: JurisdictionPolicy) -> bool:
    return policy.misdirected_payment_discharges_debt
