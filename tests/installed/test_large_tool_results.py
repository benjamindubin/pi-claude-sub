"""The installed Claude Code gives the model a long tool result whole. A fake API on this machine stands in for the
model, so no sign-in is used and no model request is made."""

from __future__ import annotations

import threading
import unittest
from typing import Any

from tests.core.support import user
from tests.installed.test_claude_installed import PRESENT, SDK
from tests.installed.test_tool_result_cleanup import MODEL, TOOLS, FixtureAPI, SpillEndpoint

# A one-pixel PNG.
PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def text_of(length: int) -> str:
    """A text of `length` characters with a code word in its middle and one at its end."""
    filler = "x " * (length // 2 + 1)
    half = length // 2
    return f"{filler[:half]}MIDDLE{filler[: length - half - 9]}END"


@unittest.skipUnless(PRESENT and SDK, "skipped: claude or the Agent SDK is not installed")
class InstalledLargeToolResultTest(unittest.TestCase):
    def received(self, content: Any) -> tuple[str, list[str]]:
        """The text and the block types of the tool result the model API receives when Pi answers a call with
        `content`."""
        with FixtureAPI(pause=False) as api:
            thread = threading.Thread(target=api.serve_forever, daemon=True)
            thread.start()
            try:
                with SpillEndpoint(api.server_address[1]) as endpoint:
                    prompt = user("Read the fixture and reply OK.")
                    headers = {"x-pi-extension": "1"}
                    first = endpoint.messages([prompt], headers=headers, tools=TOOLS, model=MODEL, timeout=30)
                    self.assertEqual(first.stop_reason, "tool_use", first.error)
                    (call,) = first.tool_uses
                    result = {"type": "tool_result", "tool_use_id": call["id"], "content": content}
                    messages = [
                        prompt,
                        {"role": "assistant", "content": [call]},
                        {"role": "user", "content": [result]},
                    ]
                    second = endpoint.messages(messages, headers=headers, tools=TOOLS, model=MODEL, timeout=40)
                    self.assertEqual((second.text, second.stop_reason), ("OK", "end_turn"), second.error)
                    received = api.result_content
                    if isinstance(received, str):
                        return received, ["text"]
                    return "".join(block.get("text", "") for block in received), [block["type"] for block in received]
            finally:
                api.shutdown()
                thread.join()

    def assert_whole(self, sent: str, text: str) -> None:
        # Not assertIn, which would print both long texts.
        self.assertTrue(sent in text, f"{len(sent)} characters sent, {len(text)} received, starting {text[:120]!r}")

    def test_a_result_of_the_largest_declared_size_arrives_whole(self) -> None:
        sent = text_of(500_000)
        text, _ = self.received(sent)
        self.assert_whole(sent, text)

    def test_a_long_result_that_holds_an_image_arrives_whole(self) -> None:
        sent = text_of(200_000)
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}
        text, types = self.received([{"type": "text", "text": sent}, image])
        self.assert_whole(sent, text)
        self.assertIn("image", types)

    def test_claude_code_saves_a_longer_result_to_a_file(self) -> None:
        text, _ = self.received(text_of(500_001))
        self.assertTrue(text.startswith("<persisted-output>"), text[:120])


if __name__ == "__main__":
    unittest.main()
