"""Regenerates the vendored core from the repository when building from a
checkout, so `pip install ./packages/dbmigrateai` always ships current code.
Built from an sdist (no repository beside it), the files already in the
source tree are used as they are."""
import importlib.util
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist

HERE = Path(__file__).resolve().parent


def _generate():
    spec = importlib.util.spec_from_file_location("build_package", HERE / "build_package.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if mod.repo_available():
        mod.generate()
    elif not (HERE / "src" / "dbmigrateai" / "_core").is_dir():
        raise SystemExit("dbmigrateai: vendored core missing and no repository to build it from")


class BuildPy(build_py):
    def run(self):
        _generate()
        super().run()


class SDist(sdist):
    def run(self):
        _generate()
        super().run()


setup(cmdclass={"build_py": BuildPy, "sdist": SDist})
