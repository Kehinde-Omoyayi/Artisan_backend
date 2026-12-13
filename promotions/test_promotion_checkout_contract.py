"""Source-level contract checks for the promotion checkout dispatch boundary.

These checks intentionally avoid a live broker or payment provider. The
runtime integration tests in promotions.tests cover database behaviour when
Django and the configured test database are available.
"""
from pathlib import Path
import unittest


BACKEND_ROOT = Path(__file__).resolve().parents[1]
VIEWS = (BACKEND_ROOT / "promotions" / "promotion_management_views.py").read_text(encoding="utf-8")
TASKS = (BACKEND_ROOT / "promotions" / "tasks.py").read_text(encoding="utf-8")
SETTINGS = (BACKEND_ROOT / "Artisan_platform" / "settings.py").read_text(encoding="utf-8")


class PromotionCheckoutDispatchContractTests(unittest.TestCase):
    def test_api_checkout_dispatches_for_reused_pending_payment_too(self):
        checkout = VIEWS.split("class PromotionCheckoutView", 1)[1].split(
            "def _valid_promotion_checkout_url", 1
        )[0]
        self.assertIn("if payment.status == PromotionPayment.Status.INITIALIZATION_PENDING:", checkout)
        self.assertIn("_dispatch_promotion_payment_initialization(", checkout)
        self.assertNotIn("if created:", checkout)
        self.assertIn('"promotion.checkout.dispatch.v2"', checkout)

    def test_dispatch_publishes_registered_task_to_payments_queue(self):
        dispatch = VIEWS.split("def _dispatch_promotion_payment_initialization", 1)[1].split(
            "class MyPromotionCampaignsView", 1
        )[0]
        self.assertIn("initialize_promotion_payment.apply_async(", dispatch)
        self.assertIn('queue="payments"', dispatch)
        self.assertIn("task_id=task_id", dispatch)
        self.assertIn("retry=False", dispatch)
        self.assertIn('"promotions.tasks.initialize_promotion_payment": {"queue": "payments"}', SETTINGS)

    def test_legacy_attempt_guard_precedes_gateway_call(self):
        worker = TASKS.split("def initialize_promotion_payment", 1)[1].split(
            "def reconcile_promotion_payment_initialization", 1
        )[0]
        self.assertIn("if payment.initialization_reconciliation_required:", worker)
        self.assertLess(
            worker.index("if payment.initialization_reconciliation_required:"),
            worker.index("FlutterwaveClient().initialize_promotion_payment("),
        )

    def test_checkout_status_get_is_read_only(self):
        status_view = VIEWS.split("class PromotionPaymentStatusView", 1)[1].split(
            "class PublicHomepagePromotionsView", 1
        )[0]
        self.assertIn("def get(self, request, pk):", status_view)
        self.assertNotIn(".delay(", status_view)
        self.assertNotIn(".apply_async(", status_view)


if __name__ == "__main__":
    unittest.main()
