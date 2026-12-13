import logging
import uuid

from celery import shared_task
from decimal import Decimal, InvalidOperation
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from notifications.events import notify_payment_failed, notify_payment_initialized

from .flutterwave import PAYMENT_OPTIONS, FlutterwaveClient, FlutterwaveError, FlutterwaveUnknownError
from .models import EscrowPayment, EscrowRelease
from .services import (
    CHECKOUT_METHODS_MARKER,
    PaymentVerificationPending,
    record_payment_ledger,
    verify_and_hold_payment,
)
from core.services import create_audit_log

logger = logging.getLogger(__name__)


def _mark_webhook_processed(webhook_event_id):
    if not webhook_event_id:
        return
    from .models import PaymentWebhookEvent

    PaymentWebhookEvent.objects.filter(
        pk=webhook_event_id, processed_at__isnull=True
    ).update(processed_at=timezone.now())


# An unknown submit is looked up once, and once only. A queue that retries for
# twenty minutes leaves the payer watching a page that never changes and never
# says why, so the outcome is reported the moment the single retry is spent:
# either the provider confirms the link, or the payment is failed in plain
# words with nothing charged.
RECONCILE_MAX_RETRIES = 1
RECONCILE_RETRY_DELAY_SECONDS = 45


def _abandon_unknown_initialization(payment_id, reason):
    """Stop waiting on a submit the provider cannot confirm, and say so."""
    with transaction.atomic():
        payment = (
            EscrowPayment.objects.select_for_update(of=("self",))
            .select_related("booking", "customer")
            .filter(pk=payment_id)
            .first()
        )
        if payment is None:
            return {"status": "not_found"}
        if (
            payment.provider_transaction_id
            or payment.status != EscrowPayment.Status.PAYMENT_PENDING
        ):
            return {"status": "already_settled", "payment_id": str(payment_id)}
        payment.status = EscrowPayment.Status.FAILED
        payment.failure_reason = (
            "The payment provider did not confirm this payment link. Nothing has "
            "been charged — ask for the link again to try once more."
        )
        payment.save(update_fields=["status", "failure_reason", "updated_at"])
        record_payment_ledger(
            payment=payment,
            event_type="PAYMENT_INITIALIZATION_ABANDONED",
            event_key=f"payment:{payment.id}:initialization-abandoned",
            status_before=EscrowPayment.Status.PAYMENT_PENDING,
            status_after=EscrowPayment.Status.FAILED,
            metadata={"reason": str(reason)[:500]},
        )
        from conversations.events import record_booking_event

        transaction.on_commit(
            lambda payment=payment: record_booking_event(
                booking=payment.booking,
                event_code="PAYMENT_FAILED",
                event_key=f"payment:{payment.id}:initialization_abandoned",
                metadata={"payment_id": str(payment.id), "reason": str(reason)[:200]},
            )
        )
        transaction.on_commit(lambda payment=payment: notify_payment_failed(payment))
        logger.warning(
            "payment_initialization_abandoned payment=%s reason=%s", payment_id, reason
        )
    return {"status": "abandoned_unknown", "payment_id": str(payment_id)}


