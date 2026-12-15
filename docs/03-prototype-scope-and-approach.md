# 03 — Prototype Task, Scope & Design Approach

## 1. Prototype Task (Engineering Brief)

Build a minimal, testable **Python** prototype of the **Import Factor Workflow Engine** that solves the core operational problem: enforcing trade-fraud checks, governing-law rules (`CH` vs. `DE`), role-tiered compliance gates, credit exposure, dispute freezes, and 90-day Payment Under Guarantee (PUG) across clean `Invoice` (intake) and `Receivable` (post-assignment lifecycle) state machines.

**Primary engineering goal:** Prove **rule correctness and state integrity first** — not production scale, visual polish, or accounting/GL completeness.

**Suggested build order:** (1) Pure domain invariants + `CH`/`DE` policy + `pytest` → (2) Fraud/KYT gate, compliance masking, and event log → (3) SQLite, FastAPI, Simulation Clock, and thin UI. Do not start step 3 until steps 1–2 pass tests.

---

## 2. Scope Boundaries (Build / Mock / Cut)

| Capability | Decision | Guidance for Implementation |
| :--- | :--- | :--- |
| **Workflow State Machines & Exposure Math** | **Build** | Core IP. Enforce every transition guard in the domain layer, never only in the UI. |
| **Jurisdiction Policy Engine (`CH` + `DE`)** | **Build** | Declarative config keyed by **governing law of the sales contract**, not scattered `if/else` country checks. |
| **Fraud & KYT Gate** (hash/fuzzy duplicate, invoice-vs-BoL cross-check, shell/dilution flags) | **Build** | Deterministic rules with structured pass/warn/block explanations. |
| **Post-Assignment Lifecycle & Simulation Clock** | **Build** | Dilutions, dispute freeze, cash allocation (full/partial/suspense/misdirected), 90d PUG, virtual date control. |
| **Immutable `DomainEvent` / `AuditEvent` Log** | **Build** | Append-only log; separates internal compliance reasons from external-facing statuses. |
| **KYB/Sanctions, Credit Bureau, Cross-Lender Hash Registry, QTSP, Bank Feed** | **Mock** | Define clean Python `Protocol` interfaces with deterministic in-memory fixtures. |
| **Double-Entry General Ledger (GL)** | **Cut (v2)** | Stop at exact-`Decimal` `Settlement` instructions + emitted `DomainEvent`s. |
| **Exporter Financing (Advances, Reserves, Interest)** | **Cut** | Out of scope — belongs to the Export Factor. |
| **Multi-Currency FX Engine** | **Cut (v2)** | Enforce one fixed currency per agreement (`CHF` or `EUR`). |
| **Live AI/OCR PDF Parsing** | **Cut (v2)** | Accept structured JSON/form payloads (optionally tagged with mocked extraction confidence). |
| **Over-Limit `UNCOVERED` Mode & Partial Dispute Splits** | **Cut (v2)** | v1 strictly rejects over-limit invoices and freezes the full invoice on dispute. |
| **Production Auth / SSO / Multi-Tenancy** | **Cut** | Use a simple role selector (`Credit | Compliance | Legal | Ops`) for audit attribution. |

---

## 3. Design Approach & Architectural Rules

* **Domain-First Modular Monolith (Python 3.12+):**
  * `domain/` — pure Python (Pydantic v2, `Decimal`, policies, state guards). Zero FastAPI or SQL imports.
  * `services/` — use-case orchestration, transaction boundaries, event emission.
  * `adapters/` — `Protocol` interfaces + deterministic mock external services.
  * `storage/` — **Hybrid SQLite persistence** (relational keys, `UNIQUE`/idempotency constraints, filter columns, and optimistic-lock `version` + validated `payload_json` with `Decimal` serialized as strings). *v1 trade-off: in production, mutable balances (`open_balance`, `utilized_amount`) should move to typed numeric columns with DB `CHECK (>= 0)` constraints.*
  * `web/` — FastAPI routes, OpenAPI `/docs`, Jinja2/HTMX + Tailwind operator UI (zero Node build).
* **Hard Engineering Rules:**
  1. Never use `float` for money or basis points (`Decimal` everywhere, serialized as strings in JSON, `ROUND_HALF_UP`).
  2. Every external write (`bank_reference`, invoice submission) must be **idempotent** (enforced via SQL `UNIQUE` constraints).
  3. Never expose internal AML/SAR hold reasons in external counterparty responses (**no tipping-off**).
  4. Never read `date.today()` directly in domain logic — inject a `Clock` so time-dependent rules (expiry, overdue, 90d PUG) are 100% deterministic in tests and demos.
