# 04 — Prototype Specification

> Implements [03-prototype-scope-and-approach.md](03-prototype-scope-and-approach.md).  
> **v1 simplifications:** Monetary amounts use Python `Decimal` fixed at 2 decimal places (`ROUND_HALF_UP`, serialized as strings in JSON) for simplicity across `CHF`/`EUR` — in production, replace with a currency-aware `Money` value object carrying per-currency minor-unit scale and rounding rules (e.g., 0 decimals for `JPY`, 3 for `KWD`). All date and aging checks use an injected `Clock` for deterministic testing and demos.

---

## 1. Domain Entities (Pydantic v2 Models)

`Invoice` (immutable commercial intake & gatekeeping) is separated from `Receivable` (live covered claim & post-assignment lifecycle; 1:0..1 in v1, schema-ready for 1:N installments in v2).

| Entity | Core Fields | Key Invariants |
| :--- | :--- | :--- |
| **`Party`** | `id`, `role` (`EXPORT_FACTOR` \| `BUYER` \| `SELLER`), `legal_name`, `reg_number`, `country`, `cdd_tier` (`CORRESPONDENT` \| `SOURCE_OF_FUNDS` \| `SANCTIONS_ONLY`), `compliance_status` (`PENDING` \| `APPROVED` \| `MANUAL_REVIEW` \| `BLOCKED`), `internal_compliance_note`, `review_expires_at` | `internal_compliance_note` is **never** returned in external responses (no tipping-off). |
| **`InterfactorAgreement`** | `id`, `export_factor_id`, `currency` (`CHF` \| `EUR`), `commission_bps` (int), `pug_grace_days` (default `90`), `max_tenor_days` (default `120`), `dispute_sla_days` (default `180`), `master_assignment_form` (`WET_INK_VERIFIED` \| `ZERTES_QES` \| `ELECTRONIC` \| `NONE`), `status` (`ACTIVE` \| `SUSPENDED`) | Single fixed currency per agreement; `commission_bps >= 0`. |
| **`CreditLimit`** | `id`, `agreement_id`, `buyer_id`, `seller_id`, `currency`, `approved_amount`, `utilized_amount`, `status` (`REQUESTED` \| `ACTIVE` \| `REDUCED` \| `SUSPENDED` \| `REVOKED` \| `EXPIRED`), `expires_at` | `available = max(0, approved_amount - utilized_amount)`. Revoking/reducing **never** strips cover from existing `Receivable`s. |
| **`Invoice`** *(Intake)* | `id`, `agreement_id`, `export_factor_id`, `seller_id`, `buyer_id`, `invoice_number`, `governing_law` (`CH` \| `DE`), `issue_date`, `due_date`, `face_amount`, `currency`, `anti_assignment_clause_present`, `buyer_waiver_verified`, `execution_form`, `shipping_doc` (`bol_number`, `declared_weight_kg`, `invoice_weight_kg`, `shipment_date`), `fingerprint_hash`, `status` (`SUBMITTED` \| `KYT_REVIEW` \| `REJECTED` \| `FACTORED`), `legal_flags`, `kyt_findings` | Unique `(seller_id, invoice_number)` among non-rejected invoices; `due_date > issue_date`; immutable once `FACTORED`. |
| **`Receivable`** *(Lifecycle)* | `id`, `invoice_id`, `agreement_id`, `credit_limit_id`, `buyer_id`, `seller_id`, `export_factor_id`, `governing_law`, `due_date`, `original_amount`, `open_balance`, `collected_amount`, `diluted_amount`, `currency`, `status` (`OPEN` \| `CLOSED` \| `GUARANTEE_PAID` \| `REASSIGNED`), `legal_flags`, `dispute_paused_days` | Created only on `Invoice = FACTORED`; `open_balance == original_amount - collected_amount - diluted_amount`. Derived on read from `Clock` + open `Dispute`: `aging_stage` (`CURRENT` \| `OVERDUE` \| `FROZEN_DISPUTE` \| `PUG_ELIGIBLE`), `coverage_status` (`COVERED` \| `FROZEN_DISPUTE` \| `RELEASED`), `payment_progress` (`UNPAID` \| `PARTIAL` \| `FULL`). |
| **`NoticeOfAssignment`** | `id`, `receivable_id`, `channel`, `status` (`SENT` \| `ACKNOWLEDGED` \| `BREACHED`), `sent_at`, `acknowledged_at`, `assignment_hash` | Created automatically with `Receivable`; required for PUG eligibility. |
| **`CreditNote`** | `id`, `receivable_id`, `credit_note_number`, `amount`, `reason` (`RETURN` \| `REBATE` \| `PRICING_ERROR` \| `DISPUTE_SETTLEMENT`), `created_at` | `0 < amount <= receivable.open_balance`; dilution is never PUG-covered. |
| **`Dispute`** | `id`, `receivable_id`, `category`, `description`, `evidence_ref`, `status` (`OPEN` \| `RESOLVED_SELLER` \| `RESOLVED_CREDIT_NOTE` \| `REASSIGNED`), `opened_date`, `resolved_date` | Max 1 `OPEN` dispute per receivable; freezes full cover and pauses PUG clock. |
| **`IncomingPayment`** | `id`, `bank_reference`, `payer_name`, `amount`, `unallocated_amount`, `currency`, `value_date`, `remittance_ref`, `is_misdirected` | Unique `bank_reference` (idempotent); `0 <= unallocated_amount <= amount`. |
| **`PaymentAllocation`** | `id`, `payment_id`, `receivable_id`, `amount`, `allocation_type` (`STANDARD` \| `MISDIRECTED_OFFSET`), `allocated_at` | Sum of allocations ≤ `payment.amount` and ≤ `receivable.open_balance`. |
| **`Settlement`** | `id`, `export_factor_id`, `receivable_id`, `settlement_type` (`COLLECTION_REMITTANCE` \| `PAYMENT_UNDER_GUARANTEE` \| `MISDIRECTED_OFFSET`), `gross_amount`, `commission_amount`, `net_amount`, `currency`, `status` (`PENDING` \| `SETTLED`), `settled_date` | Signed `net_amount`: `gross - commission` (IF pays EF) for remittance/PUG; `-commission` (EF owes IF commission only) for `MISDIRECTED_OFFSET`. |

