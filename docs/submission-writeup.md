# Deadline Autopilot — Track 1: Autopilot

## Problem

College deadlines and campus events arrive across email. A student has to read
each message, decide whether it matters, extract the right date and course,
then update a calendar and tracking sheet and prepare a reminder. Repeated
notices, forwarded threads, and ambiguous dates make manual handling easy to
get wrong.

Deadline Autopilot automates that workflow from inbox message to routed
calendar and sheet entries, while keeping uncertain or risky decisions visible
to the student.

## Architecture

An APScheduler poller fetches email read-only. The agent screens and redacts
each message, then asks a schema-validated LLM adapter to classify and extract
the relevant information. A single checkpoint gateway validates tool inputs,
permissions, destinations, risk, and rate limits before any side effect.
Calendar and sheet actions are routed to configured integrations; notification
actions wait for human approval. SQLite stores run state, deduplication keys,
reviews, approvals, and a hash-chained audit trail. The Streamlit dashboard
shows outcomes and accepts approval or clarification decisions through the
FastAPI service.

The default demo uses synthetic `.eml` files and local JSON mock integrations.
Live Google integrations are opt-in and require the operator's own OAuth
consent and configuration.

## Safety and control

- Gmail access is read-only. Untrusted or suspicious messages are quarantined
  before planning; PII is redacted from prompts and audit/display records.
- Typed tool schemas, per-agent allowlists, spreadsheet/recipient allowlists,
  rate limits, deduplication, and idempotency constrain actions.
- High-risk notifications require explicit human approval. Ambiguous dates and
  low-confidence plans are routed for review rather than guessed.
- Tool calls, approval decisions, and outcomes are recorded in a
  tamper-evident audit chain. Mock runs do not contact external services.

## Evidence

The reproducible evaluation uses 22 synthetic messages, isolated SQLite, and
temporary mock outputs. Both fixture sets match all expected action sets and
deadline dates: 12/12 original and 10/10 hard cases. Deadline extraction and
date precision/recall are 100% for both sets; the shield blocks all 5/5
injection fixtures; expected approval requests match 6/6 and 9/9 respectively.
The evaluation reports a manual-time comparison assuming five minutes per
email; this is an estimate, not a measured user study. Detailed per-message
results are in [evidence.md](./evidence.md). The full automated suite passes:
67 tests.

These are synthetic, offline results, not a live Google-account run. Mock
Calendar and Sheets actions write local JSON state; mock notifications are not
sent to a person. Live integrations are implemented but have not been
independently demonstrated with a real account in this evidence.

## Demo and remaining submission step

The repository includes a three-minute capture outline in the
[README](../README.md#three-minute-demo-video) and sample dashboard screenshots.
Record the video using the offline mock configuration so the reviewer can see
the local action outputs, an injection quarantine, a pending approval and its
approved mock result, and the audit timeline. Do not show personal email,
credentials, or real account data. A video file has not yet been recorded;
capture and attach it before submission.
