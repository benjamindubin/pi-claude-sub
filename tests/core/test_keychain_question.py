"""The question whether the login Keychain is open. A stand-in for macOS's Security framework answers, so no test asks a
real Keychain."""

from __future__ import annotations

import ctypes
import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "endpoint" / "core"))

import keychain_question  # noqa: E402

FILE = "/fixture/login.keychain-db"


class Framework:
    """Stands in for the Security framework: which Keychain was opened, and what its status call answers."""

    def __init__(self, status: int = 0, code: int = 0) -> None:
        self.status, self.code, self.opened = status, code, b""

    def SecKeychainOpen(self, path: bytes, keychain: Any) -> int:
        self.opened = path
        keychain._obj.value = 867
        return 0

    def SecKeychainGetStatus(self, keychain: Any, status: Any) -> int:
        assert keychain.value == 867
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

    def test_a_framework_that_cannot_be_loaded_gives_exit_1(self) -> None:
        with mock.patch.object(ctypes, "CDLL", side_effect=OSError("not here")), redirect_stderr(io.StringIO()) as said:
            self.assertEqual(keychain_question.main(["show-keychain-info", FILE]), 1)
        self.assertIn("not here", said.getvalue())

    def test_another_question_is_refused(self) -> None:
        self.assertEqual(self.ask(Framework(status=7), "find-generic-password", "x")[0], 2)
