# Account notification inbox

Migration `20261212_01` adds `in_app_notification`. Authenticated endpoints under
`/api/v1/me/notifications` list a cursor page, return `/unread-count`, mark
`/{id}/read` and mark `/read-all`. All operations filter by the current account;
reading another account's ID returns 404. Read mutations are idempotent.

Friendship requests/acceptances, post likes/comments and league joins record
notifications inside their event transaction. Notifications are stored even when
the recipient has no push device or declines OS permissions. Storage does not
call a delivery provider; the existing push device and sending APIs are preserved.
Self-interactions are excluded. There is no historical backfill.

The record helper accepts the future Jam category, but Jam event generation and
content access must be integrated when that backend feature exists. Notifications
retain target identifiers after content deletion so clients can explain that a
destination is unavailable; destination APIs remain responsible for authorization.
