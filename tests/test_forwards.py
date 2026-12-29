import unittest

from aiobale.types import MessageData

from bale_user_cli.main import _message_text, _raw_message_text

TEXT = {"15": {"1": "ready?"}}
FILE = {"4": {"1": 1, "2": 2, "3": 3, "4": "a.jpg", "5": "image/jpeg"}}


def msg(body, quoted=None):
    m = {"1": 5, "2": 6, "3": 7, "4": body}
    if quoted:
        m["8"] = {"1": {"1": 9}, "3": 5, "4": 7, "5": quoted, "6": {"1": 1, "2": 5}}
    return m


class Forwards(unittest.TestCase):
    def check(self, raw, want):
        self.assertEqual(_raw_message_text(raw), want)
        data = MessageData.model_validate(raw)

        class M:
            content, quoted_replied_to = data.content, data.replied_to

        self.assertEqual(_message_text(M), want)

    def test_forwarded_text(self):
        self.check(msg({"5": {}}, TEXT), "[forwarded] ready?")

    def test_forwarded_file(self):
        self.check(msg({"5": {}}, FILE), "[forwarded] [a.jpg]")

    def test_reply_keeps_its_own_text(self):
        self.check(msg({"15": {"1": "yes"}}, TEXT), "yes")

    def test_reply_that_says_empty(self):
        self.check(msg({"15": {"1": "[empty]"}}, TEXT), "[empty]")

    def test_forwarded_bot_text(self):
        self.check(msg({"5": {}}, {"13": {"1": TEXT}}), "[forwarded] ready?")

    def test_forwarded_bot_file(self):
        self.check(msg({"5": {}}, {"13": {"1": FILE}}), "[forwarded] [a.jpg]")

    def test_forwarded_localized_name(self):
        named = {"4": {**FILE["4"], "4": {"1": "report.pdf"}}}
        self.check(msg({"5": {}}, named), "[forwarded] [report.pdf]")


if __name__ == "__main__":
    unittest.main()
