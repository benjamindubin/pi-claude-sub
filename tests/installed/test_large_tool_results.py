"""The installed Claude Code gives the model a result that Pi has shortened whole, and saves a larger one to a file.
A fake API on this machine stands in for the model, so no sign-in is used and no model request is made."""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

from tests.core.support import user
from tests.installed.test_claude_installed import PRESENT, SDK
from tests.installed.test_tool_result_cleanup import MODEL, TOOLS, FixtureAPI, SpillEndpoint

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "endpoint"))

import claude_connector  # noqa: E402


def text_of(length: int) -> str:
    """A text of `length` characters with a code word in its middle and one at its end."""
    filler = "x " * (length // 2 + 1)
    half = length // 2
    return f"{filler[:half]}MIDDLE{filler[: length - half - 9]}END"


@unittest.skipUnless(PRESENT and SDK, "skipped: claude or the Agent SDK is not installed")
class InstalledLargeToolResultTest(unittest.TestCase):
    def received(self, content: str) -> str:
        """The text of the tool result the model API receives when Pi answers a call with `content`."""
        with FixtureAPI(pause=False) as api:
            thread = threading.Thread(target=api.serve_forever, daemon=True)
            thread.start()
            try:
                with SpillEndpoint(api.server_address[1]) as endpoint:
                    prompt = user("Read the fixture and reply OK.")
                    headers = {"x-pi-extension": "1"}
                    first = endpoint.messages([prompt], headers=headers, tools=TOOLS, model=MODEL)
                    self.assertEqual(first.stop_reason, "tool_use", first.error)
                    (call,) = first.tool_uses
                    result = {"type": "tool_result", "tool_use_id": call["id"], "content": content}
                    messages = [
                        prompt,
                        {"role": "assistant", "content": [call]},
                        {"role": "user", "content": [result]},
                    ]
                    second = endpoint.messages(messages, headers=headers, tools=TOOLS, model=MODEL)
                    self.assertEqual((second.text, second.stop_reason), ("OK", "end_turn"), second.error)
                    received = api.result_content
                    return received if isinstance(received, str) else "".join(block["text"] for block in received)
            finally:
                api.shutdown()
                thread.join()

    def test_a_result_of_the_declared_size_arrives_whole(self) -> None:
        sent = text_of(claude_connector.MAX_RESULT_CHARS)
        text = self.received(sent)
        # Not assertIn, which would print both long texts.
        self.assertTrue(sent in text, f"{len(sent)} characters sent, {len(text)} received, starting {text[:120]!r}")

    def test_a_larger_result_goes_to_a_file(self) -> None:
        text = self.received(text_of(claude_connector.MAX_RESULT_CHARS + 1))
        self.assertTrue(text.startswith("<persisted-output>"), text[:120])


if __name__ == "__main__":
    unittest.main()
