"""Generate the vendored core and frozen data of the ``dbmigrateai`` package.

The repository stays the single source of truth. This script copies a fixed
manifest of dependency-light modules (the rules knowledge, retrieval stack,
deterministic PL/SQL converter and verifier, CDC evidence types, repair and
CDC-diagnostics agents, provider adapters and training pipeline) into
``src/dbmigrateai/_core`` with their ``ai.`` / ``schema.`` / ``cdc.`` imports
rewritten to the package namespace, and freezes the knowledge corpus and the
fine-tuning corpus into package data.

It then checks the result: every internal import must resolve to a vendored
module, except a short allow-list of imports that are guarded and optional
(they only feed the live corpus, which the snapshot replaces). A module added
upstream that the package cannot satisfy fails the build instead of failing
for a user at import time.

Run it before building a release (``setup.py`` also runs it automatically
when built from a repository checkout)::

    python packages/dbmigrateai/build_package.py
    python -m build packages/dbmigrateai
"""
from __future__ import annotations

import ast
import gzip
import json
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
PKG = HERE / "src" / "dbmigrateai"
CORE = PKG / "_core"
NS = "dbmigrateai._core"

#: Repository modules shipped in the package, by path.
MANIFEST = [
    # provider adapters (cloud SDKs are imported lazily, as optional extras)
    "ai/providers/__init__.py", "ai/providers/base.py", "ai/providers/openai_provider.py",
    "ai/providers/anthropic_provider.py", "ai/providers/mock_provider.py",
    "ai/providers/pricing.py", "ai/providers/registry.py",
    # the local model: GGUF provider, rules floor, retrieval-grounded answers
    "ai/local/__init__.py", "ai/local/dbmigrateai.py", "ai/local/rules_fallback.py",
    "ai/local/grounded.py",
    # retrieval: chunking, embeddings, SQLite / pgvector stores, hybrid search
    "ai/copilot/kb.py", "ai/copilot/kb_pg.py",
    # agents
    "ai/repair_agent.py", "ai/cdc_diagnostics.py", "ai/issue_registry.py",
    # training pipeline (heavy ML deps are imported lazily, extra [train])
    "ai/training/__init__.py", "ai/training/dataset_builder.py",
    "ai/training/corpus_sources.py", "ai/training/finetune.py",
    # the deterministic Oracle -> PostgreSQL converter and its verifier
    "schema/transpiler.py", "schema/dbms_map.py", "schema/identifiers.py",
    "schema/outer_join.py", "schema/package_calls.py", "schema/package_converter.py",
    "schema/package_types.py", "schema/type_converter.py",
    "schema/conversion_verifier.py", "schema/compat_pack.py",
    "schema/index_converter.py", "schema/partition_converter.py",
    # modules the converter imports (directly or lazily), added since 2026-11
    "schema/type_methods.py", "schema/savepoints.py", "schema/dbms_sql.py",
    "schema/dictionary_views.py", "schema/gtt.py", "schema/compat_packages.py",
    "schema/null_concat.py", "schema/ora_date.py", "schema/spatial_map.py",
    "schema/cond_compile.py", "schema/synonyms.py", "schema/metadata_migrator.py",
    "schema/pivot.py", "schema/model_match.py", "schema/dml_error_log.py",
    "schema/multi_insert.py", "schema/partitioning.py", "schema/trigger_converter.py",
    "schema/local_subprograms.py", "schema/txn_blocks.py",
    # CDC evidence the diagnostics read
    "cdc/metrics.py", "cdc/retention_guard.py", "cdc/preflight.py",
]

#: Packages whose repository ``__init__`` imports far more than we ship; the
#: package gets an empty one instead.
EMPTY_INITS = ["ai", "ai/copilot", "schema", "cdc"]

#: Internal imports that may stay unresolved: each sits in a try/except and
#: only feeds the live corpus, which the frozen snapshot replaces.
OPTIONAL_IMPORTS = {
    f"{NS}.ai.copilot.blog_text",
    f"{NS}.schema.conversion_catalog",
}

_INTERNAL = ("ai", "schema", "cdc")
_IMPORT_RE = re.compile(r"^(\s*)(from|import)\s+(ai|schema|cdc)(?=[.\s])", re.M)


