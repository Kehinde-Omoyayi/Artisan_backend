"""Accumulated artisan payout batches.

Central rule: an earning is a separate row (``EscrowRelease``) tied to its
payment, booking/add-on order and artisan forever. Several eligible earnings of
one artisan are settled by ONE outgoing transfer once their sum reaches the
configured Flutterwave minimum (default ₦100 = 10,000 kobo, configurable
centrally via the ``payouts.withdrawal_min_kobo`` platform setting).

Guarantees implemented here:

* No transfer is ever submitted below the configured minimum.
* A release is allocated to at most one batch at a time (partial unique index
  on ``PayoutBatchAllocation`` + row locks taken before allocation).
* External Flutterwave calls happen outside database transactions.
* An unknown submission outcome is never retried with a new reference; the
  original reference is searched instead (``reconcile_payout_batch``,
  ``recover_failed_release``).
* Sum of active allocations always equals the batch total; verified on write
  and re-checkable via ``verify_batch_consistency``.
* Failed releases are recovered only through ``recover_failed_release`` /
  ``recover_failed_batch``, which always consult the provider by reference
  before any earning is reintroduced for accumulation.
"""

import logging
import uuid
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core.services import create_audit_log

from .flutterwave import (
    FlutterwaveClient,
    FlutterwaveError,
    FlutterwaveUnknownError,
    _safe_provider_message,
    sanitize_provider_payload,
)
from .models import (
    ArtisanPayoutAccount,
    EscrowPayment,
    EscrowRelease,
    PayoutBatch,
    PayoutBatchAllocation,
)
from .services import record_payment_ledger

logger = logging.getLogger(__name__)

# A release must have failed at least this long ago before recovery may
# reintroduce it on a "no transfer found" answer. The provider can lag behind
# its own write path; this window keeps recovery from paying twice.
RECOVERY_MIN_AGE_MINUTES = 30


class RetryableBatchError(Exception):
    """Provider state still unresolved; safe to check again later."""


def batch_minimum_kobo():
    """The transfer floor; centrally configurable, ₦100 by default."""
    try:
        from manager.services.config_engine import current

        return max(0, int(current("payouts.withdrawal_min_kobo")))
    except Exception:
        return int(getattr(settings, "FLW_MINIMUM_TRANSFER_KOBO", 10_000))


def _wallet_check_required():
    try:
        from manager.services.config_engine import current

        return bool(current("payouts.require_wallet_check"))
    except Exception:
        return True


def ngn_wallet_available_kobo():
    """Available NGN balance at the provider, or None when it cannot be read.

    None means "not verifiable right now" — callers should proceed and let the
    provider remain the arbiter. A concrete 0 means the wallet is empty.
    """
    try:
        balances = FlutterwaveClient().get_balances()
    except (FlutterwaveError, FlutterwaveUnknownError) as exc:
        logger.warning("provider wallet balance unreadable: %s", exc)
        return None
    except Exception:
        logger.exception("provider wallet balance check failed unexpectedly")
        return None
    for row in balances or []:
        if str(row.get("currency", "")).upper() == "NGN":
            try:
                return int(Decimal(str(row.get("available_balance", "0"))) * 100)
            except (InvalidOperation, TypeError, ValueError):
                return None
    return 0


def artisan_payout_account(artisan):
    account = getattr(artisan, "payout_account", None)
    if account is None:
        return None
    if (
        account.status != ArtisanPayoutAccount.Status.VERIFIED
        or not account.is_verified
        or not account.is_active
        or not account.provider_beneficiary_id
    ):
        return None
    return account


def verify_batch_consistency(batch):
    """Return (ok, detail) checking allocations against the batch total."""
    allocations = list(batch.allocations.exclude(status=PayoutBatchAllocation.Status.RELEASED))
    active = sum(int(allocation.amount_kobo) for allocation in allocations)
    if active != int(batch.amount_kobo):
        return False, f"allocation sum {active} != batch amount {batch.amount_kobo}"
    release_ids = [allocation.release_id for allocation in allocations]
    duplicated = PayoutBatchAllocation.objects.filter(
        release_id__in=release_ids,
        status=PayoutBatchAllocation.Status.ALLOCATED,
    ).exclude(batch=batch)
    if duplicated.exists():
        return False, "a component release is allocated to another batch"
    return True, "consistent"


def release_label(release):
    payment = release.payment
    if payment.addon_order_id:
        return f"add-on order {payment.addon_order_id}"
    return f"booking {payment.booking_id}"


def _release_identity_blockers(release):
    """Eligibility a release must still hold at allocation time."""
    payment = release.payment
    if payment.status not in {
        EscrowPayment.Status.RELEASE_PENDING,
        EscrowPayment.Status.RELEASED,
    }:
        return "payment_not_release_pending"
    booking = getattr(payment, "booking", None)
    if booking is not None and booking.status != "COMPLETED":
        return "booking_not_completed"
    return None


