# Smart-TMS Complete Project-Wide Audit, Demo Data & Verification Report

**Branch:** `feature/advanced-tms-functionalities` (uncommitted working tree, no commits or pushes performed)  
**Database Verified:** Local MySQL `smart_tms_db` (`127.0.0.1:3308`) for persistent demo records; isolated MySQL `test_smart_tms_db` for Django automated tests.

---

## 1. Project Modules & Features Audited

All 15 custom Django applications and their routes, models, views, templates, services, management commands, and integrations were audited:

1. **Accounts (`accounts`)**: Authentication (login/logout/registration/password change & reset), user CRUD, role assignment (`super_admin`, `admin`, `transport_manager`, `accountant`, `driver`, `customer`), last active Super Admin & non-Super Admin protection, `RolePermissionSetting` matrix, `ActivityLog`, `System Settings`, JSON database backup export, and the reusable `seed_demo_data` management command.
2. **Organizations (`organizations`)**: Multi-company (`Organization`) and branch (`Branch`) management, organization switcher for Super Admin, strict organization-level queryset isolation (`scope_queryset_to_org`, `get_org_object_or_404`).
3. **Dashboard (`dashboard`)**: Role-based dashboards — Staff/Admin/TM/Accountant KPI & Chart.js dashboard, **Driver Portal** (assigned trips, start/update/complete trip with digital signature & proof upload, fuel/expense submission, GPS check-in, salary/payment history), and **Customer Portal** (KPIs, booking requests, booking history, live Leaflet shipment tracking map, printable booking/LR summary, invoice PDFs, pending payment UTR submission, receipt PDFs, feedback & complaints).
4. **Vehicles (`vehicles`)**: Registry (Own/Rented, Truck, Heavy Truck, Container, Tempo, Pickup, Trailer, Other), RC/Insurance/PUC/Fitness/Permit expiry tracking, trip/expense/maintenance/fuel/mileage summary.
5. **Drivers (`drivers`)**: Profiles, licence expiry tracking, portal user linkage, daily `DriverAttendance`, `DriverSalaryRecord` generation (Monthly & Per-Trip) and balance calculation.
6. **Customers (`customers`)**: Corporate/Regular/Individual/Broker customers, credit limits, portal linkage, chronological `build_customer_ledger`, `CustomerFeedback` resolution workflow.
7. **Bookings (`bookings`)**: Booking CRUD, confirmation, vehicle/driver assignment, cancellation checks, Haversine distance estimation, QR code image generation (`bookings:qr_code`), and public token tracking (`bookings:track`).
8. **Trips (`trips`)**: Atomic trip creation & lifecycle (`create_trip_atomic`, `start_trip_atomic`, `complete_trip_atomic`, `cancel_trip_atomic`), vehicle/driver conflict prevention, automatic distance & vehicle odometer update, digital signature capture, live fleet Leaflet map (`/trips/live-tracking/`), tracking history (`/trips/tracking-history/`), honest GPS freshness badges (`Live`, `Outdated`, `No GPS Signal`), hardware device tracker registration (`VehicleGPSTracker`), and authenticated GPS ingestion API (`/trips/api/gps-ingest/`).
9. **Fuel (`fuel`)**: Diesel/Fuel purchase CRUD, automatic total cost calculation, automatic 1:1 linked `Expense` sync (`sync_fuel_expense`), vehicle mileage calculation.
10. **Expenses (`expenses`)**: Multi-category operational expenses, filterable list, protection preventing edits/deletes directly on auto-synced Fuel/Maintenance rows.
11. **Maintenance (`maintenance`)**: Service/repair logs, auto vehicle `Maintenance` <-> `Available` status sync, 9-rule deterministic prediction engine (`/maintenance/predictions/`, `MaintenanceRuleConfig`), alert tiers (`Overdue`, `Due Today`, `Due Soon`, `Upcoming`), and repeated-issue vehicle detection.
12. **Finance (`finance`)**: GST/Non-GST Tax Invoices (CGST/SGST & interstate IGST), Lorry Receipts (`LR-...`), E-Way bill storage, print & ReportLab PDF generation, atomic customer/driver/owner payments (`record_customer_payment_atomic`), pending customer-portal payment approval/rejection, cash flow ledger & Excel/PDF exports (`/finance/cash-flow/`), configurable payment reminders (`/finance/reminders/`), and Trip-wise Profit & Loss + interactive calculator (`/finance/trip-pnl/`).
13. **Notifications (`notifications`)**: Unread notification panel & AJAX mark-read, scheduled management commands (`run_maintenance_predictions`, `send_payment_reminders`, `send_expiry_reminders`, `generate_scheduled_summaries`) with daily/window deduplication.
14. **Reports & BI Analytics (`reports`)**: 19 exportable reports (Excel `.xlsx`, PDF `.pdf`, Print view) and BI Analytics Dashboard (`/reports/analytics/`) with 12 KPIs, 10 Chart.js charts, business insights, and period/entity filters.
15. **Business Assistant (`assistant`)**: Role-scoped, organization-isolated natural-language query interface (`/assistant/`) supporting Google Gemini (`GEMINI_API_KEY`) with deterministic Rule-Based Engine fallback (`ChatMessage` persistence).