@shared_task(bind=True, max_retries=RECONCILE_MAX_RETRIES, default_retry_delay=RECONCILE_RETRY_DELAY_SECONDS)
def reconcile_payment_initialization(self, payment_id):
    try:
        with transaction.atomic():
            payment = (
                EscrowPayment.objects.select_for_update(of=("self",))
                .select_related("booking")
                .get(pk=payment_id)
            )
            if (
                payment.provider_transaction_id
                or payment.status != EscrowPayment.Status.PAYMENT_PENDING
            ):
                return {"status": "not_reconciliation_candidate"}
            reference = payment.reference
            created_at = payment.created_at
            expected_amount = payment.total_amount_kobo // 100

        result = FlutterwaveClient().list_transactions(
            tx_ref=reference,
            from_date=created_at.date().isoformat(),
            to_date=timezone.now().date().isoformat(),
        )
        raw = result.get("data") or []
        candidates = raw if isinstance(raw, list) else [raw]
        matched = None
        for item in candidates:
            if not isinstance(item, dict):
                continue
            item_reference = str(
                item.get("tx_ref") or item.get("reference") or ""
            ).strip()
            item_currency = str(item.get("currency") or "").upper()
            try:
                item_amount = Decimal(str(item.get("amount")))
            except (TypeError, InvalidOperation, ValueError):
                continue
            item_id = str(item.get("id") or "").strip()
            if (
                item_reference == reference
                and item_currency == "NGN"
                and item_amount == Decimal(expected_amount)
                and item_id
            ):
                matched = item
                break

        if matched is None:
            # Nothing on the provider's side yet. Treated as an unknown outcome
            # so it shares the one-retry rule and the plain-language ending.
            raise FlutterwaveUnknownError(
                "Flutterwave initialization record has not appeared yet."
            )

        with transaction.atomic():
            payment = (
                EscrowPayment.objects.select_for_update(of=("self",))
                .select_related("booking")
                .get(pk=payment_id)
            )
            if (
                payment.provider_transaction_id
                or payment.status != EscrowPayment.Status.PAYMENT_PENDING
            ):
                return {"status": "already_reconciled"}
            payment.provider_transaction_id = str(matched["id"])
            payment.provider_reference = str(
                matched.get("flw_ref") or matched.get("reference") or reference
            )[:150]
            # The checkout marker must survive reconciliation. Overwriting the
            # payload with the provider's transaction list dropped it, which
            # made a perfectly good link look like it was minted for older
            # payment methods -- so the next press of the pay button retired
            # the live reference and handed the payer a fresh link instead.
            previous_payload = (
                payment.provider_payload
                if isinstance(payment.provider_payload, dict)
                else {}
            )
            marker = previous_payload.get(CHECKOUT_METHODS_MARKER)
            marker = marker if isinstance(marker, dict) else {}
            payment.provider_payload = {
                **result,
                CHECKOUT_METHODS_MARKER: {
                    "minted_at": marker.get("minted_at") or timezone.now().isoformat(),
                    "methods": marker.get("methods") or PAYMENT_OPTIONS,
                },
            }
            payment.provider_status = str(matched.get("status") or "initialized")[:50]
            payment.save(
                update_fields=[
                    "provider_transaction_id",
                    "provider_reference",
                    "provider_payload",
                    "provider_status",
                    "updated_at",
                ]
            )
            record_payment_ledger(
                payment=payment,
                event_type="PAYMENT_INITIALIZED_RECONCILED",
                event_key=f"payment:{payment.id}:initialized-reconciled",
                status_before=payment.status,
                status_after=payment.status,
                metadata={"provider_transaction_id": payment.provider_transaction_id},
            )
            from conversations.events import record_booking_event

            transaction.on_commit(
                lambda payment=payment: record_booking_event(
                    booking=payment.booking,
                    event_code="PAYMENT_INITIALIZED",
                    event_key=f"payment:{payment.id}:initialized",
                    metadata={"payment_id": str(payment.id), "reconciled": True},
                )
            )
        verify_flutterwave_payment.delay(
            str(payment.id), str(payment.provider_transaction_id)
        )
        return {"status": "reconciled", "payment_id": str(payment.id)}
    except FlutterwaveUnknownError as exc:
        # One look was already taken. Spending the single allowed retry is the
        # end of it: the payment is failed and the payer is told, rather than
        # left on a page that nothing will ever change.
        if self.request.retries >= RECONCILE_MAX_RETRIES:
            return _abandon_unknown_initialization(payment_id, str(exc))
        raise self.retry(exc=exc) from exc
    except EscrowPayment.DoesNotExist:
        return {"status": "not_found"}


