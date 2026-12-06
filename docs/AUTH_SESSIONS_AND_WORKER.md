# Authentication sessions and BigiSub reconciliation worker

## Authentication sessions

The existing email/password login remains available while customers migrate. It now creates a 15-minute access token and a 30-day rotating refresh token. The refresh token is stored only as a SHA-256 hash in PostgreSQL. A reused rotated token revokes its device session. Multiple devices have separate session records; logout revokes one session and logout-all revokes every session for that customer or administrator. Password reset also revokes customer sessions.

Flutter/mobile clients call `/api/v1/auth/login`, store both returned tokens in `flutter_secure_storage`, and rotate with `/api/v1/auth/refresh`. The website calls `/auth/web/login` or `/admin/web/login`; its refresh token is set as an HttpOnly cookie and refresh/logout require the matching CSRF token in `X-CSRF-Token`. Production cookies require HTTPS and an allow-listed frontend origin.

Email verified login PIN setup can use the existing `/auth/forgot-password` and `/auth/verify-reset-otp` flow, then call `/auth/login-pin/setup/complete` with the one-time `reset_token` and a six-digit non-common PIN. Existing password sign-in remains enabled. The separate login PIN never replaces the transaction PIN.

## BigiSub worker

The worker only queries existing saved BigiSub provider transaction IDs; it never submits a purchase. Retry count, next retry time, claims and manual-review state are persisted in the transaction metadata, so restarts do not reset backoff. Requeries are separated by at least the provider's documented 30-second interval and use exponential backoff. After twelve unresolved attempts, the item stays pending and is flagged for manual review; it is never automatically refunded without a provider-confirmed final failure.

Create a separate Railway service from the backend repository and select `railway.worker.json` as that service's configuration file. Give it the same database and BigiSub environment variables as the API service. Do not change the API service start command. This repository change does not create or start the Railway service.

Purchases with no provider transaction ID cannot be safely queried by ID. BigiSub's transaction-history documentation says to search by recipient and amount/date in that case, and does not store a client idempotency key. Matching such rows automatically is ambiguous when more than one purchase has the same recipient and amount, so they require audited manual review; no refund is inferred from a timeout.

## Historical pending-purchase review

Run `python -m app.bigisub.historical_reconciliation` from the backend service with the intended database and BigiSub configuration selected. It queries saved pending provider references and prints a JSON dry-run report. It never writes records, posts refunds, or changes balances. Only a provider-confirmed final failure with exact reference, service and amount matching is listed as a refund candidate. Pending, mismatched, unsupported and unqueryable rows remain review items.

The command has no apply mode. Review the report and reconcile candidate rows through the existing authenticated admin requery workflow. Any historical balance adjustment needs separate approval and an audited, idempotent operation.

## Railway worker service values

Create a separate service from this backend repository only after staging validation. Set its Railway configuration file to `railway.worker.json`; that file uses Nixpacks, starts `python -m app.bigisub.reconciliation_worker`, and restarts on failure up to ten times. Provide the same database connection and BigiSub API settings required by the backend. Do not change the API service start command. No Railway service is created or deployed by these repository changes.
