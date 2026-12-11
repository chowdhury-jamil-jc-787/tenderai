# TEC Tender API V2 database compatibility hotfix

This compatibility fix is already included in the complete V2 project ZIP. No separate patch is needed. It covers the affected models, account logic, migration, API and CLI, and regression tests. No .env, databases, or credentials are included.

## Reason

MySQL error 1071 indicates an index exceeds the server's key length limit. In the original V2 schema, ti_v1_users.email was VARCHAR(254) with a full unique index. Under utf8mb4 this can require 1016 bytes, which exceeds the 767-byte limit on older/COMPACT InnoDB configurations. The exact failing server statement has not been captured; this is the oversized key found in the supplied V2 source.

The corrected schema preserves the full email and uses a unique 64-character SHA-256 identity key derived from the complete normalized email. It does not truncate email addresses. The migration also adds/backfills this key for an already-created users table, preserving account IDs and existing data. Existing legacy constraints are retained rather than dropped. Password hashing remains Argon2id and public API responses are unchanged.

## First create and verify tables

If your local .env uses the live MySQL database, back it up first and stop the production API/worker during maintenance. Run exactly one initializer. From the activated project virtual environment:

```powershell
python -m app.cli init
python -m app.cli schema-status
```

Do not create a user until initialization succeeds and schema-status reports ready, with all required tables (16 in the Opportunity Alert extension; 15 in the original V2 hotfix), no missing columns and no missing/invalid indexes. The status command is read-only. Do not drop existing tables or change global database server settings. MySQL DDL can commit implicitly; rerunning init resumes missing steps. Restore existing production services after maintenance as appropriate. If either command reports an error, inspect that output before continuing.

## Test and deployment

```powershell
python -m pytest -q
```

The existing GitHub Actions pipeline is retained. Include all updated files and the new regression test when committing. The integration test now explicitly exercises a COMPACT utf8mb4 users table in the guarded disposable MySQL CI database.

See TEST_REPORT.md for the full consolidated test results (44 passed, 3 skipped). All declared indexes and keys were checked against a conservative 767-byte utf8mb4 budget. CLI initialization and read-only schema reporting verified on isolated SQLite, including rerunning initialization. The live MySQL server has not been changed or tested by this hotfix author.