---

## 2. Declarative Jurisdiction Policy (`CH` vs. `DE`)

Keyed by `invoice.governing_law` (law of the underlying sales contract per Rome I Art. 14(2)):

| Policy Field | `CH` (Switzerland) | `DE` (Germany) |
| :--- | :--- | :--- |
| `legal_basis` | `CO Art. 164–167` | `BGB § 398, § 407; HGB § 354a` |
| `required_execution_forms` | `WET_INK_VERIFIED`, `ZERTES_QES` *(master agreement or invoice)* | `ELECTRONIC`, `WET_INK_VERIFIED`, `ZERTES_QES` |
| `anti_assignment_override` | `TODO` *(pending Legal sign-off; conservative default: require verified buyer waiver)* | `TODO` *(pending Legal sign-off — e.g. HGB § 354a override & discharge nuances)* |
| `misdirected_payment_discharges_debt` | `False` *(post-NOA default; `TODO` confirm statutory exceptions with Legal)* | `False` *(post-NOA default; `TODO` confirm statutory exceptions with Legal)* |
| `supervisory_regime` | `CH_AMLA_SRO` | `EU_AMLR_DE_BAFIN` |
| `retention_years` | `10` | `5` |
| `sar_authority` | `MROS` | `FIU_DE` |

---

## 3. State Machines

### 3.1 `Invoice`
```mermaid
stateDiagram-v2
    [*] --> SUBMITTED
    SUBMITTED --> REJECTED : BLOCK gate failed
    SUBMITTED --> KYT_REVIEW : WARN rule triggered
    SUBMITTED --> FACTORED : All gates passed
    KYT_REVIEW --> REJECTED : Compliance rejects
    KYT_REVIEW --> FACTORED : Compliance approves
```

### 3.2 `Receivable`
```mermaid
stateDiagram-v2
    [*] --> OPEN : Invoice FACTORED + NOA SENT
    OPEN --> CLOSED : open_balance == 0
    OPEN --> GUARANTEE_PAID : PUG executed
    OPEN --> REASSIGNED : Unresolved dispute past SLA
```

### 3.3 `Dispute`
```mermaid
stateDiagram-v2
    [*] --> OPEN : Dispute opened
    OPEN --> RESOLVED_SELLER : Rejected (paused days added)
    OPEN --> RESOLVED_CREDIT_NOTE : Linked CreditNote issued
    OPEN --> REASSIGNED : Past SLA (triggers Receivable REASSIGNED)
```

---

## 4. Pre-Assignment Gate Pipeline (Order of Evaluation)

`submit_invoice()` evaluates gates in strict order, recording structured findings (`PASS` / `WARN` / `BLOCK`):

