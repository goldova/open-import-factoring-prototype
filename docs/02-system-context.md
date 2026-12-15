# 02 — System Context

## 1. Context Diagram

```mermaid
flowchart LR
    EF["Export Factor (Correspondent)"]
    BUYER["Buyer / Importer (Debtor)"]
    SELLER["Seller / Exporter (Indirect)"]

    subgraph INTERNAL["Import Factor Organization"]
        OPS["Operations & Credit"]
        LC["Legal & Compliance"]
        CORE["Import Factor Workflow Platform"]
        OPS --> CORE
        LC --> CORE
    end

    KYB["KYB / Sanctions Provider"]
    BUREAU["Credit Bureau & Registries"]
    HASH["Cross-Lender Hash Registry"]
    BANK["Bank Payment Rails (SIC / SEPA)"]
    GL["General Ledger / ERP (Downstream)"]

    EF -->|"Cover requests, invoices, trade docs"| CORE
    CORE -->|"Cover decisions, remittances, PUG"| EF
    CORE -->|"Notice of Assignment, collections"| BUYER
    BUYER -->|"Payments, disputes, waivers"| CORE
    SELLER -.->|"Credit notes, trade docs (via EF)"| EF

    CORE -->|"Screening"| KYB
    CORE -->|"Debtor risk data"| BUREAU
    CORE -->|"Double-pledge lookup"| HASH
    BANK -->|"Incoming payment advices"| CORE
    CORE -->|"Settlement events"| GL
```

---

## 2. Actors & Responsibilities

### External Counterparties
* **Export Factor (Direct Contracting Partner):** Regulated foreign factor bound by an Interfactor Agreement (FCI GRIF-style). Submits buyer cover requests, assigned invoices, and trade docs; receives collected remittances or Payment Under Guarantee (PUG).
* **Buyer / Importer (Debtor / Source of Funds):** Domestic/EU company purchasing on open-account terms. Receives Notice of Assignment (NOA), pays the Import Factor directly, signs anti-assignment waivers where required, and may raise commercial disputes.
* **Seller / Exporter (Indirect Party):** Foreign supplier contracting with the Export Factor (not directly with us). Screened for sanctions/fraud anomalies and issues credit notes for dilutions.

### Internal Operators
* **Credit Underwriter:** Reviews debtor risk data and approves, reduces, or revokes buyer credit limits.
* **Compliance Officer:** Owns role-tiered CDD approvals, KYT fraud/anomaly escalations, and SAR filings (MROS / FIU) under strict no-tipping-off controls.
* **Legal Counsel:** Defines jurisdiction policies, verifies master assignments and buyer waivers, and signs off on disputed/subrogated recoveries.
* **Operations Specialist:** Manages NOA confirmation, payment allocation, misdirected-payment handling, dispute tracking, and settlement/PUG execution.

---

## 3. External System Boundaries

| External Dependency | Direction | Role Outside the Platform |
| :--- | :--- | :--- |
| **Correspondent Rail (`edifactoring.com` / Bilateral API)** | Bidirectional | Message transport between Export Factor and Import Factor. |
| **KYB / AML / Sanctions Providers** | Outbound | Registry, UBO, PEP, and sanctions data (e.g., World-Check, ComplyAdvantage). |
| **Credit Bureaus & Trade Insurers** | Outbound | Debtor ratings, financials, and insolvency alerts (e.g., Creditsafe, Coface, D&B). |
| **Cross-Lender Invoice Hash Registry** | Outbound | Shared double-pledging lookup across participating lenders (e.g., MonetaGo). *(Requires network adoption to be effective.)* |
| **QTSP / E-Signature Providers** | Outbound | Qualified Electronic Signatures (ZertES / eIDAS) where written form is legally required. |
| **Bank Payment Rails (SIC / SEPA / ISO 20022)** | Inbound / Outbound | Incoming buyer wire feeds (`camt.053/054`) and outbound settlement transfers. |
| **General Ledger / Accounting** | Downstream | Consumes immutable financial events for double-entry bookkeeping and regulatory reporting. |

---

## 4. Regulatory & Jurisdictional Perimeter (`CH` vs. `DE`)

Under **Rome I Regulation Art. 14(2)**, assignability and debtor defenses follow the **governing law of the underlying sales contract** — not automatically the buyer's country or the factor's location.

| Perimeter Dimension | Switzerland (`CH`) | Germany (`DE`) | Legal / Compliance Ownership |
| :--- | :--- | :--- | :--- |
| **Licensing & Supervision** | Financial intermediary under **Art. 2(3)(a) AMLA (GwG)** via a FINMA-recognized **SRO** (no banking license if no public deposits). | Financial services license under **BaFin / KWG § 1(1a) Nr. 9**. *(A Swiss SRO entity cannot actively operate in DE without BaFin authorization or an EU partner/subsidiary.)* | Legal confirms operating entity & cross-border licensing boundary. |
| **Assignment Form** | **Strict written form (Art. 165 CO):** wet-ink or **ZertES QES** (master global assignment with sufficient specification or per-batch execution). | **Informal / electronic** valid under **BGB § 398**. | Legal defines acceptable perfection evidence per corridor. |
| **Anti-Assignment Clause & Discharge** | **Strictly enforceable (Art. 164 CO):** void without explicit **Buyer Waiver**. Post-NOA payment to seller does **not** discharge buyer (**Art. 167 CO**). | **Statutory override (§ 354a HGB)** for B2B commercial merchants (*Kaufleute*): assignment succeeds, **but** buyer can still discharge debt by paying seller. | Legal defines waiver requirements and misdirected-payment recovery path. |
| **AML / CDD / Retention / Privacy** | **Role-tiered CDD** (correspondent CDD on EF, source-of-funds on Buyer, sanctions/adverse-media on Seller). **10-year** retention, **MROS** SAR reporting, **Swiss FADP (revDSG)**. | **EU AMLR** role-tiered CDD, **5-year** baseline retention, **FIU Germany** SAR reporting, **EU GDPR**. Strict **no tipping-off** on AML blocks in both regimes. | Compliance signs off CDD tiers, KYT thresholds, and data-transfer rules. |