@shared_task(bind=True, max_retries=5, default_retry_delay=60)
def verify_flutterwave_payment(
    self, payment_id, transaction_id=None, webhook_event_id=None
):
    try:
        payment = verify_and_hold_payment(
            payment_id,
            provider_transaction_id=transaction_id,
        )
        _mark_webhook_processed(webhook_event_id)
        return {"status": payment.status, "payment_id": str(payment.id)}
    except PaymentVerificationPending as exc:
        raise self.retry(exc=exc) from exc
    except ValueError as exc:
        _mark_webhook_processed(webhook_event_id)
        return {"status": "rejected", "payment_id": str(payment_id), "reason": str(exc)}
    except Exception as exc:
        raise self.retry(exc=exc) from exc



@shared_task(max_retries=0, soft_time_limit=45, time_limit=60)
def release_artisan_payout(payment_id):
    """Compatibility entry point with an early artisan identity gate."""
    payment = (
        EscrowPayment.objects
        .select_related("artisan__user")
        .filter(pk=payment_id)
        .first()
    )

    if not payment:
        return {"status": "NOT_FOUND"}

    # A task queued by an older completion flow must not release escrow before review.
    from reviews.models import Review

    if not Review.objects.filter(booking_id=payment.booking_id).exists():
        return {"status": "AWAITING_ARTISAN_REVIEW"}

    if payment.status != EscrowPayment.Status.RELEASE_PENDING:
        return {"status": "NOT_RELEASE_PENDING"}

    # Check artisan eligibility before looking for a release record.
    # This prevents invalid or unverified artisans from progressing
    # through the payout workflow.
    from .payout_eligibility import artisan_destination

    if payment.artisan_id:
        _, reason = artisan_destination(payment.artisan)

        if reason in {
            "artisan_not_active",
            "artisan_identity_not_verified",
            "artisan_identity_name_mismatch",
        }:
            return {"status": reason}

    # A release must already exist before the compatibility task
    # can pass it to the independent payout allocation workflow.
    release = EscrowRelease.objects.filter(
        payment=payment
    ).first()

    if not release:
        return {"status": "NO_RELEASE_RECORD"}

    return accumulate_artisan_payout.run(
        str(payment.artisan_id),
        str(release.pk),
    )


@shared_task(max_retries=0, soft_time_limit=45, time_limit=60)
def accumulate_artisan_payout(artisan_id, release_id=None):
    from home.models import ArtisanProfile
    from .payouts import B, accumulate

    try:
        batch, state = accumulate(artisan_id, release_id=release_id)
    except ArtisanProfile.DoesNotExist:
        return {"status": "NOT_FOUND"}
    if batch and state == B.READY and settings.ARTISAN_PAYOUTS_ENABLED:
        transaction.on_commit(lambda: submit_payout_batch.delay(str(batch.pk)), robust=True)
    return {"status": state, "batch_id": str(batch.pk) if batch else None}


@shared_task(max_retries=0, soft_time_limit=140, time_limit=160)
def submit_payout_batch(batch_id):
    from .payouts import submit
    return {"status": submit(batch_id)}


def _claim_payout_webhook(event_id):
    if not event_id:
        return True
    from .models import PaymentWebhookEvent

    # Signed transfer events are a nudge, not evidence. Consume each nudge once;
    # the durable periodic poll still covers a lost worker after this claim.
    return bool(PaymentWebhookEvent.objects.filter(pk=event_id, processed_at__isnull=True).update(processed_at=timezone.now()))


@shared_task(max_retries=0, soft_time_limit=75, time_limit=95)
def reconcile_payout_batch(batch_id, webhook_event_id=None):
    from .payouts import reconcile
    if not _claim_payout_webhook(webhook_event_id):
        return {"status": "WEBHOOK_ALREADY_HANDLED"}
    return {"status": reconcile(batch_id, force=bool(webhook_event_id))}


@shared_task(max_retries=0, soft_time_limit=105, time_limit=125)
def reconcile_artisan_payout(release_id, webhook_event_id=None):
    """Read-only provider reconciliation for a legacy individual transfer."""
    from .payout_recovery import inspect_legacy
    if not _claim_payout_webhook(webhook_event_id):
        return {"status": "WEBHOOK_ALREADY_HANDLED"}
    return {"status": inspect_legacy(release_id)}