def sweep_below_minimum_payouts(artisan=None, *, actor=None):
    """Combine parked eligible earnings into payout batches.

    One sweep is one decision pass: candidates are listed, then each artisan
    group is locked and allocated in its own transaction, then the provider is
    called without any locks held. An insufficiency of the platform wallet
    skips batch creation for this pass (releases stay parked for the next
    scan) rather than half-creating batches.
    """
    summary = {
        "minimum_kobo": batch_minimum_kobo(),
        "batches_created": 0,
        "releases_batched": 0,
        "transfers_submitted": 0,
        "wallet_available_kobo": None,
        "skipped": [],
    }
    minimum = summary["minimum_kobo"]

    remaining_wallet = None
    if _wallet_check_required():
        remaining_wallet = ngn_wallet_available_kobo()
    summary["wallet_available_kobo"] = remaining_wallet

    candidates = (
        EscrowRelease.objects.filter(status=EscrowRelease.Status.AWAITING_MINIMUM)
        .select_related("payment__artisan__user", "payment__booking")
        .order_by("requested_at")
    )
    if artisan is not None:
        candidates = candidates.filter(payment__artisan=artisan)

    by_artisan = defaultdict(list)
    for release in candidates:
        by_artisan[release.payment.artisan_id].append(release)

    for artisan_id, releases in by_artisan.items():
        total = sum(int(release.amount_kobo) for release in releases)
        if total < minimum:
            summary["skipped"].append(
                {
                    "artisan_id": str(artisan_id),
                    "outstanding_kobo": total,
                    "awaiting_kobo": minimum - total,
                    "releases": len(releases),
                    "reason": "below_minimum",
                }
            )
            continue
        if remaining_wallet is not None and remaining_wallet < total:
            summary["skipped"].append(
                {
                    "artisan_id": str(artisan_id),
                    "outstanding_kobo": total,
                    "reason": "insufficient_wallet",
                    "releases": len(releases),
                }
            )
            logger.warning(
                "payout batch skipped for artisan %s: wallet has %s kobo, batch needs %s kobo",
                artisan_id,
                remaining_wallet,
                total,
            )
            continue

        with transaction.atomic():
            locked = list(
                EscrowRelease.objects.select_for_update(of=("self",))
                .filter(
                    pk__in=[release.pk for release in releases],
                    status=EscrowRelease.Status.AWAITING_MINIMUM,
                )
                .select_related("payment__artisan__user", "payment__booking")
            )
            if len(locked) != len(releases):
                continue
            total = sum(int(release.amount_kobo) for release in locked)
            if total < minimum:
                continue
            blockers = [blocker for blocker in (_release_identity_blockers(rel) for rel in locked) if blocker]
            if blockers:
                summary["skipped"].append(
                    {
                        "artisan_id": str(artisan_id),
                        "reason": blockers[0],
                        "releases": len(locked),
                    }
                )
                continue
            account = artisan_payout_account(locked[0].payment.artisan)
            if account is None:
                summary["skipped"].append(
                    {
                        "artisan_id": str(artisan_id),
                        "outstanding_kobo": total,
                        "reason": "payout_account_not_verified",
                        "releases": len(locked),
                    }
                )
                continue
            batch = PayoutBatch.objects.create(
                reference=f"BATCH-{uuid.uuid4().hex.upper()[:24]}",
                artisan_id=artisan_id,
                currency="NGN",
                amount_kobo=total,
                status=PayoutBatch.Status.PENDING,
                beneficiary_id=account.provider_beneficiary_id,
            )
            for release in locked:
                PayoutBatchAllocation.objects.create(
                    batch=batch,
                    release=release,
                    amount_kobo=release.amount_kobo,
                    status=PayoutBatchAllocation.Status.ALLOCATED,
                )
                release.status = EscrowRelease.Status.BATCHED
                release.batch = batch
                release.save(update_fields=["status", "batch", "updated_at"])
                record_payment_ledger(
                    payment=release.payment,
                    event_type="PAYOUT_BATCHED",
                    event_key=f"release:{release.id}:batched:{batch.reference}",
                    status_before=EscrowRelease.Status.AWAITING_MINIMUM,
                    status_after=EscrowRelease.Status.BATCHED,
                    metadata={
                        "release_id": str(release.id),
                        "batch_id": str(batch.id),
                        "batch_reference": batch.reference,
                        "batch_amount_kobo": total,
                        "earning_kobo": int(release.amount_kobo),
                    },
                )
            create_audit_log(
                action="PAYOUT_BATCH_CREATED",
                resource_type="PayoutBatch",
                resource_id=str(batch.id),
                actor=actor if getattr(actor, "pk", None) else None,
                metadata={
                    "batch_reference": batch.reference,
                    "artisan_id": str(artisan_id),
                    "amount_kobo": total,
                    "release_ids": [str(release.id) for release in locked],
                },
            )
            summary["batches_created"] += 1
            summary["releases_batched"] += len(locked)
            if remaining_wallet is not None:
                remaining_wallet -= total

        _submit_batch(batch.id, summary)

    return summary


