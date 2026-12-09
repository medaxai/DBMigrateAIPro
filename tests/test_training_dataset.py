"""
Tests for ai/training/dataset_builder.py — the fine-tuning corpus builder.

No GPU, no network. Verifies the builder produces valid chat-JSONL training
examples grounded in the owned knowledge base.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ai.local.rules_fallback import KNOWLEDGE
from ai.training import SYSTEM_PROMPT, build_all_examples, build_dataset, build_examples
from ai.training.corpus_sources import (
    catalog_examples,
    blog_examples,
    ddl_conversion_examples,
    issue_examples,
    transpiler_examples,
    type_mapping_examples,
)


class TestDatasetBuilder:
    def test_builds_at_least_one_example_per_entry(self):
        examples = build_examples()
        assert len(examples) >= len(KNOWLEDGE)

    def test_each_example_has_chat_triplet(self):
        for ex in build_examples():
            chat = ex.to_chat()
            roles = [m["role"] for m in chat["messages"]]
            assert roles == ["system", "user", "assistant"]
            assert chat["messages"][0]["content"] == SYSTEM_PROMPT
            assert ex.instruction and ex.response

    def test_responses_are_grounded_in_knowledge(self):
        house_answers = {e.answer for e in KNOWLEDGE}
        for ex in build_examples():
            assert ex.response in house_answers

    def test_write_jsonl_file(self, tmp_path):
        out = tmp_path / "sft.jsonl"
        n = build_dataset(out)
        lines = out.read_text(encoding="utf-8").strip().splitlines()
        assert n == len(lines) >= len(KNOWLEDGE)
        # Every line is valid JSON with the expected shape.
        for line in lines:
            obj = json.loads(line)
            assert len(obj["messages"]) == 3


class TestCorpusSources:
    def test_transpiler_examples_are_real_conversions(self):
        examples = transpiler_examples()
        # The repo ships PL/SQL fixtures, so we expect at least a few pairs.
        assert len(examples) >= 1
        for ex in examples:
            assert "Convert this Oracle PL/SQL" in ex.instruction
            assert ex.response and "transpile" in ex.tags

    def test_ddl_conversion_examples_are_real(self):
        examples = ddl_conversion_examples()
        # Repo ships index + partition fixtures, so we expect several pairs.
        assert len(examples) >= 2
        for ex in examples:
            assert "Convert this Oracle" in ex.instruction and "DDL to PostgreSQL" in ex.instruction
            assert ex.response and "transpile" in ex.tags and "ddl" in ex.tags

    def test_blog_examples_from_posts(self):
        if not (Path(__file__).resolve().parent.parent / "website" / "lib" / "posts.ts").exists():
            pytest.skip("the website is not part of the public source snapshot")
        examples = blog_examples()
        # The site ships many posts; expect a healthy batch of Q&A pairs.
        assert len(examples) >= 5
        for ex in examples:
            assert ex.instruction.startswith("Give me a quick rundown on:")
            assert ex.response and "blog" in ex.tags
        # titles are unique → no duplicate instructions
        assert len({e.instruction for e in examples}) == len(examples)

    def test_type_mapping_examples_cover_known_types(self):
        examples = type_mapping_examples()
        instructions = " ".join(e.instruction for e in examples)
        assert "NUMBER" in instructions and "VARCHAR2" in instructions
        assert all("maps to PostgreSQL" in e.response for e in examples)

    def test_issue_examples_explain_fixes(self):
        examples = issue_examples()
        assert len(examples) >= 5
        joined = " ".join(e.response for e in examples)
        assert "setval" in joined  # the duplicate-key / sequence resync fix

    def test_build_all_examples_aggregates_every_source(self):
        total = len(build_all_examples())
        parts = (
            len(build_examples())
            + len(transpiler_examples())
            + len(ddl_conversion_examples())
            + len(type_mapping_examples())
            + len(issue_examples())
            + len(blog_examples())
            + len(catalog_examples())
        )
        assert total == parts > len(build_examples())

    def test_catalog_entries_reach_the_training_set(self):
        from schema.conversion_catalog import CATALOG
        ex = catalog_examples()
        assert len(ex) == len(CATALOG)
        tags = {t for e in ex for t in e.tags}
        assert {"adb-02", "sem-14", "ddl-13"} <= tags

    def test_all_examples_form_valid_chat_triplets(self):
        for ex in build_all_examples():
            chat = ex.to_chat()
            assert [m["role"] for m in chat["messages"]] == ["system", "user", "assistant"]
            assert ex.instruction and ex.response


class TestFinetuneModuleImportSafe:
    def test_import_does_not_require_ml_stack(self):
        # Importing the trainer must not pull torch/transformers.
        import ai.training.finetune as ft

        assert hasattr(ft, "run_finetune") and hasattr(ft, "FinetuneConfig")

    def test_write_corpus_only(self, tmp_path):
        import ai.training.finetune as ft

        out = tmp_path / "corpus.jsonl"
        n = ft.write_corpus(out)
        assert n == len(build_all_examples())
        assert out.exists()

    def test_default_config_targets_small_base(self):
        from ai.training.finetune import FinetuneConfig

        cfg = FinetuneConfig()
        assert "Qwen" in cfg.base_model or "3B" in cfg.base_model
        assert cfg.load_in_4bit is True


class TestGgufExport:
    """The merge→convert→quantize export path, tested without an ML/llama.cpp stack."""

    def test_export_symbols_import_safe(self):
        import ai.training.finetune as ft

        assert hasattr(ft, "export_to_gguf") and hasattr(ft, "ExportConfig")
        assert hasattr(ft, "merge_adapter")

    def test_out_path_matches_provider_bundled_location(self):
        # The export target MUST be what the provider resolves as the bundled model.
        from ai.local.dbmigrateai import default_model_path
        from ai.training.finetune import DEFAULT_GGUF_OUT

        # No user model installed in a clean env → provider falls back to bundled path.
        assert DEFAULT_GGUF_OUT.name == "dbmigrateai.gguf"
        assert DEFAULT_GGUF_OUT.parent.name == "models"
        # default_model_path exists and references the same filename.
        assert "dbmigrateai.gguf" in default_model_path()

    def test_resolve_llama_cpp_requires_a_dir(self, monkeypatch):
        import ai.training.finetune as ft

        monkeypatch.delenv("LLAMA_CPP_DIR", raising=False)
        with pytest.raises(FileNotFoundError):
            ft._resolve_llama_cpp(ft.ExportConfig())

    def test_resolve_llama_cpp_uses_env(self, monkeypatch, tmp_path):
        import ai.training.finetune as ft

        monkeypatch.setenv("LLAMA_CPP_DIR", str(tmp_path))
        assert ft._resolve_llama_cpp(ft.ExportConfig()) == tmp_path

    def test_resolve_llama_cpp_missing_dir_raises(self, tmp_path):
        import ai.training.finetune as ft

        missing = tmp_path / "nope"
        with pytest.raises(FileNotFoundError):
            ft._resolve_llama_cpp(ft.ExportConfig(llama_cpp_dir=missing))

    def test_find_converter_and_quantizer(self, tmp_path):
        import ai.training.finetune as ft

        with pytest.raises(FileNotFoundError):
            ft._find_converter(tmp_path)
        (tmp_path / "convert_hf_to_gguf.py").write_text("# converter", encoding="utf-8")
        assert ft._find_converter(tmp_path).name == "convert_hf_to_gguf.py"

        with pytest.raises(FileNotFoundError):
            ft._find_quantizer(tmp_path)
        (tmp_path / "build" / "bin").mkdir(parents=True)
        (tmp_path / "build" / "bin" / "llama-quantize").write_text("bin", encoding="utf-8")
        assert ft._find_quantizer(tmp_path).name.startswith("llama-quantize")

    def _fake_llama_cpp(self, tmp_path, with_quantizer=True):
        d = tmp_path / "llama.cpp"
        d.mkdir()
        (d / "convert_hf_to_gguf.py").write_text("# converter", encoding="utf-8")
        if with_quantizer:
            (d / "llama-quantize").write_text("bin", encoding="utf-8")
        return d

    def test_export_orchestration_merge_convert_quantize(self, tmp_path, monkeypatch):
        import ai.training.finetune as ft

        calls = []
        monkeypatch.setattr(ft, "_run", lambda cmd: calls.append([str(c) for c in cmd]))

        def fake_merge(config):
            config.merged_dir.mkdir(parents=True, exist_ok=True)
            return config.merged_dir

        monkeypatch.setattr(ft, "merge_adapter", fake_merge)

        llama = self._fake_llama_cpp(tmp_path)
        cfg = ft.ExportConfig(
            adapter_dir=tmp_path / "adapter",
            merged_dir=tmp_path / "merged",
            out_gguf=tmp_path / "models" / "dbmigrateai.gguf",
            llama_cpp_dir=llama,
            quantize="Q4_K_M",
        )
        out = ft.export_to_gguf(cfg)

        assert out == cfg.out_gguf
        # Two steps: convert (→ f16 temp) then quantize (→ final).
        assert len(calls) == 2
        convert, quantize = calls
        assert "convert_hf_to_gguf.py" in convert[1]
        assert convert[-1] == "f16" and "dbmigrateai.f16.gguf" in convert[4]
        assert quantize[-1] == "Q4_K_M"
        assert quantize[2] == str(cfg.out_gguf)
        # Intermediate merged dir cleaned up by default.
        assert not cfg.merged_dir.exists()

    def test_export_skips_quantize_when_none(self, tmp_path, monkeypatch):
        import ai.training.finetune as ft

        calls = []
        monkeypatch.setattr(ft, "_run", lambda cmd: calls.append([str(c) for c in cmd]))
        monkeypatch.setattr(
            ft, "merge_adapter",
            lambda config: (config.merged_dir.mkdir(parents=True, exist_ok=True), config.merged_dir)[1],
        )

        # No quantizer binary present — must not be needed when quant='none'.
        llama = self._fake_llama_cpp(tmp_path, with_quantizer=False)
        cfg = ft.ExportConfig(
            adapter_dir=tmp_path / "adapter",
            merged_dir=tmp_path / "merged",
            out_gguf=tmp_path / "models" / "dbmigrateai.gguf",
            llama_cpp_dir=llama,
            quantize="none",
        )
        out = ft.export_to_gguf(cfg)

        assert out == cfg.out_gguf
        assert len(calls) == 1  # convert only, straight to the final path
        assert calls[0][4] == str(cfg.out_gguf)

    def test_export_fails_fast_without_llama_cpp(self, tmp_path, monkeypatch):
        import ai.training.finetune as ft

        monkeypatch.delenv("LLAMA_CPP_DIR", raising=False)

        def boom(config):  # merge must NOT be reached if the toolchain is missing
            raise AssertionError("merge_adapter should not run without llama.cpp")

        monkeypatch.setattr(ft, "merge_adapter", boom)
        cfg = ft.ExportConfig(adapter_dir=tmp_path / "adapter", quantize="none")
        with pytest.raises(FileNotFoundError):
            ft.export_to_gguf(cfg)


class TestFinetunePreparation:
    """What decides *what* is trained is pure Python and must be right before
    any GPU time is spent (docs/specs/v2.1_model_training_run.md)."""

    @staticmethod
    def _rec(q, a, system="sys"):
        return {"messages": [{"role": "system", "content": system},
                             {"role": "user", "content": q},
                             {"role": "assistant", "content": a}]}

    def test_default_base_is_commercially_usable(self):
        from ai.training.finetune import NON_COMMERCIAL_BASES, FinetuneConfig
        assert FinetuneConfig().base_model == "Qwen/Qwen2.5-Coder-7B-Instruct"
        assert FinetuneConfig().base_model not in NON_COMMERCIAL_BASES

    def test_non_commercial_base_is_refused_unless_opted_in(self):
        from ai.training.finetune import FinetuneConfig, check_base_license
        with pytest.raises(ValueError, match="non-commercial"):
            check_base_license(FinetuneConfig(base_model="Qwen/Qwen2.5-3B-Instruct"))
        check_base_license(FinetuneConfig(base_model="Qwen/Qwen2.5-3B-Instruct",
                                          allow_non_commercial_base=True))

    def test_prompt_completion_split_puts_only_the_answer_in_the_loss(self):
        from ai.training.finetune import to_prompt_completion
        row = to_prompt_completion(self._rec("q", "a"))
        assert [m["role"] for m in row["prompt"]] == ["system", "user"]
        assert row["completion"] == [{"role": "assistant", "content": "a"}]

    @pytest.mark.parametrize("bad", [
        {},
        {"messages": [{"role": "user", "content": "q"}]},
        {"messages": [{"role": "user", "content": "q"}, {"role": "user", "content": "q2"}]},
        {"messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "  "}]},
        {"messages": [{"role": "system", "content": "s"}, {"role": "assistant", "content": "a"}]},
        {"messages": [{"role": "hacker", "content": "q"}, {"role": "assistant", "content": "a"}]},
    ])
    def test_malformed_records_are_rejected(self, bad):
        from ai.training.finetune import to_prompt_completion
        with pytest.raises(ValueError):
            to_prompt_completion(bad)

    def test_eval_split_is_deterministic_and_disjoint(self):
        from ai.training.finetune import split_eval
        recs = [self._rec(f"q{i}", f"a{i}") for i in range(100)]
        tr1, ev1 = split_eval(recs, 0.1, seed=7)
        tr2, ev2 = split_eval(recs, 0.1, seed=7)
        assert ev1 == ev2 and len(ev1) == 10 and len(tr1) == 90
        assert not ({id(r) for r in tr1} & {id(r) for r in ev1})
        assert split_eval(recs, 0.0) == (recs, [])

    def test_leakage_ignores_case_whitespace_and_system_prompt(self):
        from ai.training.finetune import leakage
        train = [self._rec("How does NVL convert?", "COALESCE")]
        held = [self._rec("how  does nvl\nconvert?", "coalesce", system="other"),
                self._rec("different", "x")]
        assert leakage(train, held) == 1

    def test_prepare_refuses_a_leaking_eval_file(self, tmp_path):
        import json as _json
        from ai.training.finetune import FinetuneConfig, prepare_datasets
        corpus, held = tmp_path / "train.jsonl", tmp_path / "held.jsonl"
        corpus.write_text("\n".join(_json.dumps(self._rec(f"q{i}", "a")) for i in range(5)),
                          encoding="utf-8")
        held.write_text(_json.dumps(self._rec("q1", "a")), encoding="utf-8")
        with pytest.raises(ValueError, match="held-out"):
            prepare_datasets(FinetuneConfig(corpus_path=corpus, eval_path=held))
        held.write_text(_json.dumps(self._rec("new", "a")), encoding="utf-8")
        tr, ev = prepare_datasets(FinetuneConfig(corpus_path=corpus, eval_path=held))
        assert len(tr) == 5 and len(ev) == 1 and "completion" in ev[0]

    def test_manifest_pins_what_was_trained(self, tmp_path):
        from ai.training.finetune import FinetuneConfig, build_manifest, file_sha256
        corpus = tmp_path / "c.jsonl"
        corpus.write_text("{}", encoding="utf-8")
        m = build_manifest(FinetuneConfig(corpus_path=corpus), n_train=9, n_eval=1,
                           resolved_revision="abc123", metrics={"eval_loss": 1.0})
        assert m["base_revision"] == "abc123" and m["corpus_sha256"] == file_sha256(corpus)
        assert m["n_train"] == 9 and m["metrics"]["eval_loss"] == 1.0
        assert "trl" in m["packages"] and m["config"]["corpus_path"] == str(corpus)