@shared_task(max_retries=0, soft_time_limit=45, time_limit=60)
def scan_artisan_payouts(limit=25):
    from django.db.models import Exists, OuterRef, Q
    from .models import PayoutAllocation, PayoutBatch
    from .payout_eligibility import eligible_sources, minimum_kobo
    from .payout_recovery import MAX_LEGACY_CHECKS
    from .payouts import B, OPEN, OUTSTANDING, locked_wallet

    limit = max(1, min(50, int(limit)))
    now = timezone.now()
    due = PayoutBatch.objects.filter(next_action_at__lte=now).order_by("next_action_at", "pk")
    in_flight = list(due.filter(status__in=OUTSTANDING).values_list("pk", flat=True)[:limit])
    ready = list(due.filter(status=B.READY).values_list("pk", flat=True)[:1]) if settings.ARTISAN_PAYOUTS_ENABLED else []
    legacy = list(EscrowRelease.objects.filter(
        Q(status=EscrowRelease.Status.SUBMITTED, legacy_checks__lt=MAX_LEGACY_CHECKS)
        | Q(status=EscrowRelease.Status.FAILED, legacy_checks=0, legacy_recovered_at__isnull=True),
    ).filter(Q(legacy_next_check_at__isnull=True) | Q(legacy_next_check_at__lte=now))
        .order_by("updated_at", "pk").values_list("pk", flat=True)[:limit])
    # A durable keyset cursor avoids starving later artisans behind a blocked KYC/bank account.
    with transaction.atomic():
        gate = locked_wallet()
        candidates = eligible_sources().filter(
            payment__artisan__profile_status="ACTIVE", payment__artisan__payout_account__status="VERIFIED",
            payment__artisan__payout_account__is_active=True, payment__artisan__payout_account__is_verified=True,
            payment__artisan__payout_account__provider_beneficiary_id__isnull=False,
        ).filter(amount_kobo__gte=minimum_kobo()).filter(~Exists(
            PayoutAllocation.objects.filter(release_id=OuterRef("pk"), retired_at__isnull=True)
        ))
        # A sweep over unallocated releases (rather than an artisan cursor) ensures
        # multiple bookings by the same artisan are each eventually considered.
        source_rows = list(candidates.order_by("payment__artisan_id", "pk").values_list("payment__artisan_id", "pk")[:limit])
        gate.scan_after_artisan_id = None
        gate.save(update_fields=["scan_after_artisan_id"])
    for pk in in_flight:
        reconcile_payout_batch.delay(str(pk))
    for pk in legacy:
        reconcile_artisan_payout.delay(str(pk))
    for pk in ready:
        submit_payout_batch.delay(str(pk))
    for artisan_id, release_id in source_rows:
        accumulate_artisan_payout.delay(str(artisan_id), str(release_id))
    return {"individual_releases": len(source_rows), "batches_to_reconcile": len(in_flight), "legacy_to_reconcile": len(legacy), "to_submit": len(ready)}


