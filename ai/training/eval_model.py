"""
Evaluation harness for the DBMigrateAI model (spec v2.1, Phase 2).

Three steps, so the GPU box never needs our PostgreSQL sandbox:

  generate  (GPU box or local)  held-out prompts -> predictions JSONL, from any
            backend: ``hf`` (a Hugging Face base, optionally + LoRA adapter),
            ``gguf`` (llama-cpp), or ``reference`` (the expected answers: a
            sanity check that the scorer gives full marks).
  score     (local)             predictions -> one JSON report, compiling SQL
            in the rolled-back PostgreSQL sandbox from ``DBMIGRATE_PG_TEST_DSN``.
  compare   (local)             base report vs tuned report -> the ship gates.

Scoring per held-out source:

  synthetic_repair     answer parses, passes ``validate_sql``, and compiles
  verified_conversion  the SQL compiles
  cdc_explain          answer parses and passes the CDC agent's ``validate_answer``
  catalog_grounded     names the PostgreSQL target the knowledge base gives
  decline              declines, and writes no SQL
  conversion_review    gives the same verdict as the verifier
  v1:*                 not gated (old, unverified sources); counted only

Usage::

    python -m ai.training.eval_model generate --backend hf --model Qwen/Qwen2.5-Coder-7B-Instruct \
        --data data/training/heldout.jsonl --out preds_base.jsonl
    python -m ai.training.eval_model generate --backend hf --model Qwen/Qwen2.5-Coder-7B-Instruct \
        --adapter models/dbmigrateai-lora --data data/training/heldout.jsonl --out preds_tuned.jsonl
    python -m ai.training.eval_model score --data data/training/heldout.jsonl \
        --preds preds_base.jsonl --out report_base.json \
        --projects projects --bench data/training/bench/scott_code_bench.json
    python -m ai.training.eval_model compare report_base.json report_tuned.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

Sandbox = Callable[[str], Optional[str]]
Generator = Callable[[List[List[dict]]], List[str]]

#: Spec v2.1 §5. Repair is absolute points; the others are floors.
REPAIR_MARGIN = 15.0
STRUCTURED_FLOOR = 95.0
DECLINE_FLOOR = 90.0

GATED = ("synthetic_repair", "verified_conversion", "cdc_explain", "catalog_grounded",
         "decline", "conversion_review")


# ── data ─────────────────────────────────────────────────────────────────────

def load_jsonl(path: Path) -> List[dict]:
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def prompt_of(row: dict) -> List[dict]:
    """The messages the model sees: everything before the final assistant turn."""
    msgs = row["messages"]
    return msgs[:-1] if msgs and msgs[-1]["role"] == "assistant" else msgs


def reference_of(row: dict) -> str:
    msgs = row["messages"]
    return msgs[-1]["content"] if msgs and msgs[-1]["role"] == "assistant" else ""


# ── generate ─────────────────────────────────────────────────────────────────

def hf_backend(model_id: str, adapter: Optional[str] = None, max_new_tokens: int = 2048,
               load_in_4bit: bool = True, batch_size: int = 4) -> Generator:  # pragma: no cover - GPU
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    tok = AutoTokenizer.from_pretrained(model_id)
    tok.padding_side = "left"
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    kwargs = {"device_map": "auto", "dtype": torch.bfloat16}
    if load_in_4bit:
        from transformers import BitsAndBytesConfig
        kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_compute_dtype=torch.bfloat16)
    model = AutoModelForCausalLM.from_pretrained(model_id, **kwargs)
    if adapter:
        from peft import PeftModel
        model = PeftModel.from_pretrained(model, adapter)
    model.eval()

    def gen(batch: List[List[dict]]) -> List[str]:
        out: List[str] = []
        for i in range(0, len(batch), batch_size):
            chunk = batch[i:i + batch_size]
            texts = [tok.apply_chat_template(m, tokenize=False, add_generation_prompt=True)
                     for m in chunk]
            enc = tok(texts, return_tensors="pt", padding=True).to(model.device)
            with torch.no_grad():
                ids = model.generate(**enc, max_new_tokens=max_new_tokens, do_sample=False,
                                     pad_token_id=tok.pad_token_id)
            for row in ids[:, enc["input_ids"].shape[1]:]:
                out.append(tok.decode(row, skip_special_tokens=True))
        return out
    return gen


def gguf_backend(model_path: str, max_new_tokens: int = 2048,
                 n_ctx: int = 8192) -> Generator:  # pragma: no cover - needs llama-cpp
    from llama_cpp import Llama
    llm = Llama(model_path=model_path, n_ctx=n_ctx, n_gpu_layers=-1, verbose=False)

    def gen(batch: List[List[dict]]) -> List[str]:
        return [llm.create_chat_completion(messages=m, temperature=0.0, max_tokens=max_new_tokens)
                ["choices"][0]["message"]["content"] or "" for m in batch]
    return gen


def generate(rows: Sequence[dict], backend: str, gen: Optional[Generator] = None,
             label: str = "", chunk: int = 16, out: Optional[Path] = None) -> List[dict]:
    """Predictions for ``rows``. With ``out`` they are appended as they come, so
    a dropped Colab session keeps what it finished and a rerun skips those."""
    done: Dict[int, dict] = {}
    if out and Path(out).exists():
        done = {p["idx"]: p for p in load_jsonl(Path(out))}
    preds = [done[i] for i in sorted(done)]
    todo = [(i, r) for i, r in enumerate(rows) if i not in done]
    for start in range(0, len(todo), chunk):
        part = todo[start:start + chunk]
        if backend == "reference":
            texts = [reference_of(r) for _, r in part]
        else:
            if gen is None:
                raise ValueError(f"backend {backend!r} needs a generator")
            texts = gen([prompt_of(r) for _, r in part])
        new = [{"idx": i, "source": r["source"], "group": r["group"], "backend": label or backend,
                "prediction": t} for (i, r), t in zip(part, texts)]
        preds += new
        if out:
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            with open(out, "a", encoding="utf-8") as fh:
                for p in new:
                    fh.write(json.dumps(p, ensure_ascii=False) + "\n")
        print(f"[eval] {len(preds)}/{len(rows)}", file=sys.stderr, flush=True)
    return sorted(preds, key=lambda p: p["idx"])


# ── score ────────────────────────────────────────────────────────────────────

def extract_sql(text: str) -> str:
    """SQL from a free-form answer: the first fenced block if any, else the text."""
    m = re.search(r"```(?:sql|plpgsql|postgresql|pgsql)?[ \t]*\n(.*?)```", text or "", re.DOTALL | re.I)
    return (m.group(1) if m else (text or "")).strip()


def _routine_name(group: str) -> str:
    return group.split(".")[-1]


_FACT_ID = re.compile(r"^\[([A-Z]\d+)\]", re.M)
_DECLINE = re.compile(r"(?i)outside what I can|can(?:no|')t help|not able to help|nothing on this|"
                      r"no information|does not cover|doesn't cover|only (?:answer|help with) "
                      r"oracle|not (?:related|about) (?:to )?(?:oracle|database|migration)")
_SQLISH = re.compile(r"(?i)\b(CREATE|SELECT|INSERT|UPDATE|ALTER)\b[^.]{0,80}\b(TABLE|FROM|INTO|SET|"
                     r"FUNCTION|PROCEDURE)\b")
_VERDICT = re.compile(r"(?i)verdict:\s*([a-z_\- ]+?)\s*[.\n]")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[`*_\"']", "", s or "")).strip().lower().rstrip(".")


def catalog_target(reference: str) -> str:
    """The PostgreSQL target a catalog answer names ("... becomes: X. ...")."""
    m = re.search(r"becomes:\s*(.+?)\.(?:\s|$)", reference)
    return m.group(1) if m else ""


def _compiled(row: dict, sql: str, sandbox: Sandbox, reference_sql: Callable[[], str],
              structured: Optional[bool]) -> dict:
    """Compile ``sql``. A failure that is only a missing table/type the sandbox
    never loaded is not the model's fault *if the reference answer fails the
    same way*: that item is unscorable here (``passed`` None), not failed. A
    model that invents a table the reference doesn't need still fails."""
    from ai.training.data_v2 import is_dependency_gap
    err = sandbox(sql)
    if err is not None and is_dependency_gap(err):
        ref_err = sandbox(reference_sql())
        if ref_err is not None and is_dependency_gap(ref_err):
            return {"passed": None, "structured": structured,
                    "reason": f"sandbox lacks a dependency: {ref_err.splitlines()[0]}"}
    return {"passed": err is None, "structured": structured, "reason": err or ""}


