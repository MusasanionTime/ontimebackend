# Data pricing, revenue and wallet flows

This change adds admin-managed BigiSub selling prices and immutable accounting snapshots for provider-confirmed data sales. It does not activate commissions, call any live payment provider during testing, or create an admin payout route.

## Data pricing API

All paths are under `/api/v1` and require an admin bearer token unless noted.

| Method and path | Access | Purpose |
| --- | --- | --- |
| `GET /admin/data-pricing/plans` | Admin | Search/filter catalog rows with server pagination; includes approved and observed supplier costs, selling price, status and margin. |
| `POST /admin/data-pricing/catalog/sync` | Super admin | Reads the existing BigiSub plan catalog and records observed costs. It does not set selling prices or activate plans. |
| `PUT /admin/data-pricing/plans/{network_id}/{plan_id}` | Super admin | Creates a price revision; requires selling price, active status and audit reason. Accepting a changed provider cost is explicit. |
| `GET /admin/data-pricing/plans/{network_id}/{plan_id}/history` | Admin | Returns immutable administrator price history. |
| `GET /admin/data-pricing/revenue` | Admin | Paginated confirmed data-sale revenue, supplier cost, recorded fees and gross profit. |
| `GET /admin/data-pricing/wallet-flows` | Admin | Paginated customer deposits and withdrawals from the existing customer wallet ledger. |
| `GET /admin/data-pricing/wallet-flows/summary` | Admin | Customer wallet deposit/withdrawal totals and pending totals. These are not platform bank cash. |
| `GET /admin/data-pricing/pending-transactions` | Admin | Lists pending BigiSub data purchases for reconciliation. |
| `POST /admin/data-pricing/transactions/{transaction_id}/requery` | Super admin | Requests provider status for a pending purchase; throttled and audited, never resubmits the purchase. |

`GET /bigisub/data/plans` now returns only active, priced plans whose provider cost still matches the last explicitly approved cost. The selling price is returned for display. `POST /bigisub/data/purchase` continues to accept network and plan identifiers; it never accepts a customer-provided selling price. It requires the existing transaction PIN and uses a client idempotency key when supplied.

## Accounting behavior

- New plan rows start inactive with no selling price.
- Catalog sync only refreshes observed provider values. It never silently overwrites approved supplier cost, customer selling price or activation status.
- An unreviewed supplier-cost change pauses purchase availability until a super admin accepts the new cost and saves an audited price revision.
- New data purchases record supplier cost and selling price snapshots before calling BigiSub.
- A confirmed provider success atomically creates a sale record and platform ledger credit for sales revenue plus a platform ledger debit for supplier cost and recorded fees. The resulting ledger balance is a book balance, not a bank or payout balance. BigiSub prefunding remains separate.
- The current BigiSub integration exposes no separate data-purchase fee. The recorded fee is therefore zero; gross profit is selling price minus supplier cost. A future fee must be added from a verified provider contract before being recorded.
- Failed purchases are refunded by the existing wallet service only after confirmed provider failure; pending and unconfirmed purchases receive no sales or cost accounting. Duplicate idempotency keys are protected by a wallet-scoped unique database constraint.
- Existing commission rules remain as configured in the database. This work adds no commission rates and does not enable commissions.

## Existing payment flows

The backend already contains Topify reserved-account funding and signed webhook verification, Monnify invoice initialization/verification/webhook reconciliation, customer Monnify withdrawals, customer bank-account verification, and admin deposit reconciliation. These existing flows were preserved. The Flutter fund-wallet screen now also lists recent customer deposit ledger entries. The available Topify integration is account-based; no separate Topify invoice contract was found.

## BigiSub pending purchase reconciliation

BigiSub's published API documents a read-only transaction status endpoint and a requery endpoint, in addition to signed `transaction.settled` webhooks. The backend matches the provider transaction reference, the ONTIME reference when supplied, service and amount before applying a final status. Webhook signatures are verified against the raw body and timestamp; event IDs are stored uniquely for duplicate delivery protection. See the [BigiSub status API](https://rif.africa/technotronics/api/bigisub/transaction-status) and [webhook contract](https://rif.africa/technotronics/api/bigisub/webhooks).

Only provider-confirmed success finalizes sale accounting. Only provider-confirmed failure credits a refund, once. Non-final responses leave the customer transaction pending. A conflicting provider result after local finalization is retained for manual review; the system does not issue an automatic reversal because the platform ledger does not yet model a safe cash-backed reversal reserve. Requeries are audited, limited to one attempt per 30 seconds and never place another purchase order. Provider integration tests use controlled test doubles; no provider sandbox credential was available, and no live provider call was made.

## Migration and staging verification

Migration `7c1a3e9b52d4` follows `e2f471c39a60` and adds the price catalog/history, confirmed data-sale accounting, and wallet-scoped client idempotency constraint. Migration `b6d40ce79d12` adds idempotent BigiSub settlement event history. Both were exercised only in disposable temporary schemas on the dedicated Neon staging branch, including downgrade and re-upgrade; no public or production schema was migrated.

For staging only, use the guarded runner below. It reads the dedicated Neon staging connection from `.env.staging`, verifies the fixed staging host/database/branch allowlist, injects the URL only into child processes, and redacts connection details from output. It creates and removes a temporary schema for migration rollback/re-upgrade and PostgreSQL tests. Do not replace its allowlist or use a production connection.

```powershell
.\.venv\Scripts\python.exe scripts\run_neon_staging_verification.py
```

The verified staging server is PostgreSQL 18.7. SQLite unit tests remain available without staging configuration. The guard checks the dedicated staging target before any database action.

## Not implemented pending an authoritative cash source

Admin Monnify withdrawals are intentionally not exposed. The current platform wallet is an internal book ledger and there is no separate reconciled Monnify bank balance/settlement account that proves funds are withdrawable. Using its balance for a payout could spend customer liabilities or BigiSub prefund. A verified withdrawable-cash ledger and an admin beneficiary ownership model are prerequisites. Net profit is likewise not reported because other operating expenses, bank settlement fees and all cash movements are not represented.

The accounting ledger still does not establish authoritative available bank cash, separate from customer liabilities, supplier prefunding, pending settlements and fees. Therefore no admin Monnify withdrawal API is exposed, and a platform accounting balance must not be described as withdrawable cash.
