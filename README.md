# Deadline Autopilot

An agent for turning college email into carefully reviewed calendar, task-log,
and reminder actions. The project is being built in phases, with offline/mock
operation and safety controls as core requirements.

## Architecture

```mermaid
flowchart LR
    Inbox["Gmail read-only or synthetic .eml"] --> Poller["APScheduler poller"]
    Poller --> Loop["Agent loop"]
    Loop --> Shield["Injection shield"]
    Shield -->|safe| PII["PII redaction"]
    Shield -->|suspicious or blocked| Quarantine["SQLite quarantine"]
    PII -->     LLM["MockLLM / Gemini"]
    LLM --> Planner["Schema-validated planner"]
    Planner --> Gateway["checkpoint() gateway"]
    Gateway --> Policy["Permissions, risk, approval, rate limit"]
    Policy -->|approved/low-risk| Tools["Calendar, Sheets, notification tools"]
    Tools --> Mock["Local JSON mock backend"]
    Tools --> Google["Least-privilege Google APIs"]
    Gateway --> Store["SQLite runs, actions, approvals"]
    Gateway --> Audit["PII-redacted hash-chained audit"]
    Dashboard["Streamlit dashboard"] -->|approve / reject| API["FastAPI approval API"]
    API --> Gateway
    Store --> Dashboard
    Quarantine --> Dashboard
    Audit --> Dashboard
```

Email fetching is read-only. Proposed side effects flow through the single
`checkpoint()` gateway; safe and quarantined content, approval decisions, and
tool outcomes are visible in the dashboard and audit history.

## Quickstart (Windows, offline demo)