@shared_task(bind=True, max_retries=5, default_retry_delay=30)
def initialize_prepared_payment(self, payment_id):
    from .services import _initialize_prepared_payment_external

    lock_key = f"payment:init-lock:{payment_id}"
    token = getattr(self.request, "id", None) or uuid.uuid4().hex
    if not cache.add(lock_key, token, timeout=120):
        return {"status": "already_running"}
    try:
        try:
            payment = EscrowPayment.objects.select_related("customer", "booking").get(
                pk=payment_id
            )
        except EscrowPayment.DoesNotExist:
            return {"status": "not_found"}
        if payment.status != EscrowPayment.Status.PAYMENT_PENDING:
            return {"status": "not_pending"}
        
        from .services import checkout_link_is_current, rotate_checkout_reference
        
        if checkout_link_is_current(payment):
            return {
                "status": "already_initialized",
                "payment_id": str(payment.id),
            }

        if payment.provider_transaction_id:
            with transaction.atomic():
                payment = rotate_checkout_reference(
                    payment,
                    reason="stale_checkout_link",
                )
        try:
            payment, result = _initialize_prepared_payment_external(payment)
        except FlutterwaveUnknownError:
            reconcile_payment_initialization.delay(str(payment.id))
            return {"status": "submission_unknown", "payment_id": str(payment.id)}
        except FlutterwaveError as exc:
            with transaction.atomic():
                payment = (
                    EscrowPayment.objects.select_for_update(of=("self",))
                    .select_related("booking")
                    .get(pk=payment_id)
                )
                if payment.status == EscrowPayment.Status.PAYMENT_PENDING:
                    payment.status = EscrowPayment.Status.FAILED
                    payment.failure_reason = str(exc)
                    payment.save(
                        update_fields=["status", "failure_reason", "updated_at"]
                    )
                    from conversations.events import record_booking_event

                    transaction.on_commit(
                        lambda payment=payment: record_booking_event(
                            booking=payment.booking,
                            event_code="PAYMENT_FAILED",
                            event_key=f"payment:{payment.id}:initialization_failed",
                            metadata={"payment_id": str(payment.id)},
                        )
                    )
            return {"status": "failed"}
        from conversations.events import record_booking_event

        transaction.on_commit(
            lambda payment=payment: record_booking_event(
                booking=payment.booking,
                event_code="PAYMENT_INITIALIZED",
                event_key=f"payment:{payment.id}:initialized",
                metadata={"payment_id": str(payment.id)},
            )
        )
        transaction.on_commit(
            lambda payment=payment: notify_payment_initialized(payment)
        )
        return {
            "status": "initialized",
            "payment_id": str(payment.id),
            "authorization_url": (result.get("data") or {}).get("link"),
        }
    finally:
        try:
            if cache.get(lock_key) == token:
                cache.delete(lock_key)
        except Exception:
            logger.warning("payment_lock_release_failed", exc_info=True)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def reconcile_stale_payments(self, older_than_minutes=10, batch_size=100):
    cutoff = timezone.now() - __import__("datetime").timedelta(
        minutes=older_than_minutes
    )
    ids = list(
        EscrowPayment.objects.filter(
            status=EscrowPayment.Status.PAYMENT_PENDING,
            provider_transaction_id__isnull=True,
            created_at__lte=cutoff,
        )
        # A payment with a bank-transfer account of any state has its own
        # lifecycle (READY spends down to the provider timer, CREATING is
        # protected by its reservation, OUTCOME_UNKNOWN goes through the
        # unknown-account recovery task, EXPIRED/FAILED stay put). Routing one
        # of those to the hosted-checkout reconciliation could fail a live
        # account that is simply waiting for the money to land.
        .exclude(bank_transfer__isnull=False)
        .order_by("created_at")
        .values_list("id", flat=True)[:batch_size]
    )
    queued = 0
    for payment_id in ids:
        try:
            reconcile_payment_initialization.delay(str(payment_id))
            queued += 1
        except Exception:
            logger.exception(
                "Could not queue stale payment reconciliation: %s", payment_id
            )
    return {"status": "ok", "queued": queued}


@shared_task(max_retries=0)
def auto_verify_ready_transfers(batch_size=25):
    """Scheduled fallback so a paid transfer is found even if nobody is watching.

    The payer's page poll is the normal path to verification, but a browser can
    close and a webhook can be delayed. This sweep looks only at payments whose
    dedicated account is still READY and unexpired, and nudges the same
    verification the poll would — the per-payment cache gate and backoff inside
    ``auto_verify_pending_transfer()`` keep each account to one provider call
    per interval, and nothing is ever marked failed here.
    """
    from payments.models import PaymentBankTransfer
    from .services import auto_verify_pending_transfer

    now = timezone.now()
    limit = max(1, min(int(batch_size or 25), 100))
    ids = list(
        EscrowPayment.objects.filter(
            status=EscrowPayment.Status.PAYMENT_PENDING,
            bank_transfer__status=PaymentBankTransfer.Status.READY,
            bank_transfer__account_expires_at__gt=now,
        )
        .order_by("created_at")
        .values_list("id", flat=True)[:limit]
    )
    checked = 0
    for payment_id in ids:
        payment = (
            EscrowPayment.objects.select_related("booking", "customer", "artisan")
            .filter(pk=payment_id)
            .first()
        )
        if payment is None:
            continue
        try:
            auto_verify_pending_transfer(payment)
            checked += 1
        except Exception:
            logger.exception("auto_verify_ready_transfer_failed payment=%s", payment_id)
    return {"status": "ok", "checked": checked}