*Note on Public Website Pages:* No public marketing landing/about/services/contact website exists in `config/urls.py`; the root route `/` serves the authenticated dashboard (redirecting anonymous visitors to `/accounts/login/`), alongside public shipment tracking (`/bookings/track/<token>/`) and customer self-registration (`/accounts/register/`).

---

## 2. Complete Model Inventory

| App | Models Inspected |
| :--- | :--- |
| `accounts` | `User` (custom `AUTH_USER_MODEL`), `ActivityLog`, `RolePermissionSetting` |
| `organizations` | `Organization`, `Branch` |
| `vehicles` | `Vehicle` |
| `drivers` | `Driver`, `DriverAttendance`, `DriverSalaryRecord` |
| `customers` | `Customer` |
| `bookings` | `Booking`, `CustomerFeedback` |
| `trips` | `Trip`, `TripLocationLog`, `VehicleGPSTracker` |
| `fuel` | `FuelEntry` |
| `expenses` | `Expense` |
| `maintenance` | `MaintenanceRecord`, `MaintenanceRuleConfig` |
| `finance` | `Invoice`, `Payment`, `PaymentReminderConfig` |
| `notifications` | `Notification` |
| `assistant` | `ChatMessage` |

---

## 3. Reusable Seed Command & Demo Data Created (`smart_tms_db`)

### Management Command
Added reusable, idempotent command: `accounts/management/commands/seed_demo_data.py`

```powershell
# Populate local development MySQL DB using explicit dev password
.\venv\Scripts\python.exe manage.py seed_demo_data --password "<your-dev-password>"

# Or configure DEMO_USER_PASSWORD in your environment / .env and run:
.\venv\Scripts\python.exe manage.py seed_demo_data

# Inspect current demo accounts and seeded counts (read-only)
.\venv\Scripts\python.exe manage.py seed_demo_data --summary
```

- **Safeguards implemented:** Verifies database host is local (`127.0.0.1` / `localhost` / SQLite test DB), refuses `prod` database names and `DEBUG=False` (unless `--force-dev`), preserves all existing non-demo users/organizations (`admin`, `superadmin`, `rakesh`, `suresh`, `ramesh`, `sahil`, `HCL`), never creates duplicate Super Admin accounts, and reuses existing demo rows idempotently (`Created: 0 | Reused existing: 153` on repeat execution).

### Demo Record Counts Seeded in MySQL (`smart_tms_db`)

