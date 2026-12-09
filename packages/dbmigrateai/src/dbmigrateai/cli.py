"""``dbmigrateai`` command line."""
from __future__ import annotations

import argparse
import gzip
import json
import shutil
import sys
from pathlib import Path
from typing import List, Optional


def _model(args):
    from .model import MigrationModel
    return MigrationModel(model_path=getattr(args, "model", None))


def _read(path: str) -> str:
    return sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8", errors="replace")


def cmd_info(args) -> int:
    print(json.dumps(_model(args).info(), indent=2))
    return 0


def cmd_ask(args) -> int:
    a = _model(args).ask(" ".join(args.question))
    print(a.text)
    if a.sources:
        print("\nSources: " + "; ".join(f"{s['title']} ({s['source']})" for s in a.sources))
    print(f"\n[answered by: {a.backend}]", file=sys.stderr)
    return 0


def cmd_search(args) -> int:
    for i, h in enumerate(_model(args).search(" ".join(args.query), k=args.k), 1):
        print(f"[{i}] {h['title']}  ({h['source']}, coverage {h['coverage']})")
        print("    " + h["text"][:400].replace("\n", "\n    "))
    return 0


def cmd_convert(args) -> int:
    results = _model(args).convert(_read(args.file), verify=not args.no_verify)
    if args.format == "json":
        print(json.dumps([r.to_dict() for r in results], indent=2))
    else:
        for r in results:
            print(f"-- === {r.object_type.upper()} {r.object_name}"
                  + (f"  [{r.outcome}]" if r.outcome else "") + " ===")
            print(r.postgres)
            for w in r.warnings:
                print(f"-- WARNING: {w}")
            for b in r.blockers:
                print(f"-- BLOCKER: {b}")
            for f in r.findings:
                print(f"-- {f['severity'].upper()} {f['rule_id']}: {f['message']}")
            print()
    return 0 if all(r.ok for r in results) else 1


def cmd_convert_ddl(args) -> int:
    r = _model(args).convert_ddl(_read(args.file))
    print(r.postgres)
    for w in r.warnings:
        print(f"-- NOTE: {w}")
    return 0


def cmd_diagnose(args) -> int:
    preflight = json.loads(Path(args.preflight_json).read_text(encoding="utf-8")) \
        if args.preflight_json else None
    d = _model(args).diagnose_cdc(status_path=args.status_path, preflight=preflight,
                                  checkpoint_scn=args.checkpoint_scn,
                                  checkpoint_read=args.checkpoint_scn is not None,
                                  explain=args.explain)
    print(json.dumps(d.to_dict(), indent=2) if args.format == "json" else d.render())
    return {"healthy": 0, "degraded": 1, "stalled": 2, "failed": 2}.get(d.verdict, 3)


def cmd_model_install(args) -> int:
    from .weights import install_model
    dest = install_model(args.source, sha256=args.sha256, force=args.force)
    print(f"Installed model at {dest}")
    return 0


def cmd_model_path(args) -> int:
    from .weights import find_model, installed_model_path
    p = find_model()
    print(p if p else f"(no model installed; expected at {installed_model_path()})")
    return 0 if p else 1


def bundled_training_corpus(dest: Path) -> Path:
    """Write the fine-tuning corpus shipped with the package to *dest*."""
    from importlib import resources
    src = resources.files("dbmigrateai").joinpath("data/sft.jsonl.gz")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as raw, gzip.open(raw, "rb") as gz, open(dest, "wb") as out:
        shutil.copyfileobj(gz, out)
    return dest