@shared_task
def reconcile_financial_ledger(batch_size=500):
    from .ledger import assert_payment_ledger_consistent
    from .models import PayoutBatch
    from .payouts import assert_batch_consistent

    batch_size = max(1, min(1000, int(batch_size)))
    payments = EscrowPayment.objects.prefetch_related("ledger_entries__lines").order_by(
        "created_at"
    )[:batch_size]
    checked = balanced = 0
    failures = []
    for payment in payments:
        checked += 1
        try:
            assert_payment_ledger_consistent(payment)
            balanced += 1
        except ValueError as exc:
            failures.append({"payment_id": str(payment.id), "error": str(exc)})
    batch_count = 0
    for batch in PayoutBatch.objects.order_by("-created_at", "-pk")[:batch_size]:
        batch_count += 1
        try:
            assert_batch_consistent(batch)
        except ValueError as exc:
            failures.append({"batch_id": str(batch.id), "error": str(exc)})
    if failures:
        logger.error(
            "financial_ledger_inconsistent count=%s sample=%s",
            len(failures),
            failures[:10],
        )
    return {
        "status": "ok" if not failures else "attention_required",
        "checked": checked,
        "balanced": balanced,
        "payout_batches_checked": batch_count,
        "failures": failures[:25],
    }


@shared_task(bind=True, max_retries=5)
def send_payout_change_email(self, first_name, email, encrypted_code, delivery_id=None):
    """Deliver the one-time code that authorises a payout account change."""
    from home.email_delivery import run_code_email_task
    from home.email_templates import send_security_code_email

    def send(otp_code):
        send_security_code_email(
            recipient_email=email,
            recipient_name=first_name,
            subject="Confirm your payout account change",
            heading="Verify your payout account change",
            intro=(
                "Enter this one-time code in the payout account screen to confirm you want to "
                "replace the saved payout account on your Artisan Market profile."
            ),
            code=otp_code,
            code_label="PAYOUT CHANGE CODE",
            purpose_label="Payout account change",
            security_note=(
                "If you did not request this change, ignore this email and do not share the code. "
                "Your saved payout account will remain unchanged unless the code is entered."
            ),
        )

    return run_code_email_task(
        self, delivery_id=delivery_id, recipient=email,
        encrypted_code=encrypted_code, purpose="payout_change", send=send,
    )


@shared_task(bind=True, max_retries=2, retry_backoff=True, retry_backoff_max=120, retry_jitter=True)
def auto_verify_pending_transfer_task(self, payment_id):
    """Confirm a bank transfer out of the request cycle.

    The payer's page polls the payment record; a GET must never wait on the
    provider, so the actual verification (at most once per payment per backoff
    interval, enforced inside the service) happens here.
    """
    from .services import auto_verify_pending_transfer

    payment = (
        EscrowPayment.objects.filter(pk=payment_id)
        .select_related("booking", "customer", "artisan")
        .first()
    )
    if payment is None:
        return {"status": "not_found"}
    try:
        auto_verify_pending_transfer(payment)
    except Exception:
        logger.exception("auto_verify_pending_transfer_failed payment=%s", payment_id)
        raise
    return {"status": "checked", "payment_id": str(payment_id)}