| Entity | Seeded Count | Notes / Coverage |
| :--- | :---: | :--- |
| **Organizations** | 2 | `DEMO-APEX` (Mumbai, 5% GST) & `DEMO-ZENITH` (Bengaluru, 12% GST) for multi-org isolation |
| **Branches** | 5 | `MUM-HO`, `PUN-01`, `AMD-01` (Apex); `BLR-HO`, `MAA-01` (Zenith) |
| **Demo Users** | 14 | Admin (2), Transport Manager (4, incl. 1 inactive), Accountant (2), Driver (3), Customer (3); existing Super Admins (`superadmin`, `admin`) preserved untouched |
| **Vehicles** | 8 | `heavy_truck`, `container`, `truck`, `tempo`, `pickup` (rented), `trailer`; statuses: `available`, `on_trip`, `maintenance`, `inactive`; valid, expiring-soon, and expired docs |
| **Vehicle GPS Trackers** | 1 | `DEMO-GPS-MH04-01` linked to `MH04DX1001` |
| **Drivers** | 6 | Monthly & Per-Trip salaries, advance balances, valid/expiring/expired licences, `on_trip`, `available`, `on_leave` |
| **Driver Attendance** | 42 | 7 days across active drivers (`present`, `half_day`, `leave`) |
| **Driver Salary Records** | 2 | Previous month settled (`paid`) & current month (`pending`) |
| **Customers** | 5 | Corporate, Regular, Individual, Broker across both orgs |
| **Customer Feedback** | 3 | `resolved`, `open`, `in_review` |
| **Bookings** | 10 | `BK-DEMO-0001`..`0010` covering `pending`, `confirmed`, `vehicle_assigned`, `in_transit`, `delivered`, `cancelled` |
| **Trips** | 7 | `TR-DEMO-0001`..`0007` across `completed`, `in_transit`, `loading`, `scheduled`, with sample proof/signature PNGs |
| **GPS Location Logs** | 10 | Valid coordinates tagged `[DEMO]`, covering recent `Live` pings (`8-12m` ago) & `Outdated` signal (`95m` ago) |
| **Fuel Entries** | 6 | Diesel logs across this month & last month, synced 1:1 to `Expense` |
| **Maintenance Records** | 6 | Oil, servicing, brake, tyre, battery, active `in_progress` repair (3 recent issues on `MH14DX1005`) |
| **Expenses** | 20 | 6 linked fuel + 6 linked maintenance + 6 toll/FASTag/loading/unloading + 1 driver salary + 1 owner rent (zero double-counting) |
| **Invoices** | 5 | `INV-DEMO-0001`..`0005` (`paid`, `partially_paid` overdue, `unpaid` due-today, upcoming-due interstate & intrastate GST) |
| **Payments** | 8 | Customer advances/partial/full (`completed`) + 1 portal UTR `pending` verification + driver salary + rented owner payout |
| **Notifications** | 5 | Expiry, overdue payment, trip status, active assignment alerts |
| **Assistant Chat** | 2 | Initial sample user/assistant exchange |

### How to Log In Using Demo Accounts

- Passwords are **never hardcoded or committed to Git**.
- Local credentials generated during seeding are saved to **`DEMO_CREDENTIALS.local.md`** (gitignored via `.gitignore`).
- Accounts available for login testing across all roles:
  - **Super Admin (preserved existing):** `superadmin`, `admin`
  - **Admin:** `demo_admin_apex` (`DEMO-APEX`), `demo_admin_zenith` (`DEMO-ZENITH`)
  - **Transport Manager:** `demo_tm_apex`, `demo_tm_pune`, `demo_tm_zenith`, plus disabled `demo_inactive_user` (for deactivated login test)
  - **Accountant:** `demo_acc_apex`, `demo_acc_zenith`
  - **Driver:** `demo_drv_vikram`, `demo_drv_manoj`, `demo_drv_karthik`
  - **Customer:** `demo_cust_rel`, `demo_cust_bharat`, `demo_cust_deccan`

---

## 4. Bugs Discovered, Root Causes & Fixes Implemented

