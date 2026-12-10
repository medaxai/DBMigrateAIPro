# Running a migration — Oracle to PostgreSQL, with CDC

A walkthrough of one complete run in the desktop app: connect, choose objects,
load, verify, then keep the target current with change data capture.

The CLI equivalent of every step is in
[CDC_MIGRATION_RUNBOOK.md](CDC_MIGRATION_RUNBOOK.md). This guide is the
screen-by-screen version.

> **Screenshots.** Shots marked **[capture]** are not in the repo yet. Each one
> says exactly what to frame. Capture at 1440px wide or more, crop to the
> window rather than the whole desktop, and save to `docs/images/` under the
> filename given.

---

## Before you start

**Run the current build.** The app loads its code at startup, so a checkout
updated while it is open changes nothing until you restart. If something
behaves the way it did before a fix, close the app and open it again before
investigating anything else.

```bash
git -C D:\Our_Projects\migret pull --ff-only
```

**Know what you expect to move.** Get the real figure, not the estimate:

```sql
SELECT COUNT(*) FROM ERAS.AUDIT_LOG;
```

`ALL_TABLES.NUM_ROWS` is an optimiser statistic, not a count. It can be months
stale, and it is null on a table that was never analysed — so it is the wrong
number to plan against and the wrong number to judge a finished run by.

---

## Step 1 — Connect the source

Open **Manage → Connections**, add the Oracle source, and press **Test** before
saving. A connection that fails here fails later in a less obvious place.

![capture](images/01-connection-oracle.png)

> **[capture] `01-connection-oracle.png`** — the connection dialog with host,
> service name, user and schema filled in, showing the green *Connection
> successful* result. Blank the password field before capturing.

Repeat for the PostgreSQL target. The schema you name here is the schema the
objects land in.

---

## Step 2 — Discover the schema

Pick the source connection and press **Connect**. The object tree fills with
what is actually in the schema — tables with their row counts, then views,
routines, packages and sequences.

![capture](images/02-object-tree.png)

> **[capture] `02-object-tree.png`** — the left-hand OBJECTS pane after
> connecting, showing the table list with counts and the
> `19 object(s) selected` summary at the bottom.

If this comes back empty, the dialog says so in red and names the schema it
searched. That means the connection reached the database and the schema held
nothing — usually a connection pointing at a different schema than you meant,
or one that has been dropped.

---

## Step 3 — Choose objects and decide what CDC captures

Press **Start Migration** and the object picker opens. Tick the tables to
migrate; indexes, triggers, sequences and foreign keys come with them.

![capture](images/03-select-objects.png)

> **[capture] `03-select-objects.png`** — the *Select Objects* dialog with
> several tables ticked, the **CDC** column visible, and at least one table
> showing `· no PK` in Details so the greyed-out CDC box is in frame.

The **CDC** column is the important one. A table can only be captured if its
rows can be addressed, which means a primary key or a unique constraint:

| What you see | What it means |
|---|---|
| CDC box ticked | initial load, then streamed |
| CDC box clear | loaded once, never updated after |
| CDC box greyed, `· no PK` | **cannot** be captured — no row key |

A table with no key is loaded in full and then stops receiving changes. The
app warns you by name before the run starts; it does not silently drop it.

To capture such a table, give it a key first:

```sql
ALTER TABLE ERAS.TEST ADD CONSTRAINT PK_TEST PRIMARY KEY (SNO);
```

That fails if the column holds duplicates or nulls — deduplicate first, or add
a surrogate key column. Either way the target then needs the new shape, so
re-run the initial load for that table before starting the stream.

---

## Step 4 — Pick the mode

Bottom-left, under **MIGRATION MODE**:

| Mode | Use it when |
|---|---|
| **Initial load** | one-off copy; the source will not change again |
| **Initial load + CDC** | the usual choice — copy, then keep streaming |
| **CDC only** | the data is already loaded; attach a stream to it |

![capture](images/04-migration-mode.png)

> **[capture] `04-migration-mode.png`** — the MIGRATION MODE panel with
> *Initial Load + CDC* selected and the row estimate line beneath it.

**CDC only** needs the two sides to already agree. Starting a stream over a
target that is behind does not catch it up — CDC carries changes from a point
in time, not the history before it.

---

## Step 5 — Check the source is ready for capture

Before a run with CDC, confirm the source can be mined. This is read-only and
changes nothing:

```bash
python main.py cdc-preflight --source-host DESKTOP-U3NHLLG --source-db migret ^
  --source-user eras --source-pass eras --tables eras.AUDIT_LOG,eras.ORDERS
```

```
[ ok ] ARCHIVELOG mode
[ ok ] Minimal supplemental logging
[ ok ] CDC user privileges
[ ok ] Supplemental logging: ERAS.AUDIT_LOG   ALL COLUMNS logged
[ ok ] Row key: ERAS.AUDIT_LOG                primary key present
[warn] DDL during CDC
[ ok ] Start SCN                              captured SCN 50707724
RESULT: clear to start (1 warning(s))
```

Keep the **start SCN** — the stream begins there.

Every one of these conditions fails *silently* once streaming has begun, which
is why the check exists as its own step. A `[STOP]` is a blocker and will not
be waved through.

The DDL warning is permanent and worth taking seriously: DDL on a captured
table is not replicated, so altering one mid-stream desynchronises the target.

---

## Step 6 — Run the load and watch it

