"""Optional real v3 test-mode contract check. Never accepts live credentials."""
import os
from unittest import SkipTest

from django.test import SimpleTestCase, override_settings

from .flutterwave import FlutterwaveClient
from .payout_provider import read_transfer, wallet_quote


class FlutterwaveSandboxContractTests(SimpleTestCase):
    def test_read_only_sandbox_wallet_fee_and_known_transfer(self):
        key = os.environ.get("ARTISAN_FLW_SANDBOX_KEY") or ""
        ref = os.environ.get("ARTISAN_FLW_SANDBOX_TRANSFER_REFERENCE") or ""
        amount = os.environ.get("ARTISAN_FLW_SANDBOX_TRANSFER_KOBO") or ""
        if not (key and ref and amount):
            raise SkipTest("Dedicated Flutterwave v3 test-mode key and an existing sandbox transfer are required.")
        self.assertTrue(key.startswith("FLWSECK_TEST-"), "This test refuses non-test-mode keys.")
        with override_settings(FLW_SECRET_KEY=key, FLW_API_BASE_URL="https://api.flutterwave.com/v3", FLW_TIMEOUT_SECONDS=8):
            provider = FlutterwaveClient()
            fee, available, _ = wallet_quote(provider, 14_000)
            self.assertGreaterEqual(fee, 0)
            self.assertGreaterEqual(available, 0)
            evidence = read_transfer(provider, reference=ref, amount_kobo=int(amount))
            self.assertIsNotNone(evidence, "Could not verify the supplied test-mode transfer reference and amount.")
