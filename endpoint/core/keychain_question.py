"""Answers `show-keychain-info FILE` as `security` does, without making macOS open a password prompt.

    keychain_question.py show-keychain-info FILE

In a session that may not ask anyone, as over SSH, each `security show-keychain-info` on a locked Keychain makes the
Keychain service open a password prompt that nobody can see. SecKeychainGetStatus only reads the Keychain's state. Exits
with 0 for an open Keychain, with 36 and macOS's own words for a locked one, and with 1 when macOS gives no answer.
"""

from __future__ import annotations

import ctypes
import os
import sys

FRAMEWORK = "/System/Library/Frameworks/Security.framework/Security"
# kSecUnlockStateStatus
UNLOCKED = 1


def say(text: str) -> None:
    print(f"keychain_question: {text}", file=sys.stderr)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] != "show-keychain-info":  # noqa: PLR2004
        say("usage: keychain_question.py show-keychain-info FILE")
        return 2
    try:
        security = ctypes.CDLL(FRAMEWORK)
    except OSError as exc:
        say(str(exc))
        return 1
    keychain, status = ctypes.c_void_p(), ctypes.c_uint32(0)
    call, code = "SecKeychainOpen", security.SecKeychainOpen(os.fsencode(argv[1]), ctypes.byref(keychain))
    if code == 0:
        call, code = "SecKeychainGetStatus", security.SecKeychainGetStatus(keychain, ctypes.byref(status))
    if code != 0:
        say(f"{call} {argv[1]}: error {code}")
        return 1
    if status.value & UNLOCKED:
        return 0
    say(f"{argv[1]}: User interaction is not allowed.")
    return 36


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
