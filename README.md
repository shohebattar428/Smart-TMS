# Smart-TMS (Smart Transport Management System)

A full-featured, role-based Django + MySQL Transport & Logistics Management System built with Python 3.12, Django 5.2, MySQL 8.4, Bootstrap 5, Chart.js, and Leaflet (OpenStreetMap).

---

## Core & Advanced Features

1. **Multi-Organization & Role-Based Access Control (RBAC)**
   - Roles: **Super Admin**, **Admin**, **Transport Manager**, **Accountant**, **Driver**, **Customer**
   - Organization & branch isolation (`Organization`, `Branch`)
   - Super Admin protection, activity/audit logs (`ActivityLog`), configurable role permissions (`RolePermissionSetting`)

2. **Fleet, Driver, Customer, Booking & Trip Operations**
   - Vehicle registry (Own & Rented, RC/Insurance/PUC/Fitness/Permit tracking, expiry alerts)
   - Driver profiles, Aadhaar/licence tracking, daily attendance, monthly/per-trip salary generation
   - Customer directory, ledger, feedback & complaints
   - Bookings (`BK-YYYYMMDD-XXXX`) with QR tracking & Trips (`TR-YYYYMMDD-XXXX`) with conflict prevention, odometer distance calculation, delivery proof upload, and digital signature capture

3. **Live Vehicle Tracking System**
   - Interactive **Leaflet + OpenStreetMap** fleet map (`/trips/live-tracking/`) and movement history (`/trips/tracking-history/`)
   - No paid Google Maps API required for maps
   - Authenticated GPS telemetry ingestion endpoint (`POST /trips/api/gps-ingest/`) supporting session auth and `VehicleGPSTracker` hardware keys (`X-GPS-Device-ID`, `X-GPS-Device-Key`)
   - Honest signal freshness badges (`Live`, `Outdated`, `No GPS Signal`) — never fabricates vehicle movement
   - Manual GPS update form for demonstration & testing

4. **Advanced Analytics & Business Intelligence**
   - BI Dashboard (`/reports/analytics/`) with 12 KPIs, 10 interactive Chart.js charts, automated business insights, and filters (Today, This Week, This Month, Previous Month, This Year, Custom Range, Organization, Branch, Vehicle, Driver, Customer)
   - 19 exportable reports in `/reports/` supporting Excel (`.xlsx`), PDF (`.pdf`), and Print view

5. **Advanced Customer Tracking Portal**
   - Customer dashboard with active/completed bookings, pending bills, paid/outstanding totals, and recent transactions
   - Filterable booking history (`/customer-portal/bookings/`), live Leaflet tracking map, delivery proof & signature view, printable booking/LR documents, invoice PDFs, payment receipt PDFs, and payment queries

6. **Smart Vehicle Maintenance Prediction**
   - Deterministic rule-based prediction engine (`/maintenance/predictions/`) across 9 service & document rules (Engine Oil, General Servicing, Brake Inspection, Tyre Service, Battery Inspection, Insurance, PUC, Fitness, Permit)
   - Alert levels: `Overdue`, `Due Today`, `Due Soon`, `Upcoming` with configurable per-organization thresholds (`MaintenanceRuleConfig`)
   - Repeated-issue vehicle detection and automatic evaluation on trip/fuel/maintenance odometer updates

7. **Advanced Finance & Cash Flow Management**
   - Finance Dashboard (`/finance/dashboard/`), GST/Non-GST Invoices, Lorry Receipts (`LR-...`), E-Way bill storage
   - Cash Flow ledger & report (`/finance/cash-flow/`) with Excel/PDF export
   - Atomic payment recording (`select_for_update`), duplicate-reference & overpayment prevention, and Customer/Driver/Owner ledgers
   - Overdue payment monitor & configurable reminder frequency (`/finance/reminders/`)

8. **AI-Powered Transport Business Assistant**
   - Natural-language assistant (`/assistant/`) with persistent chat history (`ChatMessage`), summary tables, and direct report links
   - Supports **Google Gemini** (`google-genai` SDK via `GEMINI_API_KEY`) with automatic **Rule-Based Engine** fallback when no API key is configured
   - Strictly enforces RBAC and organization isolation (never executes arbitrary SQL or mutates records)

---

## Installation & Local Setup

