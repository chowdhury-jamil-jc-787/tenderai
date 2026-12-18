# TenderMate backend verification

The offline suite passed 93 tests. One MySQL integration test required an unavailable disposable local MySQL instance. That test includes additional combined-query assertions for CI.

- Replayed saved public WA pages for 33 listings and AusTender RSS for 106 notices. The electrical screen selected two WA and three AusTender records. Two of the latter were older than the configured ten days at the time of replay.
- Ran init twice against a fresh temporary SQLite database. Checked schema, source registration and retention preview.
- Started Waitress and the worker locally with external collection disabled for the smoke test. Health, worker heartbeat, Swagger, OpenAPI, GET and POST combined list checks returned HTTP 200.
- Tested source fixtures, calendar boundaries for retention, favourites, workflow edits and reset, scheduled collection, all eight CBD reference mappings, image generation and cursor paging. No production database, live provider availability or real delivery to WhatsApp was tested.

## Earlier test report

# Opportunity Alert stage 1 verification

## Executed in the isolated development environment

- `python -m pytest -q --disable-warnings --tb=short`: **53 passed, 4 skipped, 0 failed**.
- Python compilation of `app/` and `tests/`: successful.
- All 16 model tables and their explicit indexes compiled using the MySQL SQLAlchemy dialect. The generated `mysql_schema.sql` is a fresh-schema reference, not a script to execute on production.
- OpenAPI generated successfully: 60 operations (49 pre-existing plus 11 opportunity operations); local schema references resolved.
- PNG renderer generated a valid 1080 x 2079 sample image, visually reviewed for text wrapping and layout. Sample uses fictional data only.

The skipped checks are three Flask-dependent HTTP test modules (`test_api.py`, `test_v2_api.py`, `test_opportunity_api.py`) because Flask and its Swagger dependency are unavailable in this environment, and the disposable MySQL integration test because no local MySQL test server is configured. Pillow was available for the PNG service test. HTTP and MySQL tests are included and should be executed locally/through CI with the required dependencies. No live provider fetch or production database connection was performed for this upgrade.

## Covered by the tests

- Existing core collector, duplicate prevention, leases, failed feed rollback, historical membership, geo cache, document metadata, dynamic radius, database compatibility, account login, token rotation/revocation, password changes and reset, permission catalog, rate limiting and source settings.
- New shared opportunity tabs, daily/weekly local-calendar boundaries, next/above/unknown deadline filters, editable overrides and reset-to-source, stale version conflicts, custom choices, user/manual assignment, editable CBD distance and reference, missing values, manual creation, submission snapshots, archived restoration, source recollection preserving edits, additive migration and legacy favourite preservation, source-count repair and HTTP 304 membership, cursor order and uniqueness, explicit state suffix parsing, PNG decoding, and new OpenAPI paths.
- The disposable MySQL test has been extended to exercise the new schema, opportunity edits and queries, shared shortlist, source recollection and retention. It remains unexecuted here.

## Before production

1. Install the local image dependency from `app/requirements-opportunity.txt` and run all tests in your existing environment.
2. Review the root requirements and CI workflow separately. Ensure Pillow is installed by production and CI.
3. Back up the main MySQL database and coordinate migration during a maintenance window. Use the same main DB for local application validation; do not point the disposable integration test at it.
4. Verify the full HTTP login, refreshed tokens, permissions, dashboard data, edits, PNG download and workflow transitions locally. Confirm data written into the main DB is intended. Do not run a duplicate local worker.
5. Push to master only after local approval. Verify schema, health, worker heartbeat and repeat collection counts in production.

Known limits: provider-approved one-minute polling not enabled by default; private specification files and ten deferred providers remain unimplemented; interstate geocoding is not comprehensive; web/Android dashboard and native WhatsApp share sheet require frontend integration. No root configuration or deployment changes are included in this ZIP.
