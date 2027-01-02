"""Licensing drift checks: root texts, ``LICENSES/``, package metadata and the allow-list script stay in step."""

from __future__ import annotations

import re
import runpy
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = runpy.run_path(str(ROOT / "scripts" / "check_licenses.py"))


def _touch(folder: Path, *names: str) -> Path:
    folder.mkdir()
    for name in names:
        (folder / name).write_text("text", encoding="utf-8")
    return folder


def test_the_repository_passes_its_own_check() -> None:
    assert SCRIPT["find_problem"](ROOT / "LICENSES") is None


def test_an_unlisted_licence_is_rejected(tmp_path: Path) -> None:
    problem = SCRIPT["find_problem"](_touch(tmp_path / "LICENSES", "Apache-2.0.txt", "GPL-3.0-only.txt"))
    assert "GPL-3.0-only.txt" in problem
    assert "Apache-2.0.txt" not in problem


def test_a_missing_or_empty_folder_is_rejected(tmp_path: Path) -> None:
    assert "not found" in SCRIPT["find_problem"](tmp_path / "nowhere")
    assert "no licence" in SCRIPT["find_problem"](_touch(tmp_path / "LICENSES"))


def test_root_licences_equal_the_reuse_copies() -> None:
    for root_name, spdx in (("LICENSE-APACHE", "Apache-2.0"), ("LICENSE-CC-BY", "CC-BY-4.0")):
        assert (ROOT / root_name).read_text(encoding="utf-8") == (ROOT / "LICENSES" / f"{spdx}.txt").read_text(
            encoding="utf-8",
        )


def test_package_metadata_names_every_licence_and_ships_the_texts() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert set(re.split(r"\s+AND\s+", project["license"])) == {p.stem for p in (ROOT / "LICENSES").iterdir()}
    assert [name for name in project["license-files"] if not (ROOT / name).is_file()] == []
