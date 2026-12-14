# Smart-TMS Razorpay Payment Gateway Integration Report

## 1. Files Modified & Created

### Dependencies & Environment Configuration
- `requirements.txt`: Pinned `razorpay==2.0.1`.
- `.env` (local only, untracked): Appended `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, and `RAZORPAY_WEBHOOK_SECRET` (empty placeholder) while preserving all existing database/app variables.
- `config/settings.py`: Added `RAZORPAY_WEBHOOK_SECRET` and `RAZORPAY_CURRENCY` (`INR` default) alongside existing `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET`.
- `accounts/views.py`: Updated `system_settings_view` so Super Admins see live Razorpay gateway & webhook configuration status.

### Backend Models & Migration
- `finance/models.py`:
  - Added `Payment.PaymentMethod.RAZORPAY` (`'razorpay'`).
  - Indexed `Payment.gateway_order_id` and `Payment.gateway_payment_id`.
  - Extended `record_customer_payment_atomic` with `select_for_update()` locking on both `Invoice` and `Booking`, preventing overpayment (`amount > invoice.pending_amount` or `amount > booking.remaining_balance`) and duplicate `gateway_payment_id` captures, and syncing both `Invoice` and `Booking` balances atomically without double-counting advances.
  - Added `RazorpayTransaction` model tracking `created`, `pending`, `authorized`, `captured`, `failed`, and `refunded` gateway lifecycles, paise integer amounts (`amount_paise`), gateway method, failure diagnostics, and `OneToOne` link to captured `Payment` receipts.
  - Added `RazorpayWebhookLog` model storing verified/rejected delivery audit summaries (`signature_verified`, `event_id`, `processing_status`, sanitized metadata only).
- `finance/migrations/0003_alter_payment_gateway_order_id_and_more.py`: Generated and applied migration cleanly without resetting existing data.
- `finance/admin.py`: Registered `RazorpayTransaction` and `RazorpayWebhookLog`.
- `bookings/models.py`: Added `Booking.sync_payments()` and `Booking.payment_status_label` (`Unpaid`, `Partially Paid`, `Paid`, `Cancelled`).
- `bookings/views.py`: Passed `booking_initial_advance_included=True` when recording creation-time advance inside `booking_create`.

### Backend Services, Views & Routes
- `finance/razorpay_service.py`: Created service module implementing:
  - `decimal_to_paise()` strict `Decimal` paise conversion (rejects `<= 0` and `< Rs.1.00`).
  - `create_razorpay_order_for_target()` (server-only order creation via `razorpay.Client` with DB row locking).
  - `verify_and_capture_checkout_payment()` (HMAC signature verification via `client.utility.verify_payment_signature`, gateway `payment.fetch` amount/order/status cross-check, and idempotent `finalize_captured_transaction()`).
  - `record_failed_razorpay_payment()` (non-destructive failure audit logging).
  - `process_razorpay_webhook_event()` (raw body HMAC verification via `X-Razorpay-Signature`, duplicate `X-Razorpay-Event-Id` suppression, out-of-order protection for `payment.captured`, `order.paid`, `payment.authorized`, `payment.failed`, and `refund.processed`).
  - `reconcile_razorpay_transaction()` (server-side Razorpay order payments lookup for Accounts).
- `finance/views.py` & `finance/urls.py`:
  - `POST /finance/razorpay/create-order/` (`finance:razorpay_create_order`)
  - `POST /finance/razorpay/verify/` (`finance:razorpay_verify`)
  - `POST /finance/razorpay/fail/` (`finance:razorpay_fail`)
  - `POST /finance/razorpay/webhook/` (`finance:razorpay_webhook`)
  - `GET /finance/razorpay/transactions/` (`finance:razorpay_transactions`)
  - `POST /finance/razorpay/transactions/<pk>/reconcile/` (`finance:razorpay_reconcile`)
- `dashboard/views.py`: Updated `customer_portal`, `customer_booking_detail`, `customer_invoices`, and `customer_invoice_detail` with `payable_invoices`, `payable_bookings`, `razorpay_transactions`, and `razorpay_configured` status.

### Frontend Checkout JS & Templates
- `static/js/smart_tms_razorpay.js` & `templates/partials/razorpay_checkout_modal.html`: Reusable Standard Checkout integration (`checkout.razorpay.com/v1/checkout.js`) with button loading indicators, server-side signature callback verification, failure handler recording, and verified Receipt + PDF result modal.
- Customer Portal templates: `templates/dashboard/customer_portal.html`, `customer_booking_detail.html`, `customer_invoices.html`, `customer_invoice_detail.html`.
- Finance & Navigation templates: `templates/finance/razorpay_transactions.html`, `templates/finance/payment_list.html`, `templates/finance/invoice_detail.html`, `templates/bookings/booking_detail.html`, `templates/partials/sidebar.html`.

### Automated Tests
- `finance/tests.py`: Added `RazorpayIntegrationTests` covering 4 comprehensive end-to-end test suites using mocked SDK HTTP calls and real `razorpay.Utility` HMAC signatures.

---

## 2. Payment & Webhook Workflow

1. **Order Initialization (Backend-Only)**: Customer clicks **Pay Now** (full or custom partial amount) on Customer Dashboard, Customer Booking Detail, Customer Invoices, or Customer Invoice Detail. Browser posts to `/finance/razorpay/create-order/`. Django verifies customer ownership & org isolation, locks the `Invoice`/`Booking`, checks `Rs.1.00 <= amount <= outstanding_balance`, converts `Decimal` INR to integer paise, calls `client.order.create(..., payment_capture=1)`, creates `RazorpayTransaction(gateway_status='created')`, and returns public `key_id` + `order_id` only.
2. **Razorpay Standard Checkout**: Browser opens Razorpay Checkout (`window.Razorpay`). If Checkout fails, `payment.failed` posts to `/finance/razorpay/fail/` without mutating paid balances.
3. **Server-Side Signature Verification**: On Checkout completion, browser posts `razorpay_order_id`, `razorpay_payment_id`, `razorpay_signature` to `/finance/razorpay/verify/`. Backend verifies HMAC-SHA256 signature with the official Razorpay SDK, verifies order/amount via `client.payment.fetch()`, and calls `finalize_captured_transaction()` inside `@transaction.atomic` + `select_for_update()` to create exactly one `Payment(status='completed', payment_method='razorpay')`, update `Invoice` (`Paid` / `Partially Paid`) & `Booking` balances, emit `ActivityLog`, and notify Customer & Finance staff.
4. **Webhook Endpoint (`/finance/razorpay/webhook/`)**:
   - Expects raw JSON body + `X-Razorpay-Signature` verified against `RAZORPAY_WEBHOOK_SECRET`.
   - Rejects with HTTP `503` when `RAZORPAY_WEBHOOK_SECRET` is unset (never fakes webhook trust) and HTTP `400` on invalid signatures.
   - Handles `payment.captured`, `order.paid`, `payment.authorized`, `payment.failed`, and `refund.processed` idempotently, preventing duplicate `Payment` rows or out-of-order downgrades of captured orders.
5. **Accountant & Admin Monitor (`/finance/razorpay/transactions/`)**: Org-scoped search/date/status filters, captured/pending/failed KPIs, receipt links, sanitized webhook logs, and manual server-side `Reconcile` action synced against Razorpay Orders API.

---

## 3. Security Measures
- **No Secrets in Code or Frontend**: `RAZORPAY_KEY_SECRET` and `RAZORPAY_WEBHOOK_SECRET` remain strictly server-side via `python-decouple`; frontend receives only `RAZORPAY_KEY_ID` and `order_id`.
- **Zero Sensitive Card/UPI Storage**: Card numbers, CVVs, and UPI PINs are never processed or stored; webhook logs store sanitized metadata only.
- **Role & Organization Isolation**: Customer endpoints enforce `User.Role.CUSTOMER` + `customer=request_customer, organization=customer.organization`; Drivers (`403`) and Transport Managers (`403`) are excluded from payment execution/reconciliation; Staff monitor & reconcile enforce `FINANCE_ROLES` and `scope_queryset_to_org`.
- **Atomic Idempotency**: Database transactions + row locks (`select_for_update()`) prevent concurrent double captures, duplicate `gateway_payment_id` inserts, or overpayments exceeding outstanding balances.

---

## 4. Verification & Test Results

### Automated Django Checks & Test Suite (Post-Final Edit)
- `.\venv\Scripts\python.exe manage.py check`: `System check identified no issues (0 silenced).`
- `.\venv\Scripts\python.exe manage.py makemigrations --check --dry-run`: `No changes detected`
- `.\venv\Scripts\python.exe manage.py collectstatic --noinput`: `0 static files copied..., 138 unmodified` (`smart_tms_razorpay.js` collected prior)
- `git diff --check`: Exited `0`
- `.\venv\Scripts\python.exe manage.py test --verbosity=2`: **`Ran 30 tests in 62.606s — OK`** (0 failures, 0 skipped, including all 4 `RazorpayIntegrationTests` suites).
- Super Admin `/accounts/settings/` verified via `Client.force_login`: HTTP `200`, displays `"Razorpay Payment Gateway"` as `Configured`.

### Live Browser Verification (Chromium against `http://127.0.0.1:8017` on MySQL `smart_tms_db`)
- **Customer (`demo_cust_rel`)**:
  - Verified `/customer-portal/` displays `"Pay Outstanding Balances Online (Razorpay)"` (`Instant Checkout Active`) with `INV-DEMO-0003` and `BK-DEMO-0006` `Pay Now` buttons.
  - Verified `/customer-portal/bookings/6/` renders the booking payment card alongside `#customerTrackMap`.
  - Verified `/customer-portal/invoices/3/` (`INV-DEMO-0003`, `Rs.15945.00`) displays the Razorpay partial/full payment form with zero exposed secrets, and clicking **Pay Now with Razorpay** executed a real Test-Mode `POST /finance/razorpay/create-order/` returning **HTTP `200`** with Razorpay order `order_UAdGlgZJ9tQ7gZ` (`1594500` paise) and opened the live Razorpay Standard Checkout modal (`api.razorpay.com`).
