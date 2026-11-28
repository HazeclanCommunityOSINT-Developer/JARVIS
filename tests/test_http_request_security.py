import base64
from email.message import Message
import hashlib
import hmac
import json
import unittest

import jarvis_dashboard
from jarvis_ingress import browser_site
from jarvis_twilio import TwilioBridge, _validated_content_length as twilio_content_length


class RequestParsingSecurityTests(unittest.TestCase):
    @staticmethod
    def _headers(*content_lengths, transfer_encoding=None):
        headers = Message()
        for value in content_lengths:
            headers.add_header("Content-Length", value)
        if transfer_encoding is not None:
            headers.add_header("Transfer-Encoding", transfer_encoding)
        return headers

    def test_single_bounded_content_length_is_accepted(self):
        headers = self._headers("123")
        self.assertEqual(jarvis_dashboard._validated_content_length(headers, 8192), 123)
        self.assertEqual(twilio_content_length(headers, 16384), 123)

    def test_duplicate_or_transfer_encoded_content_length_is_rejected(self):
        duplicates = self._headers("12", "12")
        transfer_encoded = self._headers("12", transfer_encoding="chunked")
        for helper, maximum in (
                (jarvis_dashboard._validated_content_length, 8192),
                (twilio_content_length, 16384)):
            with self.subTest(helper=helper.__module__):
                self.assertIsNone(helper(duplicates, maximum))
                self.assertIsNone(helper(transfer_encoded, maximum))

    def test_invalid_and_oversized_content_lengths_are_rejected(self):
        invalid_values = (
            self._headers("+2"), self._headers("2, 2"),
            self._headers("0"), self._headers("8193"),
        )
        for headers in invalid_values:
            self.assertIsNone(jarvis_dashboard._validated_content_length(headers, 8192))
        self.assertIsNone(twilio_content_length(self._headers("16385"), 16384))

    def test_duplicate_json_object_keys_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Duplicate JSON fields"):
            json.loads(
                '{"change_type":"password","change_type":"phone"}',
                object_pairs_hook=jarvis_dashboard._json_object_no_duplicates,
            )

    def test_post_origin_must_be_present_and_match_the_local_host(self):
        headers = Message()
        headers["Host"] = "localhost:8766"
        def site():
            return browser_site(headers, "127.0.0.1", "dashboard", {}, require_origin=True)
        self.assertIsNone(site())
        headers["Origin"] = "http://localhost:8766"
        self.assertEqual(site(), ("local", "http://localhost:8766"))
        headers.replace_header("Origin", "http://attacker.example")
        self.assertIsNone(site())

    def test_twilio_signature_preserves_duplicate_parameter_values(self):
        bridge = object.__new__(TwilioBridge)
        config = {
            "auth_token": "test-auth-token",
            "webhook_url": "https://hooks.example.test",
        }
        request_path = "/twilio/authentication/" + ("A" * 43)

        def sign(fields):
            material = [config["webhook_url"] + request_path]
            for key in sorted(fields):
                for value in sorted(fields[key]):
                    material.extend((key, value))
            digest = hmac.new(
                config["auth_token"].encode(),
                "".join(material).encode(), hashlib.sha1,
            ).digest()
            return base64.b64encode(digest).decode("ascii")

        single_value = {"Digits": ["1"]}
        duplicate_value = {"Digits": ["1", "1"]}
        self.assertTrue(bridge._valid_signature(
            config, request_path, single_value, sign(single_value)))
        self.assertFalse(bridge._valid_signature(
            config, request_path, duplicate_value, sign(single_value)))
        self.assertTrue(bridge._valid_signature(
            config, request_path, duplicate_value, sign(duplicate_value)))


if __name__ == "__main__":
    unittest.main()
