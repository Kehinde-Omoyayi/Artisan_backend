"""Create idempotent, point-in-time email receipts after verified payment.

The authoritative payment verifiers call these functions while holding their
payment transaction. A receipt row and its outbox event therefore commit only
when the verified payment itself commits.
"""

import logging
import uuid
from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.services import enqueue_outbox
from .models import EscrowPayment, PaymentReceiptEmail

logger = logging.getLogger(__name__)

RECEIPT_EVENT_TYPE = "payment.receipt_email"
LAGOS = ZoneInfo("Africa/Lagos")


def _name(user, fallback="there"):
    if user is None:
        return fallback
    full = " ".join(
        part for part in (
            str(getattr(user, "first_name", "") or "").strip(),
            str(getattr(user, "last_name", "") or "").strip(),
        ) if part
    )
    return full or fallback


def _money(amount_kobo, currency="NGN"):
    amount = (Decimal(int(amount_kobo or 0)) / Decimal(100)).quantize(Decimal("0.01"))
    prefix = "₦" if str(currency or "").upper() == "NGN" else f"{str(currency or 'NGN').upper()} "
    return f"{prefix}{amount:,.2f}"


def _moment(value):
    if not value:
        return {"date": "", "time": ""}
    local = timezone.localtime(value, LAGOS)
    return {
        "date": local.strftime("%d %B %Y"),
        "time": local.strftime("%I:%M %p WAT").lstrip("0"),
    }