- **Accountant (`demo_acc_apex`)**:
  - Verified `/finance/payments/` displays the **Razorpay Monitor** button.
  - Verified `/finance/razorpay/transactions/` renders Gateway/Webhook configuration status (`Configured` / `Webhook Secret Unset (Disabled)`), KPIs, filters, the created test order `order_UAdGlgZJ9tQ7gZ`, `Reconcile` action, and Webhook Audit Logs with 0 JS console errors and 0 local HTTP errors.

---

## 5. Remaining Configuration Requirements & Known Limitations
1. **Webhook Dashboard Setup for Live Callbacks**:
   - In Razorpay Dashboard -> **Webhooks**, create a webhook pointing to `https://<your-domain>/finance/razorpay/webhook/` subscribed to `payment.captured`, `payment.failed`, `order.paid`, and `payment.authorized`.
   - Copy the generated Webhook Secret into `.env` as `RAZORPAY_WEBHOOK_SECRET=<your_webhook_secret>`. Until configured on a publicly reachable URL (or tunnel), incoming webhooks return `503` by design rather than trusting unverified payloads, and Staff can use the **Reconcile** button in `/finance/razorpay/transactions/` to sync order states.
2. **Checkout Payment Method / Refund Scope**:
   - In headless Chromium verification, real Razorpay Test-Mode order creation and Checkout modal opening were exercised against Razorpay's API, while full signature verification, failure callbacks, idempotent webhook capture, and reconciliation were verified via Django tests using mocked SDK HTTP calls paired with real `razorpay.Utility` HMAC computation.
   - Refund model state (`GatewayStatus.REFUNDED` + webhook `refund.processed` sync) is prepared without claiming automated online refund initiation from the admin UI (customer refunds remain recorded as financial ledger entries).