@shared_task(max_retries=0)
def reconcile_unknown_bank_transfers(batch_size=50):
    """Resolve transfer attempts whose provider outcome was never confirmed.

    Bounded work: at most ``batch_size`` attempts per run, one provider call
    each, always on the original reference. Rows that cannot yet be resolved
    stay OUTCOME_UNKNOWN for the next pass -- or for support.
    """
    from datetime import timedelta

    from payments.models import PaymentBankTransfer
    from .services import heal_unknown_attempt

    cutoff = timezone.now() - timedelta(minutes=2)
    rows = (
        PaymentBankTransfer.objects.filter(
            status=PaymentBankTransfer.Status.OUTCOME_UNKNOWN,
            updated_at__lte=cutoff,
        )
        .select_related("payment", "payment__booking", "payment__customer")
        .order_by("updated_at")[: max(1, min(int(batch_size or 50), 200))]
    )
    resolved = unresolved = failed = 0
    for row in rows:
        try:
            result = heal_unknown_attempt(row.payment, row)
        except Exception:
            logger.exception("bank_transfer_reconcile_failed row=%s", row.pk)
            failed += 1
            continue
        if result is None:
            # The provider confirmed the attempt never existed; it was marked
            # FAILED and can be re-minted fresh.
            resolved += 1
            continue
        state = str(result.get("status") or "")
        if state in {"READY", "PAID", "FAILED"}:
            resolved += 1
        else:
            unresolved += 1
    return {
        "status": "ok",
        "checked": len(rows),
        "resolved": resolved,
        "unresolved": unresolved,
        "failed": failed,
    }



def _wake_payment_receipt_outbox():
    try:
        from core.tasks import dispatch_outbox_events
        dispatch_outbox_events.delay(batch_size=100)
    except Exception:
        # The outbox Beat schedule retries publication even if this immediate
        # wake-up cannot reach the broker.
        logger.exception("payment_receipt_outbox_wakeup_failed")


def _schedule_payment_receipt_retry(receipt):
    from core.services import enqueue_outbox

    event = enqueue_outbox(
        event_type="payment.receipt_email",
        event_key=f"payment-receipt:{receipt.pk}:retry:{receipt.attempt_count}",
        payload={"receipt_email_id": str(receipt.pk)},
    )
    if event.processed_at is None:
        event.available_at = receipt.next_attempt_at or timezone.now()
        event.dead_lettered_at = None
        event.last_error = ""
        event.save(update_fields=["available_at", "dead_lettered_at", "last_error", "updated_at"])
        transaction.on_commit(_wake_payment_receipt_outbox, robust=True)


@shared_task

