from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Type, TypeVar, Union

from pydantic import BaseModel

from factoring.domain import (
    AuditEvent,
    CreditLimit,
    CreditNote,
    Dispute,
    DisputeStatus,
    DomainEvent,
    DuplicateResourceError,
    IncomingPayment,
    InterfactorAgreement,
    InvariantViolationError,
    Invoice,
    NoticeOfAssignment,
    Party,
    PaymentAllocation,
    Receivable,
    Settlement,
)

T = TypeVar("T", bound=BaseModel)

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS parties (
    id TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    reg_number TEXT NOT NULL,
    compliance_status TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agreements (
    id TEXT PRIMARY KEY,
    export_factor_id TEXT NOT NULL REFERENCES parties(id),
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS credit_limits (
    id TEXT PRIMARY KEY,
    agreement_id TEXT NOT NULL REFERENCES agreements(id),
    buyer_id TEXT NOT NULL REFERENCES parties(id),
    seller_id TEXT NOT NULL REFERENCES parties(id),
    status TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invoices (
    id TEXT PRIMARY KEY,
    agreement_id TEXT NOT NULL REFERENCES agreements(id),
    seller_id TEXT NOT NULL REFERENCES parties(id),
    buyer_id TEXT NOT NULL REFERENCES parties(id),
    invoice_number TEXT NOT NULL,
    fingerprint_hash TEXT NOT NULL,
    governing_law TEXT NOT NULL,
    status TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_invoice
    ON invoices(seller_id, invoice_number) WHERE status != 'REJECTED';

CREATE TABLE IF NOT EXISTS receivables (
    id TEXT PRIMARY KEY,
    invoice_id TEXT NOT NULL REFERENCES invoices(id),
    agreement_id TEXT NOT NULL REFERENCES agreements(id),
    credit_limit_id TEXT NOT NULL REFERENCES credit_limits(id),
    buyer_id TEXT NOT NULL REFERENCES parties(id),
    governing_law TEXT NOT NULL,
    status TEXT NOT NULL,
    due_date TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_receivables_invoice_id ON receivables(invoice_id);

CREATE TABLE IF NOT EXISTS notices_of_assignment (
    id TEXT PRIMARY KEY,
    receivable_id TEXT NOT NULL UNIQUE REFERENCES receivables(id),
    status TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS credit_notes (
    id TEXT PRIMARY KEY,
    receivable_id TEXT NOT NULL REFERENCES receivables(id),
    credit_note_number TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE(receivable_id, credit_note_number)
);

CREATE TABLE IF NOT EXISTS disputes (
    id TEXT PRIMARY KEY,
    receivable_id TEXT NOT NULL REFERENCES receivables(id),
    status TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_dispute
    ON disputes(receivable_id) WHERE status = 'OPEN';

CREATE TABLE IF NOT EXISTS incoming_payments (
    id TEXT PRIMARY KEY,
    bank_reference TEXT NOT NULL UNIQUE,
    currency TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payment_allocations (
    id TEXT PRIMARY KEY,
    payment_id TEXT NOT NULL REFERENCES incoming_payments(id),
    receivable_id TEXT NOT NULL REFERENCES receivables(id),
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settlements (
    id TEXT PRIMARY KEY,
    export_factor_id TEXT NOT NULL REFERENCES parties(id),
    receivable_id TEXT NOT NULL REFERENCES receivables(id),
    settlement_type TEXT NOT NULL,
    status TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS domain_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_role TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    occurred_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
"""


class SqliteRepository:
    """Hybrid SQLite persistence: relational keys/constraints + Pydantic payload_json."""

    def __init__(self, db_path: Union[str, Path] = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def reset(self) -> None:
        tables = [
            "audit_events",
            "domain_events",
            "settlements",
            "payment_allocations",
            "incoming_payments",
            "disputes",
            "credit_notes",
            "notices_of_assignment",
            "receivables",
            "invoices",
            "credit_limits",
            "agreements",
            "parties",
        ]
        with self.conn:
            for t in tables:
                self.conn.execute(f"DELETE FROM {t}")

    def _deserialize(self, row: Optional[sqlite3.Row], model_cls: Type[T]) -> Optional[T]:
        if row is None:
            return None
        return model_cls.model_validate_json(row["payload_json"])

    def _check_optimistic_update(self, cursor: sqlite3.Cursor, entity_name: str, entity_id: str) -> None:
        if cursor.rowcount == 0:
            raise InvariantViolationError(
                f"Optimistic lock conflict or missing {entity_name} ({entity_id})"
            )

    # --- Parties ---
    def save_party(self, party: Party, is_update: bool = False) -> Party:
        with self.conn:
            if not is_update:
                self.conn.execute(
                    "INSERT INTO parties (id, role, reg_number, compliance_status, version, payload_json) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        party.id,
                        party.role.value,
                        party.reg_number,
                        party.compliance_status.value,
                        party.version,
                        party.model_dump_json(),
                    ),
                )
            else:
                expected_version = party.version
                party.version += 1
                cur = self.conn.execute(
                    "UPDATE parties SET role=?, reg_number=?, compliance_status=?, version=?, payload_json=? "
                    "WHERE id=? AND version=?",
                    (
                        party.role.value,
                        party.reg_number,
                        party.compliance_status.value,
                        party.version,
                        party.model_dump_json(),
                        party.id,
                        expected_version,
                    ),
                )
                self._check_optimistic_update(cur, "Party", party.id)
        return party

    def get_party(self, party_id: str) -> Optional[Party]:
        row = self.conn.execute("SELECT payload_json FROM parties WHERE id=?", (party_id,)).fetchone()
        return self._deserialize(row, Party)

    def list_parties(self) -> List[Party]:
        rows = self.conn.execute("SELECT payload_json FROM parties ORDER BY rowid").fetchall()
        return [Party.model_validate_json(r["payload_json"]) for r in rows]

    # --- Agreements ---
    def save_agreement(self, agreement: InterfactorAgreement, is_update: bool = False) -> InterfactorAgreement:
        with self.conn:
            if not is_update:
                self.conn.execute(
                    "INSERT INTO agreements (id, export_factor_id, currency, status, version, payload_json) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        agreement.id,
                        agreement.export_factor_id,
                        agreement.currency.value,
                        agreement.status.value,
                        agreement.version,
                        agreement.model_dump_json(),
                    ),
                )
            else:
                expected = agreement.version
                agreement.version += 1
                cur = self.conn.execute(
                    "UPDATE agreements SET status=?, version=?, payload_json=? WHERE id=? AND version=?",
                    (
                        agreement.status.value,
                        agreement.version,
                        agreement.model_dump_json(),
                        agreement.id,
                        expected,
                    ),
                )
                self._check_optimistic_update(cur, "InterfactorAgreement", agreement.id)
        return agreement

    def get_agreement(self, agreement_id: str) -> Optional[InterfactorAgreement]:
        row = self.conn.execute("SELECT payload_json FROM agreements WHERE id=?", (agreement_id,)).fetchone()
        return self._deserialize(row, InterfactorAgreement)

    def list_agreements(self) -> List[InterfactorAgreement]:
        rows = self.conn.execute("SELECT payload_json FROM agreements ORDER BY rowid").fetchall()
        return [InterfactorAgreement.model_validate_json(r["payload_json"]) for r in rows]

    # --- Credit Limits ---
    def save_limit(self, limit: CreditLimit, is_update: bool = False) -> CreditLimit:
        with self.conn:
            if not is_update:
                self.conn.execute(
                    "INSERT INTO credit_limits (id, agreement_id, buyer_id, seller_id, status, version, payload_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        limit.id,
                        limit.agreement_id,
                        limit.buyer_id,
                        limit.seller_id,
                        limit.status.value,
                        limit.version,
                        limit.model_dump_json(),
                    ),
                )
            else:
                expected = limit.version
                limit.version += 1
                cur = self.conn.execute(
                    "UPDATE credit_limits SET status=?, version=?, payload_json=? WHERE id=? AND version=?",
                    (
                        limit.status.value,
                        limit.version,
                        limit.model_dump_json(),
                        limit.id,
                        expected,
                    ),
                )
                self._check_optimistic_update(cur, "CreditLimit", limit.id)
        return limit

    def get_limit(self, limit_id: str) -> Optional[CreditLimit]:
        row = self.conn.execute("SELECT payload_json FROM credit_limits WHERE id=?", (limit_id,)).fetchone()
        return self._deserialize(row, CreditLimit)

    def find_limit(self, agreement_id: str, buyer_id: str, seller_id: str) -> Optional[CreditLimit]:
        row = self.conn.execute(
            "SELECT payload_json FROM credit_limits WHERE agreement_id=? AND buyer_id=? AND seller_id=? "
            "ORDER BY rowid DESC LIMIT 1",
            (agreement_id, buyer_id, seller_id),
        ).fetchone()
        return self._deserialize(row, CreditLimit)

    def list_limits(self) -> List[CreditLimit]:
        rows = self.conn.execute("SELECT payload_json FROM credit_limits ORDER BY rowid").fetchall()
        return [CreditLimit.model_validate_json(r["payload_json"]) for r in rows]

    # --- Invoices ---
    def has_active_invoice(self, seller_id: str, invoice_number: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM invoices WHERE seller_id=? AND invoice_number=? AND status != 'REJECTED' LIMIT 1",
            (seller_id, invoice_number),
        ).fetchone()
        return row is not None

    def save_invoice(self, invoice: Invoice, is_update: bool = False) -> Invoice:
        try:
            with self.conn:
                if not is_update:
                    self.conn.execute(
                        "INSERT INTO invoices (id, agreement_id, seller_id, buyer_id, invoice_number, "
                        "fingerprint_hash, governing_law, status, version, payload_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            invoice.id,
                            invoice.agreement_id,
                            invoice.seller_id,
                            invoice.buyer_id,
                            invoice.invoice_number,
                            invoice.fingerprint_hash,
                            invoice.governing_law.value,
                            invoice.status.value,
                            invoice.version,
                            invoice.model_dump_json(),
                        ),
                    )
                else:
                    expected = invoice.version
                    invoice.version += 1
                    cur = self.conn.execute(
                        "UPDATE invoices SET status=?, version=?, payload_json=? WHERE id=? AND version=?",
                        (
                            invoice.status.value,
                            invoice.version,
                            invoice.model_dump_json(),
                            invoice.id,
                            expected,
                        ),
                    )
                    self._check_optimistic_update(cur, "Invoice", invoice.id)
        except sqlite3.IntegrityError as exc:
            raise DuplicateResourceError(
                f"Active invoice already exists for seller {invoice.seller_id} and number {invoice.invoice_number}"
            ) from exc
        return invoice

    def get_invoice(self, invoice_id: str) -> Optional[Invoice]:
        row = self.conn.execute("SELECT payload_json FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        return self._deserialize(row, Invoice)

    def list_invoices(self) -> List[Invoice]:
        rows = self.conn.execute("SELECT payload_json FROM invoices ORDER BY rowid DESC").fetchall()
        return [Invoice.model_validate_json(r["payload_json"]) for r in rows]

    # --- Receivables ---
    def save_receivable(self, receivable: Receivable, is_update: bool = False) -> Receivable:
        with self.conn:
            if not is_update:
                self.conn.execute(
                    "INSERT INTO receivables (id, invoice_id, agreement_id, credit_limit_id, buyer_id, "
                    "governing_law, status, due_date, version, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        receivable.id,
                        receivable.invoice_id,
                        receivable.agreement_id,
                        receivable.credit_limit_id,
                        receivable.buyer_id,
                        receivable.governing_law.value,
                        receivable.status.value,
                        receivable.due_date.isoformat(),
                        receivable.version,
                        receivable.model_dump_json(),
                    ),
                )
            else:
                expected = receivable.version
                receivable.version += 1
                cur = self.conn.execute(
                    "UPDATE receivables SET status=?, version=?, payload_json=? WHERE id=? AND version=?",
                    (
                        receivable.status.value,
                        receivable.version,
                        receivable.model_dump_json(),
                        receivable.id,
                        expected,
                    ),
                )
                self._check_optimistic_update(cur, "Receivable", receivable.id)
        return receivable

    def get_receivable(self, receivable_id: str) -> Optional[Receivable]:
        row = self.conn.execute("SELECT payload_json FROM receivables WHERE id=?", (receivable_id,)).fetchone()
        return self._deserialize(row, Receivable)

    def list_receivables(self) -> List[Receivable]:
        rows = self.conn.execute("SELECT payload_json FROM receivables ORDER BY rowid DESC").fetchall()
        return [Receivable.model_validate_json(r["payload_json"]) for r in rows]

    def list_receivables_by_seller(self, seller_id: str) -> List[Receivable]:
        all_rcv = self.list_receivables()
        return [r for r in all_rcv if r.seller_id == seller_id]

    def list_receivables_by_invoice(self, invoice_id: str) -> List[Receivable]:
        rows = self.conn.execute(
            "SELECT payload_json FROM receivables WHERE invoice_id=? ORDER BY rowid",
            (invoice_id,),
        ).fetchall()
        return [Receivable.model_validate_json(r["payload_json"]) for r in rows]

    # --- Notice of Assignment ---
    def save_noa(self, noa: NoticeOfAssignment, is_update: bool = False) -> NoticeOfAssignment:
        with self.conn:
            if not is_update:
                self.conn.execute(
                    "INSERT INTO notices_of_assignment (id, receivable_id, status, version, payload_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (noa.id, noa.receivable_id, noa.status.value, noa.version, noa.model_dump_json()),
                )
            else:
                expected = noa.version
                noa.version += 1
                cur = self.conn.execute(
                    "UPDATE notices_of_assignment SET status=?, version=?, payload_json=? WHERE id=? AND version=?",
                    (noa.status.value, noa.version, noa.model_dump_json(), noa.id, expected),
                )
                self._check_optimistic_update(cur, "NoticeOfAssignment", noa.id)
        return noa

    def get_noa_by_receivable(self, receivable_id: str) -> Optional[NoticeOfAssignment]:
        row = self.conn.execute(
            "SELECT payload_json FROM notices_of_assignment WHERE receivable_id=?",
            (receivable_id,),
        ).fetchone()
        return self._deserialize(row, NoticeOfAssignment)

    # --- Credit Notes ---
    def save_credit_note(self, cn: CreditNote) -> CreditNote:
        try:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO credit_notes (id, receivable_id, credit_note_number, payload_json) "
                    "VALUES (?, ?, ?, ?)",
                    (cn.id, cn.receivable_id, cn.credit_note_number, cn.model_dump_json()),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateResourceError(
                f"Credit note {cn.credit_note_number} already exists for receivable {cn.receivable_id}"
            ) from exc
        return cn

    def list_credit_notes(self, receivable_id: Optional[str] = None) -> List[CreditNote]:
        if receivable_id:
            rows = self.conn.execute(
                "SELECT payload_json FROM credit_notes WHERE receivable_id=? ORDER BY rowid",
                (receivable_id,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT payload_json FROM credit_notes ORDER BY rowid").fetchall()
        return [CreditNote.model_validate_json(r["payload_json"]) for r in rows]

    # --- Disputes ---
    def save_dispute(self, dispute: Dispute, is_update: bool = False) -> Dispute:
        try:
            with self.conn:
                if not is_update:
                    self.conn.execute(
                        "INSERT INTO disputes (id, receivable_id, status, version, payload_json) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            dispute.id,
                            dispute.receivable_id,
                            dispute.status.value,
                            dispute.version,
                            dispute.model_dump_json(),
                        ),
                    )
                else:
                    expected = dispute.version
                    dispute.version += 1
                    cur = self.conn.execute(
                        "UPDATE disputes SET status=?, version=?, payload_json=? WHERE id=? AND version=?",
                        (
                            dispute.status.value,
                            dispute.version,
                            dispute.model_dump_json(),
                            dispute.id,
                            expected,
                        ),
                    )
                    self._check_optimistic_update(cur, "Dispute", dispute.id)
        except sqlite3.IntegrityError as exc:
            raise InvariantViolationError(
                f"Receivable {dispute.receivable_id} already has an OPEN dispute"
            ) from exc
        return dispute

    def get_dispute(self, dispute_id: str) -> Optional[Dispute]:
        row = self.conn.execute("SELECT payload_json FROM disputes WHERE id=?", (dispute_id,)).fetchone()
        return self._deserialize(row, Dispute)

    def get_open_dispute(self, receivable_id: str) -> Optional[Dispute]:
        row = self.conn.execute(
            "SELECT payload_json FROM disputes WHERE receivable_id=? AND status=? LIMIT 1",
            (receivable_id, DisputeStatus.OPEN.value),
        ).fetchone()
        return self._deserialize(row, Dispute)

    def list_disputes(self, receivable_id: Optional[str] = None) -> List[Dispute]:
        if receivable_id:
            rows = self.conn.execute(
                "SELECT payload_json FROM disputes WHERE receivable_id=? ORDER BY rowid",
                (receivable_id,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT payload_json FROM disputes ORDER BY rowid DESC").fetchall()
        return [Dispute.model_validate_json(r["payload_json"]) for r in rows]

    # --- Payments & Allocations ---
    def get_payment_by_bank_ref(self, bank_reference: str) -> Optional[IncomingPayment]:
        row = self.conn.execute(
            "SELECT payload_json FROM incoming_payments WHERE bank_reference=?",
            (bank_reference,),
        ).fetchone()
        return self._deserialize(row, IncomingPayment)

    def get_payment(self, payment_id: str) -> Optional[IncomingPayment]:
        row = self.conn.execute(
            "SELECT payload_json FROM incoming_payments WHERE id=?",
            (payment_id,),
        ).fetchone()
        return self._deserialize(row, IncomingPayment)

    def save_payment(self, payment: IncomingPayment, is_update: bool = False) -> IncomingPayment:
        try:
            with self.conn:
                if not is_update:
                    self.conn.execute(
                        "INSERT INTO incoming_payments (id, bank_reference, currency, version, payload_json) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            payment.id,
                            payment.bank_reference,
                            payment.currency.value,
                            payment.version,
                            payment.model_dump_json(),
                        ),
                    )
                else:
                    expected = payment.version
                    payment.version += 1
                    cur = self.conn.execute(
                        "UPDATE incoming_payments SET version=?, payload_json=? WHERE id=? AND version=?",
                        (payment.version, payment.model_dump_json(), payment.id, expected),
                    )
                    self._check_optimistic_update(cur, "IncomingPayment", payment.id)
        except sqlite3.IntegrityError as exc:
            raise DuplicateResourceError(
                f"Payment with bank_reference {payment.bank_reference} already exists"
            ) from exc
        return payment

    def list_payments(self) -> List[IncomingPayment]:
        rows = self.conn.execute("SELECT payload_json FROM incoming_payments ORDER BY rowid DESC").fetchall()
        return [IncomingPayment.model_validate_json(r["payload_json"]) for r in rows]

    def save_allocation(self, allocation: PaymentAllocation) -> PaymentAllocation:
        with self.conn:
            self.conn.execute(
                "INSERT INTO payment_allocations (id, payment_id, receivable_id, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (
                    allocation.id,
                    allocation.payment_id,
                    allocation.receivable_id,
                    allocation.model_dump_json(),
                ),
            )
        return allocation

    def list_allocations(self, receivable_id: Optional[str] = None) -> List[PaymentAllocation]:
        if receivable_id:
            rows = self.conn.execute(
                "SELECT payload_json FROM payment_allocations WHERE receivable_id=? ORDER BY rowid",
                (receivable_id,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT payload_json FROM payment_allocations ORDER BY rowid").fetchall()
        return [PaymentAllocation.model_validate_json(r["payload_json"]) for r in rows]

    # --- Settlements ---
    def save_settlement(self, settlement: Settlement, is_update: bool = False) -> Settlement:
        with self.conn:
            if not is_update:
                self.conn.execute(
                    "INSERT INTO settlements (id, export_factor_id, receivable_id, settlement_type, "
                    "status, version, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        settlement.id,
                        settlement.export_factor_id,
                        settlement.receivable_id,
                        settlement.settlement_type.value,
                        settlement.status.value,
                        settlement.version,
                        settlement.model_dump_json(),
                    ),
                )
            else:
                expected = settlement.version
                settlement.version += 1
                cur = self.conn.execute(
                    "UPDATE settlements SET status=?, version=?, payload_json=? WHERE id=? AND version=?",
                    (
                        settlement.status.value,
                        settlement.version,
                        settlement.model_dump_json(),
                        settlement.id,
                        expected,
                    ),
                )
                self._check_optimistic_update(cur, "Settlement", settlement.id)
        return settlement

    def get_settlement(self, settlement_id: str) -> Optional[Settlement]:
        row = self.conn.execute("SELECT payload_json FROM settlements WHERE id=?", (settlement_id,)).fetchone()
        return self._deserialize(row, Settlement)

    def list_settlements(self, receivable_id: Optional[str] = None) -> List[Settlement]:
        if receivable_id:
            rows = self.conn.execute(
                "SELECT payload_json FROM settlements WHERE receivable_id=? ORDER BY rowid",
                (receivable_id,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT payload_json FROM settlements ORDER BY rowid DESC").fetchall()
        return [Settlement.model_validate_json(r["payload_json"]) for r in rows]

    # --- Append-Only Events ---
    def append_domain_event(self, event: DomainEvent) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO domain_events (event_type, entity_type, entity_id, occurred_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    event.event_type.value,
                    event.entity_type,
                    event.entity_id,
                    event.occurred_at.isoformat(),
                    json.dumps(event.payload),
                ),
            )
            return int(cur.lastrowid)

    def list_domain_events(self, entity_ids: Optional[List[str]] = None) -> List[Tuple[int, DomainEvent]]:
        if entity_ids:
            placeholders = ",".join("?" for _ in entity_ids)
            rows = self.conn.execute(
                f"SELECT * FROM domain_events WHERE entity_id IN ({placeholders}) ORDER BY seq",
                tuple(entity_ids),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM domain_events ORDER BY seq DESC").fetchall()
        return [
            (
                int(r["seq"]),
                DomainEvent(
                    event_type=r["event_type"],
                    entity_type=r["entity_type"],
                    entity_id=r["entity_id"],
                    occurred_at=r["occurred_at"],
                    payload=json.loads(r["payload_json"]),
                ),
            )
            for r in rows
        ]

    def append_audit_event(self, event: AuditEvent) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO audit_events (actor_role, action, entity_type, entity_id, "
                "from_state, to_state, occurred_at, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event.actor_role.value,
                    event.action,
                    event.entity_type,
                    event.entity_id,
                    event.from_state,
                    event.to_state,
                    event.occurred_at.isoformat(),
                    json.dumps(event.metadata),
                ),
            )
            return int(cur.lastrowid)

    def list_audit_events(self, entity_ids: Optional[List[str]] = None) -> List[Tuple[int, AuditEvent]]:
        if entity_ids:
            placeholders = ",".join("?" for _ in entity_ids)
            rows = self.conn.execute(
                f"SELECT * FROM audit_events WHERE entity_id IN ({placeholders}) ORDER BY seq",
                tuple(entity_ids),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM audit_events ORDER BY seq DESC").fetchall()
        return [
            (
                int(r["seq"]),
                AuditEvent(
                    actor_role=r["actor_role"],
                    action=r["action"],
                    entity_type=r["entity_type"],
                    entity_id=r["entity_id"],
                    from_state=r["from_state"],
                    to_state=r["to_state"],
                    occurred_at=r["occurred_at"],
                    metadata=json.loads(r["payload_json"]),
                ),
            )
            for r in rows
        ]
