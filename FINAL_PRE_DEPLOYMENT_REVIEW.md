# Smart-TMS – Final Pre-Deployment Security & Git Review

**Review Date:** 2026-12-14  
**Repository Branch:** `main` (ahead of `origin/main` only via local uncommitted/staged changes; no commits or pushes performed)  
**Review Verdict:** **APPROVED FOR COMMIT & DEPLOYMENT** (with documented Git history & Cloudinary console notes below)

---

## 1. Git Security Audit

| Check | Status | Details |
|---|---|---|
| `DEMO_CREDENTIALS.local.md` untracked in HEAD | **PASS** | `git rm --cached DEMO_CREDENTIALS.local.md` staged its removal from Git index while keeping the local file intact on disk (`Test-Path` = `True`). |
| `.gitignore` protection | **PASS** | `.env`, `DEMO_CREDENTIALS.local.md`, `db.sqlite3`, `media/`, `staticfiles/`, `venv/`, and `myenv/` are present in `.gitignore` and untracked. |
| Tracked secrets / dumps check | **PASS** | `git ls-files` contains no `.env`, `.sql`, `.sqlite3`, `.pem`, or `.key` files (only `.env.example` template placeholders). |
| Git history check (`40c2db2`) | **RISK (MITIGATED)** | `git log --all --stat -- DEMO_CREDENTIALS.local.md` confirms commit `40c2db2` (*"Demo Credentials"*, 25 insertions) previously pushed local demo credentials to `origin/main`. Removing from HEAD prevents future exposure, and **no local passwords will be reused** in the hosted environment (fresh Super Admin + fresh opt-in hosted demo password). |
| Diff whitespace & syntax (`git diff --check`) | **PASS** | Exited `0` with no whitespace/conflict markers (only standard Windows LF/CRLF checkout notices on 4 edited template files). |

---

## 2. Cloudinary & Media Access Security Audit

| Check | Status | Details |
|---|---|---|
| Public vs. Private path classification | **PASS** | `config/storage.py` uses fail-closed `is_private_media_path()`: only `website/`, `organizations/logos/`, `vehicles/images/`, `profiles/`, and `drivers/photos/` upload with `type="upload"`. All other paths (driver Aadhaar/licences, vehicle RC/insurance/PUC/fitness/permit, invoice e-way bills, fuel/expense/maintenance receipts, trip delivery proofs & signatures) upload with `type="authenticated"`. |
| No private `.url` leaks in templates | **PASS** | Inspected all `.url` occurrences across all `*.html` templates: zero private fields call `.url`. All private documents and delivery proofs/signatures route through `/secure-media/<resource>/<pk>/<field>/` (`config/media_views.py`). |
| Expiring signed URLs | **PASS** | `get_signed_private_media_url()` uses `cloudinary.utils.private_download_url(..., type="authenticated", expires_at=now+120)`. In addition, `SmartTMSCloudinaryStorage.url()` also delegates private paths to `get_signed_private_media_url(..., expires_seconds=120)` so even Django Admin widgets never emit non-expiring or direct public URLs for private files. |
| PDF & raw file delivery | **PASS** | `build_cloudinary_public_id_and_format()` maps `.pdf` and non-image documents to `resource_type="raw"` (retaining `.pdf` inside `public_id` with `format=""`) and images to `resource_type="image"`. |
| Cross-organization IDOR prevention | **PASS** | Tested in `DeploymentStorageAndMediaSecurityTests`: cross-org admin requests to `/secure-media/vehicle/<pk>/rc_document/` return `404`. |
| Customer & Driver ownership isolation | **PASS** | Tested in `DeploymentStorageAndMediaSecurityTests`: anonymous requests redirect (`302`), customers receive `403` on driver/vehicle docs and `404` on other customers' trip proofs, drivers receive `200` on their own docs/trip proofs and `404`/`403` on other drivers' or vehicle docs. |

**Important Cloudinary Console Requirement:** On Cloudinary Free accounts, PDF/ZIP delivery is disabled by default. Before Phase 10 verification, enable **Settings → Security → Allow delivery of PDF and ZIP files** in the Cloudinary Console.

---

## 3. Super Admin Creation & Pre-Run Hook Audit

Inspected `clevercloud/pre-run.sh` (verified UNIX `LF` line endings: `CRLF` = `False`):

- **Idempotency & Password Preservation:** Checks `if not User.objects.filter(username=uname).exists(): call_command('createsuperuser', interactive=False)`. Repeated deployments **never** reset an existing Super Admin's password and **never** create duplicate Super Admin accounts.
- **No Automatic Demo Seeding:** `clevercloud/pre-run.sh` runs only `migrate --noinput`, `collectstatic --noinput`, `seed_website_content` (idempotent public website defaults), and optional Super Admin initialization. It **never** calls `seed_demo_data` or `seed_hosted_portfolio_demo`.
- **Recommendation:** Once the initial Super Admin is created on first deploy, remove `DJANGO_SUPERUSER_PASSWORD` from Clever Cloud environment variables.

