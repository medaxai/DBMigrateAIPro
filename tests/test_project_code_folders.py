"""Code objects land in the project's pre-created folders (no "packagess")."""

from __future__ import annotations

from core.project_manager import ProjectManager


def _pm(tmp_path):
    return ProjectManager.create("oracle", "h", "ERAS", "postgres", "h", "eras",
                                 project_name="t", base_dir=tmp_path)


def test_packages_go_to_the_packages_folder_singular_or_plural(tmp_path):
    pm = _pm(tmp_path)
    a = pm.save_converted_code("packages", "PKG_A", "-- a")
    b = pm.save_converted_code("package", "PKG_B", "-- b")
    c = pm.save_original_code("PACKAGE BODY", "PKG_C", "-- c")
    assert a.parent.name == b.parent.name == c.parent.name == "packages"
    assert not any(p.name == "packagess" for p in pm.dir.rglob("*"))


def test_other_types_unchanged(tmp_path):
    pm = _pm(tmp_path)
    for t, folder in [("procedure", "procedures"), ("function", "functions"),
                      ("trigger", "triggers"), ("TRIGGER", "triggers"), ("jobs", "jobs")]:
        assert pm.save_converted_code(t, "X", "--").parent.name == folder


def test_every_saved_folder_was_pre_created(tmp_path):
    pm = _pm(tmp_path)
    pre = {p for p in pm.dir.rglob("*") if p.is_dir()}
    for t in ("procedure", "function", "packages", "trigger", "job"):
        assert pm.save_original_code(t, "X", "--").parent in pre
        assert pm.save_converted_code(t, "X", "--").parent in pre