def _verified_payment_moment(payment):
    """Use the timestamp returned by Flutterwave, falling back to verification time."""
    payload = payment.verification_payload if isinstance(payment.verification_payload, dict) else {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    for key in ("created_at", "charged_at", "transaction_date"):
        raw_value = data.get(key)
        if not raw_value:
            continue
        parsed = parse_datetime(str(raw_value).strip())
        if parsed is not None and timezone.is_aware(parsed):
            return _moment(parsed)
    return _moment(payment.verified_at)


def _method_from_payload(payload):
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return ""
    value = str(data.get("payment_type") or "").strip().casefold().replace(" ", "")
    return {
        "card": "Card",
        "banktransfer": "Bank transfer",
        "bank_transfer": "Bank transfer",
        "mobilemoney": "Mobile money",
        "mobile_money": "Mobile money",
        "ussd": "USSD",
        "account": "Bank account",
    }.get(value, "")


def _verified_recipient(user):
    """Return a verified, syntactically valid payer email or a safe skip reason."""
    email = str(getattr(user, "email", "") or "").strip()
    if not email:
        return "", "Payer account has no email address."
    try:
        validate_email(email)
    except ValidationError:
        return "", "Payer account email address is invalid."
    if not bool(getattr(user, "email_verified", False)):
        return "", "Payer account email address is not verified."
    return email, ""


def _support_context():
    contacts = getattr(settings, "NOTIFICATION_SUPPORT_EMAILS", None) or []
    support_email = str(contacts[0]).strip() if contacts else ""
    return {
        "support_email": support_email,
        "site_url": str(getattr(settings, "SITE_URL", "") or "").rstrip("/"),
    }


def _receipt_number(verified_at):
    stamp = verified_at.astimezone(LAGOS).strftime("%Y%m%d") if verified_at else timezone.now().astimezone(LAGOS).strftime("%Y%m%d")
    return f"AMR-{stamp}-{uuid.uuid4().hex[:8].upper()}"


def _enqueue_receipt(receipt, *, created):
    if not created or receipt.status != PaymentReceiptEmail.Status.PENDING:
        return
    enqueue_outbox(
        event_type=RECEIPT_EVENT_TYPE,
        event_key=f"payment-receipt:{receipt.pk}",
        payload={"receipt_email_id": str(receipt.pk)},
    )

    def wake_dispatcher():
        try:
            from core.tasks import dispatch_outbox_events
            dispatch_outbox_events.delay(batch_size=100)
        except Exception:
            # The once-per-minute outbox Beat task remains the durable fallback.
            logger.exception("payment_receipt_outbox_wakeup_failed receipt_id=%s", receipt.pk)

    transaction.on_commit(wake_dispatcher, robust=True)


def _create_receipt(*, source_field, source_payment, recipient, recipient_name, subject, payload):
    email, skip_reason = _verified_recipient(recipient)
    status = PaymentReceiptEmail.Status.SKIPPED if skip_reason else PaymentReceiptEmail.Status.PENDING
    number = _receipt_number(source_payment.verified_at)
    payload = {
        **payload,
        "receipt_number": number,
        "recipient_name": recipient_name,
        "support": _support_context(),
    }
    defaults = {
        "receipt_number": number,
        "recipient_email": email,
        "recipient_name": recipient_name,
        "subject": subject,
        "receipt_data": payload,
        "status": status,
        "last_error": skip_reason,
    }
    receipt, created = PaymentReceiptEmail.objects.get_or_create(
        **{source_field: source_payment},
        defaults=defaults,
    )
    _enqueue_receipt(receipt, created=created)
    return receipt


def create_escrow_payment_receipt(payment):
    """Snapshot a customer receipt only after a successful escrow verification."""
    if (
        payment.status not in {EscrowPayment.Status.HELD, EscrowPayment.Status.DISPUTED}
        or not payment.verified_at
    ):
        return None

    # The payment.customer is the authenticated payer, not the artisan associated
    # with the booking. The account's verification flag is mandatory.
    recipient = payment.customer
    booking = payment.booking
    request_obj = getattr(booking, "request", None)
    category = getattr(request_obj, "category", None)
    service = getattr(request_obj, "service", None)
    service_name = (
        str(getattr(service, "name", "") or "").strip()
        or str(getattr(category, "name", "") or "").strip()
    )
    service_description = str(getattr(request_obj, "description", "") or "").strip()[:240]
    artisan = payment.artisan
    artisan_user = getattr(artisan, "user", None)
    artisan_name = str(getattr(artisan, "business_name", "") or "").strip() or _name(artisan_user)

    if payment.addon_order_id:
        offer = getattr(payment.addon_order, "accepted_offer", None)
        description = str(getattr(offer, "description", "") or "").strip()
        service_name = description.splitlines()[0][:160] if description else "Additional service order"
        service_description = description[:240]
        purchase_label = "Additional service order payment"
    else:
        service_name = service_name or "Service booking"
        purchase_label = "Service booking payment"

    when = _verified_payment_moment(payment)
    payload = {
        "payment_kind": "booking",
        "purchase_label": purchase_label,
        "payment_status": "Successful",
        "payment_status_detail": "Payment received and secured for this booking.",
        "amount_paid": _money(payment.total_amount_kobo, "NGN"),
        "currency": "NGN",
        "payment_reference": payment.reference,
        "provider_reference": str(payment.provider_reference or ""),
        "transaction_id": str(payment.provider_transaction_id or ""),
        "payment_method": _method_from_payload(payment.verification_payload),
        "payment_date": when["date"],
        "payment_time": when["time"],
        "amount_rows": [
            {"label": "Service amount", "amount": _money(payment.service_amount_kobo, "NGN")},
            {"label": "Customer charge", "amount": _money(payment.customer_fee_kobo, "NGN")},
        ],
        "total_label": "Total paid",
        "booking_reference": str(booking.pk),
        "additional_order_reference": str(payment.addon_order_id or ""),
        "service_name": service_name,
        "service_description": service_description,
        "artisan_name": artisan_name,
        "escrow_note": (
            "Your payment has been received and secured for this booking. It is held by "
            "Artisan Marketplace and is not an artisan payout. Payout is handled separately "
            "under the booking completion and release process."
            if payment.status == EscrowPayment.Status.HELD
            else "Your payment was verified. The funds remain held while this booking is under review."
        ),
        "details_url": f"{_support_context()['site_url']}/payments/{payment.pk}/" if _support_context()["site_url"] else "",
    }
    return _create_receipt(
        source_field="escrow_payment",
        source_payment=payment,
        recipient=recipient,
        recipient_name=_name(recipient),
        subject=f"Your Artisan Marketplace payment receipt · {payment.reference}",
        payload=payload,
    )


def create_promotion_payment_receipt(payment):
    """Snapshot the artisan-payer's receipt after a matched promotion payment."""
    from promotions.models import PromotionPayment

    if not payment.verified_at or payment.status not in {
        PromotionPayment.Status.VERIFIED,
        PromotionPayment.Status.REVIEW_REQUIRED,
    }:
        return None

    campaign = payment.campaign
    artisan = campaign.artisan
    payer = artisan.user
    when = _verified_payment_moment(payment)
    campaign_target = ""
    try:
        campaign_target = str(campaign.inventory.target_label or "").strip()
    except Exception:
        snapshot = campaign.target_snapshot if isinstance(campaign.target_snapshot, dict) else {}
        campaign_target = str(snapshot.get("label") or snapshot.get("target_label") or "").strip()

    site_url = _support_context()["site_url"]
    if campaign.status == "PAYMENT_REVIEW":
        status_detail = "Your payment was verified. The promotion application requires a separate review before placement proceeds."
    else:
        status_detail = "Your promotion payment was successfully verified. Placement processing is handled separately."

    payload = {
        "payment_kind": "promotion",
        "purchase_label": "Paid promotion",
        "payment_status": "Successful",
        "payment_status_detail": status_detail,
        "amount_paid": _money(payment.amount_kobo, payment.currency),
        "currency": payment.currency,
        "payment_reference": payment.reference,
        "provider_reference": str(payment.provider_reference or ""),
        "transaction_id": str(payment.provider_transaction_id or ""),
        "payment_method": _method_from_payload(payment.verification_payload),
        "payment_date": when["date"],
        "payment_time": when["time"],
        "amount_rows": [
            {"label": "Promotion amount", "amount": _money(payment.amount_kobo, payment.currency)},
        ],
        "total_label": "Total paid",
        "campaign_reference": str(campaign.pk),
        "promotion_type": campaign.get_promotion_type_display(),
        "promotion_target": campaign_target,
        "plan_name": str(campaign.plan_name_snapshot or "").strip(),
        "details_url": f"{site_url}/account/artisan/promotions/me/" if site_url else "",
    }
    return _create_receipt(
        source_field="promotion_payment",
        source_payment=payment,
        recipient=payer,
        recipient_name=_name(payer),
        subject=f"Your Artisan Marketplace promotion receipt · {payment.reference}",
        payload=payload,
    )


def retry_failed_payment_receipt(receipt_email_id, *, confirmed_not_delivered=False):
    """Requeue a failed receipt after checking the delivery outcome.

    SMTP disconnects/timeouts during handoff are ambiguous: the server might
    have accepted the message before the connection was lost. Those records
    require an explicit provider-log reconciliation before manual retry.
    """
    uncertain_errors = {
        "SMTPServerDisconnected",
        "TimeoutError",
        "ConnectionResetError",
        "ConnectionAbortedError",
    }
    with transaction.atomic():
        receipt = PaymentReceiptEmail.objects.select_for_update().filter(pk=receipt_email_id).first()
        if receipt is None or receipt.status != PaymentReceiptEmail.Status.FAILED:
            return False
        error_name = str(receipt.last_error or "").split("(", 1)[0]
        if error_name in uncertain_errors and not confirmed_not_delivered:
            return False
        receipt.status = PaymentReceiptEmail.Status.PENDING
        receipt.next_attempt_at = None
        receipt.last_error = ""
        receipt.save(update_fields=["status", "next_attempt_at", "last_error", "updated_at"])
        enqueue_outbox(
            event_type=RECEIPT_EVENT_TYPE,
            event_key=f"payment-receipt:{receipt.pk}:manual-retry:{uuid.uuid4().hex}",
            payload={"receipt_email_id": str(receipt.pk)},
        )
        transaction.on_commit(
            lambda: _wake_outbox_dispatcher(),
            robust=True,
        )
    return True


def _wake_outbox_dispatcher():
    try:
        from core.tasks import dispatch_outbox_events
        dispatch_outbox_events.delay(batch_size=100)
    except Exception:
        logger.exception("payment_receipt_outbox_wakeup_failed")


def mark_stale_payment_receipt_failed(receipt_email_id, *, confirmed_not_delivered=False):
    """Resolve a worker-crash SENDING row only after provider-log confirmation.

    SMTP cannot prove whether a server accepted a message when the worker dies
    during handoff. This deliberately requires an operator confirmation and a
    stale-attempt threshold before exposing the receipt to the retry action.
    """
    if not confirmed_not_delivered:
        return False
    cutoff = timezone.now() - timedelta(minutes=15)
    with transaction.atomic():
        receipt = PaymentReceiptEmail.objects.select_for_update().filter(pk=receipt_email_id).first()
        if (
            receipt is None
            or receipt.status != PaymentReceiptEmail.Status.SENDING
            or receipt.last_attempt_at is None
            or receipt.last_attempt_at > cutoff
        ):
            return False
        receipt.status = PaymentReceiptEmail.Status.FAILED
        receipt.next_attempt_at = None
        receipt.last_error = "Operator reconciled provider logs and confirmed that no receipt email was accepted."
        receipt.save(update_fields=["status", "next_attempt_at", "last_error", "updated_at"])
    return True
