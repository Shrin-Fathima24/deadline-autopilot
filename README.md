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
`MOCK_MODE=true`, and `LLM_PROVIDER=mock` are safe defaults; later phases will
implement the mock tools and enforce the single safety gateway before any
external action.

## Libraries

FastAPI, SQLAlchemy, Pydantic, pydantic-settings, Streamlit, Uvicorn, HTTPX,
and pytest are listed in `requirements.txt`. Their respective licenses and
notices remain with the upstream projects.