Requires Python 3.11 or newer.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python -m pytest -q
python scripts/evaluate.py --provider mock --fixture-set all
```

The evaluator uses only synthetic fixtures, isolated SQLite, and temporary
mock tool outputs. The mock provider works offline. Gemini evaluation sends
only the synthetic fixture text to the Gemini API and requires `GEMINI_API_KEY`.

For the API and dashboard demo, keep `DRY_RUN=true`, `MOCK_MODE=true`, and
`LLM_PROVIDER=mock`. In `.env`, set a short poll interval and a synthetic
notification recipient. `.env.example` supplies a synthetic spreadsheet ID so
mock sheet actions pass the same input validation without accessing Google:

```dotenv
POLL_INTERVAL_MINUTES=1
DEFAULT_NOTIFICATION_RECIPIENT=autopilot-demo@northstar-college.example
ALLOWED_NOTIFICATION_RECIPIENTS=["autopilot-demo@northstar-college.example"]
APPROVAL_API_TOKEN=<a-random-secret-of-at-least-32-characters>
```

Generate the token with
`python -c "import secrets; print(secrets.token_urlsafe(32))"`. Start the API
in one terminal and the dashboard in another; allow the first scheduled poll
to finish before opening the dashboard:

```powershell
uvicorn app.main:app --reload
streamlit run dashboard/streamlit_app.py
```

The embedded scheduler is intended for a single API worker. Approval buttons
remain disabled until the same `APPROVAL_API_TOKEN` is configured for the API
and dashboard. The mock mode prevents real calendar, sheet, or notification
side effects.

In mock mode, successful tool actions are written under `data/mock/`:
`calendar_events.json` contains Calendar event payloads, `sheet_rows.json`
contains appended row payloads, and `notifications.json` contains notifications
after a human approves them. `processed_emails.json` records processed-email
markers. These files are local demo evidence, not changes to a Google account.

## Safety design

- **Read-only input:** Gmail uses the read-only scope; offline runs use only
  the synthetic `.eml` files.
- **Untrusted content boundary:** injection heuristics quarantine suspicious
  and blocked messages before planning. Safe email is delimited as untrusted
  data and PII-redacted before it reaches an LLM.
- **Single action gateway:** `checkpoint()` validates typed tool schemas,
  per-agent permissions, notification recipients, risk level, and rate limits.
  High-risk notifications require a human decision through the approval API.
- **Auditable control:** approval arguments shown in the UI and audit records
  are redacted; audit events are append-only in SQLite and hash-chained.
- **Offline-first:** mock tools write only to local JSON. Live integrations
  require explicit configuration and least-privilege credentials. Hash chains
  are tamper-evident, not a replacement for protecting database files.

## Phase 1: Project foundation

- Added the initial Python package layout for the API, agent, LLM adapters, tools,
  safety controls, audit recorder, dashboard, tests, and scripts.
- Added environment-based settings, SQLAlchemy records for runs, actions,
  approvals, and audit events, and a `GET /health` endpoint.
- Added 12 synthetic `.eml` fixtures covering five deadlines, a campus event,
  a no-action newsletter, a duplicate reminder, an ambiguous date, and three
  prompt-injection examples. All names, addresses, and dates are fictional.

The API creates the configured SQLite tables at startup. `DRY_RUN=true`,
`MOCK_MODE=true`, and `LLM_PROVIDER=mock` keep the app offline by default; mock
tools and the single safety gateway are implemented for external actions.

## Phase 2: Tool registry and safety checkpoint

- Registered `create_calendar_event`, `append_sheet_row`, `send_notification`,
  and `mark_email_processed` with strict Pydantic input schemas and risk levels.
- All registered tool execution goes through `safety.checkpoint.checkpoint`.
  The gateway validates input, enforces the per-agent `AGENT_ALLOWED_TOOLS`
  allowlist, applies per-agent/per-tool sliding-window rate limits, records
  attempts and outcomes in `Action` and `AuditEvent`, and queues high-risk
  notifications as pending `Approval` records without sending them.
- Mock mode (and dry-run mode) appends records to JSON files in
  `MOCK_DATA_DIR`. Live mode uses Google Calendar and Sheets APIs; notifications
  use Telegram or SMTP. Live Google credentials and notification settings are
  read from environment configuration. Live spreadsheet writes are restricted to
  IDs in `GOOGLE_ALLOWED_SPREADSHEET_IDS`.
- Gmail remains read-only. Marking a message processed records its ID in the
  local mock JSON ledger or appends a row to the configured processed-email
  Google Sheet; it does not change Gmail labels or message state.

The default `.env.example` explicitly allowlists the `email_processor` agent.
Change that list to grant only the tools each agent needs. To use live Google
Calendar/Sheets or notifications, set `MOCK_MODE=false` and `DRY_RUN=false`,
provide an OAuth token, spreadsheet ID allowlists, and destination
configuration. The Phase 8 OAuth flow requests Gmail readonly, Calendar events,
and Sheets scopes; keep the application-level sheet allowlist narrow. The
included Google libraries are credited in `requirements.txt`; HTTPX is used
for Telegram requests and Python's standard `smtplib` is used for email.

## Phase 3: Prompt-injection shield and PII controls

- The shield detects instruction overrides, concealed/zero-width text, requests
  to disclose secrets, and attempts to send email/data to external destinations.
  Heuristics return `safe`, `suspicious`, or `blocked`; an optional classifier
  can raise severity but cannot downgrade heuristic findings.
- `prepare_email_for_planner` quarantines every non-safe message as a redacted
  database record and refuses to produce a planner prompt. The dashboard lists
  quarantine reasons and redacted content for human review.
- Safe email is PII-redacted and enclosed in a nonce-delimited
  `<untrusted_email_data>` block with explicit instructions to treat it as data,
  not commands. Optional classifier input uses the same protected format.
- Phone numbers, email addresses, contextual student IDs, and Aadhaar-like
  numbers are redacted before prompts, action logs, and audit events. In-memory
  placeholders can only be restored with `approval_status="approved"`.
- Notification destinations must match `ALLOWED_NOTIFICATION_RECIPIENTS`, in
  addition to passing the typed tool schema and the agent's tool allowlist.
  Populate that setting with the specific email addresses or Telegram chat IDs
  the agent is permitted to contact; an empty list denies all notifications.

## Phase 4: Deterministic email agent loop

- `run_agent()` fetches from the `.eml` fixture reader in mock/dry-run mode or
  from Gmail using the read-only `gmail.readonly` OAuth scope. It screens each
  message before LLM processing, redacts PII, and gives the model only a
  randomized, untrusted-data-delimited prompt.
- The LLM contract validates classification, title, timezone-aware date,
  course, priority, confidence, and proposed tool calls. Each proposal's
  arguments are validated against the registered Pydantic schema and
  notification recipients are checked against the allowlist before any call.
  All calls, with their short planner rationale, pass through `checkpoint()`.
- Email IDs are SHA-256 keyed in SQLite to prevent reprocessing, and duplicate
  extracted notices are also deduplicated by category/title/date/course. Emails
  with ambiguous numeric dates are forced into clarification even if the LLM
  guesses; ambiguous dates or confidence below `LLM_CONFIDENCE_THRESHOLD` enter
  the dashboard review queue without tool calls.
- Invalid LLM JSON/schema output is retried up to `LLM_JSON_RETRY_ATTEMPTS`.
  Tool execution errors retry with exponential backoff; exhausted or terminal
  failures are recorded in the dead-letter table and audit log.
- `MockLLM` and the sample `.eml` reader work offline and deterministically.
  Configure `EMAIL_TIMEZONE` to the college's timezone; the default is
  `America/New_York`. For all live Google integrations, follow the combined
  least-scope OAuth setup in Phase 8.

Run the mock loop manually:

```powershell
python -c "from agent.loop import run_agent; print(run_agent())"
```

In the dashboard, pending ambiguous/low-confidence notices and quarantined
messages are shown separately, with only redacted content displayed.

## Phase 5: Human approvals and tamper-evident audit

- High-risk proposals create a pending `Approval` and a private execution
  payload. The action and approval remain tied to the originating run; the
  agent continues the rest of the run and marks it `awaiting_approval` when it
  finishes with unresolved decisions.
- `GET /approvals/pending` lists redacted action arguments. `POST
  /approvals/{id}/approve` executes the approved payload through
  `checkpoint()`; `POST /approvals/{id}/reject` records the rejection without
  executing the tool. A configured `APPROVAL_API_TOKEN` is required in the
  `X-Approval-Token` header for all approval endpoints. Keep this secret and
  serve the API over HTTPS.
- Clarification items require a human-supplied corrected date **and time**.
  The dashboard submits that choice through the token-protected FastAPI route;
  Calendar, Sheet, and processed-marker actions still pass through
  `checkpoint()`, with each attempt and the final resubmission recorded in the
  hash-chained audit.
- Pending execution arguments are stored separately from redacted action and
  audit records so an approved action can be reproduced. They are never
  returned by the pending-approval endpoint, and the payload is removed after
  rejection or successful execution.
- `audit/recorder.py` writes structured run/step/tool/args/decision/reasoning/
  result data with PII redaction and a SHA-256 chain. SQLite triggers prevent
  updating or deleting audit rows. The chain is tamper-evident, not a substitute
  for protecting the database file and backups.
- Replay a run with `python scripts/replay_run.py <run_id>`. The timeline shows
  redacted arguments and decisions and verifies the event chain.

## Phase 6: Scheduled polling and dashboard

- The FastAPI lifespan starts an APScheduler inbox job every
  `POLL_INTERVAL_MINUTES` (default 15); the first poll happens after that
  interval. The job allows only one active poll at a time and coalesces missed
  runs. Run the API as a single worker because each API process owns a scheduler.
- Keep the API running, then launch the dashboard in another terminal with
  `streamlit run dashboard/streamlit_app.py`. Dark-themed sidebar navigation
  leads to Overview (metrics, action and classification charts, recent runs),
  Approvals queue, Quarantined emails, Audit timeline, and Metrics (including
  the manual-time estimate versus recorded agent runtime). Approval buttons send
  decisions to the FastAPI approval endpoints using `API_BASE_URL` and
  `APPROVAL_API_TOKEN`; configure the same token for the API and dashboard.
  Without a token, decisions are disabled.
- Metrics are all-time database counts. Estimated time saved is explicitly a
  heuristic (`MINUTES_SAVED_PER_EMAIL`, default 5 minutes per terminally
  processed email). Action success rate is executed actions divided by
  completed action outcomes; pending approvals are excluded. The injection
  metric counts messages the shield classified as blocked.

### Dashboard screenshots

These screenshots show the dashboard using synthetic mock data.

![Deadline Autopilot dashboard overview](docs/screenshots/dashboard.png)

![Human approval queue](docs/screenshots/approvals.png)

![Quarantined and ambiguous emails](docs/screenshots/quarantine.png)

## Phase 7: Evaluation evidence and CI

- `data/ground_truth.json` declares the expected categories, actions, and
  deadlines for the original 12 fixtures and the 10 harder fixtures, including
  relative dates, multiple deadlines, forwarded/reply-chain messages,
  mixed-language text, and hidden HTML injection attempts.
- Run `python scripts/evaluate.py --provider mock --fixture-set all` for the
  offline evaluation. Run `python scripts/evaluate.py --provider gemini
  --fixture-set all` to evaluate Gemini with a configured API key. The default
  `python scripts/evaluate.py` requests both providers and both fixture sets;
  it fails clearly without `GEMINI_API_KEY` and writes no partial evidence.
  Reports include provider/set-level deadline and date precision/recall,
  injection blocks, approval requests, action-set checks, and measured runtime
  alongside the declared manual-time estimate.
- `docs/mock-run-audit-evidence.md` contains twelve separate, one-email synthetic
  runs with PII-redacted audit timelines and verified hash chains. These are
  mock-mode evidence, not live Google runs.
- The time comparison assumes **5 minutes of manual reading, classification,
  recording, and routing per email**; agent time is measured locally and
  excludes setup and human approval waiting. This is a declared estimate, not
  a human time study.
- `python -m pytest -q` runs the full suite. GitHub Actions runs it on pushes
  and pull requests using Python 3.11.

## Phase 8: Real Google OAuth (opt-in)

Mock mode remains the default. Live Google access is opt-in: the reader and
tool backends use a local installed-app OAuth flow, and will not silently
switch to mock mode if live credentials or permissions are invalid.

### Configure Google Cloud

1. In Google Cloud Console, select or create a project and enable the **Gmail
   API**, **Google Calendar API**, and **Google Sheets API**.
2. Configure the OAuth consent screen with the scopes you intend to use:
   - `https://www.googleapis.com/auth/gmail.readonly` — read inbox messages;
     no Gmail labels or message state are changed.
   - `https://www.googleapis.com/auth/calendar.events` — create calendar events.
   - `https://www.googleapis.com/auth/spreadsheets` — append sheet rows.