1. **Create & activate virtual environment**
   ```powershell
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

2. **Environment Variables (`.env`)**
   Configure the following variables in `.env` (keep existing credentials safe; never commit `.env`):
   ```env
   SECRET_KEY=your-django-secret-key
   DEBUG=True
   ALLOWED_HOSTS=127.0.0.1,localhost

   DB_NAME=smart_tms_db
   DB_USER=your_mysql_user
   DB_PASSWORD=your_mysql_password
   DB_HOST=127.0.0.1
   DB_PORT=3308
   TIME_ZONE=Asia/Kolkata

   # Optional External Integrations (app works with local fallbacks if omitted)
   GEMINI_API_KEY=
   GEMINI_MODEL=gemini-2.5-flash
   GOOGLE_MAPS_API_KEY=
   RAZORPAY_KEY_ID=
   RAZORPAY_KEY_SECRET=
   EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend
   EMAIL_HOST=
   EMAIL_PORT=587
   EMAIL_USE_TLS=True
   EMAIL_HOST_USER=
   EMAIL_HOST_PASSWORD=
   DEFAULT_FROM_EMAIL=noreply@smarttms.local
   ```

3. **Database Migrations & Static Files**
   ```powershell
   python manage.py migrate
   python manage.py collectstatic --noinput
   ```

4. **Create Super Admin (if needed)**
   ```powershell
   python manage.py createsuperuser
   ```

5. **Run Development Server**
   ```powershell
   python manage.py runserver
   ```

---

## Map & AI Configuration

- **Maps (Leaflet + OpenStreetMap)**: Enabled out of the box via Leaflet (`1.9.4`) and OpenStreetMap tiles in `templates/base.html` and `templates/base_auth.html` — no paid API key required. Optional `GOOGLE_MAPS_API_KEY` adds Google Maps place links where needed.
- **AI Assistant (Gemini + Fallback)**: Set `GEMINI_API_KEY` (and optionally `GEMINI_MODEL`, default `gemini-2.5-flash`) in `.env` to enable Gemini response phrasing over verified backend summaries. Without `GEMINI_API_KEY`, the built-in Rule-Based Engine handles all supported analytical queries automatically.

---

## Scheduled Management Commands (Windows Task Scheduler)

All reminder commands deduplicate notifications per day/frequency window to avoid spam:

```powershell
# Run maintenance & document prediction alerts
python manage.py run_maintenance_predictions

# Run upcoming / due-today / overdue payment reminders
python manage.py send_payment_reminders

# Run legacy document/licence expiry reminders
python manage.py send_expiry_reminders

# Master daily automation (maintenance + expiry + payments + upcoming bookings + daily summaries)
python manage.py generate_scheduled_summaries
```

---

## Demo Data Seeding (Local Development Only)

Populate the local MySQL development database (`smart_tms_db`) with an interconnected demo dataset covering two organizations (`DEMO-APEX` and `DEMO-ZENITH`), 5 branches, 14 demo user accounts across roles, vehicles, drivers, customers, bookings, trips, GPS logs, fuel entries, expenses, maintenance records, invoices, payments, notifications, and assistant logs:

```powershell
# Seed using an explicit local development password
python manage.py seed_demo_data --password "<your-dev-password>"

# Or configure DEMO_USER_PASSWORD in your environment / .env and run:
python manage.py seed_demo_data

# Inspect existing demo accounts and database counts safely (read-only):
python manage.py seed_demo_data --summary
```

- **Safe & Idempotent:** Running `seed_demo_data` multiple times reuses existing demo rows without creating duplicates, preserves all existing non-demo records and Super Admin accounts (`admin`, `superadmin`), and refuses to execute against remote hosts, `prod` database names, or when `DEBUG=False` (unless `--force-dev` is explicitly passed on localhost).
- **Local Credentials File:** When demo accounts are created or updated with `--reset-passwords`, the development login table is written locally to `DEMO_CREDENTIALS.local.md` (excluded via `.gitignore` so credentials are never committed to Git). Never enable demo passwords in production.
- **Distinguishing Demo Records:** Seeded records use explicit identifiers (`DEMO-APEX`, `DEMO-ZENITH`, `demo_*` usernames, `MH04DX1001`–`TN09ZX2002`, `BK-DEMO-*`, `TR-DEMO-*`, `INV-DEMO-*`, `RCP-DEMO-*`, and `[DEMO]` descriptions/location notes).

**Windows Task Scheduler Setup:**
1. Open **Task Scheduler** -> **Create Basic Task** (Daily, e.g., 08:00 AM).
2. **Action**: Start a program:
   - Program/script: `C:\path\to\Smart-TMS\venv\Scripts\python.exe`
   - Add arguments: `manage.py generate_scheduled_summaries`
   - Start in: `C:\path\to\Smart-TMS`

---

## Running Tests & Verification

```powershell
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test --verbosity=2
python manage.py collectstatic --noinput
```
