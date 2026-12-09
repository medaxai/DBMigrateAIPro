"""Where the local GGUF model lives, and installing one with a checksum.

The package ships the knowledge, the converter and the agents; model weights
are a separate, large file. They are installed explicitly (from a path or a
URL the user names, verified against a SHA-256 they supply) rather than
downloaded silently on first use: a migration tool should never pull
gigabytes, or unverified code-adjacent artefacts, behind the user's back.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path
from typing import Optional

MODEL_ENV = "DBMIGRATEAI_MODEL"
MODEL_FILENAME = "dbmigrateai.gguf"


def models_dir() -> Path:
    return Path.home() / ".dbmigratepro" / "models"


def installed_model_path() -> Path:
    return models_dir() / MODEL_FILENAME


def find_model() -> Optional[Path]:
    """The GGUF model to use, or None: ``$DBMIGRATEAI_MODEL``, then the
    per-user install location (the same places the desktop app looks)."""
    env = os.environ.get(MODEL_ENV, "").strip()
    if env:
        p = Path(env).expanduser()
        return p if p.is_file() else None
    p = installed_model_path()
    return p if p.is_file() else None


def llama_cpp_available() -> bool:
    try:
        import llama_cpp  # noqa: F401
    except ImportError:
        return False
    return True


def sha256_of(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def _is_gguf(path: Path) -> bool:
    with open(path, "rb") as fh:
        return fh.read(4) == b"GGUF"


def install_model(source: str, *, sha256: Optional[str] = None,
                  dest: Optional[Path] = None, force: bool = False) -> Path:
    """Install a GGUF model from a local path or an http(s) URL.

    A URL requires ``sha256``: a file fetched from the network is only
    installed when its checksum matches the one the user expects. The file
    must also be a GGUF container. The install is atomic: nothing replaces an
    existing model until the new one is verified.
    """
    dest = Path(dest) if dest else installed_model_path()
    is_url = source.lower().startswith(("http://", "https://"))
    if is_url and not sha256:
        raise ValueError("installing from a URL requires the expected sha256 (--sha256)")
    if dest.exists() and not force:
        raise FileExistsError(f"a model is already installed at {dest} "
                              f"(--force / force=True replaces it)")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, suffix=".part")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        if is_url:
            with urllib.request.urlopen(source) as resp, open(tmp, "wb") as out:  # noqa: S310
                shutil.copyfileobj(resp, out, 1 << 20)
        else:
            src = Path(source).expanduser()
            if not src.is_file():
                raise FileNotFoundError(f"no model file at {src}")
            shutil.copyfile(src, tmp)
        if not _is_gguf(tmp):
            raise ValueError("not a GGUF model file (bad magic header)")
        if sha256:
            got = sha256_of(tmp)
            if got.lower() != sha256.strip().lower():
                raise ValueError(f"checksum mismatch: expected {sha256}, got {got}")
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()
    return dest