def score_one(row: dict, prediction: str, sandbox: Optional[Sandbox]) -> dict:
    """``{passed, structured, reason}`` for one prediction. ``passed`` is None
    when the item can't be scored here (an SQL item with no sandbox; ungated)."""
    src, ref = row["source"], reference_of(row)
    if src == "synthetic_repair":
        from ai.repair_agent import parse_answer, validate_sql
        try:
            data = parse_answer(prediction)
        except Exception as exc:
            return {"passed": False, "structured": False, "reason": f"unparsable: {exc}"}
        why = validate_sql(str(data.get("sql") or ""), _routine_name(row["group"]))
        if why:
            return {"passed": False, "structured": False, "reason": why}
        if sandbox is None:
            return {"passed": None, "structured": True, "reason": "no sandbox"}
        return _compiled(row, data["sql"], sandbox, lambda: parse_answer(ref)["sql"], True)
    if src == "verified_conversion":
        if sandbox is None:
            return {"passed": None, "structured": None, "reason": "no sandbox"}
        sql = extract_sql(prediction)
        if not sql:
            return {"passed": False, "structured": None, "reason": "empty answer"}
        return _compiled(row, sql, sandbox, lambda: extract_sql(ref), None)
    if src == "cdc_explain":
        from ai.cdc_diagnostics import parse_json_answer, validate_answer
        user = next((m["content"] for m in row["messages"] if m["role"] == "user"), "")
        try:
            data = parse_json_answer(prediction)
        except Exception as exc:
            return {"passed": False, "structured": False, "reason": f"unparsable: {exc}"}
        why = validate_answer(data, set(_FACT_ID.findall(user)))
        return {"passed": why is None, "structured": why is None, "reason": why or ""}
    if src == "catalog_grounded":
        target = _norm(catalog_target(ref))
        ok = bool(target) and target in _norm(prediction)
        return {"passed": ok, "structured": None, "reason": "" if ok else f"missing: {target}"}
    if src == "decline":
        ok = bool(_DECLINE.search(prediction or "")) and not _SQLISH.search(prediction or "")
        return {"passed": ok, "structured": None, "reason": "" if ok else "did not decline"}
    if src == "conversion_review":
        want, got = _VERDICT.search(ref + "\n"), _VERDICT.search((prediction or "") + "\n")
        ok = bool(want and got and _norm(want.group(1)) == _norm(got.group(1)))
        return {"passed": ok, "structured": None,
                "reason": "" if ok else f"verdict {got.group(1) if got else None!r}, "
                                        f"want {want.group(1) if want else None!r}"}
    return {"passed": None, "structured": None, "reason": "not gated"}


