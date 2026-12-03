import json
from unittest import TestCase
from unittest.mock import patch

import httpx
from mig_data import MIGError, QuotaExceeded, begin_free_key_signup, confirm_free_key_signup, request_free_key


class VerifiedSignupTests(TestCase):
    def test_explicit_and_callback_signup_use_both_contract_steps(self):
        calls = []

        def reply(request):
            body = json.loads(request.content)
            calls.append((request.url.path, body))
            if request.url.path.endswith("/confirm"):
                self.assertEqual(body, {"challenge_id": "challenge", "code": "123456"})
                return httpx.Response(200, json={"data": {"api_key": "mig_fixture"}})
            self.assertEqual(body, {"email": "fixture@example.invalid"})
            return httpx.Response(202, json={"data": {"challenge_id": "challenge"}})

        client = httpx.Client
        with patch("mig_data.client.httpx.Client",
                   side_effect=lambda **kw: client(**kw, transport=httpx.MockTransport(reply))):
            challenge = begin_free_key_signup("fixture@example.invalid")
            self.assertEqual(confirm_free_key_signup(challenge, "123456"), "mig_fixture")
            self.assertEqual(request_free_key("fixture@example.invalid", read_code=lambda _: "123456"), "mig_fixture")
            with self.assertRaises(MIGError):
                request_free_key("fixture@example.invalid")
        self.assertEqual(len(calls), 4)

    def test_throttled_signup_preserves_the_server_retry(self):
        client = httpx.Client
        def reply(_):
            return httpx.Response(429, headers={"Retry-After": "30"}, json={"detail": {"error": "cooldown"}})
        with patch("mig_data.client.httpx.Client",
                   side_effect=lambda **kw: client(**kw, transport=httpx.MockTransport(reply))):
            with self.assertRaises(QuotaExceeded) as error:
                begin_free_key_signup("fixture@example.invalid")
        self.assertEqual(error.exception.payload["retry_after"], "30")
