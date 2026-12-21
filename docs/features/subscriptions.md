# Subscriptions, Free plan usage metering, and first-run tour

Status: **Implemented** (routes, service, persistence, Alembic migration `20261221_01`, unit and PostgreSQL integration tests).

This feature provides account-scoped state for:

1. **First-run product tour** (`pending`, `completed`, `dismissed`).
2. **Free plan usage metering** for AI form checks (rolling 30-day allowance) and AI agent answers (lifetime allowance).
3. **Mock Premium subscription** with one-tap activation, end-of-period cancellation, restore before expiry, and simulated 30-day auto-renewal.

## Configuration

| Environment variable | Default | Constraints | Purpose |
| --- | --- | --- | --- |
| `FREE_FORM_CHECKS_PER_30_DAYS` | `3` | Integer, `0..999` | Free AI form-check allowance per 30-day window. |
| `FREE_AGENT_ANSWERS_LIFETIME` | `1` | Integer, `0..999` | Free AI agent-answer lifetime allowance. |
| `PREMIUM_PRICE_EUR` | `4.99` | Decimal, `> 0`, `<= 9999.99`, max 2 decimals | Display price in EUR returned by the API as a 2-decimal string (e.g. `"4.99"`). |

## REST API contract

All routes require `CurrentUser` authentication under `/api/v1/me/...`. Ownership is always derived from the authenticated session; client-supplied account IDs are never accepted.

| Method and path | Status codes | Behavior |
| --- | --- | --- |
| `GET /api/v1/me/subscription` | `200` | Lazily creates the user's `user_subscriptions` row if missing, reconciles period transitions at server UTC time, and returns `SubscriptionResponse`. |
| `POST /api/v1/me/subscription/activate` | `200` | One-tap mock Premium activation. Transitions Free to Premium for 30 days (`cancel_at_period_end=false`). If already Premium, clears `cancel_at_period_end` idempotently. |
| `POST /api/v1/me/subscription/cancel` | `200`, `409` | Marks an active Premium subscription with `cancel_at_period_end=true`; Premium remains active until `premium_period_ends_at`. Returns `409 Conflict` when Free or already expired. |
| `POST /api/v1/me/subscription/restore` | `200`, `409` | Clears `cancel_at_period_end` before expiry. Returns `409 Conflict` when Free or already expired. |
| `POST /api/v1/me/form-checks/consume` | `200`, `402`, `422` | Body `{"attempt_id": "..."}` (trimmed, 1–64 chars, unknown fields rejected). Records an idempotent usage event and increments Free usage when applicable. Returns `402 Payment Required` with `{"code": "form_check_limit_reached", "message": "Free AI form check limit reached"}` when remaining Free allowance is 0. |
| `PUT /api/v1/me/tour` | `200`, `422` | Body `{"status": "completed" \| "dismissed"}` (unknown fields rejected). Persists `tour_status` and `tour_updated_at`. |

## Authoritative clock and period semantics

All timestamps and period boundaries are evaluated against authoritative server UTC time (injected via a controllable clock dependency for deterministic testing):

- **Initial Free window**: When a user's `user_subscriptions` row is first created, `free_period_started_at` is initialized to `now`. Whenever `plan == "free"`, `free_period_started_at` is set, and `now >= free_period_started_at + 30 days`, `free_period_started_at` advances by `k * 30 days` (`k = (now - free_period_started_at) // 30 days`) and `free_form_checks_used` resets to `0`.
- **Simulated Premium auto-renewal**: When `plan == "premium"`, `cancel_at_period_end` is `false`, and `now >= premium_period_ends_at`, `premium_period_ends_at` advances in 30-day increments until `premium_period_ends_at > now`.
- **Canceled Premium expiry**: When `plan == "premium"`, `cancel_at_period_end` is `true`, and `now >= premium_period_ends_at`, the account transitions back to `plan = "free"`, clears Premium timestamps and `cancel_at_period_end`, resets `free_form_checks_used = 0`, and sets `free_period_started_at = null`. A fresh Free allowance is immediately available, and its next 30-day window starts when the next counted form-check result is recorded.
- **Concurrency and idempotency**: `POST /api/v1/me/form-checks/consume` locks the user's `user_subscriptions` row (`SELECT ... FOR UPDATE`) before checking `(user_id, attempt_id)` in `form_check_usage_events` and decrementing remaining allowance. Duplicate `attempt_id` submissions return `200 OK` with `recorded: false` and do not double-charge. Concurrent last-credit attempts serialize cleanly so at most one succeeds.

## Limits of enforcement with on-device analysis

Kinetix runs AI form-check video processing and pose estimation **on-device**; raw workout videos and pose keypoints are never uploaded to the backend for metering.

Because inference happens locally on the user's device:

- A modified or tampered client could theoretically execute local pose analysis without calling `POST /api/v1/me/form-checks/consume`.
- Server-side metering is therefore **authoritative for honest clients and cross-device quota synchronization**, not a cryptographic DRM gate over local inference.
- This is an intentional privacy-preserving tradeoff: enforcing hard server-side execution gating would require uploading user video or pose telemetry to backend servers, which Kinetix deliberately avoids.
