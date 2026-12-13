"""Tests for customer and payer receipts generated after provider verification."""

import smtplib
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from core.models import OutboxEvent
from payments.models import EscrowPayment, PaymentReceiptEmail
from payments.receipt_email import (
    create_escrow_payment_receipt,
    create_promotion_payment_receipt,
    mark_stale_payment_receipt_failed,
    retry_failed_payment_receipt,
)
from payments.services import PaymentVerificationPending, verify_and_hold_payment
from payments.tasks import send_payment_receipt_email
from promotions.models import PromotionPayment

from .test_lifecycle import PaymentFixtureMixin, provider_result


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="receipts@example.test",
    SITE_URL="https://marketplace.example.test",
    NOTIFICATION_SUPPORT_EMAILS=["support@example.test"],
)
class EscrowPaymentReceiptTests(PaymentFixtureMixin, TestCase):
    def setUp(self):
        self.make_world()
        self.customer_user.email_verified = True
        self.customer_user.save(update_fields=["email_verified"])

    def verify(self, result=None):
        result = result or provider_result()
        with patch("payments.services.FlutterwaveClient.verify_transaction", return_value=result):
            return verify_and_hold_payment(self.payment.pk, 777)

    def make_receipt(self, result=None):
        self.verify(result)
        return PaymentReceiptEmail.objects.get(escrow_payment=self.payment)

    def test_verified_payment_creates_one_receipt_and_duplicate_verification_is_a_noop(self):
        self.verify()
        self.payment.refresh_from_db()
        receipt = PaymentReceiptEmail.objects.get(escrow_payment=self.payment)
        self.assertEqual(self.payment.status, EscrowPayment.Status.HELD)
        self.assertEqual(receipt.status, PaymentReceiptEmail.Status.PENDING)
        self.assertEqual(receipt.recipient_email, self.customer_user.email)
        self.assertEqual(receipt.receipt_data["amount_paid"], "₦20,150.00")
        self.assertEqual(receipt.receipt_data["payment_reference"], self.payment.reference)
        self.assertEqual(receipt.receipt_data["booking_reference"], str(self.booking.pk))
        self.assertIn("secured", receipt.receipt_data["escrow_note"].lower())
        self.assertIn("not an artisan payout", receipt.receipt_data["escrow_note"].lower())
        self.assertEqual(
            OutboxEvent.objects.filter(
                event_type="payment.receipt_email",
                event_key=f"payment-receipt:{receipt.pk}",
            ).count(),
            1,
        )

        original_receipt_id = receipt.pk
        self.verify()
        self.assertEqual(PaymentReceiptEmail.objects.filter(escrow_payment=self.payment).count(), 1)
        self.assertEqual(PaymentReceiptEmail.objects.get(escrow_payment=self.payment).pk, original_receipt_id)

    def test_pending_and_failed_provider_statuses_do_not_create_receipts(self):
        with self.assertRaises(PaymentVerificationPending):
            self.verify(provider_result(status="pending"))
        self.assertFalse(PaymentReceiptEmail.objects.filter(escrow_payment=self.payment).exists())

        self.verify(provider_result(status="failed"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, EscrowPayment.Status.FAILED)
        self.assertFalse(PaymentReceiptEmail.objects.filter(escrow_payment=self.payment).exists())

    def test_gateway_transaction_timestamp_is_used_when_it_is_present_and_valid(self):
        provider = provider_result(created_at="2026-12-09T10:15:00.000Z")
        receipt = self.make_receipt(provider)
        self.assertEqual(receipt.receipt_data["payment_date"], "09 December 2026")
        self.assertEqual(receipt.receipt_data["payment_time"], "11:15 AM WAT")

    def test_unverified_payer_email_is_recorded_as_skipped_without_changing_payment(self):
        self.customer_user.email_verified = False
        self.customer_user.save(update_fields=["email_verified"])
        self.verify()
        self.payment.refresh_from_db()
        receipt = PaymentReceiptEmail.objects.get(escrow_payment=self.payment)
        self.assertEqual(self.payment.status, EscrowPayment.Status.HELD)
        self.assertEqual(receipt.status, PaymentReceiptEmail.Status.SKIPPED)
        self.assertEqual(receipt.recipient_email, "")
        self.assertFalse(
            OutboxEvent.objects.filter(
                event_type="payment.receipt_email",
                payload__receipt_email_id=str(receipt.pk),
            ).exists()
        )

    def test_unverified_payment_cannot_be_turned_into_a_receipt_by_calling_helper(self):
        self.assertIsNone(create_escrow_payment_receipt(self.payment))
        self.assertFalse(PaymentReceiptEmail.objects.filter(escrow_payment=self.payment).exists())

    def test_html_and_plain_text_receipts_are_sent_once_with_safe_transaction_data(self):
        provider = provider_result(
            payment_type="card",
            card={"number": "4111111111111111", "cvv": "123"},
        )
        receipt = self.make_receipt(provider)

        result = send_payment_receipt_email.apply(args=[str(receipt.pk)], throw=True).get()
        self.assertEqual(result["status"], "sent")
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, PaymentReceiptEmail.Status.SENT)
        self.assertEqual(receipt.attempt_count, 1)
        self.assertIsNotNone(receipt.sent_at)
        self.assertEqual(len(mail.outbox), 1)

        message = mail.outbox[0]
        self.assertEqual(message.to, [self.customer_user.email])
        self.assertIn("payment receipt", message.subject.lower())
        self.assertIn("₦20,150.00", message.body)
        self.assertIn(self.payment.reference, message.body)
        self.assertIn("secured", message.body.lower())
        self.assertTrue(message.alternatives)
        html_body = str(message.alternatives[0][0])
        self.assertIn("PAYMENT SUCCESSFUL", html_body)
        self.assertIn("View Payment Details", html_body)
        self.assertNotIn("4111111111111111", html_body)
        self.assertNotIn("4111111111111111", message.body)

        second = send_payment_receipt_email.apply(args=[str(receipt.pk)], throw=True).get()
        self.assertEqual(second["status"], "sent")
        self.assertEqual(len(mail.outbox), 1)

    def test_permanent_delivery_failure_can_be_retried_without_changing_payment(self):
        receipt = self.make_receipt()
        with patch(
            "home.email_brand.BrandedEmailMultiAlternatives.send",
            side_effect=smtplib.SMTPAuthenticationError(535, b"authentication failed"),
        ):
            failed = send_payment_receipt_email.apply(args=[str(receipt.pk)], throw=True).get()
        self.assertEqual(failed["status"], "failed")
        receipt.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(receipt.status, PaymentReceiptEmail.Status.FAILED)
        self.assertEqual(self.payment.status, EscrowPayment.Status.HELD)

        self.assertTrue(retry_failed_payment_receipt(receipt.pk))
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, PaymentReceiptEmail.Status.PENDING)
        recovered = send_payment_receipt_email.apply(args=[str(receipt.pk)], throw=True).get()
        self.assertEqual(recovered["status"], "sent")
        receipt.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(receipt.status, PaymentReceiptEmail.Status.SENT)
        self.assertEqual(receipt.attempt_count, 2)
        self.assertEqual(self.payment.status, EscrowPayment.Status.HELD)
        self.assertEqual(len(mail.outbox), 1)

    def test_transient_delivery_failure_is_recorded_and_scheduled_for_retry(self):
        receipt = self.make_receipt()
        with patch(
            "home.email_brand.BrandedEmailMultiAlternatives.send",
            side_effect=ConnectionRefusedError("temporary mail server failure"),
        ):
            result = send_payment_receipt_email.apply(args=[str(receipt.pk)], throw=True).get()
        self.assertEqual(result["status"], "retry_queued")
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, PaymentReceiptEmail.Status.PENDING)
        self.assertEqual(receipt.attempt_count, 1)
        self.assertIsNotNone(receipt.next_attempt_at)
        self.assertTrue(
            OutboxEvent.objects.filter(
                event_type="payment.receipt_email",
                event_key=f"payment-receipt:{receipt.pk}:retry:1",
            ).exists()
        )
        # Duplicate Celery deliveries cannot skip the recorded backoff window.
        not_due = send_payment_receipt_email.apply(args=[str(receipt.pk)], throw=True).get()
        self.assertEqual(not_due["status"], "not_due")
        self.assertEqual(receipt.attempt_count, 1)

    def test_stale_sending_receipt_requires_provider_confirmation_before_retry(self):
        receipt = self.make_receipt()
        receipt.status = PaymentReceiptEmail.Status.SENDING
        receipt.last_attempt_at = timezone.now() - timedelta(minutes=20)
        receipt.save(update_fields=["status", "last_attempt_at", "updated_at"])

        self.assertFalse(mark_stale_payment_receipt_failed(receipt.pk))
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, PaymentReceiptEmail.Status.SENDING)

        self.assertTrue(
            mark_stale_payment_receipt_failed(
                receipt.pk, confirmed_not_delivered=True
            )
        )
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, PaymentReceiptEmail.Status.FAILED)
        self.assertIn("confirmed", receipt.last_error.lower())

    def test_ambiguous_smtp_disconnect_is_not_automatically_retried(self):
        receipt = self.make_receipt()
        with patch(
            "home.email_brand.BrandedEmailMultiAlternatives.send",
            side_effect=smtplib.SMTPServerDisconnected("connection closed during send"),
        ):
            result = send_payment_receipt_email.apply(args=[str(receipt.pk)], throw=True).get()
        self.assertEqual(result["status"], "failed")
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, PaymentReceiptEmail.Status.FAILED)
        self.assertIsNone(receipt.next_attempt_at)
        self.assertFalse(
            OutboxEvent.objects.filter(
                event_type="payment.receipt_email",
                event_key=f"payment-receipt:{receipt.pk}:retry:1",
            ).exists()
        )
        self.assertFalse(retry_failed_payment_receipt(receipt.pk))
        self.assertTrue(
            retry_failed_payment_receipt(receipt.pk, confirmed_not_delivered=True)
        )