| # | Bug Discovered | Root Cause | Files Modified & Fix |
| :---: | :--- | :--- | :--- |
| 1 | **HTTP 500 on 5 Edit Views** (`/bookings/<id>/edit/`, `/fuel/<id>/edit/`, `/expenses/<id>/edit/`, `/maintenance/<id>/edit/`, `/finance/invoices/<id>/edit/`) | Templates evaluated `\|default:today` / `\|default:default_due`, while the edit views omitted `'today'`/`'default_due'` from context (`VariableDoesNotExist`). | `bookings/views.py`, `fuel/views.py`, `expenses/views.py`, `maintenance/views.py`, `finance/views.py` — supplied `'today'` (and `'default_due'` in `invoice_edit`). |
| 2 | **HTTP 500 on Create Invoice (`/finance/invoices/create/`)** | `templates/finance/invoice_form.html` evaluated `selected_booking.transport_charges` inside `\|default:` when `selected_booking` was `None`. | `templates/finance/invoice_form.html` — replaced unsafe `\|default:` chains with explicit `{% if invoice %}...{% elif selected_booking %}...{% else %}0.00{% endif %}` and added `id="is_interstate"` for the label. |
| 3 | **HTTP 500 (`ValueError`) on Payment Submit with Blank/Invalid Customer or PK Filters** | Submitting `customer=''` or non-numeric PKs to `.filter(pk=val)` in `payment_create`, `invoice_create`, `trip_create`, etc. raised `ValueError: Field 'id' expected a number`. | `accounts/utils.py` (`safe_get_by_pk`), `finance/views.py`, `trips/views.py`, `bookings/views.py`, `fuel/views.py`, `maintenance/views.py`, `organizations/views.py`. |
| 4 | **Cross-Organization IDOR on Payment Creation** | `finance/views.py` `payment_create` queried `Invoice.objects.filter(pk=inv_id)` instead of `scope_queryset_to_org(...)`, allowing Org A finance users to reference Org B invoices; Driver/Owner payments also lacked duplicate `reference_number` checks. | `finance/views.py` — scoped `Invoice` lookup with `scope_queryset_to_org` and added duplicate `reference_number` checks on Driver & Vehicle Owner payments. |
| 5 | **Unauthenticated Booking QR Code Enumeration (IDOR)** | `bookings/views.py` `booking_qr_code` lacked `@login_required` or org/owner authorization, allowing unauthenticated requests to fetch `/bookings/<id>/qr.png` and read private `tracking_token`s. | `bookings/views.py` — added `@login_required`, restricting download to owning customer or org-scoped staff. |
| 6 | **Open Redirect Vulnerability on Login & Org Switcher** | `accounts/views.py` and `organizations/views.py` checked `next_url.startswith('/')`, which permits protocol-relative URLs like `//evil.com`. | `accounts/views.py`, `organizations/views.py` — enforced `url_has_allowed_host_and_scheme`. |
| 7 | **HTTP 500 (`ValueError`/`ValidationError`) on Malformed Date & Salary Filters** | Invalid query params (`?month=bad` on `drivers/salaries/`, `?preset=custom&date_from=bad` on `reports/analytics/`, invalid `?date_from=` across list/report views) were passed directly to `int()`, `fromisoformat()`, or ORM date lookups. | `accounts/utils.py` (`parse_date_safe`), `drivers/views.py`, `reports/analytics.py`, `reports/views.py`, `bookings/views.py`, `expenses/views.py`, `fuel/views.py`, `finance/views.py`, `finance/services.py`, `trips/views.py`. |
| 8 | **ReportLab PDF Crash on `&`, `<`, `>` Characters** | `finance/pdf_utils.py` and `reports/exports.py` passed raw company/customer/route strings containing `&`, `<`, `>` into `Paragraph()`, causing XML parser HTTP 500 errors. | `finance/pdf_utils.py`, `reports/exports.py` — wrapped dynamic text with `xml.sax.saxutils.escape`. |
| 9 | **Decimal Truncation in Template Sums** | Django's `\|add:` filter uses `int()`, truncating fractional `.xx` values on Loading/Unloading and Driver Deductions across 4 templates. | `bookings/models.py` (`loading_unloading_total`), `finance/models.py` (`loading_unloading_total`), `drivers/models.py` (`total_deductions`), `templates/bookings/booking_detail.html`, `templates/dashboard/customer_invoice_detail.html`, `templates/drivers/salary_list.html`, `templates/dashboard/driver_payments.html`. |
| 10 | **Missing Branch Filter & Early Slice in BI Analytics** | `reports/analytics.py` omitted `branch_id` on 6-month Fuel/Trip/Maintenance trends and sliced `vehicles_qs[:15]`, `drivers_qs[:15]`, `customers_qs[:15]` before sorting top performers. | `reports/analytics.py` — added `branch_id` filtering on trend querysets and moved `[:15]` slice after sorting. |
| 11 | **Booking Edit Live Balance Preview Resetting Advance to 0** | `templates/bookings/booking_form.html` read `#bkAdvance` (only rendered in create mode), resetting remaining balance preview during edit. | `templates/bookings/booking_form.html` — read `data-advance` fallback when `#bkAdvance` is absent. |
| 12 | **Salary Sheet POST Not Preserving Viewed Month/Year** | `templates/drivers/salary_list.html` Generate form omitted hidden `month`/`year` inputs and `drivers/views.py` ignored POST period fields. | `templates/drivers/salary_list.html`, `drivers/views.py`. |
| 13 | **Forbidden Action Buttons Rendered for Accountant / Transport Manager** | Admin dashboard showed `+ New Booking`/`New Trip` to Accountants; Booking Detail showed `Generate Invoice` to Transport Managers and edit controls to Accountants. | `templates/dashboard/admin_dashboard.html`, `templates/bookings/booking_detail.html`. |
| 14 | **Inactive Account Login Returned Generic Invalid Credentials** | Django's default `ModelBackend.authenticate()` returns `None` for `is_active=False`, leaving `if not user.is_active:` unreachable. | `accounts/views.py` — after password verification via `check_password()`, shows explicit deactivated-account message. |
| 15 | **UI Responsive/Chart Issues Found in Chromium Audit** | (a) Expense doughnut stretched to `781x781px`; (b) Customer portal 6-column `.kpi-card` text overflowed right border (`Rs.15945.00`); (c) Mobile `375x812` had horizontal page overflow; (d) Browser back navigation could keep `#tmsLoader` visible. | `static/css/smart_tms.css`, `templates/dashboard/admin_dashboard.html`, `templates/dashboard/customer_portal.html`, `static/js/smart_tms.js`. |