def _batch_payments(batch):
    return [
        allocation.release.payment
        for allocation in batch.allocations.select_related(
            "release__payment__booking", "release__payment__addon_order"
        ).filter(
            status__in=[
                PayoutBatchAllocation.Status.ALLOCATED,
                PayoutBatchAllocation.Status.SETTLED,
            ]
        )
    ]


def _extract_transfer_fee_kobo(result_or_row):
    """Best-effort provider fee in kobo; None when not reported."""
    payload = result_or_row if isinstance(result_or_row, dict) else {}
    data = payload.get("data") if "data" in payload else payload
    if isinstance(data, list):
        data = next((row for row in data if isinstance(row, dict)), {})
    if not isinstance(data, dict):
        return None
    raw = data.get("fee")
    try:
        return int(Decimal(str(raw)) * 100) if raw not in (None, "") else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _submit_batch(batch_id, summary=None):
    """Call the provider without holding any database locks."""
    batch = (
        PayoutBatch.objects.select_related("artisan__user")
        .prefetch_related("allocations__release__payment")
        .get(pk=batch_id)
    )
    # Idempotent claim: exactly one worker moves PENDING -> SUBMITTING.
    claimed = PayoutBatch.objects.filter(
        pk=batch.pk, status=PayoutBatch.Status.PENDING
    ).update(status=PayoutBatch.Status.SUBMITTING, updated_at=timezone.now())
    if not claimed:
        return
    batch.status = PayoutBatch.Status.SUBMITTING

    account = artisan_payout_account(batch.artisan)
    if account is None or account.provider_beneficiary_id != batch.beneficiary_id:
        _release_batch_for_retry(
            batch,
            reason="Artisan payout account is no longer verified.",
        )
        return

    amount_ngn = Decimal(batch.amount_kobo) / Decimal("100")
    try:
        result = FlutterwaveClient().create_transfer(
            amount_ngn=amount_ngn,
            beneficiary_id=batch.beneficiary_id,
            reference=batch.reference,
            narration=f"Artisan payout batch {batch.reference}",
            callback_url=getattr(settings, "FLW_TRANSFER_CALLBACK_URL", ""),
        )
    except FlutterwaveUnknownError as exc:
        # Outcome unknown: the provider may have received the request. Never
        # mint a new reference; resolve by searching this one.
        batch.status = PayoutBatch.Status.UNKNOWN
        batch.failure_reason = (
            "Submission outcome unknown (timeout or provider unavailability); "
            "verify by reference before any retry."
        )
        batch.updated_at = timezone.now()
        batch.save(update_fields=["status", "failure_reason", "updated_at"])
        create_audit_log(
            action="PAYOUT_BATCH_UNKNOWN",
            resource_type="PayoutBatch",
            resource_id=str(batch.id),
            metadata={"batch_reference": batch.reference, "reason": _safe_provider_message(str(exc))},
        )
        logger.warning("batch %s submission outcome unknown; reconcile by reference", batch.reference)
        return
    except FlutterwaveError as exc:
        provider_payload = {
            "http_status": exc.status_code,
            "provider_code": exc.provider_code,
            "message": str(exc)[:240],
        }
        if exc.correlation_id:
            provider_payload["correlation_id"] = exc.correlation_id
        provider_payload.update(sanitize_provider_payload(exc.provider_payload))
        batch.status = PayoutBatch.Status.FAILED
        batch.failure_reason = _safe_provider_message(str(exc)) or "The payment provider rejected the combined transfer."
        batch.provider_payload = provider_payload
        batch.completed_at = timezone.now()
        batch.save(
            update_fields=[
                "status",
                "failure_reason",
                "provider_payload",
                "completed_at",
                "updated_at",
            ]
        )
        _mark_batch_failure_ledger(batch, category="provider_rejected")
        _notify_batch_failed(batch, category="provider_rejected", detail=batch.failure_reason)
        create_audit_log(
            action="PAYOUT_BATCH_FAILED",
            resource_type="PayoutBatch",
            resource_id=str(batch.id),
            metadata={
                "batch_reference": batch.reference,
                "http_status": exc.status_code,
                "provider_code": exc.provider_code,
                "correlation_id": exc.correlation_id,
            },
        )
        return

    transfer_id = str((result.get("data") or {}).get("id") or "") or None
    batch.provider_transfer_id = transfer_id
    batch.provider_reference = batch.reference
    batch.provider_payload = sanitize_provider_payload(result)
    batch.fee_kobo = _extract_transfer_fee_kobo(result)
    batch.status = PayoutBatch.Status.SUBMITTED
    batch.submitted_at = timezone.now()
    batch.save(
        update_fields=[
            "provider_transfer_id",
            "provider_reference",
            "provider_payload",
            "fee_kobo",
            "status",
            "submitted_at",
            "updated_at",
        ]
    )
    payments = _batch_payments(batch)
    for payment in payments:
        record_payment_ledger(
            payment=payment,
            event_type="PAYOUT_INITIATED",
            event_key=f"payment:{payment.id}:payout-initiated:batch:{batch.reference}",
            status_before=EscrowPayment.Status.RELEASE_PENDING,
            status_after=EscrowPayment.Status.RELEASE_PENDING,
            amount_kobo=payment.artisan_payout_kobo,
            metadata={
                "batch_id": str(batch.id),
                "batch_reference": batch.reference,
                "batch_amount_kobo": int(batch.amount_kobo),
                "earning_kobo": int(payment.artisan_payout_kobo),
                "beneficiary_id": batch.beneficiary_id,
            },
        )
    create_audit_log(
        action="PAYOUT_BATCH_SUBMITTED",
        resource_type="PayoutBatch",
        resource_id=str(batch.id),
        metadata={
            "batch_reference": batch.reference,
            "provider_transfer_id": transfer_id,
            "amount_kobo": int(batch.amount_kobo),
            "fee_kobo": batch.fee_kobo,
        },
    )
    try:
        from notifications.events import notify_payout_batch_pending

        notify_payout_batch_pending(
            artisan_user=batch.artisan.user, payments=payments, batch=batch
        )
    except Exception:
        logger.exception("batch pending notification failed batch=%s", batch.id)
    try:
        from .tasks import reconcile_payout_batch_task

        transaction.on_commit(lambda bid=batch.id: reconcile_payout_batch_task.delay(str(bid)))
    except Exception:
        logger.exception("batch submitted but reconciliation enqueue failed batch=%s", batch.id)
    if summary is not None:
        summary["transfers_submitted"] += 1


