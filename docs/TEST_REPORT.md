# Complete V2 package verification

## Executed for this package

- `python -m pytest -q`: **44 passed, 3 skipped**. The skips are two Flask-dependent modules and one disposable MySQL integration test. Includes all original core/config/HTTP tests, account/session/permission service tests, dynamic filters, persistent radius toggle, all-record retention, document metadata and availability, change history, location cache, conditional 304 response, scheduling permission, heartbeat, schema migration and legacy MySQL index budget.
- Offline replay of the original saved VendorPanel RSS: 382 valid unique records inserted; zero discarded; 43 electrical records; specification counts extracted for all 382 records, 358 positive counts. Second replay: 382 unchanged, zero new or updated. No provider request was made.
- Compiled Python sources, MySQL DDL and indexes; confirmed 15 model tables and 49 documented REST operations. Validated YAML parsing, master push trigger, all workflow Bash blocks, embedded remote Python, and standalone shell syntax. Regenerated SQL and OpenAPI documentation from final code.

## Not verified in this environment

Flask, Flask Swagger UI, Waitress and PyMySQL are not installed here. The full HTTP tests and MySQL runtime integration test are included in the GitHub Actions workflow and must pass there before deployment. The service-level tests used SQLite and mocked HTTP. No production database, VPS, GitHub repository or live provider was accessed. Provider approval, authenticated supplier document access, SMTP delivery and live operation remain operator verification items.

## Security and operational boundaries

No live `.env`, SSH keys, source snapshot or database is included. The existing hourly VendorPanel request floor is retained until permitted one-minute access is confirmed; the worker checks due schedules at most every 10 seconds while idle. Private document retrieval is not implemented without a supported provider integration. File rollback does not reverse database DDL; back up MySQL before deployment.