1. **Duplicate & Fingerprint (`BLOCK`):** Reject if `(seller_id, invoice_number)` already exists in non-rejected state. Compute `fingerprint_hash = SHA256(seller_reg|buyer_reg|invoice_number|face_amount|currency)`.
2. **Compliance Gate (`BLOCK` — No Tipping-Off):** `ExportFactor`, `Buyer`, and `Seller` must all be `APPROVED` with `review_expires_at >= clock.today()`. Any failure returns generic external code `COMPLIANCE_HOLD`.
3. **Agreement & Tenor (`BLOCK`):** Agreement `ACTIVE`, currency matches, `due_date > issue_date`, `due_date >= clock.today()`, `(due_date - issue_date).days <= max_tenor_days`.
4. **Legal Policy (`JurisdictionPolicy[governing_law]`):**
   * Valid execution form (`agreement.master_assignment_form` or `invoice.execution_form` in `required_execution_forms`) → else `BLOCK`.
   * Anti-assignment clause: conservative v1 default blocks unless `buyer_waiver_verified == True`. *(`TODO`: specify jurisdiction-specific statutory overrides and discharge rules with Legal.)*
5. **Fraud & KYT Gate:**
   * **Cross-Lender Hash Registry:** Exact `fingerprint_hash` match → `BLOCK (DOUBLE_PLEDGE_EXACT)`; fuzzy invoice-number + amount/party match → `WARN (DOUBLE_PLEDGE_FUZZY)` → `KYT_REVIEW`.
   * **Trade-Doc Cross-Check (`WARN`):** If `shipping_doc` present and `abs(invoice_weight_kg - declared_weight_kg) / declared_weight_kg > 0.05` (or `shipment_date > issue_date`) → `WARN (SHIPPING_MISMATCH)`.
   * **Offshore Shell / Dilution Anomaly (`WARN`):** High-risk offshore jurisdiction (e.g. `VG`/BVI), seller historical dilution `> 10%`, or single invoice `> 80%` of limit → `WARN`.
6. **Credit Limit (`BLOCK`):** Active, non-expired `CreditLimit` exists and `face_amount <= limit.available_amount`.
7. **Binding:** No `BLOCK` and no `WARN` → `Invoice = FACTORED`, spawn `Receivable(status=OPEN)`, `limit.utilized_amount += face_amount`, create `NoticeOfAssignment(status=SENT)`. If `WARN` only → `Invoice = KYT_REVIEW` (no `Receivable` or limit binding until Compliance approves).

---

## 5. Post-Assignment Rules & Formulas

* **Credit Note (Dilution):** Reduces `receivable.open_balance` and `limit.utilized_amount`. Never triggers remittance or PUG.
* **Dispute Freeze & PUG Clock:**
  * While an `OPEN` `Dispute` exists on a receivable, derived `coverage_status = FROZEN_DISPUTE` and `aging_stage = FROZEN_DISPUTE` (PUG is blocked).
  * Resolving in seller's favor on `resolved_date`: `added_pause = max(0, (resolved_date - max(opened_date, due_date)).days)`, `receivable.dispute_paused_days += added_pause`; derived `coverage_status` returns to `COVERED`.
  * Resolving as `REASSIGNED` transitions `receivable.status = REASSIGNED` and releases `limit.utilized_amount` by `open_balance`.
  * **Undisputed days past due:** `max(0, (clock.today() - due_date).days - dispute_paused_days)` (when no `OPEN` dispute exists).
* **Payment Allocation & Commission:**
  * Standard allocation reduces `open_balance` and `limit.utilized_amount`, creates `Settlement(COLLECTION_REMITTANCE)`: `commission = (amount * commission_bps / Decimal(10000)).quantize(Decimal("0.01"), ROUND_HALF_UP)`, `net = amount - commission`.
  * Unmatched/excess wire stays in `payment.unallocated_amount` (suspense).
  * **Misdirected payment:** Marks `NOA.status = BREACHED`. Conservative default does not discharge buyer debt (`BUYER_DOUBLE_PAYMENT_LIABILITY` flagged) unless Ops explicitly elects Export Factor offset (`MISDIRECTED_OFFSET`). *(`TODO`: plug in Legal-confirmed statutory discharge exceptions.)*
* **Payment Under Guarantee (PUG) — 5 Mandatory Conditions:**
  1. `receivable.status == OPEN` (derived `coverage_status == COVERED`)
  2. No `OPEN` dispute
  3. `NOA.status in (SENT, ACKNOWLEDGED)`
  4. `undisputed_days_past_due >= agreement.pug_grace_days` (default 90)
  5. `open_balance > 0`
  * Execution creates `Settlement(PAYMENT_UNDER_GUARANTEE)` for `open_balance - commission`, sets `receivable.status = GUARANTEE_PAID` (derived `coverage_status = RELEASED`), and reduces `limit.utilized_amount`.