class PromotionPayerReceiptContractTests(TestCase):
    def test_promotion_receipt_uses_the_artisan_who_paid_not_a_booking_customer(self):
        payer = SimpleNamespace(
            email="artisan@example.test",
            email_verified=True,
            first_name="Ayo",
            last_name="Artisan",
        )
        campaign = SimpleNamespace(
            pk="campaign-123",
            artisan=SimpleNamespace(user=payer),
            inventory=SimpleNamespace(target_label="Abeokuta, Ogun"),
            target_snapshot={},
            status="QUEUED",
            plan_name_snapshot="State Promotion",
            get_promotion_type_display=lambda: "State Promotion",
        )
        payment = SimpleNamespace(
            status=PromotionPayment.Status.VERIFIED,
            verified_at=timezone.now(),
            campaign=campaign,
            amount_kobo=200000,
            currency="NGN",
            reference="PROMO-TEST-123",
            provider_reference="FLW-REF-123",
            provider_transaction_id="777001",
            verification_payload={"data": {"payment_type": "bank_transfer"}},
            pk="payment-123",
        )
        with patch("payments.receipt_email._create_receipt", return_value="receipt") as create:
            result = create_promotion_payment_receipt(payment)
        self.assertEqual(result, "receipt")
        self.assertIs(create.call_args.kwargs["recipient"], payer)
        payload = create.call_args.kwargs["payload"]
        self.assertEqual(payload["payment_kind"], "promotion")
        self.assertNotIn("booking_reference", payload)
        self.assertIn("/account/artisan/promotions/me/", payload["details_url"])

    def test_unverified_promotion_payment_does_not_generate_a_receipt(self):
        campaign = SimpleNamespace(artisan=SimpleNamespace(user=object()))
        payment = SimpleNamespace(
            status=PromotionPayment.Status.INITIALIZED,
            verified_at=None,
            campaign=campaign,
        )
        with patch("payments.receipt_email._create_receipt") as create:
            self.assertIsNone(create_promotion_payment_receipt(payment))
            create.assert_not_called()
