"""
Fine-tuning dataset builder.

Turns DBMigrateAIPro's owned knowledge (the curated :data:`KNOWLEDGE` base) into
instruction→response training pairs in chat-JSONL format — the input to the
LoRA/QLoRA fine-tune that makes the local model *the DBMigrateAIPro model*.

This runs with no GPU and no network. Today it draws from the curated knowledge
base; the same builder is where we later fold in additional owned corpora
(transpiler before/after fixtures, the Oracle→PG quirk registry, whitepapers),
each contributing more instruction pairs. Multiple natural phrasings per house
answer teach the model the *answer*, not a single prompt's wording.

Output format (one JSON object per line)::

    {"messages": [
        {"role": "system",    "content": "<SYSTEM_PROMPT>"},
        {"role": "user",      "content": "<instruction>"},
        {"role": "assistant", "content": "<house answer>"}
    ]}
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from ai.local.rules_fallback import KNOWLEDGE, KnowledgeEntry

SYSTEM_PROMPT = (
    "You are DBMigrateAIPro, an expert assistant for Oracle-to-PostgreSQL "
    "database migration. You run locally on the user's machine. Answer "
    "precisely and technically, prefer paste-able SQL, and never invent "
    "Oracle licensing costs."
)


# Natural-language phrasings per knowledge entry. Each phrasing pairs with the
# entry's house answer to form a training example. Keyed by KnowledgeEntry.name.
INSTRUCTION_TEMPLATES: Dict[str, List[str]] = {
    "greeting": ["hi", "hello there"],
    "capabilities": [
        "what can you help me with?",
        "what are your capabilities?",
        "help",
    ],
    "type_mapping": [
        "how do I map Oracle data types to PostgreSQL?",
        "what does Oracle NUMBER become in PostgreSQL?",
        "give me the Oracle to Postgres type mapping",
    ],
    "plsql_swaps": [
        "how do I convert PL/SQL to PL/pgSQL?",
        "what's the PostgreSQL equivalent of NVL and DECODE?",
        "list the common PL/SQL to PL/pgSQL function swaps",
    ],
    "packages": [
        "how do I migrate an Oracle package to PostgreSQL?",
        "PostgreSQL has no CREATE PACKAGE, what do I do?",
        "how do I handle package state in Postgres?",
    ],
    "sequences": [
        "how do I migrate Oracle sequences?",
        "I'm getting duplicate key errors after migration, why?",
        "how do I resync sequences after a data load?",
    ],
    "validation": [
        "how do I validate a migration?",
        "are row counts enough to prove the data is correct?",
        "what is Merkle validation?",
    ],
    "cdc_cutover": [
        "how do I do a zero-downtime migration?",
        "how does CDC cutover work?",
        "how do I minimize downtime during cutover?",
    ],
    "assessment": [
        "where do I start with an Oracle migration?",
        "what should I assess before migrating?",
        "what goes into a migration assessment?",
    ],
    "timeline": [
        "how long does an Oracle to PostgreSQL migration take?",
        "how do I estimate the migration timeline?",
        "how many weeks for a migration?",
    ],
    "triggers": [
        "how do I migrate Oracle triggers to PostgreSQL?",
        "what happens to :NEW and :OLD in PostgreSQL triggers?",
    ],
    "materialized_views": [
        "how do I migrate Oracle materialized views to PostgreSQL?",
        "what's the PostgreSQL equivalent of fast refresh / refresh on commit?",
    ],
    "db_links_fdw": [
        "how do I migrate Oracle database links to PostgreSQL?",
        "what replaces a DB link in PostgreSQL?",
    ],
    "synonyms": [
        "how do I migrate Oracle synonyms to PostgreSQL?",
        "PostgreSQL has no synonyms, what do I use instead?",
    ],
    "dates_timezones": [
        "why should Oracle DATE map to TIMESTAMP in PostgreSQL?",
        "how do I handle Oracle dates and timezones in PostgreSQL?",
    ],
    "nulls_empty_strings": [
        "how does Oracle handle empty strings vs NULL compared to PostgreSQL?",
        "why do empty strings behave differently after migrating to PostgreSQL?",
    ],
    "character_set": [
        "how do I handle character set / encoding in an Oracle to PostgreSQL migration?",
        "what encoding should the target PostgreSQL database use?",
    ],
    "dynamic_sql": [
        "how do I convert EXECUTE IMMEDIATE to PostgreSQL?",
        "how does dynamic SQL work in PL/pgSQL?",
    ],
}


@dataclass
class TrainingExample:
    instruction: str
    response: str
    tags: List[str] = field(default_factory=list)

    def to_chat(self) -> Dict[str, object]:
        return {
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": self.instruction},
                {"role": "assistant", "content": self.response},
            ]
        }


def _instructions_for(entry: KnowledgeEntry) -> List[str]:
    templates = INSTRUCTION_TEMPLATES.get(entry.name)
    if templates:
        return templates
    # Fallback phrasing derived from the entry's tags — guarantees coverage
    # even for entries we haven't hand-authored prompts for yet.
    topic = entry.tags[0] if entry.tags else entry.name.replace("_", " ")
    return [f"tell me about {topic} in an Oracle to PostgreSQL migration"]


def build_examples(knowledge: Optional[List[KnowledgeEntry]] = None) -> List[TrainingExample]:
    """Build instruction pairs from the curated knowledge base only.

    Kept knowledge-only for callers (and tests) that want just the house Q&A.
    For the full multi-source corpus, use :func:`build_all_examples`.
    """
    entries = knowledge if knowledge is not None else KNOWLEDGE
    examples: List[TrainingExample] = []
    for entry in entries:
        for instruction in _instructions_for(entry):
            examples.append(
                TrainingExample(instruction=instruction, response=entry.answer, tags=list(entry.tags))
            )
    return examples


def build_all_examples() -> List[TrainingExample]:
    """Aggregate every owned corpus source into one training set.

    Sources: curated knowledge base + real transpiler before/after pairs +
    type-mapping Q&A + self-healing issue→fix pairs. Imported lazily to avoid a
    circular import (corpus_sources imports TrainingExample from this module).
    """
    from .corpus_sources import (
        blog_examples,
        catalog_examples,
        ddl_conversion_examples,
        issue_examples,
        transpiler_examples,
        type_mapping_examples,
    )

    examples: List[TrainingExample] = []
    examples.extend(build_examples())
    examples.extend(transpiler_examples())
    examples.extend(ddl_conversion_examples())
    examples.extend(type_mapping_examples())
    examples.extend(issue_examples())
    examples.extend(blog_examples())
    examples.extend(catalog_examples())
    return examples


def build_dataset(
    out_path: str | Path,
    examples: Optional[List[TrainingExample]] = None,
) -> int:
    """Write the chat-JSONL training file. Returns the number of examples written.

    Defaults to the full multi-source corpus (:func:`build_all_examples`).
    """
    examples = examples if examples is not None else build_all_examples()
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        for ex in examples:
            fh.write(json.dumps(ex.to_chat(), ensure_ascii=False) + "\n")
    return len(examples)


if __name__ == "__main__":  # pragma: no cover - manual invocation
    target = Path(__file__).resolve().parents[2] / "data" / "training" / "dbmigrateai_sft.jsonl"
    n = build_dataset(target)
    print(f"Wrote {n} training examples to {target}")