def _batch_release_rows(batch):
    return list(
        PayoutBatchAllocation.objects.filter(batch=batch)
        .select_related("release", "release__payment")
        .order_by("created_at")
    )


def _mark_batch_failure_ledger(batch, *, category):
    for payment in _batch_payments(batch):
        record_payment_ledger(
            payment=payment,
            event_type="PAYOUT_FAILED",
            event_key=f"payment:{payment.id}:payout-failed:batch:{batch.reference}",
            status_before=EscrowPayment.Status.RELEASE_PENDING,
            status_after=EscrowPayment.Status.RELEASE_PENDING,
            metadata={
                "batch_id": str(batch.id),
                "batch_reference": batch.reference,
                "category": category,
                "earning_kobo": int(payment.artisan_payout_kobo),
            },
        )


def _notify_batch_failed(batch, *, category, detail=""):
    try:
        from notifications.events import notify_payout_batch_failed

        payments = _batch_payments(batch)
        notify_payout_batch_failed(
            artisan_user=batch.artisan.user,
            payments=payments,
            batch=batch,
            category=category,
            detail=detail,
        )
    except Exception:
        logger.exception("batch failure notification failed batch=%s", batch.id)


def _release_batch_for_retry(batch, *, reason):
    """Return the allocations to AWAITING_MINIMUM; no provider call was made."""
    with transaction.atomic():
        allocations = list(
            PayoutBatchAllocation.objects.select_for_update(of=("self",))
            .filter(batch=batch)
            .exclude(status=PayoutBatchAllocation.Status.RELEASED)
            .select_related("release", "release__payment")
        )
        for allocation in allocations:
            allocation.status = PayoutBatchAllocation.Status.RELEASED
            allocation.save(update_fields=["status", "updated_at"])
            release = allocation.release
            release.status = EscrowRelease.Status.AWAITING_MINIMUM
            release.batch = None
            release.updated_at = timezone.now()
            release.save(update_fields=["status", "batch", "updated_at"])
            record_payment_ledger(
                payment=release.payment,
                event_type="PAYOUT_BATCH_RELEASED",
                event_key=f"release:{release.id}:batch-released:{batch.reference}",
                status_before=EscrowRelease.Status.BATCHED,
                status_after=EscrowRelease.Status.AWAITING_MINIMUM,
                metadata={
                    "batch_id": str(batch.id),
                    "batch_reference": batch.reference,
                    "earning_kobo": int(release.amount_kobo),
                    "reason": reason,
                },
            )
        batch.status = PayoutBatch.Status.FAILED
        batch.failure_reason = reason
        batch.completed_at = timezone.now()
        batch.save(update_fields=["status", "failure_reason", "completed_at", "updated_at"])
    create_audit_log(
        action="PAYOUT_BATCH_RELEASED",
        resource_type="PayoutBatch",
        resource_id=str(batch.id),
        metadata={"batch_reference": batch.reference, "reason": reason},
    )


def _provider_batch_lookup(batch):
    """Return (data_dict, list_payload, raw_payload) for the batch reference."""
    client = FlutterwaveClient()
    if batch.provider_transfer_id:
        result = client.get_transfer(batch.provider_transfer_id)
    else:
        result = client.get_transfer_by_reference(batch.reference)
    data = result.get("data") or {}
    if isinstance(data, list):
        exact = [item for item in data if str(item.get("reference", "")) == batch.reference]
        return (exact[0] if exact else {}, data, result)
    return (data if isinstance(data, dict) else {}, data, result)


