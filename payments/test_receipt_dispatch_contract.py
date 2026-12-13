"""Dependency-free source contracts for the payment receipt integration."""

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PaymentReceiptDispatchContractTests(unittest.TestCase):
    def test_outbox_dispatch_has_one_receipt_email_route(self):
        source = (ROOT / "core" / "tasks.py").read_text(encoding="utf-8")
        self.assertEqual(source.count('event.event_type == "payment.receipt_email"'), 1)
        self.assertIn("send_payment_receipt_email.delay(event.payload[\"receipt_email_id\"])", source)

    def test_booking_receipt_is_created_only_inside_verified_escrow_success_path(self):
        source = (ROOT / "payments" / "services.py").read_text(encoding="utf-8")
        verifier = source.split("def verify_and_hold_payment", 1)[1]
        call = "create_escrow_payment_receipt(payment)"
        self.assertIn(call, verifier)
        success_assignment = verifier.rindex('payment.status = EscrowPayment.Status.DISPUTED if disputed else EscrowPayment.Status.HELD')
        self.assertLess(verifier.index('payment.save(', success_assignment), verifier.index(call, success_assignment))
        self.assertIn('provider_status not in {"successful", "failed", "cancelled"}', verifier)

    def test_promotion_receipt_is_created_only_after_matched_provider_success(self):
        source = (ROOT / "promotions" / "tasks.py").read_text(encoding="utf-8")
        verifier = source.split("if provider_status not in {\"successful\", \"success\"}:", 1)[1]
        self.assertIn("create_promotion_payment_receipt(payment)", verifier)
        self.assertIn("provider_verified=True", verifier)

    def test_repeated_verification_can_backfill_receipts_for_legacy_verified_payments(self):
        booking_source = (ROOT / "payments" / "services.py").read_text(encoding="utf-8")
        booking_guard = booking_source.split("if payment.status in {EscrowPayment.Status.HELD, EscrowPayment.Status.DISPUTED}:", 1)[1][:500]
        self.assertIn("if payment.verified_at:", booking_guard)
        self.assertIn("create_escrow_payment_receipt(payment)", booking_guard)

        promotion_source = (ROOT / "promotions" / "tasks.py").read_text(encoding="utf-8")
        verified_guard = promotion_source.split("if payment.status in {PromotionPayment.Status.VERIFIED, PromotionPayment.Status.REFUNDED, PromotionPayment.Status.PARTIALLY_REFUNDED}:", 1)[1][:600]
        self.assertIn("create_promotion_payment_receipt(payment)", verified_guard)
        self.assertIn("payment.status == PromotionPayment.Status.VERIFIED and payment.verified_at", verified_guard)

    def test_receipt_template_has_html_and_plain_text_variants(self):
        html = ROOT / "payments" / "templates" / "emails" / "payment_receipt.html"
        plain = ROOT / "payments" / "templates" / "emails" / "payment_receipt.txt"
        self.assertTrue(html.is_file())
        self.assertTrue(plain.is_file())
        self.assertIn("PAYMENT SUCCESSFUL", html.read_text(encoding="utf-8").upper())
        self.assertIn("PAYMENT SUCCESSFUL", plain.read_text(encoding="utf-8"))

    def test_promotion_receipt_links_to_existing_authenticated_promotion_centre(self):
        source = (ROOT / "payments" / "receipt_email.py").read_text(encoding="utf-8")
        frontend_urls = (ROOT.parent / "Artisan_frontend" / "frontend" / "account_urls.py").read_text(encoding="utf-8")
        self.assertIn('/account/artisan/promotions/me/', source)
        self.assertIn("path('artisan/promotions/me/'", frontend_urls)

    def test_receipt_uses_payer_verified_email_and_database_idempotency(self):
        receipts = (ROOT / "payments" / "receipt_email.py").read_text(encoding="utf-8")
        models = (ROOT / "payments" / "models.py").read_text(encoding="utf-8")
        tasks = (ROOT / "payments" / "tasks.py").read_text(encoding="utf-8")
        self.assertIn('getattr(user, "email_verified", False)', receipts)
        self.assertIn('\"payments.EscrowPayment\"', models)
        self.assertIn('\"promotions.PromotionPayment\"', models)
        self.assertIn("PaymentReceiptEmail.Status.SENDING", tasks)
        self.assertIn("receipt.next_attempt_at > timezone.now()", tasks)

    def test_ambiguous_or_crashed_sending_attempt_requires_explicit_provider_reconciliation(self):
        receipt_service = (ROOT / "payments" / "receipt_email.py").read_text(encoding="utf-8")
        admin = (ROOT / "payments" / "admin.py").read_text(encoding="utf-8")
        helper = receipt_service.split("def mark_stale_payment_receipt_failed", 1)[1]
        self.assertIn("confirmed_not_delivered", helper)
        self.assertIn("timedelta(minutes=15)", helper)
        self.assertIn("PaymentReceiptEmail.Status.SENDING", helper)
        self.assertIn("mark_stale_payment_receipt_failed", admin)
        self.assertIn("confirmed_not_delivered=True", admin)
        self.assertIn("check provider logs", admin.lower())

    def test_durable_outbox_dispatch_has_a_celery_beat_fallback(self):
        settings = (ROOT / "Artisan_platform" / "settings.py").read_text(encoding="utf-8")
        self.assertIn('"dispatch-outbox-every-minute"', settings)
        self.assertIn('"task": "core.tasks.dispatch_outbox_events"', settings)
        self.assertIn('"core.tasks.dispatch_outbox_events": {"queue": "maintenance"}', settings)

    def test_customer_gets_the_structured_receipt_not_a_second_generic_payment_email(self):
        source = (ROOT / "notifications" / "events.py").read_text(encoding="utf-8")
        block = source.split("def notify_payment_held", 1)[1].split("def notify_payment_failed", 1)[0]
        self.assertIn("create_in_app_notification", block)
        self.assertIn('event_key=f"{NotificationEvent.PAYMENT_HELD}:{payment.id}:artisan"', block)
        self.assertNotIn('event_key=f"{NotificationEvent.PAYMENT_HELD}:{payment.id}:customer",\n        recipient=', block)


if __name__ == "__main__":
    unittest.main()