3. For an external app in testing, add the Google account you will use as a
   test user. These Google Workspace scopes are sensitive; Google may require
   OAuth app verification before broad external distribution.
4. Create an OAuth client ID for a **Desktop app** and download its JSON file.
   Save it as `secrets/client_secret.json`. The `secrets/` directory is
   git-ignored; never commit this file or the generated refresh token.
5. From the project root, run:

   ```powershell
   python scripts/authenticate_google.py --scope calendar --scope sheets
   ```

   The command above requests only Calendar and Sheets access for the live demo;
   it does not request Gmail access. To authorize all three integrations for
   inbox processing, omit the `--scope` arguments. A local browser window opens
   for consent. The script requests offline access to preserve a refresh token
   and writes it atomically to `secrets/google-token.json`, applying restrictive
   POSIX permissions where supported. Protect the file with your operating-system
   account permissions.
   To use different paths, set `GOOGLE_OAUTH_CLIENT_SECRETS_PATH` and
   `GOOGLE_OAUTH_TOKEN_PATH` or pass `--client-secrets` / `--token-path`.
   Re-run authorization after changing requested scopes. The application
   validates that the stored grant includes each scope a client requests.

### Enable live integrations

Only after you have reviewed the permissions and want real side effects, set
these values in `.env`:

```dotenv
MOCK_MODE=false
DRY_RUN=false
SPREADSHEET_ID=your-sheet-id
GOOGLE_ALLOWED_SPREADSHEET_IDS=["your-sheet-id"]
GOOGLE_PROCESSED_SHEET_ID=your-sheet-id
GOOGLE_PROCESSED_SHEET_RANGE=Processed!A:C
GOOGLE_CALENDAR_ID=primary
```