---

## 4. Database Safety Audit

| Check | Status | Details |
|---|---|---|
| Existing migrations preserved | **PASS** | `git diff` confirms zero migration files were modified or deleted; `manage.py makemigrations --check --dry-run` reports `No changes detected`. |
| Local MySQL untouched | **PASS** | Local MySQL `8.4.13` record counts verified unchanged (`21` users, `3` organizations, `10` bookings, `7` trips). |
| Hosted demo seeder safeguards | **PASS** | `accounts/management/commands/seed_demo_data.py` retains `_verify_local_dev_db()` untouched. The separate `seed_hosted_portfolio_demo` command requires `--confirm-hosted-demo` and a `>=10`-character password (`--password` or `HOSTED_DEMO_PASSWORD`), never writes credential files, and only touches `DEMO-APEX` / `DEMO-ZENITH` records. |

---

## 5. Deployment Configuration Audit

- **Clever Cloud Env Mapping:** `config/settings.py` automatically switches to `MYSQL_ADDON_DB`, `MYSQL_ADDON_USER`, `MYSQL_ADDON_PASSWORD`, `MYSQL_ADDON_HOST`, `MYSQL_ADDON_PORT` when `MYSQL_ADDON_HOST` and `MYSQL_ADDON_DB` are present, while preserving local `.env` (`DB_*`) unchanged.
- **Gunicorn Startup:** `gunicorn==27.0.1` is pinned in `requirements.txt`; Clever Cloud `pip` mode binds Gunicorn automatically via `CC_PYTHON_MODULE=config.wsgi:application` and `CC_PYTHON_VERSION=3.12`.
- **WhiteNoise Static Files:** `whitenoise==6.12.0` + `WhiteNoiseMiddleware` (immediately after `SecurityMiddleware`) + `STORAGES["staticfiles"]` using `CompressedStaticFilesStorage` when `DEBUG=False` (`STATIC_URL='/static/'`).
- **HTTPS, Proxy & CSRF:** Configures `SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')`, `USE_X_FORWARDED_HOST`, `CSRF_TRUSTED_ORIGINS`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SESSION_COOKIE_HTTPONLY`, `SECURE_CONTENT_TYPE_NOSNIFF`, `SECURE_SSL_REDIRECT`, and `SECURE_HSTS_SECONDS=3600` when `DEBUG=False`.
- **Cloudinary Storage:** `STORAGES["default"]` activates `config.storage.SmartTMSCloudinaryStorage` automatically when `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, and `CLOUDINARY_API_SECRET` are set.

---

## 6. Final Verification Command Results (Post-Final Edit)

| Command | Result |
|---|---|
| `python manage.py check` | **PASS** — `System check identified no issues (0 silenced).` |
| `python manage.py check --deploy` (`DEBUG=False`, 60+ char test `SECRET_KEY`, `ALLOWED_HOSTS=example.cleverapps.io`) | **PASS** — `0` errors; only optional `security.W005` (`SECURE_HSTS_INCLUDE_SUBDOMAINS`) and `security.W021` (`SECURE_HSTS_PRELOAD`), intentionally `False` for `*.cleverapps.io`. |
| `python manage.py makemigrations --check --dry-run` | **PASS** — `No changes detected` |
| `python manage.py collectstatic --noinput --dry-run` (`DEBUG=False`) | **PASS** — `16 static files copied..., 127 unmodified.` |
| `git diff --check` | **PASS** — Exit code `0` (no whitespace or conflict-marker errors). |
| `python manage.py test --verbosity=2` | **PASS** — `Ran 57 tests in 133.865s` — **`OK` (57/57 passed)**. |

---

## 7. Residual Risks & Notes

1. **GitHub Commit History (`40c2db2`):** Old local demo credentials remain in historical commit `40c2db2` on `origin/main` unless history is rewritten. **Mitigation:** Never reuse those credentials in any live/hosted environment; optionally rewrite history later only if you want `40c2db2` purged from GitHub.
2. **Clever Cloud Trial & MySQL DEV Limits:** Clever Cloud Nano (512 MB) consumes free trial credits per second until exhausted; MySQL DEV (€0) is capped at 256 MB storage with no automated backups or SLA.
3. **Final Pre-Commit File List:** Note that this report (`FINAL_PRE_DEPLOYMENT_REVIEW.md`) is currently untracked in the repository root; let me know whether to include it in the commit or keep it local/gitignored before pushing.