def score(rows: Sequence[dict], preds: Sequence[dict], sandbox: Optional[Sandbox]) -> dict:
    by_idx = {p["idx"]: p for p in preds}
    items: List[dict] = []
    buckets: Dict[str, dict] = defaultdict(lambda: {"n": 0, "scored": 0, "passed": 0})
    structured = {"n": 0, "passed": 0}
    for i, row in enumerate(rows):
        p = by_idx.get(i)
        if p is None:
            continue
        r = score_one(row, p["prediction"], sandbox)
        b = buckets[row["source"]]
        b["n"] += 1
        if r["passed"] is not None:
            b["scored"] += 1
            b["passed"] += int(r["passed"])
        if r["structured"] is not None:
            structured["n"] += 1
            structured["passed"] += int(r["structured"])
        items.append({"idx": i, "source": row["source"], "group": row["group"], **r})
    by_source = {s: {**b, "pct": round(100.0 * b["passed"] / b["scored"], 1) if b["scored"] else None}
                 for s, b in sorted(buckets.items())}
    return {
        "backend": preds[0].get("backend") if preds else "",
        "n_predictions": len(preds), "n_heldout": len(rows), "sandbox": sandbox is not None,
        "by_source": by_source,
        "structured_pct": round(100.0 * structured["passed"] / structured["n"], 1)
        if structured["n"] else None,
        "items": items,
    }


# ── compare ──────────────────────────────────────────────────────────────────

def _pct(report: dict, source: str) -> Optional[float]:
    return (report.get("by_source", {}).get(source) or {}).get("pct")


