from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, List, Optional, Set

from factoring.domain import ComplianceStatus, Currency, Party, quantize_money

from .protocols import CreditBureauReport, HashRegistryResult, ScreeningResult

SANCTIONED_COUNTRIES: Set[str] = {"IR", "KP", "SY", "CU"}
OFFSHORE_HIGH_RISK_COUNTRIES: Set[str] = {"VG", "KY", "BZ", "PA", "SC"}


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _normalize_inv_num(invoice_number: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", invoice_number.upper())


class MockKybSanctionsAdapter:
    """Deterministic KYB/Sanctions mock (replaces ComplyAdvantage / World-Check in v1)."""

    def __init__(self, sanctioned_regs: Optional[Set[str]] = None) -> None:
        self.sanctioned_regs: Set[str] = set(sanctioned_regs or set())

    def screen_party(self, party: Party) -> ScreeningResult:
        country = party.country.upper()
        if country in SANCTIONED_COUNTRIES or party.reg_number in self.sanctioned_regs:
            return ScreeningResult(
                recommended_status=ComplianceStatus.BLOCKED,
                risk_flags=["SANCTIONS_HIT"],
                internal_note=f"Automated sanctions hit on {party.legal_name} ({country}); SAR review required.",
            )
        if country in OFFSHORE_HIGH_RISK_COUNTRIES:
            return ScreeningResult(
                recommended_status=ComplianceStatus.MANUAL_REVIEW,
                risk_flags=["OFFSHORE_HIGH_RISK_JURISDICTION"],
                internal_note=f"Offshore shell jurisdiction ({country}); enhanced UBO verification required.",
            )
        return ScreeningResult(
            recommended_status=ComplianceStatus.APPROVED,
            risk_flags=[],
            internal_note=f"Automated {party.cdd_tier.value if party.cdd_tier else 'CDD'} screening passed.",
        )


class MockCreditBureauAdapter:
    """Deterministic credit bureau mock (replaces Creditsafe / Coface / D&B in v1)."""

    def __init__(self, overrides: Optional[Dict[str, CreditBureauReport]] = None) -> None:
        self._overrides: Dict[str, CreditBureauReport] = dict(overrides or {})

    def get_buyer_report(self, buyer: Party) -> CreditBureauReport:
        if buyer.reg_number in self._overrides:
            return self._overrides[buyer.reg_number]
        if buyer.country.upper() in ("CH", "DE"):
            return CreditBureauReport(
                buyer_reg=buyer.reg_number,
                rating="AA-",
                score=84,
                suggested_limit=Decimal("250000.00"),
                insolvency_flag=False,
            )
        return CreditBureauReport(
            buyer_reg=buyer.reg_number,
            rating="BBB",
            score=65,
            suggested_limit=Decimal("100000.00"),
            insolvency_flag=False,
        )


@dataclass(frozen=True)
class _PledgeRecord:
    fingerprint_hash: str
    lender_name: str
    seller_reg: str
    buyer_reg: str
    invoice_number: str
    normalized_invoice_number: str
    amount: Decimal
    currency: Currency


class MockCrossLenderHashRegistry:
    """Simulated shared hash registry (e.g. MonetaGo) catching exact and fuzzy double-pledging."""

    def __init__(self) -> None:
        self._by_hash: Dict[str, _PledgeRecord] = {}
        self._records: List[_PledgeRecord] = []

    def register_pledge(
        self,
        fingerprint_hash: str,
        lender_name: str,
        seller_reg: str,
        buyer_reg: str,
        invoice_number: str,
        amount: Decimal,
        currency: Currency,
    ) -> None:
        rec = _PledgeRecord(
            fingerprint_hash=fingerprint_hash,
            lender_name=lender_name,
            seller_reg=seller_reg.strip().upper(),
            buyer_reg=buyer_reg.strip().upper(),
            invoice_number=invoice_number.strip().upper(),
            normalized_invoice_number=_normalize_inv_num(invoice_number),
            amount=quantize_money(amount),
            currency=currency,
        )
        self._by_hash[fingerprint_hash] = rec
        self._records.append(rec)

    def check_pledge(
        self,
        fingerprint_hash: str,
        seller_reg: str,
        buyer_reg: str,
        invoice_number: str,
        amount: Decimal,
        currency: Currency,
    ) -> HashRegistryResult:
        if fingerprint_hash in self._by_hash:
            hit = self._by_hash[fingerprint_hash]
            return HashRegistryResult(
                exact_match=True,
                fuzzy_match=False,
                matched_lender=hit.lender_name,
                matched_invoice_number=hit.invoice_number,
            )

        norm_seller = seller_reg.strip().upper()
        norm_buyer = buyer_reg.strip().upper()
        norm_inv = _normalize_inv_num(invoice_number)
        q_amount = quantize_money(amount)

        for rec in self._records:
            if (
                rec.seller_reg == norm_seller
                and rec.buyer_reg == norm_buyer
                and rec.currency == currency
            ):
                amount_diff_ratio = abs(rec.amount - q_amount) / max(rec.amount, Decimal("1.00"))
                dist = _levenshtein(rec.normalized_invoice_number, norm_inv)
                if amount_diff_ratio <= Decimal("0.01") and dist <= 2:
                    return HashRegistryResult(
                        exact_match=False,
                        fuzzy_match=True,
                        matched_lender=rec.lender_name,
                        matched_invoice_number=rec.invoice_number,
                    )

        return HashRegistryResult(exact_match=False, fuzzy_match=False)