def cmd_train(args) -> int:
    """Fine-tune the model (QLoRA) or export it to GGUF: needs a GPU and the
    [train] extra. ``--corpus-only`` just writes the training corpus."""
    corpus = Path(args.corpus) if args.corpus else bundled_training_corpus(
        Path(args.workdir) / "dbmigrateai_sft.jsonl")
    if args.corpus_only:
        print(f"Training corpus: {corpus}")
        return 0
    from ._core.ai.training import finetune
    argv = ["--corpus", str(corpus), "--output", str(Path(args.workdir) / "dbmigrateai-lora"),
            "--base", args.base, "--epochs", str(args.epochs)]
    if args.eval:
        argv += ["--eval", args.eval]
    if args.max_steps:
        argv += ["--max-steps", str(args.max_steps)]
    if args.export_gguf:
        argv = ["--export-gguf", "--adapter", str(Path(args.workdir) / "dbmigrateai-lora"),
                "--gguf-out", str(Path(args.workdir) / "dbmigrateai.gguf")]
        if args.llama_cpp:
            argv += ["--llama-cpp", args.llama_cpp]
    finetune.main(argv)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dbmigrateai",
                                description="DBMigrateAI: the Oracle -> PostgreSQL migration model")
    p.add_argument("--model", default=None, help="GGUF model file (default: the installed model)")
    p.add_argument("--verbose", "-v", action="store_true", help="show engine log lines")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("info", help="what is installed and which backend answers")
    s.set_defaults(fn=cmd_info)

    s = sub.add_parser("ask", help="ask a migration question")
    s.add_argument("question", nargs="+")
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("search", help="search the bundled knowledge corpus")
    s.add_argument("query", nargs="+")
    s.add_argument("-k", type=int, default=5)
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("convert", help="convert Oracle PL/SQL to PL/pgSQL (file or - for stdin)")
    s.add_argument("file")
    s.add_argument("--no-verify", action="store_true")
    s.add_argument("--format", choices=["text", "json"], default="text")
    s.set_defaults(fn=cmd_convert)

    s = sub.add_parser("convert-ddl", help="convert an Oracle CREATE INDEX / partitioned table")
    s.add_argument("file")
    s.set_defaults(fn=cmd_convert_ddl)

    s = sub.add_parser("diagnose-cdc", help="explain a stalled or erroring CDC stream")
    s.add_argument("--status-path", default=None)
    s.add_argument("--preflight-json", default=None)
    s.add_argument("--checkpoint-scn", type=int, default=None)
    s.add_argument("--explain", action="store_true", help="add a model explanation")
    s.add_argument("--format", choices=["text", "json"], default="text")
    s.set_defaults(fn=cmd_diagnose)

    m = sub.add_parser("model", help="install or locate the local GGUF model")
    msub = m.add_subparsers(dest="model_cmd", required=True)
    s = msub.add_parser("install", help="install from a path, or a URL with --sha256")
    s.add_argument("source")
    s.add_argument("--sha256", default=None)
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_model_install)
    s = msub.add_parser("path", help="print the model in use")
    s.set_defaults(fn=cmd_model_path)

    s = sub.add_parser("train", help="fine-tune (GPU + [train] extra) or export to GGUF")
    s.add_argument("--workdir", default=".")
    s.add_argument("--corpus", default=None, help="chat-JSONL corpus (default: bundled)")
    s.add_argument("--corpus-only", action="store_true", help="only write the bundled corpus")
    s.add_argument("--base", default="Qwen/Qwen2.5-Coder-7B-Instruct",
                   help="base model (Apache-2.0 default; non-commercial bases are refused)")
    s.add_argument("--eval", default=None, help="held-out chat-JSONL")
    s.add_argument("--max-steps", type=int, default=None, help="dry run: stop after N steps")
    s.add_argument("--epochs", type=float, default=3.0)
    s.add_argument("--export-gguf", action="store_true")
    s.add_argument("--llama-cpp", default=None)
    s.set_defaults(fn=cmd_train)
    return p


def _prepare_console(verbose: bool) -> None:
    # Answers quote the corpus (arrows, dashes, accents); a Windows console
    # defaults to a legacy code page that cannot print them.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if not verbose:
        # The engines log every warning they also return; the CLI prints the
        # returned ones, so the log lines are noise unless asked for.
        from loguru import logger
        logger.disable("dbmigrateai")


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    _prepare_console(args.verbose)
    try:
        return int(args.fn(args) or 0)
    except Exception as exc:          # a CLI prints the reason, not a traceback
        from .model import GenerativeModelRequired
        if isinstance(exc, (GenerativeModelRequired, FileExistsError, FileNotFoundError, ValueError)):
            print(f"dbmigrateai: {exc}", file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    sys.exit(main())