def rewrite_imports(source: str) -> str:
    """``from ai.x import y`` -> ``from dbmigrateai._core.ai.x import y``."""
    return _IMPORT_RE.sub(lambda m: f"{m.group(1)}{m.group(2)} {NS}.{m.group(3)}", source)


def _module_of(path: Path) -> str:
    rel = path.relative_to(PKG.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolves(module: str, root: Path) -> bool:
    p = root.joinpath(*module.split("."))
    return p.with_suffix(".py").is_file() or (p / "__init__.py").is_file()


def unresolved_imports(root: Path = PKG.parent) -> list[str]:
    """Internal imports in the vendored core that point at nothing."""
    bad = []
    for f in sorted((root / "dbmigrateai" / "_core").rglob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        pkg = _module_of(f) if f.name == "__init__.py" else _module_of(f).rsplit(".", 1)[0]
        for node in ast.walk(tree):
            targets = []
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    base = pkg.split(".")
                    base = base[: len(base) - (node.level - 1)]
                    mod = ".".join(base + ([node.module] if node.module else []))
                else:
                    mod = node.module or ""
                if mod.startswith(NS):
                    # "from pkg import name" may name a submodule or an attribute
                    targets.append((mod, [f"{mod}.{a.name}" for a in node.names]))
            elif isinstance(node, ast.Import):
                targets += [(a.name, []) for a in node.names if a.name.startswith(NS)]
            for mod, subs in targets:
                if mod in OPTIONAL_IMPORTS or _resolves(mod, root):
                    continue
                if subs and all(s in OPTIONAL_IMPORTS for s in subs):
                    continue
                bad.append(f"{f.relative_to(root)}: {mod}")
            # a bare repo-namespace import that escaped the rewrite
            if isinstance(node, (ast.Import, ast.ImportFrom)) and not getattr(node, "level", 0):
                names = [node.module] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
                for n in names:
                    if n and n.split(".")[0] in _INTERNAL:
                        bad.append(f"{f.relative_to(root)}: unrewritten import {n}")
    return bad


def vendor() -> int:
    if CORE.exists():
        shutil.rmtree(CORE)
    for rel in MANIFEST:
        src = REPO / rel
        if not src.is_file():
            raise SystemExit(f"manifest entry missing from the repository: {rel}")
        dst = CORE / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        header = (f"# Vendored from the DBMigrateAIPro repository: {rel}\n"
                  f"# Generated by packages/dbmigrateai/build_package.py - edit the original.\n")
        dst.write_text(header + rewrite_imports(src.read_text(encoding="utf-8")), encoding="utf-8")
    for rel in [""] + EMPTY_INITS:
        init = CORE / rel / "__init__.py"
        if not init.exists():
            init.parent.mkdir(parents=True, exist_ok=True)
            init.write_text("", encoding="utf-8")
    return len(MANIFEST)


def freeze_data() -> dict:
    """The knowledge corpus and the fine-tuning corpus, as of this build."""
    sys.path.insert(0, str(REPO))
    try:
        from ai.copilot.kb import gather_default_corpus, write_corpus_snapshot
        from ai.training.dataset_builder import build_all_examples
        docs = gather_default_corpus()
        n_docs = write_corpus_snapshot(CORE / "ai" / "copilot" / "corpus" / "snapshot.jsonl.gz", docs)
        examples = build_all_examples()
        sft = PKG / "data" / "sft.jsonl.gz"
        sft.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(sft, "wt", encoding="utf-8") as fh:
            for ex in examples:
                fh.write(json.dumps(ex.to_chat(), ensure_ascii=False) + "\n")
    finally:
        sys.path.remove(str(REPO))
    return {"corpus_documents": n_docs, "training_examples": len(examples)}


def copy_license() -> None:
    lic = REPO / "LICENSE"
    if lic.is_file():
        shutil.copyfile(lic, HERE / "LICENSE")


def generate() -> dict:
    n = vendor()
    stats = freeze_data()
    copy_license()
    bad = unresolved_imports()
    if bad:
        raise SystemExit("vendored core has unresolved imports:\n  " + "\n  ".join(bad))
    stats["vendored_modules"] = n
    (PKG / "_build_info.json").write_text(json.dumps(stats, indent=2), encoding="utf-8")
    return stats


def repo_available() -> bool:
    return (REPO / "ai" / "copilot" / "kb.py").is_file()


if __name__ == "__main__":
    print(json.dumps(generate(), indent=2))