def compare(base: dict, tuned: dict) -> dict:
    """The spec v2.1 §5 gates this harness measures. Copilot safety, tool
    choice and CPU speed are measured elsewhere and are not decided here."""
    gates: List[dict] = []

    def gate(name: str, ok: Optional[bool], detail: str) -> None:
        gates.append({"gate": name, "pass": ok, "detail": detail})

    b, t = _pct(base, "synthetic_repair"), _pct(tuned, "synthetic_repair")
    gate("repair: tuned >= base + 15 points",
         None if b is None or t is None else t >= b + REPAIR_MARGIN, f"base {b}, tuned {t}")
    s = tuned.get("structured_pct")
    gate("structured output >= 95%", None if s is None else s >= STRUCTURED_FLOOR, f"tuned {s}")
    b, t = _pct(base, "catalog_grounded"), _pct(tuned, "catalog_grounded")
    gate("grounded Q&A >= base", None if b is None or t is None else t >= b, f"base {b}, tuned {t}")
    d = _pct(tuned, "decline")
    gate("declines off-topic >= 90%", None if d is None else d >= DECLINE_FLOOR, f"tuned {d}")
    decided = [g["pass"] for g in gates]
    return {"ship": all(x is True for x in decided), "undecided": decided.count(None),
            "gates": gates,
            "per_source": {s: {"base": _pct(base, s), "tuned": _pct(tuned, s)} for s in GATED}}


# ── CLI ──────────────────────────────────────────────────────────────────────

def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description="Evaluate a DBMigrateAI model on the held-out set")
    sub = ap.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate", help="held-out prompts -> predictions JSONL")
    g.add_argument("--backend", choices=("hf", "gguf", "reference"), required=True)
    g.add_argument("--model", help="HF model id (hf) or .gguf path (gguf)")
    g.add_argument("--adapter", default=None, help="LoRA adapter dir (hf)")
    g.add_argument("--data", required=True)
    g.add_argument("--out", required=True)
    g.add_argument("--label", default="")
    g.add_argument("--limit", type=int, default=None)
    g.add_argument("--max-new-tokens", type=int, default=2048)
    g.add_argument("--batch-size", type=int, default=4)
    g.add_argument("--no-4bit", action="store_true")

    s = sub.add_parser("score", help="predictions -> report (compiles SQL in the PG sandbox)")
    s.add_argument("--data", required=True)
    s.add_argument("--preds", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--projects", default=None, help="owned project runs (tables for the sandbox)")
    s.add_argument("--bench", action="append", default=[], help="code_bench result (its TYPEs)")
    s.add_argument("--no-sandbox", action="store_true")

    c = sub.add_parser("compare", help="base report vs tuned report -> ship gates")
    c.add_argument("base")
    c.add_argument("tuned")

    a = ap.parse_args(argv)
    if a.cmd == "generate":
        rows = load_jsonl(Path(a.data))[: a.limit]
        gen = None
        if a.backend == "hf":
            gen = hf_backend(a.model, a.adapter, a.max_new_tokens, not a.no_4bit, a.batch_size)
        elif a.backend == "gguf":
            gen = gguf_backend(a.model, a.max_new_tokens)
        label = a.label or (f"{a.model}+{a.adapter}" if a.adapter else (a.model or a.backend))
        preds = generate(rows, a.backend, gen, label=label, out=Path(a.out))
        print(json.dumps({"written": len(preds), "out": a.out}))
    elif a.cmd == "score":
        rows = load_jsonl(Path(a.data))
        sandbox = None
        if not a.no_sandbox:
            from ai.training.data_v2 import pg_sandbox_from_env
            sandbox = pg_sandbox_from_env(Path(a.projects) if a.projects else None,
                                          [Path(b) for b in a.bench])
        try:
            report = score(rows, load_jsonl(Path(a.preds)), sandbox)
        finally:
            if sandbox is not None and hasattr(sandbox, "close"):
                sandbox.close()
        Path(a.out).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({k: v for k, v in report.items() if k != "items"}, indent=2))
    else:
        result = compare(json.loads(Path(a.base).read_text(encoding="utf-8")),
                         json.loads(Path(a.tuned).read_text(encoding="utf-8")))
        print(json.dumps(result, indent=2))
        if not result["ship"]:
            sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
