# Open (Disclosed) Import Factoring — Workflow Prototype

> **About this prototype:** A product-architecture showcase for two-factor cross-border open import factoring (`CH` / `DE`). I authored the problem framing, domain model (`Invoice` / `Receivable` / `Dispute`), `CH` vs. `DE` legal and compliance perimeter, scope cuts (deferring GL via a `DomainEvent` contract), and workflow invariants, then built and verified the working Python prototype using AI-assisted coding tools.

---

## Workbench Preview

**1. Dispute Freeze vs. 90-Day Payment Under Guarantee (PUG) + Simulation Clock**  
Advancing the virtual clock `+125d` makes the undisputed receivable `PUG_ELIGIBLE` (despite a non-retroactive credit limit revocation), while the disputed receivable remains `FROZEN_DISPUTE`. The right-hand Inspector surfaces the `CH` policy, derived PUG checks, and emitted v2 GL `DomainEvent` payloads.

![Dispute Freeze vs 90-Day PUG Workbench](docs/screenshots/workbench-pug-vs-dispute.png)

**2. Trade Fraud / KYT Review + External No-Tipping-Off Masking**  
An invoice with a Bill of Lading weight mismatch (`>5%`) and offshore shell jurisdiction routes to Compliance review and binds zero credit exposure. Toggling the Inspector to **External (Masked)** hides internal AML/MROS SAR rationales to enforce anti-tipping-off controls.

![KYT Review and No Tipping-Off Inspector](docs/screenshots/workbench-kyt-no-tipping-off.png)

---

## Documentation (Read in Order)

1. [01-problem-definition.md](docs/01-problem-definition.md) — Target operator context, where existing factoring workflows break, concrete failure modes (including 2025–2026 double-pledging & phantom-cargo precedents).
2. [02-system-context.md](docs/02-system-context.md) — Actors, external system boundaries, and `CH` vs. `DE` regulatory/legal perimeter.
3. [03-prototype-scope-and-approach.md](docs/03-prototype-scope-and-approach.md) — Engineering brief, Build/Mock/Cut scope decisions (GL deferred to v2 via `DomainEvent` contract), and architectural rules.
4. [04-prototype-spec.md](docs/04-prototype-spec.md) — Domain entities (`Invoice` intake vs. `Receivable` lifecycle + separate `Dispute`), state machines, 7-step intake pipeline, PUG formulas, hybrid SQLite layout, and API surface.

---

## Quick Start

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"   # or: .venv/bin/pip install pydantic pytest fastapi uvicorn jinja2 python-multipart httpx

# Run full domain invariant + end-to-end scenario + API test suite (18 tests)
.venv/bin/pytest -v

# Start the interactive operator workbench + OpenAPI docs (resets cleanly on each restart)
.venv/bin/uvicorn --app-dir src factoring.web.app:app --reload --port 8000
```

* **Operator Workbench UI:** `http://127.0.0.1:8000/` (1-click seeded scenarios, `+30d/+90d/+125d` Simulation Clock, and "Under the Hood" Inspector)
* **Interactive OpenAPI Docs:** `http://127.0.0.1:8000/docs`

---

## Architecture Overview

```text
src/factoring/
├── domain/      # Pure Python (Pydantic v2, Decimal-only money, Clock, CH/DE JurisdictionPolicy, rules)
├── adapters/    # Protocols + deterministic mocks (KYB/Sanctions, Credit Bureau, Cross-Lender Hash Registry)
├── storage/     # Hybrid SQLite repo (relational keys, partial UNIQUE indexes, version lock, payload_json)
├── services/    # FactoringService (7-step intake gate, post-assignment workflow, events) + 5 demo scenarios
└── web/         # FastAPI REST API + lightweight Jinja2/Tailwind Operator Workbench & Inspector
```

### Key Design Calls
* **`Invoice` vs. `Receivable` + separate `Dispute`:** Keeps intake immutable (`SUBMITTED → KYT_REVIEW → REJECTED | FACTORED`), `Receivable` minimal (`OPEN → CLOSED | GUARANTEE_PAID | REASSIGNED`), and aging/coverage/PUG eligibility derived dynamically from an injected `Clock`.
* **Workflow-first (GL cut from v1):** Exact-`Decimal` `Settlement` instructions (signed `net_amount`: positive IF→EF payout, negative EF→IF commission offset on misdirected payments) + append-only `DomainEvent` stream for a future v2 GL subscriber.
* **Legal `TODO` discipline:** Declarative `CH` vs. `DE` policy enforces execution form (ZertES QES / wet-ink vs. electronic), retention (10y vs. 5y), and SAR authority (`MROS` vs. `FIU_DE`), while keeping jurisdiction-specific statutory anti-assignment overrides explicitly marked `TODO(Legal)` pending counsel sign-off.
