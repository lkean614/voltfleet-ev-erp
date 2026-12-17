# VoltFleet EV Service Center ERP

**Course:** AMCS2194 Software Engineering  
**Group:** DCS2 (G7) — Lim Wei Jun, Low Wei Kean, Wong Li Hang  
**Stack:** Python 3.11+ · Flask 3.1 · PostgreSQL (psycopg 3) · Jinja2 · Vanilla JS/CSS

---

## 1. Prerequisites

- **Python 3.11 or newer** (`python --version`)
- **PostgreSQL 15+ database** (local PostgreSQL or Supabase PostgreSQL Session Pooler URI)

---

## 2. Quick Start

### Step 1 — Create and activate a virtual environment

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

### Step 2 — Install dependencies

```bash
pip install -r requirements.txt
```

### Step 3 — Configure environment variables

Copy `.env.example` to `.env` and fill in your PostgreSQL connection string and Flask secret key:

```powershell
Copy-Item .env.example .env
```

Edit `.env`:
```env
# PostgreSQL connection URI (local Postgres or Supabase Session Pooler port 5432)
DATABASE_URL=postgresql://<user>:<password>@<host>:5432/<database>

# Flask session signing key (any random string)
FLASK_SECRET_KEY=replace-with-a-random-secret-key
```

### Step 4 — Initialize the 16-table database & seed data

Run the schema and deterministic seed initializer (creates all 16 PostgreSQL tables, sample records, and the 5 staff accounts with salted password hashes):

```bash
python -m core.init_db
```

> **Note:** If the database already contains tables and you want to wipe and restore the clean demo dataset, pass `--reset`:
> ```bash
> python -m core.init_db --reset
> ```
> To initialize into an isolated schema instead of `public`, pass `--schema <schema_name>`.

### Step 5 — Start the web application

```bash
python app.py
```

Open your browser and visit:

**http://127.0.0.1:5000**

Click **Staff Login** (or navigate directly to `http://127.0.0.1:5000/login`) and sign in using any of the accounts below.

---

## 3. Demo Staff Accounts (Login Credentials)

All 5 accounts are created automatically by `python -m core.init_db`:

| Staff ID | Name | Email | Password | Role | Permitted Modules |
|---|---|---|---|---|---|
| `STF-000` | System Administrator | `admin@voltfleet.my` | `Admin@123` | `Admin` | Full access (M1–M6, Staff Management, Audit Log) |
| `STF-001` | Lim Wei Jun | `lim.weijun@voltfleet.my` | `VoltFleet@123` | `Procurement_Officer` | M1 (Procurement), M2 (Inventory & UF-1) |
| `STF-002` | Low Wei Kean | `low.weikean@voltfleet.my` | `VoltFleet@123` | `Workshop_Manager` | M3 (Packages & BOM), M4 (Bay Scheduling & UF-2), M5 (Fleet) |
| `STF-003` | Wong Li Hang | `wong.lihang@voltfleet.my` | `VoltFleet@123` | `Billing_Officer` | M5 (Fleet), M6 (Billing & UF-3 Warranty) |
| `STF-004` | Ir. Ahmad Faiz bin Razak | `faiz.razak@voltfleet.my` | `VoltFleet@123` | `Technician` | M4 (Assigned Work Orders & QC) |

> **Tip for testing RBAC:** Sign in as `admin@voltfleet.my` / `Admin@123` for unrestricted access across all modules. To verify Role-Based Access Control enforcement, sign in as a non-Admin account (e.g. `lim.weijun@voltfleet.my`) and visit `/admin/staff` — the server returns **HTTP 403 Forbidden**.

---

## 4. Modules & Unique Features Overview

| Module | Route | Key Capabilities |
|---|---|---|
| **Public Portal & Dashboard** | `/`, `/dashboard` | Public workshop landing page; authenticated KPI dashboard |
| **M1 — Procurement** | `/m1/pos` | Create/filter/delete Draft POs, receive shipment QA, blacklisted vendor guard |
| **M2 — Inventory & UF-1** | `/m2/inventory` | Serialized battery & spare parts registry, stock-take, HazMat scrap, **UF-1 SoH Auto-Grading** (`/m2/batteries/soh`) & **ROP Auto-Draft Scanner** (`/m2/rop`) |
| **M3 — Packages & BOM** | `/m3/packages` | Service package catalog, BOM mapping, **BOM Readiness Matrix** (`/m3/packages/readiness`) |
| **M4 — Bay Scheduling & UF-2** | `/m4/workorders` | Work order dispatch, **UF-2 HV Safety & Cert-Level Interlock**, Gantt Bay Schedule (`/m4/schedule`), QC pass/fail |
| **M5 — Customer & EV Fleet** | `/m5/fleet` | Customer & EV registration, **monotonic odometer guard**, vehicle status lifecycle |
| **M6 — Billing & UF-3** | `/m6/invoices` | Invoice ledger, partial/full payments, void draft, **UF-3 Dual-Factor Prorated Warranty Calculator** (`/m6/warranty`) |
| **Admin Governance** | `/admin/staff`, `/admin/audit-log` | Staff account RBAC administration and immutable sensitive-action audit trail |

---

## 5. Project Structure

```text
.
├── app.py                  # Flask application factory, CSRF protection & blueprint registry
├── requirements.txt        # Python dependencies
├── .env.example            # Environment variable template
├── core/
│   ├── auth.py             # Session auth & RBAC decorators
│   ├── audit.py            # Immutable audit_log helper
│   ├── database.py         # PostgreSQL connection pooling & schema helper
│   ├── init_db.py          # 16-table DDL & deterministic seed CLI
│   ├── schema_postgres.sql # PostgreSQL 16-table schema DDL
│   ├── seed_data.sql       # Deterministic operational seed dataset
│   └── validators.py       # Shared domain validators
├── modules/                # 7 Flask blueprints (admin + m1 through m6)
├── templates/              # Jinja2 HTML templates (shared layout + per-module views)
└── static/                 # Stylesheets and client-side scripts
```

---

## 6. Troubleshooting

- **`Refusing to overwrite existing tables ... without --reset`**: The target database already has tables. Re-run `python -m core.init_db --reset` to reinitialize cleanly.
- **Database connection error**: Verify `DATABASE_URL` in `.env` is reachable and uses PostgreSQL port `5432` (for Supabase, use the IPv4 Session Pooler URI).
- **Port 5000 already in use**: Stop the conflicting process or change the port in `app.py` (line 90).
