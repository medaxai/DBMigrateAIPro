"""
QLoRA fine-tune for the DBMigrateAIPro local model.

Turns the owned corpus into a LoRA adapter on top of an open-weights base,
producing *the DBMigrateAIPro model*. Realistic on one 24-48 GB GPU (rentable
by the hour): 4-bit base + LoRA adapters. The plan, gates and data rules are
in docs/specs/v2.1_model_training_run.md.

This module is **import-safe**: heavy ML deps (torch, transformers, peft, trl,
bitsandbytes) are imported only inside :func:`run_finetune` and
:func:`merge_adapter`. Everything that decides *what* is trained - record
validation, the prompt/completion split, the eval split, the base-model
license check and the run manifest - is pure Python and unit-tested.

Typical flow (on a GPU box)::

    pip install -r requirements-train.txt
    python -m ai.training.finetune --corpus train.jsonl --eval heldout.jsonl

Then export the shipped model (needs a built llama.cpp checkout)::

    python -m ai.training.finetune --export-gguf --llama-cpp /path/to/llama.cpp
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from loguru import logger

from .dataset_builder import SYSTEM_PROMPT, build_all_examples

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CORPUS = _REPO_ROOT / "data" / "training" / "dbmigrateai_sft.jsonl"
DEFAULT_OUTPUT = _REPO_ROOT / "models" / "dbmigrateai-lora"

#: Apache-2.0, strongest of the permissively licensed candidates at code.
DEFAULT_BASE = "Qwen/Qwen2.5-Coder-7B-Instruct"

#: Bases whose license forbids commercial use. A product model must not be
#: built on them; the default used to be the first of these. Checked on the
#: Hugging Face model cards 2026-11-12 (license tag ``qwen-research``).
NON_COMMERCIAL_BASES = frozenset({
    "Qwen/Qwen2.5-3B-Instruct", "Qwen/Qwen2.5-3B",
    "Qwen/Qwen2.5-Coder-3B-Instruct", "Qwen/Qwen2.5-Coder-3B",
})


@dataclass
class FinetuneConfig:
    """All knobs for a QLoRA run. Defaults target a 7B base on one 24-48 GB GPU."""

    base_model: str = DEFAULT_BASE
    #: Pin the base to a commit so a run is reproducible; None = latest.
    base_revision: Optional[str] = None
    corpus_path: Path = DEFAULT_CORPUS
    #: Held-out file (same chat-JSONL format). None = carve ``eval_fraction``
    #: out of the corpus instead.
    eval_path: Optional[Path] = None
    eval_fraction: float = 0.05
    output_dir: Path = DEFAULT_OUTPUT
    epochs: float = 3.0
    #: Stop after this many optimizer steps (dry runs); None = full epochs.
    max_steps: Optional[int] = None
    learning_rate: float = 2e-4
    batch_size: int = 2
    grad_accum: int = 8
    max_seq_len: int = 2048
    # LoRA: attention and MLP projections (attention-only under-fits code)
    lora_r: int = 16
    lora_alpha: int = 32
    lora_dropout: float = 0.05
    lora_targets: List[str] = field(
        default_factory=lambda: ["q_proj", "k_proj", "v_proj", "o_proj",
                                 "gate_proj", "up_proj", "down_proj"]
    )
    # 4-bit base (QLoRA). Needs CUDA + bitsandbytes; ignored without CUDA.
    load_in_4bit: bool = True
    seed: int = 42
    #: Train on a base listed in NON_COMMERCIAL_BASES anyway (research only).
    allow_non_commercial_base: bool = False


# ── Corpus prep (pure-Python, always available) ──────────────────────────────

def write_corpus(path: Optional[Path] = None) -> int:
    """Materialise the full owned corpus to chat-JSONL. Returns example count."""
    out = Path(path) if path else DEFAULT_CORPUS
    out.parent.mkdir(parents=True, exist_ok=True)
    examples = build_all_examples()

    with out.open("w", encoding="utf-8") as fh:
        for ex in examples:
            fh.write(json.dumps(ex.to_chat(), ensure_ascii=False) + "\n")
    logger.info(f"[finetune] wrote {len(examples)} examples to {out}")
    return len(examples)


def load_records(path: Path) -> List[dict]:
    """Chat-JSONL records (``{"messages": [...]}``), plain or gzipped."""
    import gzip
    path = Path(path)
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def to_prompt_completion(record: dict) -> Dict[str, list]:
    """Split one chat record into TRL's conversational prompt/completion form.

    The loss is then computed on the completion (the final assistant turn)
    only. Training on the whole text teaches the model to reproduce our
    system prompt and the user's question, which wastes capacity and, for
    repair records, rewards copying the broken input.
    """
    msgs = record.get("messages") if isinstance(record, dict) else None
    if not isinstance(msgs, list) or len(msgs) < 2:
        raise ValueError("record needs a 'messages' list with a prompt and an answer")
    for m in msgs:
        if not isinstance(m, dict) or m.get("role") not in ("system", "user", "assistant", "tool") \
                or not isinstance(m.get("content"), str):
            raise ValueError(f"malformed message: {m!r}"[:200])
    if msgs[-1]["role"] != "assistant" or not msgs[-1]["content"].strip():
        raise ValueError("the last message must be a non-empty assistant answer")
    if not any(m["role"] == "user" for m in msgs[:-1]):
        raise ValueError("the prompt has no user turn")
    return {"prompt": msgs[:-1], "completion": [msgs[-1]]}


def split_eval(records: Sequence[dict], fraction: float, seed: int = 42) -> Tuple[list, list]:
    """Deterministic train/eval split (same seed, same corpus -> same split)."""
    rows = list(records)
    if fraction <= 0 or len(rows) < 2:
        return rows, []
    rng = random.Random(seed)
    idx = list(range(len(rows)))
    rng.shuffle(idx)
    n_eval = max(1, int(round(len(rows) * fraction)))
    held = set(idx[:n_eval])
    return ([r for i, r in enumerate(rows) if i not in held],
            [r for i, r in enumerate(rows) if i in held])


def _norm_key(record: dict) -> str:
    text = " ".join(m.get("content", "") for m in record.get("messages", [])
                    if m.get("role") != "system")
    return hashlib.sha256(" ".join(text.lower().split()).encode("utf-8")).hexdigest()


def leakage(train: Sequence[dict], held: Sequence[dict]) -> int:
    """How many held-out records also appear (whitespace/case-normalised) in train."""
    seen = {_norm_key(r) for r in train}
    return sum(1 for r in held if _norm_key(r) in seen)


def check_base_license(config: FinetuneConfig) -> None:
    if config.base_model in NON_COMMERCIAL_BASES and not config.allow_non_commercial_base:
        raise ValueError(
            f"{config.base_model} is licensed for non-commercial use only and cannot be the "
            f"base of a product model; use {DEFAULT_BASE} (Apache-2.0) or pass "
            f"--allow-non-commercial-base for research")


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _git_sha() -> Optional[str]:
    import subprocess
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=_REPO_ROOT, capture_output=True,
                              text=True, timeout=10).stdout.strip() or None
    except Exception:
        return None


def _package_versions() -> Dict[str, Optional[str]]:
    from importlib import metadata
    out: Dict[str, Optional[str]] = {}
    for name in ("torch", "transformers", "peft", "trl", "datasets", "accelerate",
                 "bitsandbytes"):
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = None
    return out


def build_manifest(config: FinetuneConfig, *, n_train: int, n_eval: int,
                   resolved_revision: Optional[str] = None,
                   metrics: Optional[dict] = None) -> dict:
    """Everything needed to reproduce, or audit, the run that made an adapter."""
    cfg = {k: (str(v) if isinstance(v, Path) else v) for k, v in asdict(config).items()}
    return {
        "base_model": config.base_model,
        "base_revision": resolved_revision or config.base_revision,
        "corpus_sha256": (file_sha256(config.corpus_path)
                          if Path(config.corpus_path).is_file() else None),
        "eval_sha256": (file_sha256(config.eval_path)
                        if config.eval_path and Path(config.eval_path).is_file() else None),
        "n_train": n_train,
        "n_eval": n_eval,
        "git_sha": _git_sha(),
        "packages": _package_versions(),
        "config": cfg,
        "metrics": metrics or {},
    }


def prepare_datasets(config: FinetuneConfig) -> Tuple[List[dict], List[dict]]:
    """Validated prompt/completion rows for train and eval. Pure Python."""
    if not Path(config.corpus_path).exists():
        write_corpus(config.corpus_path)
    records = load_records(config.corpus_path)
    if config.eval_path:
        train, held = records, load_records(config.eval_path)
        leaked = leakage(train, held)
        if leaked:
            raise ValueError(f"{leaked} held-out record(s) also appear in the training corpus")
    else:
        train, held = split_eval(records, config.eval_fraction, config.seed)
    return [to_prompt_completion(r) for r in train], [to_prompt_completion(r) for r in held]


# ── The actual training run (heavy deps, lazy) ───────────────────────────────

def _resolve_revision(config: FinetuneConfig) -> Optional[str]:
    try:
        from huggingface_hub import model_info
        return model_info(config.base_model, revision=config.base_revision).sha
    except Exception:
        return config.base_revision


def run_finetune(config: FinetuneConfig) -> Path:  # pragma: no cover - needs the ML stack
    """Run QLoRA SFT and save the LoRA adapter + run manifest to ``output_dir``.

    Loss is on the assistant completion only; an eval set is scored each
    epoch. Requires torch + transformers + peft + trl + datasets (+
    bitsandbytes and CUDA for 4-bit). Returns the adapter directory.
    """
    check_base_license(config)
    train_rows, eval_rows = prepare_datasets(config)

    import torch
    from datasets import Dataset
    from peft import LoraConfig
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
    from trl import SFTConfig, SFTTrainer

    cuda = torch.cuda.is_available()
    use_4bit = config.load_in_4bit and cuda
    if config.load_in_4bit and not cuda:
        logger.warning("[finetune] no CUDA device: loading the base unquantized (dry run)")
    bf16 = cuda and torch.cuda.is_bf16_supported()
    revision = _resolve_revision(config)
    logger.info(f"[finetune] base={config.base_model}@{revision} train={len(train_rows)} "
                f"eval={len(eval_rows)} 4bit={use_4bit} bf16={bf16}")

    tokenizer = AutoTokenizer.from_pretrained(config.base_model, revision=revision)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    quant_config = None
    if use_4bit:
        quant_config = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=torch.bfloat16 if bf16 else torch.float16,
            bnb_4bit_use_double_quant=True,
        )

    model = AutoModelForCausalLM.from_pretrained(
        config.base_model,
        revision=revision,
        quantization_config=quant_config,
        device_map="auto" if cuda else None,
        dtype=torch.bfloat16 if bf16 else torch.float32,
    )

    lora = LoraConfig(
        r=config.lora_r,
        lora_alpha=config.lora_alpha,
        lora_dropout=config.lora_dropout,
        target_modules=config.lora_targets,
        bias="none",
        task_type="CAUSAL_LM",
    )

    has_eval = bool(eval_rows)
    dry = bool(config.max_steps)
    sft_config = SFTConfig(
        output_dir=str(config.output_dir),
        num_train_epochs=config.epochs,
        max_steps=config.max_steps if dry else -1,
        per_device_train_batch_size=config.batch_size,
        per_device_eval_batch_size=config.batch_size,
        gradient_accumulation_steps=config.grad_accum,
        learning_rate=config.learning_rate,
        lr_scheduler_type="cosine",
        warmup_steps=0.03,          # a float < 1 is a ratio of total steps (transformers 5)
        max_length=config.max_seq_len,
        completion_only_loss=True,
        gradient_checkpointing=cuda,
        logging_steps=1 if dry else 5,
        save_strategy="no" if dry else "epoch",
        eval_strategy="no" if not has_eval else ("steps" if dry else "epoch"),
        eval_steps=config.max_steps if (has_eval and dry) else None,
        bf16=bf16,
        seed=config.seed,
        report_to=[],
    )

    trainer = SFTTrainer(
        model=model,
        args=sft_config,
        train_dataset=Dataset.from_list(train_rows),
        eval_dataset=Dataset.from_list(eval_rows) if has_eval else None,
        peft_config=lora,
        processing_class=tokenizer,
    )
    result = trainer.train()
    metrics = {"train_loss": getattr(result, "training_loss", None)}
    if has_eval:
        metrics.update(trainer.evaluate())
    trainer.save_model(str(config.output_dir))
    tokenizer.save_pretrained(str(config.output_dir))
    manifest = build_manifest(config, n_train=len(train_rows), n_eval=len(eval_rows),
                              resolved_revision=revision, metrics=metrics)
    (Path(config.output_dir) / "run_manifest.json").write_text(
        json.dumps(manifest, indent=2, default=str), encoding="utf-8")
    logger.info(f"[finetune] LoRA adapter + run_manifest.json saved to {config.output_dir}")
    return Path(config.output_dir)


# ── GGUF export: merge → convert → quantize (heavy steps lazy) ───────────────

DEFAULT_MERGED_DIR = _REPO_ROOT / "models" / "dbmigrateai-merged"
# Must match ai.local.dbmigrateai.default_model_path() bundled location.
DEFAULT_GGUF_OUT = _REPO_ROOT / "models" / "dbmigrateai.gguf"


@dataclass
class ExportConfig:
    """Paths + knobs for turning a trained LoRA adapter into the shipped GGUF."""

    adapter_dir: Path = DEFAULT_OUTPUT           # produced by run_finetune()
    merged_dir: Path = DEFAULT_MERGED_DIR
    out_gguf: Path = DEFAULT_GGUF_OUT
    # A llama.cpp checkout providing convert_hf_to_gguf.py + a built llama-quantize.
    # Falls back to $LLAMA_CPP_DIR when None.
    llama_cpp_dir: Optional[Path] = None
    quantize: str = "Q4_K_M"        # ~4.7 GB for a 7B; "none"/"f16" skips quantize
    keep_intermediate: bool = False  # keep the merged HF dir + f16 gguf for debugging


def _run(cmd: List[object]) -> None:
    """Run one export subprocess step, surfacing the command + output on failure.

    Isolated (and monkeypatch-friendly) so the orchestration in
    :func:`export_to_gguf` is testable without a real llama.cpp toolchain.
    """
    import subprocess

    printable = [str(c) for c in cmd]
    logger.info("[export] $ " + " ".join(printable))
    proc = subprocess.run(printable, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"export step failed ({proc.returncode}): {' '.join(printable)}\n"
            f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
        )


def _resolve_llama_cpp(config: ExportConfig) -> Path:
    """Locate a llama.cpp checkout (config arg → ``$LLAMA_CPP_DIR``), or raise."""
    import os

    root = config.llama_cpp_dir or os.environ.get("LLAMA_CPP_DIR")
    if not root:
        raise FileNotFoundError(
            "llama.cpp not found. Clone github.com/ggerganov/llama.cpp, build it, "
            "then pass --llama-cpp <dir> or set $LLAMA_CPP_DIR (needs "
            "convert_hf_to_gguf.py and a built llama-quantize)."
        )
    root = Path(root)
    if not root.exists():
        raise FileNotFoundError(f"llama.cpp dir does not exist: {root}")
    return root


def _find_converter(llama_cpp: Path) -> Path:
    """The HF→GGUF converter script (name varies across llama.cpp versions)."""
    for name in ("convert_hf_to_gguf.py", "convert-hf-to-gguf.py"):
        candidate = llama_cpp / name
        if candidate.exists():
            return candidate
    raise FileNotFoundError(f"convert_hf_to_gguf.py not found under {llama_cpp}")


def _find_quantizer(llama_cpp: Path) -> Path:
    """The built ``llama-quantize`` binary (layout varies by platform/build)."""
    for rel in (
        "llama-quantize", "llama-quantize.exe",
        "build/bin/llama-quantize", "build/bin/llama-quantize.exe",
        "quantize", "quantize.exe",  # legacy binary name
    ):
        candidate = llama_cpp / rel
        if candidate.exists():
            return candidate
    raise FileNotFoundError(
        f"llama-quantize binary not found under {llama_cpp} — build llama.cpp first."
    )


def merge_adapter(config: ExportConfig) -> Path:  # pragma: no cover - needs ML stack
    """Merge the LoRA adapter into its base model, saving a standalone HF model."""
    from peft import AutoPeftModelForCausalLM
    from transformers import AutoTokenizer

    if not Path(config.adapter_dir).exists():
        raise FileNotFoundError(
            f"adapter dir not found: {config.adapter_dir} — run run_finetune first."
        )
    import torch

    logger.info(f"[export] merging adapter {config.adapter_dir} -> {config.merged_dir}")
    # bf16, not the fp32 default: a 7B base in fp32 needs ~30 GB of RAM to
    # merge, in bf16 ~15 GB, and the GGUF is converted to f16 anyway.
    model = AutoPeftModelForCausalLM.from_pretrained(
        str(config.adapter_dir), dtype=torch.bfloat16, low_cpu_mem_usage=True)
    merged = model.merge_and_unload()
    config.merged_dir.mkdir(parents=True, exist_ok=True)
    merged.save_pretrained(str(config.merged_dir))
    # Carry the tokenizer so the merged dir is self-contained for conversion.
    AutoTokenizer.from_pretrained(str(config.adapter_dir)).save_pretrained(
        str(config.merged_dir)
    )
    return config.merged_dir


def export_to_gguf(config: Optional[ExportConfig] = None) -> Path:
    """Turn a trained LoRA adapter into the shipped ``models/dbmigrateai.gguf``.

    Three logged steps: (1) merge the adapter into its base, (2) convert the
    merged HF model to a GGUF with llama.cpp's converter, (3) quantize it for
    shipping (``Q4_K_M`` ≈ 4.7 GB for a 7B). Needs a built llama.cpp checkout
    (``--llama-cpp`` / ``$LLAMA_CPP_DIR``) plus peft+transformers for the merge.

    Import-safe: nothing heavy is imported at module load — only inside the
    steps. Returns the final GGUF path, which is exactly what
    ``ai.local.dbmigrateai.default_model_path()`` resolves as the bundled model.
    """
    config = config or ExportConfig()

    # Fail fast on a missing toolchain *before* the expensive merge.
    llama_cpp = _resolve_llama_cpp(config)
    converter = _find_converter(llama_cpp)
    quantizing = str(config.quantize).lower() not in ("", "none", "f16")
    quantizer = _find_quantizer(llama_cpp) if quantizing else None

    # 1. merge adapter → standalone HF model
    merged = merge_adapter(config)

    # 2. convert merged HF model → GGUF (f16). When quantizing, this is a temp.
    import sys

    config.out_gguf.parent.mkdir(parents=True, exist_ok=True)
    f16_out = config.out_gguf.with_suffix(".f16.gguf") if quantizing else config.out_gguf
    _run([sys.executable, converter, merged, "--outfile", f16_out, "--outtype", "f16"])

    # 3. quantize f16 → shipped GGUF
    if quantizing:
        _run([quantizer, f16_out, config.out_gguf, config.quantize])
        if not config.keep_intermediate:
            Path(f16_out).unlink(missing_ok=True)

    if not config.keep_intermediate and Path(config.merged_dir).exists():
        import shutil

        shutil.rmtree(config.merged_dir, ignore_errors=True)

    logger.info(f"[export] shipped model ready: {config.out_gguf}")
    return config.out_gguf


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="QLoRA fine-tune the DBMigrateAIPro model")
    parser.add_argument("--base", default=FinetuneConfig.base_model, help="base model id")
    parser.add_argument("--corpus", default=str(DEFAULT_CORPUS), help="chat-JSONL corpus path")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="adapter output dir")
    parser.add_argument("--epochs", type=float, default=FinetuneConfig.epochs)
    parser.add_argument("--revision", default=None, help="pin the base model to a commit")
    parser.add_argument("--eval", default=None, help="held-out chat-JSONL (else 5%% of corpus)")
    parser.add_argument("--max-steps", type=int, default=None,
                        help="stop after N optimizer steps (dry runs)")
    parser.add_argument("--batch-size", type=int, default=FinetuneConfig.batch_size)
    parser.add_argument("--grad-accum", type=int, default=FinetuneConfig.grad_accum)
    parser.add_argument("--max-seq-len", type=int, default=FinetuneConfig.max_seq_len)
    parser.add_argument("--no-4bit", action="store_true", help="load the base unquantized")
    parser.add_argument("--allow-non-commercial-base", action="store_true",
                        help="permit a non-commercially licensed base (research only)")
    parser.add_argument("--write-corpus-only", action="store_true",
                        help="only build the corpus JSONL, don't train")
    # GGUF export (post-training): merge adapter → convert → quantize.
    parser.add_argument("--export-gguf", action="store_true",
                        help="export a trained adapter to the shipped GGUF (no training)")
    parser.add_argument("--adapter", default=str(DEFAULT_OUTPUT),
                        help="LoRA adapter dir to export (with --export-gguf)")
    parser.add_argument("--gguf-out", default=str(DEFAULT_GGUF_OUT),
                        help="output GGUF path (with --export-gguf)")
    parser.add_argument("--llama-cpp", default=None,
                        help="llama.cpp checkout dir (else $LLAMA_CPP_DIR)")
    parser.add_argument("--quant", default=ExportConfig.quantize,
                        help="quantization, e.g. Q4_K_M; 'none' keeps f16")
    parser.add_argument("--keep-intermediate", action="store_true",
                        help="keep the merged HF dir + f16 gguf")
    args = parser.parse_args(argv)

    if args.write_corpus_only:
        n = write_corpus(Path(args.corpus))
        print(f"Wrote {n} examples to {args.corpus}")
        return

    if args.export_gguf:
        out = export_to_gguf(ExportConfig(
            adapter_dir=Path(args.adapter),
            out_gguf=Path(args.gguf_out),
            llama_cpp_dir=Path(args.llama_cpp) if args.llama_cpp else None,
            quantize=args.quant,
            keep_intermediate=args.keep_intermediate,
        ))
        print(f"Shipped model ready: {out}")
        return

    config = FinetuneConfig(
        base_model=args.base,
        base_revision=args.revision,
        corpus_path=Path(args.corpus),
        eval_path=Path(args.eval) if args.eval else None,
        output_dir=Path(args.output),
        epochs=args.epochs,
        max_steps=args.max_steps,
        batch_size=args.batch_size,
        grad_accum=args.grad_accum,
        max_seq_len=args.max_seq_len,
        load_in_4bit=not args.no_4bit,
        allow_non_commercial_base=args.allow_non_commercial_base,
    )
    run_finetune(config)


if __name__ == "__main__":  # pragma: no cover
    main()