def send_payment_receipt_email(receipt_email_id):
    """Send one verified payment receipt from its immutable receipt snapshot.

    The database row is the idempotency fence. A concurrent/duplicate task sees
    SENT or SENDING and does not issue another message. Known transient failures
    are returned to the durable outbox for a bounded retry; permanent failures
    are recorded for operator review.
    """
    from urllib.parse import urlsplit
    import smtplib

    from django.template.loader import render_to_string
    from home.email_brand import BrandedEmailMultiAlternatives
    from home.email_errors import (
        EMAIL_MAX_RETRIES,
        PERMANENT,
        classify_email_exception,
        describe_email_error,
        retry_countdown,
    )
    from .models import PaymentReceiptEmail

    with transaction.atomic():
        receipt = (
            PaymentReceiptEmail.objects.select_for_update()
            .filter(pk=receipt_email_id)
            .first()
        )
        if receipt is None:
            return {"status": "not_found"}
        if receipt.status in {
            PaymentReceiptEmail.Status.SENT,
            PaymentReceiptEmail.Status.SKIPPED,
        }:
            return {"status": receipt.status.casefold()}
        if receipt.status == PaymentReceiptEmail.Status.SENDING:
            return {"status": "already_sending"}
        if receipt.status != PaymentReceiptEmail.Status.PENDING:
            return {"status": receipt.status.casefold()}
        if receipt.next_attempt_at and receipt.next_attempt_at > timezone.now():
            return {"status": "not_due"}
        if not receipt.recipient_email or not isinstance(receipt.receipt_data, dict):
            receipt.status = PaymentReceiptEmail.Status.SKIPPED
            receipt.last_error = "Receipt recipient or snapshot is unavailable."
            receipt.save(update_fields=["status", "last_error", "updated_at"])
            return {"status": "skipped"}

        receipt.status = PaymentReceiptEmail.Status.SENDING
        receipt.attempt_count += 1
        receipt.last_attempt_at = timezone.now()
        receipt.next_attempt_at = None
        receipt.save(update_fields=["status", "attempt_count", "last_attempt_at", "next_attempt_at", "updated_at"])
        snapshot = dict(receipt.receipt_data)
        recipient_email = receipt.recipient_email
        recipient_name = receipt.recipient_name or "there"
        subject = receipt.subject
        stable_receipt_id = str(receipt.pk)
        attempt_count = receipt.attempt_count

    context = {
        "subject": subject,
        "recipient_name": recipient_name,
        "receipt": snapshot,
    }
    try:
        text_body = render_to_string("emails/payment_receipt.txt", context).strip()
        html_body = render_to_string("emails/payment_receipt.html", context)
        domain = urlsplit(str(getattr(settings, "SITE_URL", "") or "")).hostname or "artisanmarketplace.local"
        message = BrandedEmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
            to=[recipient_email],
            headers={
                "Message-ID": f"<payment-receipt-{stable_receipt_id}@{domain}>",
                "X-Artisan-Payment-Receipt-ID": stable_receipt_id,
            },
        )
        message.attach_alternative(html_body, "text/html")
        sent = message.send(fail_silently=False)
        if sent != 1:
            raise RuntimeError("Configured email backend did not accept the receipt message.")
    except Exception as exc:
        kind = classify_email_exception(exc)
        error_code = describe_email_error(exc)
        # A server disconnect/timeout while handing off message data has an
        # ambiguous outcome: the remote SMTP server may already have accepted
        # the message. Do not auto-send a second copy in that case. An operator
        # can reconcile provider logs and use the explicit failed-receipt retry.
        uncertain_smtp_outcome = isinstance(
            exc, (smtplib.SMTPServerDisconnected, TimeoutError, ConnectionResetError, ConnectionAbortedError)
        )
        should_retry = (
            kind != PERMANENT
            and not uncertain_smtp_outcome
            and attempt_count <= EMAIL_MAX_RETRIES
        )
        with transaction.atomic():
            current = PaymentReceiptEmail.objects.select_for_update().get(pk=receipt_email_id)
            if current.status == PaymentReceiptEmail.Status.SENDING:
                current.last_error = error_code[:240]
                current.status = (
                    PaymentReceiptEmail.Status.PENDING
                    if should_retry
                    else PaymentReceiptEmail.Status.FAILED
                )
                if should_retry:
                    from datetime import timedelta
                    retry_at = timezone.now() + timedelta(seconds=retry_countdown(attempt_count))
                    current.next_attempt_at = retry_at
                else:
                    current.next_attempt_at = None
                current.save(update_fields=["status", "next_attempt_at", "last_error", "updated_at"])
                if should_retry:
                    _schedule_payment_receipt_retry(current)
        logger.warning(
            "payment_receipt_email_failed receipt_id=%s attempt=%s error=%s retry=%s",
            stable_receipt_id,
            attempt_count,
            error_code,
            should_retry,
        )
        return {
            "status": "retry_queued" if should_retry else "failed",
            "receipt_email_id": stable_receipt_id,
            "attempt": attempt_count,
        }

    with transaction.atomic():
        current = PaymentReceiptEmail.objects.select_for_update().get(pk=receipt_email_id)
        if current.status == PaymentReceiptEmail.Status.SENDING:
            current.status = PaymentReceiptEmail.Status.SENT
            current.sent_at = timezone.now()
            current.next_attempt_at = None
            current.last_error = ""
            current.save(update_fields=["status", "sent_at", "next_attempt_at", "last_error", "updated_at"])
    logger.info(
        "payment_receipt_email_sent receipt_id=%s attempt=%s",
        stable_receipt_id,
        attempt_count,
    )
    return {
        "status": "sent",
        "receipt_email_id": stable_receipt_id,
        "attempt": attempt_count,
    }
