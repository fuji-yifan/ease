# Runtime State Migrations

Runtime state is stored outside source code. The EASE web store lives in
`~/.ease/ease.db` (`EASE_HOME`; a legacy `~/.agentclinic` directory is copied
once and never modified). Kernel-era runtime files still use `.evolva/`
(`EVOLVA_RUNTIME_HOME`). Before upgrading a long-lived workspace, stop active
EASE processes and take a backup only if your organization has an approved
encrypted location for sensitive data.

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

## SQLite: run governance and stability columns

Further `run` columns are added the same way at startup (`PRAGMA table_info(run)`
+ `ALTER TABLE`, idempotent):

| Column | Purpose |
|---|---|
| `gate_json` | latest gate verdict (`{}` until a gate is evaluated) |
| `budget_json` | run budget (`max_tasks` / `max_duration_s` / `max_total_tokens` / `max_cost_usd`; `{}` = unlimited) |
| `trials` | per-task stability repeats (`1..3`, default `1`) |

Legacy runs keep the `'{}'` / `1` defaults and behave exactly as before.

## SQLite: one active run per target

After the column migrations, startup closes legacy duplicates: among runs in
`queued` / `preparing` / `running`, only the newest per target survives (the
others are marked `status = 'error'` with
`superseded by an active run after upgrade`). A partial unique index is then
created:

```sql
CREATE UNIQUE INDEX IF NOT EXISTS run_active_target ON run(target_id)
  WHERE status IN ('queued', 'preparing', 'running');
```

This enforces one active run per target; new requests return `409 RUN_BUSY`.

## SQLite: experience lifecycle columns

The `experience` table gains lifecycle metadata via `PRAGMA table_info` +
`ALTER TABLE`: `scope`, `kind`, `status`, `tags_json`, `confidence`,
`source_run_id`, `source_candidate_id`, `source_change_id`, `applicability`,
`usage_count`, `success_count`, `updated_at`. Legacy rows are backfilled with
`updated_at = created_at`, and the index `experience_project_status_idx`
(`project_id`, `status`) is created. No other values are rewritten.

## SQLite: experience revision history

The `experience_version` table is created with `CREATE TABLE IF NOT EXISTS` and
stores immutable snapshots of the user-editable fields
(`UNIQUE(experience_id, version)`, descending lookup index). History is
append-only: create/update/merge/restore each append a row (create records
version 1; empty edits are deduplicated by content hash). Legacy experiences
have no snapshots until their next edit; older versions are never rewritten or
backfilled.
