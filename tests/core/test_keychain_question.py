"""The question whether the login Keychain is open. A stand-in for macOS's Security framework answers, so no test asks a
real Keychain."""

from __future__ import annotations

import ctypes
import io
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "endpoint" / "core"))

import keychain_question  # noqa: E402
import provider_core  # noqa: E402

from tests.core.temp_folders import temp_folder  # noqa: E402

FILE = "/fixture/login.keychain-db"


class Framework:
    """Stands in for the Security framework: which Keychain was opened, and what its two calls answer."""

    def __init__(self, status: int = 0, code: int = 0, open_code: int = 0) -> None:
        self.status, self.code, self.open_code = status, code, open_code
        self.opened, self.asked = b"", 0

    def SecKeychainOpen(self, path: bytes, keychain: Any) -> int:
        self.opened = path
        keychain._obj.value = 867
        return self.open_code

    def SecKeychainGetStatus(self, keychain: Any, status: Any) -> int:
        assert keychain.value == 867
        self.asked += 1
        status._obj.value = self.status
        return self.code


class KeychainQuestionTest(unittest.TestCase):
    def ask(self, framework: Framework, *args: str) -> tuple[int, str]:
        said = io.StringIO()
        with mock.patch.object(ctypes, "CDLL", return_value=framework), redirect_stderr(said), redirect_stdout(said):
            code = keychain_question.main(list(args) or ["show-keychain-info", FILE])
        return code, said.getvalue()

    def test_an_open_keychain_gives_exit_0(self) -> None:
        framework = Framework(status=7)
        self.assertEqual(self.ask(framework)[0], 0)
        self.assertEqual(framework.opened, FILE.encode())

    def test_a_locked_keychain_is_answered_in_the_words_of_security(self) -> None:
        code, said = self.ask(Framework(status=6))
        self.assertEqual(code, 36)
        self.assertIn("User interaction is not allowed", said)

    def test_a_failed_question_gives_the_error_code_and_is_not_taken_for_a_locked_keychain(self) -> None:
        code, said = self.ask(Framework(code=-25294))
        self.assertEqual(code, 1)
        self.assertIn("-25294", said)
        self.assertNotIn("User interaction", said)

    def test_a_keychain_that_cannot_be_opened_gives_the_error_code_and_its_status_is_not_asked(self) -> None:
        framework = Framework(status=7, open_code=-25291)
        code, said = self.ask(framework)
        self.assertEqual(code, 1)
        self.assertIn("SecKeychainOpen: error -25291", said)
        self.assertEqual(framework.asked, 0)

    def test_the_answer_never_names_the_file(self) -> None:
        for framework in (Framework(status=6), Framework(code=-25294), Framework(open_code=-25291)):
            self.assertNotIn("fixture", self.ask(framework)[1])

    def test_a_framework_that_cannot_be_loaded_gives_exit_1(self) -> None:
        with mock.patch.object(ctypes, "CDLL", side_effect=OSError("not here")), redirect_stderr(io.StringIO()) as said:
            self.assertEqual(keychain_question.main(["show-keychain-info", FILE]), 1)
        self.assertIn("not here", said.getvalue())

    def test_another_question_is_refused(self) -> None:
        self.assertEqual(self.ask(Framework(status=7), "find-generic-password", "x")[0], 2)


class NamedProgramTest(unittest.TestCase):
    def test_a_program_named_without_a_folder_is_never_the_one_in_the_opened_folder(self) -> None:
        opened, chosen = temp_folder(self, "opened-"), temp_folder(self, "chosen-")
        for folder in (opened, chosen):
            (folder / "ask-keychain").write_text("#!/bin/sh\n", encoding="utf-8")
            (folder / "ask-keychain").chmod(0o755)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(opened)
        name = f"{provider_core.ENV_PREFIX}_SECURITY"
        for path, found in ((f":.:{chosen}", (chosen / "ask-keychain").resolve()), (".:", None), ("", None)):
            with self.subTest(path=path), mock.patch.dict(os.environ, {name: "ask-keychain", "PATH": path}):
                self.assertEqual(provider_core.security_program(), found)
