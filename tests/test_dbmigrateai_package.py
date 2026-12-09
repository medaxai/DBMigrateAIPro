"""The pip-installable ``dbmigrateai`` package (packages/dbmigrateai).

The package is generated from the repository, so these tests prove three
things: the build vendors a closed set of modules (no import points outside
the package), the built package works with the repository NOT importable,
and the model-weights installer refuses unverified files."""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = ROOT / "packages" / "dbmigrateai"
SRC = PKG_DIR / "src"

sys.path.insert(0, str(PKG_DIR))
import build_package  # noqa: E402

sys.path.remove(str(PKG_DIR))


@pytest.fixture(scope="module")
def built():
    return build_package.generate()


def test_import_rewrite_only_touches_repo_namespaces():
    src = ("from ai.copilot.kb import X\nimport schema.transpiler\n"
           "    from cdc.metrics import y\nfrom aiohttp import z\nfrom .base import w\n")
    out = build_package.rewrite_imports(src)
    assert "from dbmigrateai._core.ai.copilot.kb import X" in out
    assert "import dbmigrateai._core.schema.transpiler" in out
    assert "    from dbmigrateai._core.cdc.metrics import y" in out
    assert "from aiohttp import z" in out and "from .base import w" in out


def test_build_vendors_a_closed_set_and_freezes_data(built):
    assert built["vendored_modules"] == len(build_package.MANIFEST)
    assert built["corpus_documents"] > 1000 and built["training_examples"] > 100
    assert build_package.unresolved_imports() == []
    core = SRC / "dbmigrateai" / "_core"
    assert (core / "ai" / "copilot" / "corpus" / "snapshot.jsonl.gz").is_file()
    assert (SRC / "dbmigrateai" / "data" / "sft.jsonl.gz").is_file()
    head = (core / "schema" / "transpiler.py").read_text(encoding="utf-8").splitlines()[0]
    assert head.startswith("# Vendored from")


_SCRIPT = textwrap.dedent(r"""
    import json, sys
    from datetime import datetime, timezone
    from dbmigrateai import MigrationModel, GenerativeModelRequired
    from dbmigrateai._core.ai.providers.mock_provider import MockProvider, text_response

    out = {}
    m = MigrationModel(kb_path=sys.argv[1], prefer_minilm=False)
    out["backend"] = m.backend
    c = m.convert("CREATE OR REPLACE FUNCTION f(p NUMBER) RETURN NUMBER IS BEGIN "
                  "RETURN NVL(p, 0); END;\n/\n")
    out["convert"] = [c[0].object_name, c[0].ok, "COALESCE" in c[0].postgres, "/;" in c[0].postgres]
    d = m.convert_ddl("CREATE BITMAP INDEX ix ON emp(dept)")
    out["ddl"] = [d.object_type, "CREATE INDEX" in d.postgres]
    snap = {"generated_at": datetime.now(timezone.utc).isoformat(), "status": "ERROR",
            "log": [{"time": "t", "level": "ERROR", "message": "ORA-01291: missing logfile"}]}
    out["diag"] = m.diagnose_cdc(snap).verdict
    a = m.ask("How does NVL convert to PostgreSQL?")
    out["ask"] = [a.backend, "COALESCE" in a.text.upper() or "coalesce" in a.text]
    try:
        m.repair("f", "", "", "err", lambda s: None)
        out["repair_rules"] = "no error"
    except GenerativeModelRequired:
        out["repair_rules"] = "refused"
    fix = ("CREATE OR REPLACE FUNCTION f(p numeric) RETURNS numeric LANGUAGE plpgsql "
           "AS $$ BEGIN RETURN coalesce(p, 0); END $$")
    prov = MockProvider([text_response(json.dumps({"sql": fix, "explanation": "ok", "evidence": []}))])
    pm = MigrationModel(provider=prov, kb_path=sys.argv[1], prefer_minilm=False)
    out["provider_backend"] = pm.backend
    out["repair"] = pm.repair("f", "FUNCTION f", "bad", "err", lambda s: None).status
    out["leaked"] = sorted(k for k in ("ai", "schema", "cdc", "core") if k in sys.modules)
    import dbmigrateai
    out["file"] = dbmigrateai.__file__
    from dbmigrateai.cli import main
    out["cli_info"] = main(["info"])
    print("RESULT" + json.dumps(out))
""")


def test_built_package_works_without_the_repository(built, tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH",)}
    env["PYTHONPATH"] = str(SRC)
    env["DBMIGRATEAI_MODEL"] = str(tmp_path / "no-model.gguf")
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run([sys.executable, "-c", _SCRIPT, str(tmp_path / "kb.sqlite")],
                          cwd=tmp_path, env=env, capture_output=True, text=True,
                          encoding="utf-8", timeout=600)
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT")), None)
    assert line, proc.stdout[-2000:] + proc.stderr[-3000:]
    r = json.loads(line[len("RESULT"):])
    assert r["backend"] == "rules"
    assert r["convert"] == ["F", True, True, False]
    assert r["ddl"] == ["index", True]
    assert r["diag"] == "failed"
    assert r["ask"][0] == "rules" and r["ask"][1]
    assert r["repair_rules"] == "refused"
    assert r["provider_backend"].startswith("provider:") and r["repair"] == "repaired"
    assert r["leaked"] == []                       # nothing came from the repository
    assert Path(r["file"]).resolve().is_relative_to(SRC.resolve())
    assert r["cli_info"] == 0


# ── model weights ───────────────────────────────────────────────────────────

@pytest.fixture()
def weights(built):
    sys.path.insert(0, str(SRC))
    try:
        from dbmigrateai import weights as w
        yield w
    finally:
        sys.path.remove(str(SRC))


def test_model_install_verifies_before_replacing(weights, tmp_path):
    good = tmp_path / "m.gguf"
    good.write_bytes(b"GGUF\x03\x00\x00\x00weights")
    dest = tmp_path / "models" / "dbmigrateai.gguf"
    with pytest.raises(ValueError, match="GGUF"):
        bad = tmp_path / "bad.gguf"
        bad.write_bytes(b"MZ not a model")
        weights.install_model(str(bad), dest=dest)
    with pytest.raises(ValueError, match="checksum"):
        weights.install_model(str(good), dest=dest, sha256="00" * 32)
    assert not dest.exists()                               # nothing half-installed
    weights.install_model(str(good), dest=dest, sha256=weights.sha256_of(good))
    assert dest.read_bytes() == good.read_bytes()
    with pytest.raises(FileExistsError):
        weights.install_model(str(good), dest=dest)
    with pytest.raises(ValueError, match="sha256"):
        weights.install_model("https://example.invalid/m.gguf", dest=dest, force=True)
    assert not list(dest.parent.glob("*.part"))


def test_find_model_honours_the_environment(weights, tmp_path, monkeypatch):
    f = tmp_path / "x.gguf"
    f.write_bytes(b"GGUF")
    monkeypatch.setenv(weights.MODEL_ENV, str(f))
    assert weights.find_model() == f
    monkeypatch.setenv(weights.MODEL_ENV, str(tmp_path / "missing.gguf"))
    assert weights.find_model() is None
