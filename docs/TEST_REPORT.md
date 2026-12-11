# V2 verification report

## Executed locally in the artifact environment

- `python -m pytest -q`: 39 passed; 3 skipped (two Flask-dependent test modules and one isolated MySQL integration test). Tests include prior core/config/HTTP tests, dynamic filters, all-record retention, document count, history, cache, geocoder failure, 304 handling, schedule permission, heartbeat, Argon2 password hashing, session rotation/replay, revocation, password reset, rate limiting, OpenAPI references.
- Replay of the actual saved VendorPanel XML from the supplied archive using SQLite (no provider network or geocoding): 382 rows parsed, 382 unique rows persisted, 43 electrical matches, declared document count extracted for all 382, 358 positive counts, unchanged replay 382 / new 0. Original XML excluded from deliverable.
- Python compilation; MySQL DDL compilation for every registered model and index (existing test); workflow YAML parse, `master` push trigger, Bash syntax checks, embedded deployment Python syntax. Existing bootstrap and embedded deployment scripts included.

## Not verified locally

Flask, Flask Swagger UI, Waitress and PyMySQL could not be installed in the artifact environment (package index unavailable). The service-level tests used installed SQLAlchemy, SQLite, Argon2 and mocked HTTP responses. Real Flask HTTP routing and MySQL runtime integration tests are provided and required in GitHub CI, which installs dependencies and launches a disposable MySQL 8.4 service. Do not interpret 39 passing tests as a successful live deployment. No actual production credentials, server services or database were accessed. Actual provider rate approval, live geocoding, SMTP delivery, HTTPS routes and first scheduled production collection must be verified by the operator.
