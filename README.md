# SK POS Care: backend

FastAPI service for support tickets, installations, quotations and reports. It serves the
website and the mobile app.

## Local setup

Python 3.12 is required (see `runtime.txt`).

```
python -m venv .venv
.venv\Scripts\activate            # macOS or Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env            # macOS or Linux: cp .env.example .env
uvicorn app.main:app --reload --port 8000
```

The API is at http://localhost:8000 and its documentation at http://localhost:8000/docs.
With the default settings it uses a SQLite file, `sk-pos-care.db`. Missing tables and columns
are added at startup.

**Before you start it locally:** if `.env` holds real Twilio or SMTP details, the app sends real
WhatsApp messages and emails. For local work, leave `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`,
`SMTP_USER` and `SMTP_PASSWORD` empty, and set `REMINDER_SCHEDULER_ENABLED=false` and
`INSTALL_REMINDER_SCHEDULER_ENABLED=false`.

## Environment variables

`.env.example` lists every variable with an explanation. The main ones:

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | SQLite file for local work, PostgreSQL in production |
| `APP_ENV` | `production` turns on the stricter startup checks |
| `JWT_SECRET` | Signs login tokens. At least 32 characters in production |
| `CORS_ORIGINS` | Website addresses allowed to call the API, separated by commas |
| `CUSTOMER_SIGN_URL_BASE` | Website address used in customer and field signing links |
| `STORAGE_BACKEND` | `local`, `s3` or `supabase`, for uploads, signatures and PDFs |
| `SMTP_*`, `SUPPORT_INBOX` | Outgoing email |
| `TWILIO_*` | WhatsApp messages |

## Tests

```
pip install pytest
pytest tests
```

Name the `tests` folder. Plain `pytest` also collects `scripts/test_s3_storage.py`, which needs
an extra package (`moto`). The report and sign-off tests use throwaway databases.

## Endpoints added by CR-001

Interactive documentation for every endpoint is at `/docs`.

| Endpoint | Who | What it does |
|---|---|---|
| `GET /api/v1/admin/reports/tickets/export` | Manager, Admin, Super Admin | Excel workbook of tickets created in the range |
| `GET /api/v1/admin/reports/installations/export` | Manager, Admin, Super Admin | Excel workbook of installations created in the range |
| `POST /api/v1/admin/tickets/{reference}/confirm-signoff` | Assigned engineer | Confirms a third-party ticket and closes it |

`sign-engineer` on tickets and installations is retired and returns 410.

### Excel reports

Both export endpoints need `date_from` and `date_to` (`YYYY-MM-DD`). These are IST calendar days,
both included, up to 366 days. The reply is an `.xlsx` file; `X-Report-Row-Count` holds the number
of rows on its main sheet.

- `app/services/report_exports.py` decides which rows and columns each workbook holds.
- `app/services/report_workbook.py` holds the shared parts: dates, labels, cell types and layout.
- Files are built in memory and never saved on the server.
- Each request writes one log line starting with `Report download:`.