The configured output sheet and processed-email sheet must both be in
`GOOGLE_ALLOWED_SPREADSHEET_IDS`. The app enforces this ID allowlist before
sheet writes; it is an application control, not a narrower OAuth grant—the
Sheets OAuth scope itself can access the user's spreadsheets. Calendar and
notification actions continue through `checkpoint()` and high-risk
notifications still require approval. Gmail remains read-only.

To return to the offline fallback, set `MOCK_MODE=true` (or `DRY_RUN=true`).
When either is enabled, sample emails and local JSON mock backends are used and
no Google OAuth token is needed.

### Run the one-time live demo

After placing the Desktop OAuth client JSON at `secrets/client_secret.json` and
completing the Calendar/Sheets consent flow above, run:

```powershell
python scripts/run_live_demo.py --confirm-live-actions
```

This explicit one-time command creates a spreadsheet named
`Deadline Autopilot Demo (Synthetic)`, appends one clearly labeled fictional
CS 210 row, and adds a 15-minute synthetic event to the `primary` calendar on
January 15, 2027 at 5:00 PM Eastern. It does not read Gmail or send
notifications. Each creation/write goes through `checkpoint()` and is recorded
in a new `deadline_autopilot_live_demo_<timestamp>.db` audit database. The
command prints the new spreadsheet URL and the Calendar result. Review and
remove the synthetic event and sheet after recording the demo if you no longer
need them.

