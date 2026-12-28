# Glixify WhatsApp Alert Notification Service

Sends Glixify's existing Very Low / Very High glucose alerts over WhatsApp, separately to the
patient, the patient's current doctor and current DHA, through Meta's WhatsApp Cloud API directly.
WhatsApp is a supplementary channel: it never replaces CGM alarms, the Glixify app or emergency care.

**Current state:** built and covered by automated tests. The Glixify Java backend sends each alert to
`POST /api/v1/glucose-alerts`; the payload fields are awaiting the Java team's confirmation. Sending to
WhatsApp is switched off (dry run). See [Status](#status) for exactly what is implemented, tested and pending.

---

## What runs

| Process | Command | Job |
| --- | --- | --- |
| API | `uvicorn app.main:app --port 8000` | Alert intake from the Glixify backend (`POST /api/v1/glucose-alerts`), Meta webhooks (`/webhooks/whatsapp`), `/health`, `/ops/summary` |
| Notification worker | `python -m app.workers.notification_worker` | Re-checks each job, sends (or dry-runs), records the result |
| Campaign worker | `python -m app.workers.campaign_worker` | Sends (or dry-runs) approved marketing campaigns; only needed for [campaigns](#campaigns) |

- The Glixify backend has already detected and classified each alert. The service never polls for alerts
  and never recalculates glucose thresholds.

- Glixify MySQL is read with a read-only user, and every connection is also switched to read-only mode.
  The service never writes to Glixify.
- The service's own records (received alerts, jobs, statuses, opt-outs, audit trail) live in their own schema,
  `whatsapp_notify`, inside Glixify's existing PostgreSQL database. The service never reads or writes any
  other schema there, and its migration history is kept inside its own schema. No separate service database
  or PostgreSQL instance is needed.

## Project layout

```
glixify-whatsapp-notifications/
├── app/
│   ├── main.py                    FastAPI app (alert intake, webhooks, health, operations)
│   ├── config.py                  settings from environment / .env
│   ├── database.py                service schema in PostgreSQL + read-only Glixify MySQL connections
│   ├── domain.py                  job states, skip reasons, roles
│   ├── models.py                  the service's own tables
│   ├── wiring.py                  builds services from settings
│   ├── integrations/
│   │   ├── alert_source.py        the alert as received from the Glixify backend
│   │   ├── meta_templates.py      approved Marketing templates, read from Meta
│   │   ├── user_directory.py      read-only queries: users and offer consent for campaigns
│   │   ├── glixify_directory.py   read-only queries: people, care team, consent
│   │   └── whatsapp_client.py     Meta Cloud API client
│   ├── services/                  alert processor, recipients/consent, sender, webhook statuses, templates, phone, audit
│   ├── workers/                   notification_worker.py, runner.py
│   └── api/                       alerts.py (alert intake), webhooks.py, ops.py
├── migrations/                    Alembic (0001 alerts, 0002 campaigns)
├── tests/                         212 automated tests
├── .env.example                   all settings, with placeholders only
├── templates.example.json         template mapping, to fill after Meta approval
├── requirements.txt, requirements-dev.txt
├── Dockerfile, docker-compose.yml
└── alembic.ini
```

---

## Windows setup (PowerShell)

### 1. Install prerequisites

- **Python 3.11 or newer** from python.org (tested on 3.13). Tick "Add python.exe to PATH".
- **PostgreSQL 16** from the EnterpriseDB installer. Note the password you set for the `postgres` user.
  `psql` is in `C:\Program Files\PostgreSQL\16\bin\` if it is not on your PATH.

### 2. Create a virtual environment and install dependencies

```powershell
cd glixify-whatsapp-notifications
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
```

If PowerShell blocks `Activate.ps1`, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.
In Command Prompt, activate with `.venv\Scripts\activate.bat`.

### 3. Prepare your local PostgreSQL

The service needs no database of its own. Locally, it uses a schema inside an existing **local,
non-production** database: your local copy of Glixify's PostgreSQL database if you have one, otherwise
the default `postgres` database that every installation has.

```powershell
# The service schema, inside an existing LOCAL non-production database:
psql -U postgres -d YOUR_LOCAL_DATABASE -c "CREATE SCHEMA whatsapp_notify;"

# Two separate throwaway databases for the automated tests:
psql -U postgres -c "CREATE DATABASE wa_test;"             # automated tests only
psql -U postgres -c "CREATE DATABASE wa_migrate_test;"     # migration test only
# Mark ONLY the two test databases as disposable (the tests refuse any database without this mark):
psql -U postgres -c "COMMENT ON DATABASE wa_test IS 'glixify-whatsapp-disposable-test-db';"
psql -U postgres -c "COMMENT ON DATABASE wa_migrate_test IS 'glixify-whatsapp-disposable-test-db';"
```

Never put the disposable mark on any other database. Never create the schema in Glixify's QA or production
databases yourself: see [Deployment](#deployment-to-qa-and-production).

### 4. Configure

```powershell
Copy-Item .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(32))"   # paste the output as PHONE_HASH_KEY
notepad .env
```

Set at least:

- `DATABASE_URL=postgresql+psycopg://postgres:YOUR_PASSWORD@localhost:5432/YOUR_LOCAL_DATABASE`
  (the database that holds the `whatsapp_notify` schema; do not add `options` to the URL)
- `DATABASE_SCHEMA=whatsapp_notify` (the default; `public` is refused)
- `PHONE_HASH_KEY=<the generated value>`
- `GLIXIFY_MYSQL_URL=mysql+pymysql://READONLY_USER:PASSWORD@QA_HOST:3306/QA_DATABASE_NAME`
  (alert intake and the notification worker need it to find recipients and re-check them)
- `ALERT_API_KEY=<a second generated value>` (the key the Glixify backend sends; empty = intake disabled)

Leave `WHATSAPP_SENDING_ENABLED=false`. Leave the approval-dependent settings empty until they are approved:
an empty value means "not set", never a default.

### 5. Run the database migration

```powershell
alembic upgrade head
```

This creates the service's nine tables, and its own `alembic_version`, inside `whatsapp_notify` only.
It stops with a message if that schema does not exist; it never creates it. Tables in other schemas,
including any `alembic_version` of Glixify's own, are never read or changed. To undo it, run
`alembic downgrade base` (this removes only the service's tables).

To see the SQL without running it (for example for a database administrator to review), run
`alembic upgrade head --sql`.

### 6. Run the automated tests

The tests drop and recreate tables, so they only run against a database that meets **all** of these:

- its URL is given explicitly (there is no default);
- its name contains `test`;
- it carries the disposable mark from step 3;
- it holds no tables other than this service's own, in any schema.

Otherwise they stop before changing anything. The tests create the `whatsapp_notify` schema inside these
two test databases themselves, so they exercise the same schema set-up as the application.

```powershell
$env:TEST_DATABASE_URL = "postgresql+psycopg://postgres:YOUR_PASSWORD@localhost:5432/wa_test"
$env:TEST_MIGRATION_DATABASE_URL = "postgresql+psycopg://postgres:YOUR_PASSWORD@localhost:5432/wa_migrate_test"
python -m pytest
```

Expected result: `212 passed`. Glixify and Meta are replaced by stand-ins inside the tests, so no
network access or credentials are needed.

In Command Prompt, use `set TEST_DATABASE_URL=...` instead of `$env:...`.

### 7. Run the application

Each process runs in its own terminal, with the virtual environment activated.

```powershell
uvicorn app.main:app --port 8000           # then open http://localhost:8000/health
python -m app.workers.notification_worker  # dry run: processes jobs without calling Meta
```

**Alert intake answers `503` until it is ready.** It needs `ALERT_API_KEY`, `GLIXIFY_MYSQL_URL` and the
approval-dependent settings `ELIGIBLE_ALERT_LEVELS`, `ALERT_MAX_AGE_MINUTES` and `REPEAT_COOLDOWN_MINUTES`.
The API logs what is missing at start-up, and `GET /ops/summary` lists it under `alert_intake`.

### Docker (optional)

Compose starts only the service's processes; it does not start a database. `DATABASE_URL` in `.env`
points at the existing PostgreSQL. Migrations never run on `up`: run them deliberately with
`docker compose --profile migrate run --rm migrate`, then `docker compose up --build`.
The Docker files have not been built or run in testing.

---

## Deployment to QA and production

The service's tables go into Glixify's existing PostgreSQL database, in their own schema. Nothing is created
there without approval from the Glixify database administrator, who runs the one-time set-up below.
The automated tests never run in QA or production; their databases exist only on developer machines.

**One-time set-up by the database administrator** (per environment; names are suggestions):

```sql
CREATE ROLE glixify_wa_app LOGIN;            -- then: \password glixify_wa_app
GRANT CONNECT ON DATABASE <glixify_postgres_database> TO glixify_wa_app;
CREATE SCHEMA whatsapp_notify AUTHORIZATION glixify_wa_app;
```

**Minimum permissions**

| Login | Needs | Must not have |
| --- | --- | --- |
| Service login on Glixify PostgreSQL (`glixify_wa_app`) | `CONNECT` on the database; ownership of schema `whatsapp_notify` only (creates its tables during migration, then reads and writes them) | Any privilege on other schemas or on Glixify's tables; superuser |
| Read-only login on Glixify MySQL | `SELECT` on `users`, `patients_doctors_mapping`, `consent_master` | Any `INSERT`, `UPDATE`, `DELETE` or schema privilege |

- The service never deletes rows at run time; it only selects, inserts and updates its own tables.
- On PostgreSQL 14 or older, every login can create tables in `public` unless the administrator has revoked
  that from `PUBLIC`. The service never does (its connections only see `whatsapp_notify`), but the
  administrator may want to revoke it anyway.
- Run the migration as a deliberate deployment step, not automatically: `alembic upgrade head`, after the
  administrator has reviewed the SQL from `alembic upgrade head --sql`.

---

## QA sending safety: test-recipient allowlist

`WHATSAPP_RESTRICT_TO_TEST_RECIPIENTS=true` is the default. While it is on, only numbers listed in
`WHATSAPP_TEST_RECIPIENTS` (comma-separated, e.g. `+91XXXXXXXXXX`) can receive messages. An empty
list means nobody can, and any other recipient is skipped with reason `NOT_A_TEST_RECIPIENT`.

- The list is checked when a job is created and again just before sending.
- An invalid number in the list stops the worker at start-up.
- Set it to `false` only for approved production use.

## Workers, leases and concurrency

The intended set-up is **one API process and one notification worker**. No extra framework is used.

- **Leases:** a job being worked on carries a lease (`JOB_LEASE_SECONDS`, default 120). The lease must be
  more than twice `WHATSAPP_HTTP_TIMEOUT_SECONDS`, or the worker refuses to start.
- **Expired leases** are only found after a crash or restart. Recovery then puts the job back in the queue
  if Meta was not yet called, or marks it `UNKNOWN` if it was. `UNKNOWN` jobs are never resent.
- **Row locks:** while a job is being checked or its result recorded, its row is locked. Recovery skips
  locked rows, so a job still being worked on is never reset even if its lease has run out.
- **Late send results:** if a Meta webhook (sent, delivered, read or failed) arrives before the HTTP result
  of the send call, the webhook wins. A later timeout or error does not change the status and does not
  schedule a retry.
- **Alert intake** can run in several API processes: the unique alert ID makes concurrent submissions of the
  same alert create one set of jobs.
- **Rate limit:** the send rate limit (`WHATSAPP_MAX_SENDS_PER_SECOND`) applies per worker process.

## Status

### Implemented and covered by automated tests (212 tests, all passing)

| Area | What the tests prove |
| --- | --- |
| Alert intake API | Key required (checked before the body); invalid requests (missing fields, wrong types, no time-zone offset, future time) rejected with nothing stored; `202` only after the alert and its jobs are committed; `503` and nothing stored when settings are missing or a database fails, then a retry with the same ID succeeds |
| Identical and conflicting resubmissions | Same ID and details returns `200 duplicate` (the same moment in another time-zone offset counts as identical); same ID with different details returns `409` naming the fields, keeps the first submission, counts the conflict and shows it in `/ops/summary` |
| Alert eligibility | Only levels in `ELIGIBLE_ALERT_LEVELS`; blank levels skipped; alerts older than `ALERT_MAX_AGE_MINUTES` recorded but not sent |
| Duplicate prevention | Resubmitted, out-of-order and concurrently submitted alerts create one set of jobs; concurrent workers never take the same job; repeated webhooks are stored once |
| Recipients | Patient, current doctor and current DHA resolved independently; missing doctor or DHA, inactive users, invalid and shared numbers, and reassignment are each skipped with a recorded reason |
| Consent | Missing, withdrawn or unconfigured WhatsApp consent, and missing patient disclosure consent, prevent sending. This is checked when the job is created and again just before sending |
| Opt-out | A STOP reply blocks later messages to that number |
| Repeat cooldown | Repeat alerts inside `REPEAT_COOLDOWN_MINUTES` are skipped |
| Dry run | With sending off, jobs end as `DRY_RUN` and Meta is never called. `DRY_RUN` jobs are never sent later, even after sending is enabled |
| Sending (mocked Meta) | Success; temporary errors retried with backoff and jitter; permanent errors fail; invalid token pauses sending; retry limit; expiry |
| Unknown outcomes | A timeout after sending becomes `UNKNOWN` and is never resent automatically; a worker that stops after submitting leaves the job `UNKNOWN`; a later Meta webhook carrying the job ID resolves it |
| Webhooks | Subscription check; HMAC-SHA256 signature on the raw body; other accounts and numbers ignored; statuses only move forward; failure never overrides delivery; unmatched events stored without phone numbers |
| Read-only Glixify access | Every Glixify query is a SELECT; every Glixify connection is switched to read-only |
| Migration | `alembic upgrade head` matches the models exactly; `downgrade base` removes everything |
| Schema isolation | In a database that already has other tables and its own `alembic_version`, migrations create and remove only the service's tables in `whatsapp_notify`; autogenerate proposes no change to tables the service does not own; migrations refuse to run if the schema does not exist |
| Settings | `.env.example` loads; empty values are treated as not set; an empty required secret is rejected; `DATABASE_SCHEMA` refuses `public`, system schemas and invalid names |
| Windows time zones | `Asia/Kolkata` resolves with no system time-zone data (supplied by `tzdata`) |
| Send result vs webhook | A timeout, error or late "accepted" never overrides a sent/delivered/read/failed webhook, and no retry is scheduled |
| Leases | A job whose lease expired while it is still being checked is not reset by recovery |
| Test-recipient allowlist | Empty list blocks everyone; only listed numbers are sent to; removal before sending blocks the send |
| Test-database guard | Missing URL, non-test name, unmarked database and foreign tables are each refused |

### Implemented but not yet tested against real systems

- The five Glixify MySQL queries (people, care team, consent) use the table and column names verified in
  QA, but have not yet been run against a copy of the QA database.
- Alert intake has been called over HTTP against a real migrated schema, but not yet by the Glixify Java backend.
- The Meta Cloud API client and webhook handling are tested only against mocked Meta responses.
- The Docker image and Compose file have not been built.

### Pending integration work

| Item | Waits on |
| --- | --- |
| Confirmation of the intake payload (alert ID, classification values, alert time and time zone, unit) and of the Java retry behaviour | Glixify Java team (see the alert intake API spec) |
| Local end-to-end dry run against restored copies of the Glixify databases | The database backups |
| Real sending to Meta test recipients | Meta credentials, approved templates, webhook URL |
| Values for `ELIGIBLE_ALERT_LEVELS`, `ALERT_MAX_AGE_MINUTES`, `REPEAT_COOLDOWN_MINUTES` | Clinical approval |
| Values for `WHATSAPP_CONSENT_TYPE`, `PATIENT_DISCLOSURE_CONSENT_TYPE` (consent collected in the app) | Legal approval and a Glixify app change |
| How a WhatsApp STOP reply reaches Glixify's `consent_master` | Decision by the Glixify team |
| `whatsapp_notify` schema and service login in Glixify's QA and production PostgreSQL; read-only MySQL logins | Approval and set-up by the Glixify database administrator |

---

## Campaigns

Offers sent to selected patients with a Marketing template that Meta has approved.
API: `/api/v1/campaigns` (listed at `/docs`).

**Set-up** (in `.env`):

1. `CAMPAIGN_OPERATORS=<admin id>:CREATOR:<key>,<another admin id>:APPROVER:<another key>`. Create each key with
   `python -c "import secrets; print(secrets.token_urlsafe(32))"` and give it only to that person.
2. `MARKETING_CONSENT_TYPE=WHATSAPP_MARKETING` (the row must exist in Glixify's `consent_type_master`, and the
   Glixify app must collect the consent in `consent_master`).
3. Set `META_GRAPH_API_VERSION`, `WHATSAPP_ACCESS_TOKEN` and `WHATSAPP_BUSINESS_ACCOUNT_ID`: templates are then read
   from Meta. `GET /api/v1/campaign-options` lists the usable ones (approved, Marketing, with a "Stop offers" button)
   and why any other Marketing template cannot be used. A newly approved template appears within a minute.
   Without these settings, `campaign_templates.json` is used (copy `campaign_templates.example.json`).
4. Run `alembic upgrade head`, restart the API, and start `python -m app.workers.campaign_worker` (one copy).

**Flow:** create a draft, check who would receive it, send a test, have a *different* person approve it, then start or
schedule it. It can be paused, resumed or cancelled. Any edit removes the approval.

**Rules**

- Only active patients with marketing consent receive offers. This is checked when the campaign starts and again
  before each message. The reason for every skipped person is in the report.
- The "Stop offers" button, a typed `STOP OFFERS`, WhatsApp's own offers setting and Meta error 131050 stop offers
  only. A typed `STOP` or `UNSUBSCRIBE` still stops **every** message, glucose alerts included.
- WhatsApp's "resume offers" setting is not applied automatically: the opt-out recorded here stays.
- Campaigns wait while any glucose alert is due to be sent.
- A message whose outcome is unknown is never sent again. Errors that would affect everyone (template paused, payment
  problem, spam limit) pause the campaign.
- `WHATSAPP_SENDING_ENABLED` and `WHATSAPP_RESTRICT_TO_TEST_RECIPIENTS` apply to alerts and campaigns together.
  While restricted, everyone outside `WHATSAPP_TEST_RECIPIENTS` is skipped, in dry run too.
- A campaign completed in dry run is not sent later; create it again. Finish or cancel dry-run campaigns before
  enabling sending, because messages still waiting would then be sent for real.
- Users cannot be filtered by health data. Coupon codes are not checked against Glixify's `coupon_master`.

The nullable columns `processed_alerts.alert_threshold` and `whatsapp_notifications.meta_message_status` exist for the
alert flow but are not filled yet.

## Behaviour worth knowing

- **What `UNKNOWN` means:** Meta was called but no answer arrived. These jobs are never resent automatically.
  `GET /ops/summary` lists them for a person to review.
- **Dry run and the cooldown:** dry-run jobs count toward the repeat cooldown. Right after sending is enabled,
  a repeat alert inside the cooldown of a dry-run job is skipped, exactly as it would be with live sends.
- **What is never stored:** phone numbers (only the last four digits, plus keyed hashes for opt-outs) and
  message text.
- **No real data in this project:** test data is synthetic (fictitious users and numbers that are never
  contacted), and `.env.example` contains placeholders only.

## Operations

`GET /ops/summary` with header `X-Ops-Key: <OPS_API_KEY>` shows:

- jobs by status and the oldest due job
- failures in the last 24 hours, by Meta error code
- `UNKNOWN` jobs needing review
- missing settings, and how many alert IDs were resubmitted with different details

The endpoint is disabled while `OPS_API_KEY` is empty.