def reconcile_payout_batch(batch_id, *, actor=None):
    """Verify a submitted/unknown batch by its reference; settle on success."""
    batch = (
        PayoutBatch.objects.select_related("artisan__user")
        .prefetch_related("allocations__release__payment")
        .filter(pk=batch_id)
        .first()
    )
    if batch is None:
        return "missing"
    if batch.status in {PayoutBatch.Status.SUCCESSFUL, PayoutBatch.Status.FAILED}:
        return batch.status.lower()

    now = timezone.now()
    try:
        data, _raw, result = _provider_batch_lookup(batch)
    except FlutterwaveUnknownError as exc:
        PayoutBatch.objects.filter(pk=batch.pk).update(reconciled_at=now, updated_at=now)
        raise RetryableBatchError(str(exc)) from exc
    except FlutterwaveError as exc:
        # 404-style definite failures from the provider mean the record is
        # either not found yet or rejected; reconciliation is scheduled again.
        PayoutBatch.objects.filter(pk=batch.pk).update(reconciled_at=now, updated_at=now)
        raise RetryableBatchError(_safe_provider_message(str(exc)) or "provider lookup failed") from exc

    def _stamp_reconciled():
        PayoutBatch.objects.filter(pk=batch.pk).update(reconciled_at=now, updated_at=now)

    resolved_transfer_id = data.get("id")
    transfer_status = str(data.get("status", "")).upper()
    provider_reference = str(data.get("reference", "")).strip()
    provider_currency = str(data.get("currency", "")).upper()
    expected_amount = Decimal(batch.amount_kobo) / Decimal("100")
    try:
        provider_amount = Decimal(str(data.get("amount")))
    except (TypeError, ValueError, InvalidOperation):
        provider_amount = None

    if not resolved_transfer_id and not transfer_status:
        _stamp_reconciled()
        raise RetryableBatchError("Flutterwave transfer could not yet be found by reference.")

    if (
        provider_reference != batch.reference
        or provider_currency != "NGN"
        or provider_amount != expected_amount
    ):
        _stamp_reconciled()
        batch.status = PayoutBatch.Status.FAILED
        batch.failure_reason = (
            "Provider response identity or amount does not match the batch; "
            "held for manual review."
        )
        batch.save(update_fields=["status", "failure_reason", "updated_at"])
        _mark_batch_failure_ledger(batch, category="provider_mismatch")
        _notify_batch_failed(batch, category="provider_mismatch", detail=batch.failure_reason)
        create_audit_log(
            action="PAYOUT_BATCH_MISMATCH",
            resource_type="PayoutBatch",
            resource_id=str(batch.id),
            actor=actor if getattr(actor, "pk", None) else None,
            metadata={
                "batch_reference": batch.reference,
                "provider_transfer_id": str(resolved_transfer_id or ""),
            },
        )
        return "mismatch"

    if transfer_status in {"NEW", "PENDING", "PROCESSING"}:
        _stamp_reconciled()
        if batch.status != PayoutBatch.Status.PROCESSING:
            batch.status = PayoutBatch.Status.PROCESSING
            batch.provider_transfer_id = str(resolved_transfer_id or batch.provider_transfer_id or "") or None
            batch.provider_reference = batch.reference
            batch.provider_payload = sanitize_provider_payload(result)
            batch.save(
                update_fields=[
                    "status",
                    "provider_transfer_id",
                    "provider_reference",
                    "provider_payload",
                    "updated_at",
                ]
            )
        raise RetryableBatchError("Batch transfer is still processing.")

    if transfer_status not in {"SUCCESSFUL", "SUCCESS"}:
        with transaction.atomic():
            batch = (
                PayoutBatch.objects.select_for_update(of=("self",))
                .prefetch_related("allocations__release__payment")
                .get(pk=batch.pk)
            )
            batch.provider_transfer_id = (
                str(resolved_transfer_id) if resolved_transfer_id else batch.provider_transfer_id
            )
            batch.provider_reference = batch.reference
            batch.provider_payload = sanitize_provider_payload(result)
            batch.status = PayoutBatch.Status.FAILED
            batch.failure_reason = _safe_provider_message(
                data.get("complete_message") or "Flutterwave batch transfer failed."
            )
            batch.completed_at = timezone.now()
            batch.reconciled_at = timezone.now()
            batch.fee_kobo = _extract_transfer_fee_kobo(result) or batch.fee_kobo
            batch.save(
                update_fields=[
                    "provider_transfer_id",
                    "provider_reference",
                    "provider_payload",
                    "status",
                    "failure_reason",
                    "completed_at",
                    "reconciled_at",
                    "fee_kobo",
                    "updated_at",
                ]
            )
        _mark_batch_failure_ledger(batch, category="provider_rejected")
        _notify_batch_failed(batch, category="provider_rejected", detail=batch.failure_reason)
        create_audit_log(
            action="PAYOUT_BATCH_FAILED",
            resource_type="PayoutBatch",
            resource_id=str(batch.id),
            actor=actor if getattr(actor, "pk", None) else None,
            metadata={"batch_reference": batch.reference, "source": "reconcile"},
        )
        return "failed"

    # Provider-confirmed success: settle everything atomically.
    with transaction.atomic():
        batch = (
            PayoutBatch.objects.select_for_update(of=("self",))
            .prefetch_related("allocations__release__payment__artisan", "allocations__release__payment__booking")
            .get(pk=batch.pk)
        )
        if batch.status == PayoutBatch.Status.SUCCESSFUL:
            return "already_successful"
        now = timezone.now()
        batch.provider_transfer_id = (
            str(resolved_transfer_id) if resolved_transfer_id else batch.provider_transfer_id
        )
        batch.provider_reference = batch.reference
        batch.provider_payload = sanitize_provider_payload(result)
        batch.fee_kobo = _extract_transfer_fee_kobo(result) or batch.fee_kobo
        batch.status = PayoutBatch.Status.SUCCESSFUL
        batch.completed_at = now
        batch.reconciled_at = now
        batch.save(
            update_fields=[
                "provider_transfer_id",
                "provider_reference",
                "provider_payload",
                "fee_kobo",
                "status",
                "completed_at",
                "reconciled_at",
                "updated_at",
            ]
        )
        releases = []
        allocations = list(
            PayoutBatchAllocation.objects.select_for_update(of=("self",))
            .filter(batch=batch)
            .exclude(status=PayoutBatchAllocation.Status.RELEASED)
            .select_related("release__payment__booking", "release__payment__artisan", "release__payment__addon_order")
        )
        for allocation in allocations:
            release = allocation.release
            payment = release.payment
            allocation.status = PayoutBatchAllocation.Status.SETTLED
            allocation.save(update_fields=["status", "updated_at"])
            release.status = EscrowRelease.Status.SUCCESSFUL
            release.completed_at = now
            release.provider_transfer_id = batch.provider_transfer_id
            release.provider_reference = batch.reference
            release.provider_payload = sanitize_provider_payload(result)
            release.failure_reason = ""
            release.save(
                update_fields=[
                    "status",
                    "completed_at",
                    "provider_transfer_id",
                    "provider_reference",
                    "provider_payload",
                    "failure_reason",
                    "updated_at",
                ]
            )
            old_payment_status = payment.status
            payment.status = EscrowPayment.Status.RELEASED
            payment.released_at = now
            payment.save(update_fields=["status", "released_at", "updated_at"])
            record_payment_ledger(
                payment=payment,
                event_type="PAYOUT_COMPLETED",
                event_key=f"payment:{payment.id}:payout-completed-batch:{batch.reference}",
                status_before=old_payment_status,
                status_after=payment.status,
                amount_kobo=payment.artisan_payout_kobo,
                metadata={
                    "release_id": str(release.id),
                    "batch_id": str(batch.id),
                    "batch_reference": batch.reference,
                    "earning_kobo": int(release.amount_kobo),
                    "recovery": False,
                },
            )
            releases.append(release)
        create_audit_log(
            action="PAYOUT_BATCH_SUCCESSFUL",
            resource_type="PayoutBatch",
            resource_id=str(batch.id),
            actor=actor if getattr(actor, "pk", None) else None,
            metadata={
                "batch_reference": batch.reference,
                "provider_transfer_id": batch.provider_transfer_id,
                "settled_release_ids": [str(release.id) for release in releases],
                "amount_kobo": int(batch.amount_kobo),
                "fee_kobo": batch.fee_kobo,
            },
        )
    try:
        from notifications.events import notify_payout_batch_successful

        notify_payout_batch_successful(
            artisan_user=batch.artisan.user,
            payments=[release.payment for release in releases],
            batch=batch,
        )
    except Exception:
        logger.exception("batch success notification failed batch=%s", batch.id)
    return "successful"


