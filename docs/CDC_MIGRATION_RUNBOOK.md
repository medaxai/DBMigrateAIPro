# Oracle → PostgreSQL CDC migration runbook

Follows the reference architecture: assess → prepare source → load and stream
→ prepare target → validate → monitor → cutover.

Read **Known limits** at the bottom before you start. It is short and it
matters more than the rest.

---

## Before the window (do this the day before)

### 1. Assess and convert the schema

```bash
python main.py advise --input schema.sql
python main.py transpile -i package.sql -o package_pg.sql
python main.py verify-conversion -i package.sql --fail-on critical
```

`verify-conversion` reports what will not compile or will behave differently.
Deploy the reviewed PostgreSQL schema **before** loading data. Code conversion
and CDC are separate workstreams — do not let one block the other.

### 2. Prepare the source — run the preflight

```bash
python main.py cdc-preflight \
  --source-host ORA_HOST --source-db ORCL \
  --source-user cdc_user --source-pass '***' \
  --tables HR.EMPLOYEES,HR.DEPARTMENTS \
  --fix-sql preflight_fix.sql
```

Read-only; it changes nothing. It verifies ARCHIVELOG mode, database and
**per-table supplemental logging**, the CDC user's privileges, row-key
coverage, column types LogMiner cannot represent, and archive retention —
then captures the start SCN.

Exits non-zero on a blocker. Hand `preflight_fix.sql` to a DBA; re-run until
clear. **Do this the day before**, not in the window: every condition it
checks fails silently once streaming has started.

### 3. Prepare the target

Reviewed tables and types deployed. Plan to control FKs and triggers during
the bulk load and rebuild indexes after. Keep target writes blocked until
cutover — the application must not write to PostgreSQL while CDC is applying.

---

## The window

### 4. Initial full load

```bash
python main.py migrate \
  --source oracle --source-host ORA_HOST --source-db ORCL \
  --source-user hr --source-pass '***' \
  --target postgres --target-host PG_HOST --target-db appdb \
  --target-user app --target-pass '***' \
  --table HR.EMPLOYEES
```

The migrate step records the snapshot SCN so CDC can start exactly where the
snapshot ended. Do not take a snapshot by one route and start CDC by another
— that is the gap that loses changes.

### 5. Start CDC

```bash
python main.py cdc \
  --source oracle --source-host ORA_HOST --source-db ORCL \
  --source-user cdc_user --source-pass '***' \
  --target postgres --target-host PG_HOST --target-db appdb \
  --target-user app --target-pass '***' \
  --tables HR.EMPLOYEES=hr.employees,HR.DEPARTMENTS=hr.departments
```

Preflight runs again automatically and refuses to start on a blocker.
`--skip-preflight` exists; using it means you have verified the source another
way.

Start point precedence: `--start-scn` → durable checkpoint in
`_cdc_checkpoint` → the snapshot handoff SCN. A restart resumes from the
checkpoint, so it neither loses nor double-applies committed transactions.

### 6. Monitor

Open the live dashboard from the CDC panel in the desktop app, or watch the
log. Things to actually watch:

- **Source → target lag.** Rising steadily means apply is slower than capture.
- **Retention headroom.** The run now measures lag against how much archived
  redo the source still holds and reports `healthy` / `watch` / `critical` /
  `lost` in the status feed, logging an error on any actionable transition.
  This is the number that matters: 25 minutes of lag is comfortable against a
  four-hour window and nearly fatal against a thirty-minute one, and the lag
  figure alone cannot tell you which you have. Past `lost`, the stream cannot
  be resumed and the remedy is a fresh full load.
- **Errors and retries.** A growing error queue means rows are not landing.

### 7. Validate

```bash
python main.py validate-all \
  --source oracle --source-host ORA_HOST --source-db ORCL \
  --source-user hr --source-pass '***' \
  --target postgres --target-host PG_HOST --target-db appdb \
  --target-user app --target-pass '***' \
  --tables HR.EMPLOYEES=hr.employees,HR.DEPARTMENTS=hr.departments \
  --level checksum --output validation_report.txt
```

