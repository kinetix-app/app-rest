# AI trainer POC

Configure `OPENAI_API_KEY` in the backend environment. `OPENAI_MODEL` defaults to
`gpt-5.6-luna`. Restart the API after changing settings and apply migrations through
`20261214_01`. No frontend API key is required.

Authenticated `POST /api/v1/me/trainer/analyze` accepts only `weight_loss` or
`muscle_gain`, `es`/`en`, an IANA timezone and a UUID request ID. The backend gathers
14 local calendar dates including the partially elapsed current day. It reuses
nutrition aggregation for foods and recipes, provides daily totals, logged-day
averages, target percentages, and two seven-day training summaries (completed
sessions, strength sessions, minutes, sets and kg-repetition volume). Only the
caller's completed workouts and meals are queried. Selected objectives and current
nutrition targets are contextual; no body measurements or social data are sent.

The provider receives numeric aggregates rather than raw meal names, session notes
or account identifiers. The response is schema-validated and saved with the input
snapshot in account-owned history. Provider storage is disabled. Failures are
reported without storing a fabricated answer or exposing provider messages/keys.
Retries with a saved request ID reuse the response; simultaneous duplicate calls
can still incur multiple provider requests, but only one history row is saved.

`GET /api/v1/me/trainer/history` returns the latest 50 analyses chronologically.
The app renders the question and assessment, suggested action and data-quality
explanation in a chat modal opened by the Home chat icon. Each analysis is independent.

Food coverage measures dates with at least one entry, not verified complete intake.
Missing dates do not represent zero intake; rest days do not prove missing training.
The prompt treats 3–5 sessions/week as the POC coaching reference, not a medical
requirement, and avoids claiming weight change or hypertrophy from these inputs.
Today's records are partial and fourteen days cannot establish long-term progress.

This POC has no free-text questions, RAG, automatic plan changes, deletion UI,
streaming, billing quotas or cross-request conversation context. Native visual and
live end-to-end generation should be checked with two accounts before release.