def _provider_transfer_by_reference(reference):
    """Return the provider's transfer dict for a reference, or None."""
    result = FlutterwaveClient().get_transfer_by_reference(reference)
    data = result.get("data") or []
    if not isinstance(data, list):
        data = [data] if isinstance(data, dict) and data else []
    exact = [item for item in data if str(item.get("reference", "")) == reference]
    return exact[0] if exact else None


def _settle_release_with_recovery(release, *, result, provider_transfer_id):
    """Settle one release after the provider confirmed its transfer landed."""
    payment = release.payment
    now = timezone.now()
    release.status = EscrowRelease.Status.SUCCESSFUL
    release.completed_at = now
    release.provider_transfer_id = str(provider_transfer_id or release.provider_transfer_id or "") or None
    release.provider_reference = release.reference
    release.provider_payload = sanitize_provider_payload(result)
    release.failure_reason = ""
    release.save(
        update_fields=[
            "status",
            "completed_at",
            "provider_transfer_id",
            "provider_reference",
            "provider_payload",
            "failure_reason",
            "updated_at",
        ]
    )
    old_payment_status = payment.status
    payment.status = EscrowPayment.Status.RELEASED
    payment.released_at = now
    payment.save(update_fields=["status", "released_at", "updated_at"])
    record_payment_ledger(
        payment=payment,
        event_type="PAYOUT_COMPLETED",
        event_key=f"payment:{payment.id}:payout-completed-recovery:{release.reference}",
        status_before=old_payment_status,
        status_after=payment.status,
        amount_kobo=payment.artisan_payout_kobo,
        metadata={
            "release_id": str(release.id),
            "release_reference": release.reference,
            "recovery": True,
        },
    )