One run, every table, one verdict. It keeps going after a failure so every
problem surfaces in a single pass rather than one per re-run, and a table it
could not validate counts against the result — unvalidated is
indistinguishable from failed. Exits non-zero unless every table passed.

Checksum is the default depth on purpose. Row counts are necessary and not
sufficient: they match when a numeric was truncated, a timestamp lost its
time, or an empty string became NULL. Beyond the automated check, confirm by
hand: NULL vs empty string, numeric precision, timezone handling, and LOB
fidelity.

Use `validate` for a single table when you are investigating one result.

---

## Cutover

### 8. Stop writes and record the boundary

Stop Oracle application writes **and scheduled jobs**. Jobs are the ones
people forget.

### 9. Drain CDC through the boundary

```bash
python main.py cdc-cutover \
  --source-host ORA_HOST --source-db ORCL \
  --source-user cdc_user --source-pass '***' \
  --target-host PG_HOST --target-db appdb \
  --target-user app --target-pass '***' \
  --tables 'HR.EMPLOYEES=hr.employees,HR.DBM_HEARTBEAT=hr.dbm_heartbeat' \
  --heartbeat-table HR.DBM_HEARTBEAT
```

`--tables` is the same list given to `cdc`: it identifies the stream's
checkpoint (source + table set). A list that matches no checkpoint stops at
once and prints the checkpoints the target has.

Records the final committed SCN and waits until the target's durable
checkpoint reaches it. The checkpoint advances in the same transaction that
applies the data, so this is a fact rather than an estimate.

**Exits non-zero if it does not drain. Do not switch the application on a
non-zero exit.**

### 10. Reconcile and switch

1. **Sequences.** The single most common go-live failure. Every sequence must
   be set past the loaded data or the first application insert collides:
   ```bash
   python main.py reconcile-sequences \
     --target-host PG_HOST --target-db appdb \
     --target-user app --target-pass '***' --schema hr
   ```
   Exits non-zero if any sequence failed or has no owning column. An Oracle
   sequence usually converts to a bare `CREATE SEQUENCE` with no owner — those
   are reported for you to point at the right column, not skipped. Re-run with
   `--verify` after go-live as proof.
2. Re-enable constraints and triggers; verify indexes exist and are valid.
3. `ANALYZE` the database. A bulk load leaves the planner with no statistics,
   and this resolves more "PostgreSQL is slow" reports than anything else.
4. Switch the application endpoint. Run smoke tests.
5. Enable PostgreSQL writes only after acceptance.

### 11. Rollback

- **Before any target write:** fence the target and return to Oracle. Clean.
- **After target writes:** you cannot simply go back. It becomes a
  reconciliation or a reverse migration. Decide in advance who makes that call
  and on what signal.

---

## Known limits

Read these. They are the honest edges of the tool.

- **Not exactly-once under all failures.** The checkpoint is atomic with the
  apply, so a clean restart neither loses nor duplicates committed
  transactions. A target crash mid-apply can still require reconciliation.
  Validate after cutover regardless.
- **Not zero downtime.** The window between stopping writes and switching the
  endpoint is real. Plan for minutes.
- **DDL is not replicated.** DDL on a captured table during CDC will
  desynchronise the target. Freeze it, or apply each change to both sides
  deliberately.
- **LOB, LONG, XMLTYPE and ROWID columns do not stream usable values.**
  LogMiner does not give us the data. Move them in the full load and re-sync
  at cutover, or exclude the table from CDC. Preflight warns per column.
- **A table with no primary key or unique constraint cannot be captured.**
  UPDATE and DELETE have no way to address the row. Preflight blocks on this.
- **Sequences are not replicated.** They are reconciled at cutover, by you,
  in step 10.
- **Oracle RAC and ASM are not exercised** by our testing. Single instance
  and CDB/PDB have been.

If something in the window does not match this document, stop and reconcile
rather than improvising. The target is recoverable right up until the moment
the application writes to it.