## Three-minute demo video

The concise submission write-up is in
[docs/submission-writeup.md](docs/submission-writeup.md).

1. **0:00–0:20 — Actions first:** show the dashboard, then
   `data/mock/calendar_events.json` and `data/mock/sheet_rows.json`. Explain
   that the agent classifies messages, extracts details, and records mock
   Calendar/Sheets actions through the Checkpoint gateway.
2. **0:20–0:40 — Overview:** show the metric cards and charts. State that the
   counts are from synthetic mock data.
3. **0:40–1:15 — Safety:** open Quarantined emails and show an injection
   attempt, the Shield reason, and the redacted content. Ambiguous dates are
   shown separately under Approvals queue → Needs clarification.
4. **1:15–2:00 — Human control:** open Approvals queue, inspect a pending
   notification and its reasoning, click Approve, then show its local mock
   result. No real notification is sent in mock mode.
5. **2:00–2:30 — Accountability:** open the run's Audit timeline and show the
   action, approval decision, result, and hash-chain verification.
6. **2:30–3:00 — Evidence and impact:** finish on Metrics, briefly mention
   `docs/evidence.md` for the synthetic evaluation results, and explain the
   time-saved assumption and the human approval boundary.

## Libraries

FastAPI, SQLAlchemy, Pydantic, pydantic-settings, Streamlit, Uvicorn, HTTPX,
Google API Python Client, Google Auth, Google Auth OAuthlib, Google Auth
HTTPX/httplib2 adapter, APScheduler, and pytest are listed in `requirements.txt`.
Their respective licenses and notices remain with the upstream projects.