def _reintroduce_release(release, *, reason):
    """Earning confirmed unpaid at the provider: back to accumulation."""
    now = timezone.now()
    allocations = list(
        PayoutBatchAllocation.objects.filter(release=release)
        .exclude(status=PayoutBatchAllocation.Status.RELEASED)
        .select_related("batch")
    )
    for allocation in allocations:
        allocation.status = PayoutBatchAllocation.Status.RELEASED
        allocation.save(update_fields=["status", "updated_at"])
    release.status = EscrowRelease.Status.AWAITING_MINIMUM
    release.batch = None
    release.failure_reason = (
        f"Recovered on {now:%Y-%m-%d}: {reason}. Earning reintroduced into accumulation."
    )
    release.updated_at = now
    release.save(update_fields=["status", "batch", "failure_reason", "updated_at"])
    record_payment_ledger(
        payment=release.payment,
        event_type="PAYOUT_RECOVERED",
        event_key=f"release:{release.id}:reintroduced:{now:%Y%m%d%H%M%S}:{uuid.uuid4().hex[:8]}",
        status_before=EscrowRelease.Status.FAILED,
        status_after=EscrowRelease.Status.AWAITING_MINIMUM,
        metadata={
            "release_id": str(release.id),
            "release_reference": release.reference,
            "earning_kobo": int(release.amount_kobo),
            "reason": reason,
        },
    )


def recover_failed_release(release_id, *, actor=None):
    """Controlled recovery of a FAILED earning; never a blind re-send.

    The provider is always consulted by the original reference. Outcomes:

    * success found  -> the earning is settled (money already moved);
    * definitively failed/nonexistent at provider AND the release has been in
      FAILED for at least ``RECOVERY_MIN_AGE_MINUTES`` -> reintroduced into
      accumulation exactly once (marked RELEASED elsewhere, ledger-recorded);
    * still processing / too recent / provider unreadable -> untouched,
      support is told, nothing moves.
    """
    result = {"release_id": str(release_id), "status": "not_failed"}
    with transaction.atomic():
        release = (
            EscrowRelease.objects.select_for_update(of=("self",))
            .select_related("payment__artisan__user", "payment__booking", "payment__addon_order")
            .filter(pk=release_id)
            .first()
        )
        if release is None:
            return {"release_id": str(release_id), "status": "missing"}
        if release.status != EscrowRelease.Status.FAILED:
            return result
        failure_age = timezone.now() - (release.updated_at or release.requested_at)
        too_recent = failure_age.total_seconds() < RECOVERY_MIN_AGE_MINUTES * 60
        try:
            provider_row = _provider_transfer_by_reference(release.reference)
        except (FlutterwaveError, FlutterwaveUnknownError) as exc:
            record_payment_ledger(
                payment=release.payment,
                event_type="PAYOUT_RECOVERY_CHECK",
                event_key=f"release:{release.id}:recovery-check:{uuid.uuid4().hex[:12]}",
                status_before=release.status,
                status_after=release.status,
                metadata={
                    "release_reference": release.reference,
                    "outcome": "provider_unreadable",
                    "detail": _safe_provider_message(str(exc)),
                },
            )
            create_audit_log(
                action="PAYOUT_RECOVERY_UNREADABLE",
                resource_type="EscrowRelease",
                resource_id=str(release.id),
                actor=actor if getattr(actor, "pk", None) else None,
                metadata={"release_reference": release.reference},
            )
            return {"release_id": str(release.id), "status": "provider_unreadable"}

        if provider_row:
            provider_status = str(provider_row.get("status", "")).upper()
            if provider_status in {"SUCCESSFUL", "SUCCESS"}:
                _settle_release_with_recovery(
                    release,
                    result=provider_row,
                    provider_transfer_id=provider_row.get("id"),
                )
                record_payment_ledger(
                    payment=release.payment,
                    event_type="PAYOUT_RECOVERED",
                    event_key=f"release:{release.id}:recovered-settled:{uuid.uuid4().hex[:12]}",
                    status_before=EscrowRelease.Status.FAILED,
                    status_after=EscrowRelease.Status.SUCCESSFUL,
                    metadata={
                        "release_reference": release.reference,
                        "provider_status": provider_status,
                        "provider_transfer_id": str(provider_row.get("id") or ""),
                        "recovery": True,
                    },
                )
                create_audit_log(
                    action="PAYOUT_RECOVERED_SETTLED",
                    resource_type="EscrowRelease",
                    resource_id=str(release.id),
                    actor=actor if getattr(actor, "pk", None) else None,
                    metadata={
                        "release_reference": release.reference,
                        "provider_transfer_id": str(provider_row.get("id") or ""),
                    },
                )
                return {"release_id": str(release.id), "status": "settled"}
            if provider_status in {"FAILED"}:
                _reintroduce_release(release, reason="Provider confirms the transfer failed; no money moved")
                create_audit_log(
                    action="PAYOUT_RECOVERED_REINTRODUCED",
                    resource_type="EscrowRelease",
                    resource_id=str(release.id),
                    actor=actor if getattr(actor, "pk", None) else None,
                    metadata={
                        "release_reference": release.reference,
                        "provider_status": provider_status,
                    },
                )
                return {"release_id": str(release.id), "status": "reintroduced"}
            # NEW/PENDING/PROCESSING at provider: never reintroduce.
            record_payment_ledger(
                payment=release.payment,
                event_type="PAYOUT_RECOVERY_CHECK",
                event_key=f"release:{release.id}:recovery-processing:{uuid.uuid4().hex[:12]}",
                status_before=release.status,
                status_after=release.status,
                metadata={
                    "release_reference": release.reference,
                    "outcome": "provider_processing",
                    "provider_status": provider_status,
                },
            )
            return {"release_id": str(release.id), "status": "provider_processing"}

        if too_recent:
            record_payment_ledger(
                payment=release.payment,
                event_type="PAYOUT_RECOVERY_CHECK",
                event_key=f"release:{release.id}:recovery-recent:{uuid.uuid4().hex[:12]}",
                status_before=release.status,
                status_after=release.status,
                metadata={
                    "release_reference": release.reference,
                    "outcome": "too_recent",
                    "min_age_minutes": RECOVERY_MIN_AGE_MINUTES,
                },
            )
            return {"release_id": str(release.id), "status": "too_recent"}

        _reintroduce_release(
            release,
            reason="No transfer found at the provider for the original reference",
        )
        create_audit_log(
            action="PAYOUT_RECOVERED_REINTRODUCED",
            resource_type="EscrowRelease",
            resource_id=str(release.id),
            actor=actor if getattr(actor, "pk", None) else None,
            metadata={
                "release_reference": release.reference,
                "provider_status": "not_found",
            },
        )
    return {"release_id": str(release_id), "status": "reintroduced"}


