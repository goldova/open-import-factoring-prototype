# 01 — Problem Definition

## 1. Domain Context

In **two-factor open (disclosed) import factoring**, an **Import Factor** in the buyer's market partners with a foreign **Export Factor**. The Import Factor does not finance the exporter directly; it owns four regulated responsibilities:

1. Underwrites domestic buyers and grants **credit cover** (payment guarantee up to an approved limit).
2. Verifies legal **assignment of receivables** and notifies the buyer (**Notice of Assignment**) to pay the Import Factor directly.
3. Collects payments, handles credit notes (dilutions), and manages commercial disputes.
4. Remits collected funds — or pays **under guarantee (PUG)** (typically 90 days past due if undisputed) — to the Export Factor.

---

## 2. Target Context & Why Current Workflows Break

**Target operator:** A growing, regulated **Import Factor (CH/EU)** operating bilateral and correspondent cross-border corridors where legacy enterprise suites (e.g., Lendscape, Comarch) are too heavy to deploy, and where correspondent messaging rails (e.g., FCI `edifactoring.com`) only solve message transport — not internal risk or legal enforcement.

Even at mature lenders that automate happy-path EDI intake and bank matching, workflows still break at the **seams and exception paths**:

* **Messaging ≠ enforcement:** EDI rails transmit credit requests and invoice batches, but do not verify trade authenticity, governing-law assignment validity, or cross-lender double-pledging.
* **Siloed control functions:** Legal (PDF master assignments, governing-law clauses, waivers), Compliance (KYB/AML/KYT case tools), Credit (buyer limits), and Operations (shipping docs, disputes, dilutions, PUG timing) sit in separate systems and fall back to email and manual checklists on exceptions.
* **Cross-lender & document blind spots:** Standard core engines catch duplicates only inside one lender's database — not across competing lenders/SPVs — and rarely cross-check invoices against shipping manifests or structured dispute evidence automatically.

As a result, **trade authenticity, governing-law enforceability, compliance clearance, and credit exposure drift out of sync**.

---

## 3. Concrete Failure Modes

| Category | Failure Mode | Business & Legal Impact |
| :--- | :--- | :--- |
| **Trade Fraud & Authenticity** | **Double-pledging & fabricated trade:** Same receivable assigned to multiple lenders, invoice-vs-shipping mismatches (phantom goods), or offshore shell / circular "invoice factory" rings. | Direct principal loss. Precedents (2025–2026): *First Brands* (USD 2.3B double-pledging), *Trafigura v. Gupta* (USD 500M phantom cargo), *Wenda / HSBC* (USD 2.96M BVI circular invoices), and EU *invoice factory* rings. |
| **Legal Enforceability** | **Invalid cross-border assignment:** Invoice accepted without satisfying governing-law form (e.g., written/QES perfection or buyer waiver for an anti-assignment clause). | Void transfer (e.g., under Swiss CO Art. 164–165); Import Factor loses legal standing to collect or subrogate on buyer insolvency. |
| **Guarantee Leakage** | **Wrongful PUG payout:** Commercial dispute or credit note arrives via email, but Ops fails to freeze cover or pause the 90-day PUG clock. | Unrecoverable guarantee loss on claims excluded under FCI GRIF rules (dilutions and bona fide disputes are never covered). |
| **Collection Breach** | **Misdirected payment exposure:** Buyer ignores the Notice of Assignment and pays the seller directly; Ops misapplies local discharge rules. | Double-collection disputes or lost recourse — especially where local law still discharges the buyer (e.g., DE § 354a HGB vs. CH Art. 167 CO). |
| **Compliance & Limit Drift** | **Stale checks & delayed exposure updates:** Assignments proceed on expired KYC/sanctions, AML blocks leak externally, or limits update only at day-end. | Regulatory penalties / tipping-off violations (CH AMLA / MROS, EU AMLR / FIU), limit over-exposure, or wrongful rejections. |

---

## 4. Problem Statement

> **How do we replace fragmented manual checks across Legal, Compliance, Credit, and Operations with a single enforceable workflow — where a cross-border invoice cannot be covered, collected, disputed, or paid under guarantee unless trade authenticity, governing-law validity, compliance clearance, and credit exposure all hold?**

A working solution must deliver four outcomes:
1. **Pre-assignment gatekeeping:** Catch duplicate/double-pledged invoices, document mismatches, unscreened parties, and invalid governing-law assignments *before* credit cover is bound.
2. **Jurisdiction-driven legal rules:** Encode governing-law differences (e.g. Switzerland vs. Germany) as explicit workflow gates rather than tribal knowledge.
3. **Real-time risk state integrity:** Keep credit utilization, dispute freezes, dilutions, and payment allocations synchronized on every event.
4. **Auditability without tipping-off:** Record every decision and state change immutably while shielding internal AML/SAR rationales from external parties.
