"""Regression coverage for installing and packaging the orchestrator skill."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from zipfile import ZipFile


class InstallRegressions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "source checkout"
        self.repo.mkdir()
        source = Path(__file__).resolve().parents[1]
        for directory in ("scripts", "skills", "codex-config", "router"):
            shutil.copytree(source / directory, self.repo / directory,
                            ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy2(source / "README.md", self.repo / "README.md")
        self.target = self.root / "test project"
        self.config = self.target / ".codex/config.toml"
        self.agent = self.config.parent / "agents/executor.toml"
        self.output = self.root / "tested skill.zip"

    def run_script(self, script, *args, expected=0, env=None):
        result = subprocess.run(
            ["/bin/bash", str(self.repo / "scripts" / script), *map(str, args)],
            capture_output=True, text=True, timeout=15, env=env,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def install(self, *args, expected=0):
        return self.run_script("install-codex.sh", "--scope", "project",
                               "--target", self.target, *args, expected=expected)

    def test_upgrade_preserves_model_and_backs_up_customization(self):
        self.install("--executor-model", "local-pin")
        custom = b"# user's agent tweaks\n" + self.agent.read_bytes()
        self.agent.write_bytes(custom)
        self.install()
        self.assertEqual(tomllib.loads(self.agent.read_text())["model"], "local-pin")
        self.assertIn(custom, [p.read_bytes() for p in self.agent.parent.glob("executor.toml.bak.*")])
        self.install("--executor-model", "new-pin")
        self.assertEqual(tomllib.loads(self.agent.read_text())["model"], "new-pin")

    def test_preflight_rejects_directory_without_creating_config(self):
        self.agent.mkdir(parents=True)
        self.install("--enable-auto-trigger", expected=1)
        self.assertFalse(self.config.exists())
        self.assertFalse((self.target / "AGENTS.md").exists())
        self.assertFalse((self.target / ".agents").exists())

    def test_install_rejects_symlinked_destination_file_and_subdirectory(self):
        outside = self.root / "outside.toml"
        outside.write_text("keep me")
        self.agent.parent.mkdir(parents=True)
        self.agent.symlink_to(outside)
        self.install(expected=1)
        self.assertEqual(outside.read_text(), "keep me")
        self.assertFalse(self.config.exists())
        self.agent.unlink()

        assets = self.target / ".agents/skills/plan-execute-orchestrator/assets"
        assets.parent.mkdir(parents=True)
        outside_dir = self.root / "outside-dir"
        outside_dir.mkdir()
        assets.symlink_to(outside_dir, target_is_directory=True)
        self.install(expected=1)
        self.assertEqual(list(outside_dir.iterdir()), [])
        self.assertFalse(self.config.exists())

    def test_failed_zip_preserves_old_package(self):
        self.output.write_bytes(b"previous package")
        shim = self.root / "zip"
        shim.write_text("#!/bin/sh\nexit 2\n")
        shim.chmod(0o755)
        env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}")
        self.run_script("package-chatgpt-skill.sh", "--output", self.output, expected=2, env=env)
        self.assertEqual(self.output.read_bytes(), b"previous package")
        self.assertEqual(list(self.root.glob(".orchestrator-skill.*")), [])

    def test_package_validates_without_pycache_and_excludes_scratch_files(self):
        skill = self.repo / "skills/plan-execute-orchestrator"
        for name in ("foo.tmp", ".DS_Store", "bar.pyc", "draft.bak.1", "draft~"):
            (skill / name).write_text("scratch")
        self.run_script("package-chatgpt-skill.sh", "--output", self.output)
        with ZipFile(self.output) as archive:
            self.assertIsNone(archive.testzip())
            files = {info.filename for info in archive.infolist() if not info.is_dir()}
            source_skills = Path(__file__).resolve().parents[1] / "skills"
            expected = {str(p.relative_to(source_skills)) for p in source_skills.rglob("*")
                        if p.is_file() and p.name != ".DS_Store"}
            self.assertEqual(files, expected)
        self.assertEqual(list(self.repo.rglob("__pycache__")), [])

    def test_package_rejects_external_symlink(self):
        skill = self.repo / "skills/plan-execute-orchestrator"
        outside = self.root / "outside.txt"
        outside.write_text("keep outside")
        (skill / "linked.txt").symlink_to(outside)
        self.run_script("package-chatgpt-skill.sh", "--output", self.output, expected=1)
        self.assertFalse(self.output.exists())