def recover_failed_batch(batch_id, *, actor=None):
    """Reconcile a FAILED batch: settle it if money moved, else reintroduce earnings."""
    batch = (
        PayoutBatch.objects.select_related("artisan__user")
        .prefetch_related("allocations__release__payment__artisan", "allocations__release__payment__booking")
        .filter(pk=batch_id)
        .first()
    )
    if batch is None:
        return "missing"
    if batch.status != PayoutBatch.Status.FAILED:
        return batch.status.lower()
    try:
        row = _provider_transfer_by_reference(batch.reference)
    except (FlutterwaveError, FlutterwaveUnknownError) as exc:
        return f"provider_unreadable: {_safe_provider_message(str(exc))[:120]}"
    if row:
        provider_status = str(row.get("status", "")).upper()
        if provider_status in {"SUCCESSFUL", "SUCCESS"}:
            return reconcile_payout_batch(batch.id, actor=actor)
        if provider_status in {"NEW", "PENDING", "PROCESSING"}:
            return "provider_processing"
        # Provider confirms the transfer failed: the funds never left, so the
        # earnings are payable again (age gate still applies).
    # Nothing at the provider, or a provider-confirmed failure: every earning
    # is payable again, unless the failure was too recent to be sure.
    now = timezone.now()
    age = now - (batch.completed_at or batch.created_at)
    if age.total_seconds() < RECOVERY_MIN_AGE_MINUTES * 60:
        return "too_recent"
    reintroduced = 0
    with transaction.atomic():
        allocations = list(
            PayoutBatchAllocation.objects.select_for_update(of=("self",))
            .filter(batch=batch, status=PayoutBatchAllocation.Status.ALLOCATED)
            .select_related("release", "release__payment")
        )
        for allocation in allocations:
            allocation.status = PayoutBatchAllocation.Status.RELEASED
            allocation.save(update_fields=["status", "updated_at"])
            release = allocation.release
            release.status = EscrowRelease.Status.AWAITING_MINIMUM
            release.batch = None
            release.failure_reason = (
                f"Recovered on {now:%Y-%m-%d}: no transfer found at the provider for batch "
                f"{batch.reference}. Earning reintroduced into accumulation."
            )
            release.updated_at = now
            release.save(update_fields=["status", "batch", "failure_reason", "updated_at"])
            record_payment_ledger(
                payment=release.payment,
                event_type="PAYOUT_RECOVERED",
                event_key=f"release:{release.id}:batch-reintroduced:{batch.reference}",
                status_before=EscrowRelease.Status.BATCHED,
                status_after=EscrowRelease.Status.AWAITING_MINIMUM,
                metadata={
                    "release_id": str(release.id),
                    "batch_reference": batch.reference,
                    "earning_kobo": int(release.amount_kobo),
                    "recovery": True,
                },
            )
            reintroduced += 1
    create_audit_log(
        action="PAYOUT_BATCH_RECOVERED",
        resource_type="PayoutBatch",
        resource_id=str(batch.id),
        actor=actor if getattr(actor, "pk", None) else None,
        metadata={"batch_reference": batch.reference, "reintroduced": reintroduced},
    )
    return f"reintroduced:{reintroduced}"