The progress window lists every table with its bar, rows, throughput, elapsed
time and status.

![Migration progress](images/06-migration-progress.png)

While a table is loading, the denominator is the source's **estimate** and is
shown as `~198K`. When the table finishes, the engine counts both sides and
replaces it with the verified figure, and the tilde disappears. So a finished
row reading `198K / 198K` has been checked, not assumed.

**`DONE` means verified.** Every table runs a `COUNT(*)` on both sides at the
end. A mismatch is an error, not a warning — a short load reports `INCOMPLETE`
and the CLI exits non-zero. If you see `DONE`, the counts agreed.

A run refuses to start against a target table that already holds rows, because
a load appends rather than replaces and would duplicate them. Use
`--drop-target` on the CLI, truncate the table, or migrate into an empty
schema.

---

## Step 7 — Read the log

The **Log** tab carries the per-table breakdown: initial load count, then the
inserts, updates and deletes CDC has applied since.

![Per-table breakdown](images/07-log-per-table-breakdown.png)

This is the table to reconcile against, because it separates what the load
copied from what the stream has carried since. The total at the bottom is the
sum of the initial load column.

---

## Step 8 — Verify independently

The tool's own verdict is worth having and is not the same as checking
yourself. Count both sides:

```bash
python main.py validate-all --level checksum
```

Or straight from the databases, which is the version to use when it matters:

```sql
-- Oracle
SELECT COUNT(*) FROM ERAS.AUDIT_LOG;
-- PostgreSQL
SELECT COUNT(*) FROM eras.audit_log;
```

Row counts catch a whole-table failure and nothing subtler — they match even
when a numeric was truncated or a date lost its time component. `--level
checksum` compares content; Merkle fingerprints prove a partition is
byte-identical.

---

## Step 9 — Start the stream

With the load verified, start CDC from the SCN preflight gave you:

```bash
python main.py cdc --source oracle --source-host DESKTOP-U3NHLLG ^
  --source-db migret --source-user eras --source-pass eras ^
  --target postgres --target-host 127.0.0.1 --target-db postgres ^
  --target-user postgres --target-pass postgres ^
  --tables "eras.AUDIT_LOG=eras.audit_log" --start-scn 50707724
```

```
CDC chain starting: oracle -> postgres, tables=['ERAS.AUDIT_LOG']
[retention] healthy: Lag 0s against 2375.2h retention
LogMiner: mining Oracle redo without CONTINUOUS_MINE (19c-compatible)
```

![capture](images/08-cdc-live.png)

> **[capture] `08-cdc-live.png`** — the CDC tab while streaming: status badge,
> captured vs applied counters, and the throughput chart with some movement in
> it.

### Confirm it is actually live

The status badge reads from a snapshot the running process rewrites every two
seconds. If that process stops, the file keeps its last value — so the panel
shows **STALE** with the snapshot's age once the writer has gone. Treat
`STALE` as *nothing is being replicated*, not as a display quirk.

Prove the path end to end rather than trusting the badge:

```sql
INSERT INTO ERAS.AUDIT_LOG (...) VALUES (...);
COMMIT;
```

then count the target. For a rigorous check there is a deterministic workload
whose correct outcome is known before it runs:

```bash
python scripts/cdc_validation.py setup
python scripts/cdc_validation.py baseline
#  ... initial load, then start cdc ...
python scripts/cdc_validation.py workload   # 100 inserts, 40 updates, 20 deletes
python scripts/cdc_validation.py verify     # exits non-zero on any mismatch
```

---

## Step 10 — Cut over

When the stream has caught up, prove it has drained before switching anything:

```bash
python main.py cdc-cutover --source-host DESKTOP-U3NHLLG --source-db migret ^
  --source-user eras --source-pass eras --target-host 127.0.0.1 ^
  --target-db postgres --target-user postgres --target-pass postgres ^
  --tables ERAS.CDC_VALIDATE=eras.cdc_validate,ERAS.DBM_HEARTBEAT=eras.dbm_heartbeat ^
  --heartbeat-table ERAS.DBM_HEARTBEAT
```

This captures a boundary SCN and waits for the applied checkpoint to reach it.
Cutover is a deliberate, human-approved action — the tool will not switch
production on its own.

One thing the load does not do for you: **reconcile sequences.** A sequence
left behind its data collides on the first insert after cutover, while every
row count and checksum still passes, because the data is right and the counter
is not.

```bash
python main.py reconcile-sequences
```

---

## When something looks wrong

| What you see | What it usually is |
|---|---|
| A finished table shows fewer rows than you expect | Compare against a real `COUNT(*)`, not `NUM_ROWS`. The estimate goes stale. |
| A table is not replicating | Is it in `--tables`? Does it have a primary key? Is the CDC process still running — does the panel say `STALE`? |
| CDC panel says `RUNNING` but nothing moves | Check the snapshot age. A killed process never writes `STOPPED`. |
| The object picker is empty | It names the schema it searched. Wrong schema in the connection, or the schema was dropped. |
| A fix you just merged has no effect | Restart the app. It loads its code at startup. |
| `ORA-00947: not enough values` | The table has more columns than your `VALUES` list. Name the columns explicitly. |

---

## Capturing the remaining screenshots

Eight slots are marked **[capture]** above. For each: frame the window only,
1440px wide or more, blank any password field, and save to `docs/images/`
under the filename in the note. Markdown references are already in place, so
the images appear as soon as the files exist.
