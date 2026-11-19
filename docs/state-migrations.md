# Runtime State Migrations

Runtime state is stored outside source code under `.evolva/` by default. Before
upgrading a long-lived workspace, stop active Evolva processes and take a backup
only if your organization has an approved encrypted location for sensitive data.

## Schema 2: persisted secret redaction

Schema 2 redacts known credential patterns from legacy JSON, JSONL, and runtime
Skill Markdown state.
Audit the migration first:

```bash
evolva migrate state
```

The command reports scanned, changed, skipped, and invalid files without writing.
Apply it explicitly after reviewing the counts:

```bash
evolva migrate state --apply
```

Writes are atomic and no plaintext backup is retained. A successful migration
creates `.evolva/state.json` with `schema_version: 2`. Invalid files are listed as
errors and cause a non-zero exit; they are not modified.

The migration excludes provider configuration and MCP server configuration.
Move provider secrets to the operating-system credential store separately by
setting `EVOLVA_CREDENTIAL_BACKEND=keyring`, installing `evolva[credentials]`,
and saving the API key again from `/config wizard`.

## SQLite: taskset snapshot versioning

`~/.ease/ease.db` is migrated automatically at startup. The `taskset_version`
table is created with `CREATE TABLE IF NOT EXISTS`; the `run` table gains five
columns via `ALTER TABLE`, guarded by `PRAGMA table_info(run)` so restarts are
idempotent:

| Column | Purpose |
|---|---|
| `taskset_version_id` | bound snapshot id (`''` for legacy runs) |
| `taskset_hash` | sha256 of the exact bytes executed |
| `taskset_name` | taskset file name at run time |
| `taskset_version` | snapshot version number |
| `gate_config_json` | gate config captured when the run was created |

Legacy runs are backfilled with `taskset_name = basename(taskset_path)`; their
version columns stay empty and the worker falls back to reading the file, as
before. No manual step or data rewrite is required. Snapshots are kept when a
taskset file is renamed or deleted, so historical runs remain reproducible.
