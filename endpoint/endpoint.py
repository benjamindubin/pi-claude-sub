#!/usr/bin/python3
"""The package's local endpoint: the shared core with this package's one connector.

    endpoint.py serve [--port N] [--state-dir D] [--session-root R] [--idle-timeout S]
                      [--exit-idle S] [--ready-file F] [--fixture ROOT]

The extension starts it on demand with --exit-idle, so it ends itself when no Pi session needs
it. See core/provider_core.py for the endpoint and the session rule.
"""

from __future__ import annotations

import contextlib
import signal
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Set before the sibling imports, so no bytecode is written into the package.
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
for folder in (HERE, HERE / "core"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import claude_connector  # noqa: E402
import provider_core  # noqa: E402

STOP_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


@contextlib.contextmanager
def unwinding_on_stop() -> Iterator[None]:
    """Have the first stop signal end the command by unwinding it, and ignore any more until that is done.

    Python otherwise ends at once on SIGTERM and SIGHUP, so a command would leave the program it started running and
    its temporary folder in place. A signal the caller has this process ignore stays ignored, as under nohup."""
    held = {number: signal.getsignal(number) for number in STOP_SIGNALS}
    caught = [number for number, handler in held.items() if handler is not signal.SIG_IGN]

    def stop(number: int, _frame: Any) -> None:
        for each in caught:
            signal.signal(each, signal.SIG_IGN)
        raise SystemExit(128 + number)

    for number in caught:
        signal.signal(number, stop)
    try:
        yield
    finally:
        for number in caught:
            signal.signal(number, held[number])


def main(argv: list[str]) -> int:
    connectors = [claude_connector.ClaudeConnector()]
    # `serve` drains on its own signals.
    if argv and argv[0] == "serve":
        return provider_core.main(argv, connectors)
    with unwinding_on_stop():
        return provider_core.main(argv, connectors)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
