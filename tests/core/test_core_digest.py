"""The shared core matches the digest bridge.json records, and the digest notices every kind of change."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

from tests.core.temp_folders import temp_folder

ROOT = Path(__file__).resolve().parents[2]


def load_core_digest() -> ModuleType:
    path = ROOT / "script" / "core-digest"
    loader = importlib.machinery.SourceFileLoader("core_digest", str(path))
    spec = importlib.util.spec_from_loader("core_digest", loader)
    if spec is None:
        raise ImportError(path)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


core_digest = load_core_digest()


class WriteTest(unittest.TestCase):
    def test_a_write_that_fails_leaves_bridge_json_whole(self) -> None:
        folder = temp_folder(self, "digest-")
        config = folder / "bridge.json"
        data = json.loads((ROOT / "bridge.json").read_text(encoding="utf-8"))
        data["core"]["sha256"] = "0" * 64
        before = json.dumps(data, indent=2) + "\n"
        config.write_text(before, encoding="utf-8")
        replace_fails = mock.patch("os.replace", side_effect=OSError("disk full"))
        with mock.patch.object(core_digest, "CONFIG", config), replace_fails, self.assertRaises(OSError):
            core_digest.main(["--write"])
        self.assertEqual(config.read_text(encoding="utf-8"), before)


class WriteRecordTest(unittest.TestCase):
    def test_write_records_the_digest_keeps_every_other_value_and_reads_utf8_under_any_locale(self) -> None:
        folder = temp_folder(self, "digest-utf8-")
        (folder / "script").mkdir()
        shutil.copy(ROOT / "script" / "core-digest", folder / "script" / "core-digest")
        (folder / "endpoint" / "core").mkdir(parents=True)
        (folder / "endpoint" / "core" / "a.py").write_text("x = 1\n", encoding="utf-8")
        config = {"label": "Caf\u00e9", "core": {"version": "9.9.9", "sha256": "0" * 64}}
        (folder / "bridge.json").write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        env = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PYTHONIOENCODING": "ascii"}
        done = subprocess.run(  # nosec B603
            ["/usr/bin/python3", str(folder / "script" / "core-digest"), "--write"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        written = json.loads((folder / "bridge.json").read_text(encoding="utf-8"))
        self.assertEqual(written["label"], "Caf\u00e9")
        self.assertEqual(written["core"]["version"], "9.9.9")
        self.assertEqual(written["core"]["sha256"], core_digest.digest(folder))


class RecordedDigestTest(unittest.TestCase):
    def test_bridge_json_records_the_digest_of_the_core_files(self) -> None:
        self.assertEqual(core_digest.recorded(ROOT / "bridge.json"), core_digest.digest(ROOT))

    def test_bridge_json_names_every_package_value(self) -> None:
        config = json.loads((ROOT / "bridge.json").read_text(encoding="utf-8"))
        for key in ("package", "provider", "cli", "port", "stateDir", "cacheDir", "envPrefix", "mcpServer"):
            self.assertIn(key, config)
        for key in ("schemaPrefix", "piPatchSymbol", "providerName"):
            self.assertIn(key, config)
        self.assertRegex(config["core"]["version"], r"^\d+\.\d+\.\d+$")
        self.assertIsInstance(config["port"], int)


class DigestChangeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_folder(self, "digest-root-")
        for entry in core_digest.CORE_PATHS:
            source = ROOT / entry
            target = self.root / entry
            if source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            else:
                shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
        self.before = core_digest.digest(self.root)

    def test_an_edited_core_file_changes_the_digest(self) -> None:
        core_file = self.root / "endpoint" / "core" / "provider_mcp.py"
        core_file.write_text(core_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        self.assertNotEqual(core_digest.digest(self.root), self.before)

    def test_an_added_core_file_changes_the_digest(self) -> None:
        (self.root / "endpoint" / "core" / "extra.py").write_text("", encoding="utf-8")
        self.assertNotEqual(core_digest.digest(self.root), self.before)

    def test_a_renamed_core_file_changes_the_digest(self) -> None:
        core_file = self.root / "endpoint" / "core" / "provider_mcp.py"
        core_file.rename(core_file.with_name("renamed.py"))
        self.assertNotEqual(core_digest.digest(self.root), self.before)

    def test_bytecode_caches_leave_the_digest_unchanged(self) -> None:
        cache = self.root / "endpoint" / "core" / "__pycache__"
        cache.mkdir()
        (cache / "x.cpython-39.pyc").write_bytes(b"\0")
        self.assertEqual(core_digest.digest(self.root), self.before)


if __name__ == "__main__":
    unittest.main()
