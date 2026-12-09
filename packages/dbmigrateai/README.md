# dbmigrateai

The DBMigrateAI Oracle → PostgreSQL migration model, as a Python package.

```bash
pip install dbmigrateai            # converter, verifier, knowledge, CDC diagnostics
pip install "dbmigrateai[gguf]"    # + run the local fine-tuned GGUF model on CPU/GPU
```

```python
from dbmigrateai import MigrationModel

m = MigrationModel()
print(m.info())                                   # which backend is answering

m.ask("How do I convert CONNECT BY to PostgreSQL?")   # cited, from the bundled corpus
for c in m.convert(open("hr_pkg.sql").read()):        # deterministic PL/SQL -> PL/pgSQL
    print(c.object_name, c.outcome, c.ok)
m.convert_ddl("CREATE BITMAP INDEX ix ON emp(dept_id)")
m.diagnose_cdc(status_path="~/.dbmigrate_pro/cdc_status.json").render()
```

```bash
dbmigrateai info
dbmigrateai ask "what replaces DBMS_OUTPUT.PUT_LINE?"
dbmigrateai convert hr_pkg.sql --format json
dbmigrateai diagnose-cdc --status-path cdc_status.json
```

## What is in the package

| Part | What it does | Needs |
|---|---|---|
| PL/SQL converter | procedures, functions, packages, triggers, blocks → PL/pgSQL | nothing |
| Conversion verifier | flags every way a conversion could break in production | nothing |
| DDL converters | indexes (bitmap, function-based, reverse...) and partitioned tables | nothing |
| Knowledge corpus | curated Oracle→PG rules, conversion catalog, the PostgreSQL manual, articles; hybrid BM25 + vector search | nothing (`[embeddings]` for MiniLM) |
| CDC diagnostics | verdict + findings + cited evidence for a stalled/erroring stream | nothing |
| Local model | answers and drafts with the fine-tuned GGUF model | `[gguf]` + an installed model |
| AI repair | fixes a routine PostgreSQL rejected, proven in your rolled-back sandbox | a generative backend |
| Training | QLoRA fine-tune on the bundled corpus, GGUF export | `[train]` + a GPU |

## Backends

`MigrationModel` answers with the strongest backend it has:

1. a provider you pass: `MigrationModel(provider=build_provider("anthropic", "claude-sonnet-5-5"))`
   (key read from `ANTHROPIC_API_KEY`; extras `[anthropic]`, `[openai]`);
2. the local GGUF model: `dbmigrateai model install ./dbmigrateai.gguf`
   (or a URL with `--sha256`; the file is verified before it is installed);
3. otherwise the rules floor: curated house answers and quoted, cited passages.
   Nothing is invented. Generative-only features say so instead of guessing.

## Training your own weights

```bash
pip install "dbmigrateai[train]"         # on a machine with a 24 GB GPU
dbmigrateai train --workdir run1          # QLoRA on the bundled corpus
dbmigrateai train --workdir run1 --export-gguf --llama-cpp /path/to/llama.cpp
dbmigrateai model install run1/dbmigrateai.gguf
```

## What it never does

It never moves rows, never runs SQL against your databases, and never puts
row data or credentials into a prompt. Conversions and repairs come back to
you for review. CDC log lines are redacted before any model sees them, and
the CDC verdict always comes from the deterministic rules.