---

## 6. Hybrid SQLite Storage & Event Contract

Tables store structural/constraint columns + validated `payload_json` (`Decimal` as string) + `version` (int):

* `parties` (`id PK`, `role`, `reg_number`, `compliance_status`, `version`, `payload_json`)
* `agreements` (`id PK`, `export_factor_id FK`, `currency`, `status`, `version`, `payload_json`)
* `credit_limits` (`id PK`, `agreement_id FK`, `buyer_id FK`, `seller_id FK`, `status`, `version`, `payload_json`)
* `invoices` (`id PK`, `agreement_id FK`, `seller_id FK`, `buyer_id FK`, `invoice_number`, `fingerprint_hash`, `governing_law`, `status`, `version`, `payload_json`)
* `receivables` (`id PK`, `invoice_id FK`, `agreement_id FK`, `credit_limit_id FK`, `buyer_id FK`, `governing_law`, `status`, `due_date`, `version`, `payload_json`)
* `notices_of_assignment` (`id PK`, `receivable_id FK UNIQUE`, `status`, `version`, `payload_json`)
* `credit_notes` (`id PK`, `receivable_id FK`, `credit_note_number`, `payload_json`, `UNIQUE(receivable_id, credit_note_number)`)
* `disputes` (`id PK`, `receivable_id FK`, `status`, `version`, `payload_json`)
* `incoming_payments` (`id PK`, `bank_reference UNIQUE`, `currency`, `version`, `payload_json`)
* `payment_allocations` (`id PK`, `payment_id FK`, `receivable_id FK`, `payload_json`)
* `settlements` (`id PK`, `export_factor_id FK`, `receivable_id FK`, `settlement_type`, `status`, `version`, `payload_json`)
* `domain_events` *(append-only, v2 GL hook)* (`seq PK`, `event_type`, `entity_type`, `entity_id`, `occurred_at`, `payload_json`)
* `audit_events` *(append-only)* (`seq PK`, `actor_role`, `action`, `entity_type`, `entity_id`, `from_state`, `to_state`, `occurred_at`, `payload_json`)

**Emitted `DomainEvent` Types (v2 GL Contract):** `INVOICE_FACTORED`, `RECEIVABLE_CREATED`, `CREDIT_NOTE_APPLIED`, `PAYMENT_RECEIVED`, `PAYMENT_ALLOCATED`, `MISDIRECTED_PAYMENT_RECORDED`, `REMITTANCE_SETTLED`, `PUG_EXECUTED`, `RECEIVABLE_REASSIGNED`.

---

## 7. API Surface & Seeded Scenarios

**Core FastAPI Endpoints:**
* `POST /parties`, `POST /parties/{id}/compliance`
* `POST /agreements`, `POST /limits`, `POST /limits/{id}/action` *(approve / reduce / revoke)*
* `POST /invoices`, `POST /invoices/{id}/kyt-decision`
* `POST /receivables/{id}/noa-ack`, `POST /receivables/{id}/credit-notes`, `POST /receivables/{id}/disputes`, `POST /disputes/{id}/resolve`
* `POST /payments`, `POST /payments/{id}/allocate`
* `POST /clock/advance`, `POST /receivables/{id}/execute-pug`, `POST /settlements/{id}/settle`
* `GET /receivables/{id}/inspector` & `GET /invoices/{id}/inspector`

**5 Seeded Scenarios (`pytest` Acceptance Suite + 1-Click Demo):**
1. **Clean Swiss Corridor (`CH`):** Blocked without buyer waiver & ZertES QES; succeeds once verified → spawns `Receivable` → partial payment + credit note + final remittance.
2. **German Corridor (`DE`) & Misdirected Payment Offset:** Electronic assignment passes under `DE` policy (no QES required); misdirected payment breaches NOA and routes recovery via explicit Export Factor offset.
3. **Double-Pledging Fraud (`BLOCK`):** Exact hash match in cross-lender registry rejects `Invoice`; no `Receivable` or exposure created.
4. **Phantom Cargo & Offshore Shell (`KYT_REVIEW`):** Invoice-vs-BoL weight mismatch (>5%) + BVI party routes `Invoice` to Compliance; external rejection hides internal AML note.
5. **Dispute Freeze vs. 90-Day PUG + Non-Retroactive Limit Revocation:** Two covered `Receivable`s; limit revoked (both retain cover); Receivable A disputed (frozen past +95d); Receivable B undisputed (becomes `PUG_ELIGIBLE` at +90d and executes PUG).