---

## 5. Financial Calculation Verification

Verified programmatically directly against `smart_tms_db` demo records:
- **Apex (`DEMO-APEX`):** Total Invoiced = `Rs.131,670.00`, Completed Customer Payments = `Rs.47,775.00`, Invoice `paid_amount` Sum = `Rs.47,775.00`, Pending Receivables = `Rs.83,895.00` (`Invoiced - Paid == Pending`), Total Expenses = `Rs.113,817.10`.
- **Fuel & Maintenance Sync:** `FuelEntry.total_cost` sum (`Rs.35,707.10` Apex / `Rs.14,823.00` Zenith) matches linked `Expense(fuel_entry__isnull=False)` 1:1; `MaintenanceRecord.service_cost` sum (`Rs.39,500.00` Apex / `Rs.2,400.00` Zenith) matches linked `Expense(maintenance_record__isnull=False)` 1:1.
- **Customer Ledger Reconciliation:** For all 5 demo customers, `build_customer_ledger(customer)` closing balance matches sum of non-cancelled `Invoice.pending_amount` (`0.00`, `67,950.00`, `0.00`, `15,945.00`, `0.00`).

---

## 6. Automated Testing, Checks & Browser Verification Results

### Django Commands Run After Final Edit
- `.\venv\Scripts\python.exe manage.py check`: `System check identified no issues (0 silenced).`
- `.\venv\Scripts\python.exe manage.py makemigrations --check --dry-run`: `No changes detected`
- `.\venv\Scripts\python.exe manage.py collectstatic --noinput`: `0 static files copied..., 137 unmodified.`
- `git diff --check`: Exited with code `0` (standard Windows LF/CRLF warnings only).
- `.\venv\Scripts\python.exe manage.py test --verbosity=2`: **`Ran 26 tests in 39.355s — OK`** (`System check identified no issues (0 silenced).`, 0 failures, 0 skipped).

## 8. Final Summary Counts

| Metric | Count |
| :--- | :---: |
| **Demo Users Seeded** | 14 (+ 2 preserved existing Super Admins untouched) |
| **Demo Organizations Seeded** | 2 (`DEMO-APEX`, `DEMO-ZENITH`) |
| **Demo Branches Seeded** | 5 |
| **Demo Vehicles Seeded** | 8 (+ 1 `VehicleGPSTracker`) |
| **Demo Drivers Seeded** | 6 (+ 42 attendance logs, 2 salary sheets) |
| **Demo Customers Seeded** | 5 (+ 3 feedback/complaint records) |
| **Demo Bookings Seeded** | 10 |
| **Demo Trips Seeded** | 7 (+ 10 GPS location logs) |
| **Demo Financial Records Seeded** | 5 Invoices, 8 Payments, 20 Expenses (1:1 synced with 6 Fuel & 6 Maintenance records) |
| **Other Entities Seeded** | 5 Notifications, 2 Assistant Chat rows, 1 `ActivityLog`, Org Maintenance & Payment configs |
| **Bugs Discovered & Fixed** | 15 (100% of discovered bugs fixed; 0 left unresolved) |
| **Automated Tests Passed / Failed** | **26 / 0** (`Ran 26 tests in 39.355s — OK`) |
| **Custom Apps Audited** | 15 (`accounts`, `organizations`, `dashboard`, `vehicles`, `drivers`, `customers`, `bookings`, `trips`, `fuel`, `expenses`, `maintenance`, `finance`, `notifications`, `reports`, `assistant`) |

