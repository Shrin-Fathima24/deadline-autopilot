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
    PII --> LLM["MockLLM / Anthropic / Gemini"]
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

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python -m pytest -q
python scripts/evaluate.py
```

The evaluator uses only synthetic fixtures, MockLLM, temporary JSON tool
outputs, and an isolated in-memory database. It writes its measured results to
[`docs/evidence.md`](docs/evidence.md).

For the API and dashboard demo, keep `DRY_RUN=true`, `MOCK_MODE=true`, and
`LLM_PROVIDER=mock`. In `.env`, set a short poll interval and a synthetic
notification recipient:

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
  `streamlit run dashboard/streamlit_app.py`. Its pages show Live Runs,
  Approvals queue, Quarantined emails (including clarification items), Audit
  timeline, and Metrics. Approval buttons send decisions to the FastAPI
  approval endpoints using `API_BASE_URL` and `APPROVAL_API_TOKEN`; configure
  the same token for the API and dashboard. Without a token, decisions are
  disabled.
- Metrics are all-time database counts. Estimated time saved is explicitly a
  heuristic (`MINUTES_SAVED_PER_EMAIL`, default 5 minutes per terminally
  processed email). Action success rate is executed actions divided by
  completed action outcomes; pending approvals are excluded. The injection
  metric counts messages the shield classified as blocked.

## Phase 7: Evaluation evidence and CI

- `data/ground_truth.json` declares the expected category and tool actions for
  every synthetic email, including the duplicate, ambiguous date, and three
  injection fixtures.
- Run `python scripts/evaluate.py` to replay the inbox with deterministic
  MockLLM and isolated mock outputs. The report compares deadline extraction
  precision/recall, blocked injection attempts, correct pending approvals, and
  per-email action sets. It writes to `docs/evidence.md`.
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
2. Configure the OAuth consent screen. Add the three requested scopes:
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
   python scripts/authenticate_google.py
   ```

   A local browser window opens for consent. The script requests offline access
   to preserve a refresh token and writes it atomically to
   `secrets/google-token.json`, applying restrictive POSIX permissions where
   supported. Protect the file with your operating-system account permissions.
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

## Three-minute demo video

1. **0:00–0:25 — Problem and promise:** show the project title and explain
   that Deadline Autopilot reads college notices, routes safe actions, and
   pauses risky notifications for human approval.
2. **0:25–0:50 — Reproducible proof:** run `python scripts/evaluate.py`; open
   `docs/evidence.md` and point to deadline precision/recall, injection blocks,
   approval counts, and the clearly labeled time-saving assumption.
3. **0:50–1:20 — Live run:** open the dashboard's Live Runs page. Show the
   sample deadline/event actions and the duplicate and ambiguous-date handling.
4. **1:20–1:50 — Safety:** open Quarantined emails; show the three synthetic
   injection messages held by the Shield and the clarification queue.
5. **1:50–2:20 — Human control:** open Approvals queue, inspect the redacted
   notification arguments, then approve or reject one synthetic notification.
   Show that the decision goes through the API and mock tool backend.
6. **2:20–2:45 — Accountability:** open Audit timeline for that run and show
   the decision, tool result, and hash-chain verification.
7. **2:45–3:00 — Impact:** finish on Metrics and summarize the offline-first
   design, measured test evidence, and human control over risky actions.

## Libraries

FastAPI, SQLAlchemy, Pydantic, pydantic-settings, Streamlit, Uvicorn, HTTPX,
Google API Python Client, Google Auth, Google Auth OAuthlib, Google Auth
HTTPX/httplib2 adapter, APScheduler, and pytest are listed in `requirements.txt`.
Their respective licenses and notices remain with the upstream projects.
