from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import List, Optional, Protocol

from factoring.domain import ComplianceStatus, Currency, Party


@dataclass(frozen=True)
class ScreeningResult:
    recommended_status: ComplianceStatus
    risk_flags: List[str] = field(default_factory=list)
    internal_note: str = ""


@dataclass(frozen=True)
class CreditBureauReport:
    buyer_reg: str
    rating: str
    score: int  # 0-100
    suggested_limit: Decimal
    insolvency_flag: bool = False


@dataclass(frozen=True)
class HashRegistryResult:
    exact_match: bool = False
    fuzzy_match: bool = False
    matched_lender: Optional[str] = None
    matched_invoice_number: Optional[str] = None


class KybSanctionsAdapter(Protocol):
    def screen_party(self, party: Party) -> ScreeningResult: ...


class CreditBureauAdapter(Protocol):
    def get_buyer_report(self, buyer: Party) -> CreditBureauReport: ...


class CrossLenderHashRegistry(Protocol):
    def check_pledge(
        self,
        fingerprint_hash: str,
        seller_reg: str,
        buyer_reg: str,
        invoice_number: str,
        amount: Decimal,
        currency: Currency,
    ) -> HashRegistryResult: ...

    def register_pledge(
        self,
        fingerprint_hash: str,
        lender_name: str,
        seller_reg: str,
        buyer_reg: str,
        invoice_number: str,
        amount: Decimal,
        currency: Currency,
    ) -> None: ...