### Programmatic Route, Edge-Case & IDOR Crawl
Tested 85+ GET/POST endpoints across `superadmin`, `demo_admin_apex`, `demo_tm_apex`, `demo_acc_apex`, `demo_drv_vikram`, `demo_cust_rel`, and anonymous clients against seeded MySQL data:
- **Zero** unhandled 500 exceptions across valid & malformed filter URLs (`?month=bad`, `?preset=custom&date_from=not-a-date`, `?date_from=not-a-date`, `?vehicle=bad`, `?customer=bad`).
- Cross-org reads (`vehicles`, `bookings`, `invoices`) returned `404`; cross-org payment POST left Zenith balances untouched; unauthenticated `/bookings/<id>/qr.png` redirected `302` to login; open redirect `//evil.com` blocked.

### Chromium Browser Verification (`http://127.0.0.1:8013` against MySQL `smart_tms_db`)
- **0 failed HTTP requests (4xx/5xx)** and **0 JavaScript console errors** across tested screens.
- Verified:
  - Inactive user login (`demo_inactive_user`) blocked with `"Your account is deactivated. Contact your administrator."`
  - **Admin (`demo_admin_apex`):** Dashboard KPIs & proportional `274x240px` doughnut chart; BI Analytics 10 Chart.js charts & insights; Maintenance Predictions alerts & repeated issue vehicle `MH14DX1005`; Live Vehicle Map (`12/12` OpenStreetMap tiles, zoom, markers, `layers-2x.png` loaded) at desktop & `375x812` mobile (zero horizontal overflow); AI Assistant chat query returning live database totals & summary table.
  - **Accountant (`demo_acc_apex`):** Forbidden `+ New Booking` / `New Trip` hidden on Dashboard; Finance Dashboard, Cash Flow, Create Invoice form, and Trip P&L verified cleanly.
  - **Driver (`demo_drv_vikram`):** Driver Portal, Trip `TR-DEMO-0003` workspace & HTML5 digital signature canvas, Driver Payments.
  - **Customer (`demo_cust_rel`):** Customer Portal 3x2 KPI grid (`Total Paid Rs.32775.00`, `Outstanding Rs.15945.00` without overflow), Booking History, Delivery Proof & Signature PNG previews on `BK-DEMO-0001`, Live Shipment Map & QR code on `BK-DEMO-0003`, Invoices & Receipts.

---

## 7. Remaining Limitations & Honest Scope Notes

1. **External Optional API Integrations:** Tested in built-in local fallback modes because no external API credentials were added to `.env`:
   - Google Gemini AI (`GEMINI_API_KEY` unset -> tested Rule-Based Engine).
   - SMTP email (`console.EmailBackend`), SMS/WhatsApp webhooks, Razorpay payment gateway, FASTag API, and paid Google Maps API (Leaflet + OpenStreetMap verified without paid keys).
2. **Browser Visual Notes:**
   - All 4 UI issues detected in the initial browser pass were fixed and re-verified in Chromium (`http://127.0.0.1:8013`); the minor visual observation of native browser select indicator alongside Bootstrap styling on `<select>` controls remains non-blocking.
   - Destructive delete actions (via confirm modal) and `System Settings` -> JSON backup download were verified at Django view/automated-test level rather than full file-download interaction inside Chromium.
3. **Demo vs Existing Account Switching:** If an existing Super Admin account switches organization context to `All Organizations` or `Apex Freight & Logistics Ltd.`, they see all seeded demo data; `HCL` remains cleanly isolated with its own records untouched.
