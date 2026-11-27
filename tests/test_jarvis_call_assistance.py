import re
import threading
import unittest

from jarvis_call_assistance import CallerAssistance, parse_owner_reply


class OwnerReplyParsingTests(unittest.TestCase):
    def test_direct_and_unusual_responses(self):
        cases = {
            "approve": ("approve", ""),
            "go ahead please": ("approve", ""),
            "no, stop": ("deny", "stop"),
            "not now": ("defer", ""),
            "never mind": ("cancel", ""),
            "call me back": ("attention", ""),
            "what do you mean?": ("clarify", "what do you mean?"),
        }
        for reply, expected in cases.items():
            with self.subTest(reply=reply):
                self.assertEqual(parse_owner_reply(reply), expected)

    def test_conditions_are_preserved_with_approval(self):
        intent, note = parse_owner_reply("approve if you include the total cost")
        self.assertEqual(intent, "approve")
        self.assertEqual(note, "if you include the total cost")

    def test_hedged_or_contradictory_responses_never_approve(self):
        for reply in ("yes, maybe", "yes, I guess", "approve but not sure",
                      "yes?", "probably", "yes, not now"):
            with self.subTest(reply=reply):
                self.assertEqual(parse_owner_reply(reply)[0], "clarify")

    def test_owner_reply_must_be_authorized_and_is_single_use(self):
        sent = []
        ready = threading.Event()

        def send(users, message):
            sent.append((users, message))
            ready.set()

        assistance = CallerAssistance(
            send,
            lambda: {7},
            lambda _call_id: True,
            wait_seconds=2,
        )
        result = []
        worker = threading.Thread(target=lambda: result.append(
            assistance.request("call-1", [7], "confirmation", "May I proceed?")
        ))
        worker.start()
        self.assertTrue(ready.wait(1))
        code = re.search(r"/answer ([A-F0-9]{8})", sent[0][1]).group(1)
        self.assertIn("not authorized", assistance.submit(99, code, "approve"))
        self.assertIn("sent to JARVIS", assistance.submit(7, code, "approve"))
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result[0]["intent"], "approve")
        self.assertIn("invalid or expired", assistance.submit(7, code, "approve"))


if __name__ == "__main__":
    unittest.main()
