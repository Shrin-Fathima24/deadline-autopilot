# Deadline Autopilot

An agent for turning college email into carefully reviewed calendar, task-log,
and reminder actions. The project is being built in phases, with offline/mock
operation and safety controls as core requirements.

## Phase 1: Project foundation

- Added the initial Python package layout for the API, agent, LLM adapters, tools,
  safety controls, audit recorder, dashboard, tests, and scripts.
- Added environment-based settings, SQLAlchemy records for runs, actions,
  approvals, and audit events, and a `GET /health` endpoint.
- Added 12 synthetic `.eml` fixtures covering five deadlines, a campus event,
  a no-action newsletter, a duplicate reminder, an ambiguous date, and three
  prompt-injection examples. All names, addresses, and dates are fictional.

### Setup

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --reload
```

Check `http://127.0.0.1:8000/health` for `{"status":"ok"}`. Run the tests with
`pytest`.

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
provide an OAuth token file and destination configuration, and keep the granted
OAuth scopes limited to Calendar events and the required spreadsheets. The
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
  `America/New_York`. For live Gmail, authorize only the read-only Gmail scope.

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

## Libraries

FastAPI, SQLAlchemy, Pydantic, pydantic-settings, Streamlit, Uvicorn, HTTPX,
Google API Python Client, Google Auth, Google Auth HTTPX/httplib2 adapter,
APScheduler, and pytest are listed in `requirements.txt`. Their respective licenses and notices
remain with the upstream projects.
