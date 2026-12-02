"""Accumulated NGN payouts. Provider calls are deliberately outside atomic blocks."""
import logging
import uuid
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Sum
from django.utils import timezone

from booking.models import Booking, BookingAdditionalOrder
from home.models import ArtisanProfile
from services.models import ServiceRequest

from .flutterwave import FlutterwaveClient, FlutterwaveError, FlutterwaveUnknownError
from .ledger import assert_payment_ledger_consistent, record_financial_event
from .models import EscrowPayment, EscrowRelease, PayoutAllocation, PayoutBatch, PayoutWalletGate
from .payout_eligibility import artisan_destination, eligible_sources, minimum_kobo, provider_minimum_kobo, record_eligibility
from .payout_provider import (
    FAILED, PROCESSING, SUCCESS, PayoutEvidenceError, definite_rejection, error_evidence,
    provider_amount, read_transfer, sanitized_response, validate_transfer, verified_beneficiary, wallet_quote,
)

logger = logging.getLogger(__name__)
B = PayoutBatch.Status
OUTSTANDING = (B.SUBMITTING, B.SUBMITTED, B.PROCESSING, B.UNKNOWN)
OPEN = (B.READY, *OUTSTANDING)
PROTECTED = (EscrowPayment.Status.HELD, EscrowPayment.Status.DISPUTED, EscrowPayment.Status.REFUND_PENDING, EscrowPayment.Status.RELEASE_PENDING)
MAX_PREFLIGHT_CHECKS = 8
MAX_RECONCILE_CHECKS = 12
# 3 preflight calls + 1 POST, <=30 s each; longer than the Celery hard limit.
WALLET_LEASE_SECONDS = 210
RECONCILE_LEASE_SECONDS = 150


def _delay(checks):
    return timedelta(seconds=min(1800, 60 * 2 ** min(checks, 5)))


def locked_wallet():
    gate, _ = PayoutWalletGate.objects.select_for_update().get_or_create(currency="NGN")
    return gate


def _artisan_locked(artisan_id):
    return ArtisanProfile.objects.select_for_update(no_key=True, of=("self",)).get(pk=artisan_id)


def _event(batch, allocations, event, suffix, *, actor=None, **extra):
    for allocation in allocations:
        record_financial_event(
            payment=allocation.release.payment, event_type=event, event_key=f"batch:{batch.pk}:{suffix}:{allocation.release_id}",
            amount_kobo=allocation.amount_kobo, actor=actor,
            metadata={"batch_id": str(batch.pk), "batch_reference": batch.reference, "batch_amount_kobo": batch.amount_kobo,
                      "release_id": str(allocation.release_id), "batch_status": batch.status, **extra},
        )


def _alert(batch, reason):
    logger.warning("payout_attention batch=%s state=%s reason=%s", batch.pk, batch.status, reason)
    from notifications.events import notify_support
    transaction.on_commit(lambda: notify_support(
        event_key=f"payout-attention:{batch.pk}:{reason}", subject="Artisan payout needs review",
        message=f"Payout batch {batch.reference} ({batch.status}) requires finance review: {reason}.",
    ), robust=True)


def _batch_notice(batch, allocations, state):
    from notifications.events import notify_payout_batch
    from conversations.events import record_booking_event

    transaction.on_commit(lambda: notify_payout_batch(batch, state), robust=True)
    event = {"pending": "PAYOUT_INITIATED", "successful": "PAYOUT_COMPLETED", "failed": "PAYOUT_FAILED"}[state]
    for a in allocations:
        payment = a.release.payment
        transaction.on_commit(lambda p=payment: record_booking_event(
            booking=p.booking, event_code=event, event_key=f"batch:{batch.pk}:{p.pk}:{state}",
            metadata={"payment_id": str(p.pk)},
        ), robust=True)


@transaction.atomic
def accumulate(artisan_id, release_id=None):
    """Claim one eligible release only; never add a second booking to its transfer."""
    artisan = _artisan_locked(artisan_id)
    account, reason = artisan_destination(artisan, lock=True)
    if reason:
        return None, reason
    source_qs = eligible_sources(EscrowRelease.objects.filter(payment__artisan_id=artisan_id))
    if release_id:
        source_qs = source_qs.filter(pk=release_id)
    releases = list(source_qs.select_for_update(no_key=True, of=("self",))
                    .select_related("payment").order_by("pk")[:1])
    if not releases:
        return None, "NO_ELIGIBLE_EARNINGS"
    release = releases[0]
    record_eligibility(release)
    # Preserve one in-flight provider transfer per artisan for safe reconciliation,
    # but never add this booking to that transfer. This release remains unclaimed
    # and will be retried by the scanner after the existing transfer is terminal.
    existing = PayoutBatch.objects.filter(artisan=artisan, status__in=OPEN).first()
    if existing:
        return None, "ANOTHER_BOOKING_TRANSFER_IN_FLIGHT"
    if PayoutAllocation.objects.filter(release=release, retired_at__isnull=True).exists():
        return None, "RELEASE_ALREADY_ALLOCATED"
    if release.amount_kobo < minimum_kobo():
        return None, "BELOW_PER_BOOKING_MINIMUM"
    # A payout record is scoped to this exact EscrowRelease. The old schema calls
    # this object a batch; it now contains exactly one source and one booking.
    total = release.amount_kobo
    batch = PayoutBatch.objects.create(
        artisan=artisan, amount_kobo=total, reference=f"PAYOUT-{uuid.uuid4().hex}",
        beneficiary_id=account.provider_beneficiary_id, bank_code=account.bank_code,
        account_last4=account.account_number_last4, account_identity_digest=account.account_identity_digest,
        next_action_at=timezone.now(),
    )
    allocations = [PayoutAllocation.objects.create(
        batch=batch, release=release, amount_kobo=release.amount_kobo
    )]
    _event(batch, allocations, "PAYOUT_BATCH_CREATED", "created")
    _event(batch, allocations, "PAYOUT_ALLOCATED", "allocated")
    return batch, batch.status


def _allocations(batch):
    return list(batch.allocations.select_related("release__payment").order_by("release_id"))


def _has_unreviewed_allocations(rows):
    from reviews.models import Review

    return any(
        not Review.objects.filter(
            booking_id=row.release.payment.booking_id
        ).exists()
        for row in rows
    )


def _pause_ready_batch_for_review(batch, rows):
    marker = "mandatory_artisan_review_pending"
    if batch.failure_code != marker or batch.next_action_at is not None:
        batch.failure_code = marker
        batch.failure_reason = (
            "Payout paused until every linked booking has a submitted artisan review."
        )
        batch.next_action_at = None
        batch.save(
            update_fields=["failure_code", "failure_reason", "next_action_at"]
        )
        _event(
            batch,
            rows,
            "PAYOUT_PREFLIGHT_BLOCKED",
            f"mandatory-review:{batch.pk}",
            code=marker,
        )
    return True


@transaction.atomic
def _pause_unreviewed_ready_batch(batch_id):
    batch = PayoutBatch.objects.select_for_update().filter(
        pk=batch_id, status=B.READY
    ).first()
    if batch is None:
        return False
    rows = _allocations(batch)
    if not _has_unreviewed_allocations(rows):
        return False
    return _pause_ready_batch_for_review(batch, rows)


def resume_review_blocked_batches(booking_id):
    # Resume pre-existing READY batches after the booking review commits.
    from .tasks import submit_payout_batch

    batch_ids = list(
        PayoutBatch.objects.filter(
            status=B.READY,
            failure_code="mandatory_artisan_review_pending",
            allocations__release__payment__booking_id=booking_id,
        ).values_list("pk", flat=True).distinct()
    )
    for batch_id in batch_ids:
        updated = PayoutBatch.objects.filter(
            pk=batch_id,
            status=B.READY,
            failure_code="mandatory_artisan_review_pending",
        ).update(
            failure_code="",
            failure_reason="",
            next_action_at=timezone.now(),
        )
        if updated:
            submit_payout_batch.delay(str(batch_id))
    return len(batch_ids)


def assert_batch_consistent(batch, allocations=None):
    rows = _allocations(batch) if allocations is None else allocations
    if not rows or sum(row.amount_kobo for row in rows) != batch.amount_kobo or batch.currency != "NGN":
        raise ValueError("batch_total_mismatch")
    for row in rows:
        release, payment = row.release, row.release.payment
        if row.amount_kobo != release.amount_kobo or release.amount_kobo != payment.artisan_payout_kobo or payment.artisan_id != batch.artisan_id:
            raise ValueError("allocation_source_mismatch")
        if (row.retired_at is not None) != (batch.recovered_at is not None):
            raise ValueError("allocation_retirement_mismatch")
        if batch.status == B.SUCCESSFUL:
            if release.status != EscrowRelease.Status.SUCCESSFUL or payment.status != EscrowPayment.Status.RELEASED:
                raise ValueError("settlement_state_mismatch")
            entries = list(payment.ledger_entries.filter(event_type="PAYOUT_COMPLETED").values_list("amount_kobo", flat=True))
            if entries != [row.amount_kobo]:
                raise ValueError("settled_amount_not_posted_to_ledger")
    return rows


@transaction.atomic
def _wallet_lease(batch_id):
    gate = locked_wallet()
    now = timezone.now()
    if gate.leased_until and gate.leased_until > now:
        return None, None
    batch = PayoutBatch.objects.select_for_update().filter(pk=batch_id, status=B.READY, next_action_at__lte=now).first()
    if not batch:
        return None, None
    if batch.preflight_checks >= MAX_PREFLIGHT_CHECKS:
        _backoff_ready(batch, _allocations(batch), "preflight_worker_interrupted")
        return None, None
    gate.lease_token = uuid.uuid4()
    gate.leased_until = now + timedelta(seconds=WALLET_LEASE_SECONDS)
    gate.save(update_fields=["lease_token", "leased_until"])
    batch.preflight_checks += 1
    batch.next_action_at = gate.leased_until
    batch.save(update_fields=["preflight_checks", "next_action_at"])
    return gate.lease_token, batch


def _wallet_release(token):
    PayoutWalletGate.objects.filter(currency="NGN", lease_token=token).update(lease_token=None, leased_until=None)


def _backoff_ready(batch, allocations, code, *, response=None):
    batch.failure_code = code
    batch.failure_reason = "Transfer not sent. Payout checks must pass before submission."
    batch.next_action_at = timezone.now() + _delay(batch.preflight_checks) if batch.preflight_checks < MAX_PREFLIGHT_CHECKS else None
    if response is not None:
        batch.provider_response = {**batch.provider_response, "preflight_error": response}
    batch.save(update_fields=["preflight_checks", "failure_code", "failure_reason", "next_action_at", "provider_response"])
    _event(batch, allocations, "PAYOUT_PREFLIGHT_BLOCKED", f"preflight:{batch.preflight_checks}:{batch.next_action_at or 'final'}:{code}",
           code=code, provider_response=response)
    if batch.next_action_at is None:
        _alert(batch, "preflight_checks_exhausted")


@transaction.atomic
def _block_ready(batch_id, token, code, response=None):
    gate = locked_wallet()
    if gate.lease_token == token:
        batch = PayoutBatch.objects.select_for_update().get(pk=batch_id)
        if batch.status == B.READY:
            _backoff_ready(batch, _allocations(batch), code, response=response)


def _lock_sources(rows, *, after_payment_locks=None):
    payments = [a.release.payment for a in rows]
    bookings = list(Booking.objects.select_for_update(of=("self",), no_key=True).filter(
        pk__in={p.booking_id for p in payments},
    ).order_by("pk"))
    list(BookingAdditionalOrder.objects.select_for_update(of=("self",), no_key=True).filter(
        pk__in={p.addon_order_id for p in payments if p.addon_order_id},
    ).order_by("pk"))
    list(EscrowPayment.objects.select_for_update(of=("self",), no_key=True).filter(pk__in=[p.pk for p in payments]).order_by("pk"))
    # Booking review and completion take the booking first; never wait on a
    # booking while holding the artisan lock they might need for rating updates.
    locked = after_payment_locks() if after_payment_locks else None
    list(EscrowRelease.objects.select_for_update(of=("self",), no_key=True).filter(pk__in=[a.release_id for a in rows]).order_by("pk"))
    # A preservation hold save takes this same row lock.
    list(ServiceRequest.objects.select_for_update(of=("self",), no_key=True).filter(pk__in={b.request_id for b in bookings}).order_by("pk"))
    return locked



def _protected_wallet_reserve(rows):

    current_payment_ids = [
        row.release.payment_id for row in rows
    ]

    full_protection_statuses = (
        EscrowPayment.Status.HELD,
        EscrowPayment.Status.DISPUTED,
        EscrowPayment.Status.REFUND_PENDING,
    )

    # Full gross exposure for unrelated held or refundable payments.
    full_protection = EscrowPayment.objects.filter(
        status__in=full_protection_statuses,
    ).exclude(
        pk__in=current_payment_ids,
    )

    full_gross_kobo = (
        full_protection.aggregate(
            total=Sum("total_amount_kobo"),
        )["total"] or 0
    )

    # Identify releases whose provider transfers are already acknowledged.
    provider_encumbered = PayoutAllocation.objects.filter(
        release__payment_id=OuterRef("pk"),
        retired_at__isnull=True,
        batch__status__in=(
            B.SUBMITTED,
            B.PROCESSING,
        ),
        batch__provider_transfer_id__isnull=False,
    ).exclude(
        batch__provider_transfer_id="",
    )

    # Other completed bookings still awaiting artisan payout.
    pending_releases = (
        EscrowPayment.objects.filter(
            status=EscrowPayment.Status.RELEASE_PENDING,
        )
        .exclude(
            pk__in=current_payment_ids,
        )
        .annotate(
            provider_encumbered=Exists(provider_encumbered),
        )
    )

    # Do not count funds already encumbered by acknowledged transfers.
    outstanding_releases = pending_releases.filter(
        provider_encumbered=False,
    )

    release_pending_kobo = (
        outstanding_releases.aggregate(
            total=Sum("artisan_payout_kobo"),
        )["total"] or 0
    )

    already_encumbered_count = pending_releases.filter(
        provider_encumbered=True,
    ).count()

    full_protection_count = full_protection.count()
    outstanding_release_count = outstanding_releases.count()

    total_reserved_kobo = (
        full_gross_kobo + release_pending_kobo
    )

    return {
        "total_kobo": total_reserved_kobo,
        "held_disputed_refund_kobo": full_gross_kobo,
        "release_pending_kobo": release_pending_kobo,
        "full_protection_count": full_protection_count,
        "outstanding_release_count": outstanding_release_count,
        "already_encumbered_count": already_encumbered_count,
    }



@transaction.atomic
def _authorize(
    batch_snapshot,
    token,
    destination,
    digest,
    fee,
    available,
    quote,
    quoted_at,
):
    gate = locked_wallet()

    if (
        gate.lease_token != token
        or not gate.leased_until
        or gate.leased_until <= timezone.now()
    ):
        return None

    batch = PayoutBatch.objects.select_for_update().get(
        pk=batch_snapshot.pk,
    )

    if batch.status != B.READY:
        return None

    rows = _allocations(batch)

    account, reason = _lock_sources(
        rows,
        after_payment_locks=lambda: artisan_destination(
            _artisan_locked(batch.artisan_id),
            lock=True,
        ),
    )

    rows = _allocations(batch)

    # Recheck after source rows are locked to close the review submission race.
    if _has_unreviewed_allocations(rows):
        _pause_ready_batch_for_review(batch, rows)
        return None

    release_ids = [
        allocation.release_id for allocation in rows
    ]

    try:
        assert_batch_consistent(batch, rows)

        for row in rows:
            assert_payment_ledger_consistent(
                row.release.payment,
            )

    except ValueError:
        reason = "ledger_or_allocation_inconsistent"

    # Revalidate the exact beneficiary after acquiring the locks.
    if not reason and (
        account is None
        or account.pk != destination.pk
        or account.updated_at != destination.updated_at
        or account.provider_beneficiary_id != batch.beneficiary_id
        or account.bank_code != batch.bank_code
        or account.account_number_last4 != batch.account_last4
        or account.account_identity_digest != batch.account_identity_digest
        or account.account_identity_digest != digest
    ):
        reason = "beneficiary_changed"

    # Confirm that every allocation remains independently eligible.
    if not reason:
        valid_sources = eligible_sources(
            EscrowRelease.objects.filter(
                pk__in=release_ids,
            ),
            unallocated=False,
        ).count()

        if valid_sources != len(rows):
            reason = "source_no_longer_eligible"

    # Recheck payout settings and provider minimum.
    if not reason and (
        not settings.ARTISAN_PAYOUTS_ENABLED
        or batch.amount_kobo < provider_minimum_kobo()
    ):
        reason = "payout_paused_or_below_provider_minimum"

    # Do not authorize against a stale provider balance.
    if not reason and (
        timezone.now() - quoted_at > timedelta(seconds=35)
    ):
        reason = "stale_wallet_balance"

    # Calculate outstanding liabilities without double-counting
    # acknowledged provider transfers.
    reserve = _protected_wallet_reserve(rows)

    required_kobo = (
        reserve["total_kobo"]
        + batch.amount_kobo
        + fee
    )

    # The available Flutterwave NGN balance must cover:
    # 1. Unrelated protected escrow obligations.
    # 2. This individual booking's artisan payout.
    # 3. The provider transfer fee.
    if not reason and available < required_kobo:
        reason = "insufficient_unencumbered_wallet_balance"

    if reason:
        _backoff_ready(
            batch,
            rows,
            reason,
            response={
                "quote": quote,
                "wallet_available_kobo": available,
                "required_kobo": required_kobo,
                "protected_reserve": reserve,
                "payout_amount_kobo": batch.amount_kobo,
                "transfer_fee_kobo": fee,
                "shortfall_kobo": max(
                    0,
                    required_kobo - available,
                ),
            },
        )

        return None

    # All checks passed. Authorize exactly one booking's transfer.
    now = timezone.now()

    batch.status = B.SUBMITTING
    batch.submitted_at = now
    batch.quoted_fee_kobo = fee
    batch.account_identity_digest = digest

    batch.provider_response = {
        **batch.provider_response,
        "fee_quote": quote,
    }

    batch.failure_code = ""
    batch.failure_reason = ""

    batch.next_action_at = (
        now + timedelta(seconds=RECONCILE_LEASE_SECONDS)
    )

    batch.save(
        update_fields=[
            "status",
            "submitted_at",
            "quoted_fee_kobo",
            "account_identity_digest",
            "provider_response",
            "failure_code",
            "failure_reason",
            "next_action_at",
        ]
    )

    _event(
        batch,
        rows,
        "PAYOUT_SUBMISSION_STARTED",
        "submission-started",
        quoted_fee_kobo=fee,
        protected_other_escrow_kobo=reserve["total_kobo"],
        wallet_available_kobo=available,
        wallet_required_kobo=required_kobo,
        reserve_breakdown=reserve,
        beneficiary_id=batch.beneficiary_id,
    )

    return batch



@transaction.atomic
def _record_submission(batch_id, state, *, response, ident=None, provider_state="", code=""):
    batch = PayoutBatch.objects.select_for_update().get(pk=batch_id)
    rows = _allocations(batch)
    if ident and (PayoutBatch.objects.filter(provider_transfer_id=ident).exclude(pk=batch_id).exists()
                  or EscrowRelease.objects.filter(provider_transfer_id=ident).exists()):
        state, code, ident = B.UNKNOWN, "transfer_id_already_used", None
    # A fast signed webhook + GET may already have advanced this batch.
    apply_state = batch.status == B.SUBMITTING
    batch.provider_response = {**batch.provider_response, "submission": response}
    if batch.status == B.UNKNOWN and ident and not batch.provider_transfer_id:
        # A reference lookup can run before the POST acknowledgement arrives.
        # Save the acknowledged identity without overriding a newer outcome.
        batch.provider_transfer_id = ident
    if apply_state:
        now = timezone.now()
        batch.status = state
        batch.provider_transfer_id = ident
        batch.provider_status = provider_state[:50]
        batch.failure_code = code[:80]
        batch.failure_reason = "Provider rejected the transfer." if state == B.FAILED else ("The provider did not confirm submission." if state == B.UNKNOWN else "")
        batch.next_action_at = None if state == B.FAILED else now + timedelta(seconds=60)
        batch.completed_at = now if state == B.FAILED else None
    batch.save(update_fields=["provider_response", "status", "provider_transfer_id", "provider_status", "failure_code", "failure_reason", "next_action_at", "completed_at"])
    _event(batch, rows, "PAYOUT_PROVIDER_RESPONSE", "submission-response", provider_transfer_id=ident, code=code, provider_response=response)
    if apply_state and state == B.FAILED:
        _event(batch, rows, "PAYOUT_BATCH_FAILED", "failed", reason=code)
        _batch_notice(batch, rows, "failed")
        _alert(batch, "submission_rejected")
    elif apply_state and state == B.SUBMITTED:
        _batch_notice(batch, rows, "pending")
    return batch.status


def submit(batch_id):
    if not settings.ARTISAN_PAYOUTS_ENABLED:
        return "PAYOUTS_PAUSED"
    # Pause a legacy READY batch before leasing the wallet or calling Flutterwave.
    if _pause_unreviewed_ready_batch(batch_id):
        return "AWAITING_ARTISAN_REVIEW"
    token, batch = _wallet_lease(batch_id)
    if not token:
        return "NOT_CLAIMED"
    try:
        rows = _allocations(batch)
        if len(rows) != 1 or rows[0].amount_kobo != batch.amount_kobo:
            with transaction.atomic():
                gate = locked_wallet()
                current = PayoutBatch.objects.select_for_update().get(pk=batch_id)
                if gate.lease_token == token and current.status == B.READY:
                    current.status = B.RECONCILIATION_REQUIRED
                    current.next_action_at = None
                    current.failure_code = "legacy_multi_booking_transfer"
                    current.failure_reason = (
                        "This historical transfer contains more than one booking. It was not sent; "
                        "reconcile its provider evidence and each preserved booking obligation manually."
                    )
                    current.save(update_fields=["status", "next_action_at", "failure_code", "failure_reason"])
                    _event(current, rows, "PAYOUT_RECONCILIATION_REQUIRED", "legacy-multi-booking", allocation_count=len(rows))
            return "RECONCILIATION_REQUIRED"
        try:
            destination, reason = artisan_destination(batch.artisan)
            if reason:
                raise PayoutEvidenceError(reason)
            if batch.amount_kobo < provider_minimum_kobo():
                raise PayoutEvidenceError("below_provider_transfer_minimum")
            client = FlutterwaveClient()
            bank, number, name, digest = verified_beneficiary(client, destination)
            fee, available, quote = wallet_quote(client, batch.amount_kobo)
            quoted_at = timezone.now()
        except (FlutterwaveError, FlutterwaveUnknownError, PayoutEvidenceError) as exc:
            _block_ready(batch_id, token, getattr(exc, "code", getattr(exc, "kind", "provider_preflight_rejected")), error_evidence(exc))
            return "PREFLIGHT_BLOCKED"
        authorized = _authorize(batch, token, destination, digest, fee, available, quote, quoted_at)
        if not authorized:
            current = PayoutBatch.objects.filter(pk=batch_id).values_list(
                "failure_code", flat=True
            ).first()
            return (
                "AWAITING_ARTISAN_REVIEW"
                if current == "mandatory_artisan_review_pending"
                else "PREFLIGHT_BLOCKED"
            )
        identity = {"account_number": number, "beneficiary_name": name}
        try:
            response = client.create_transfer(
                amount_ngn=Decimal(authorized.amount_kobo) / 100, beneficiary_id=authorized.beneficiary_id,
                account_bank=bank, account_number=number, reference=authorized.reference,
                narration="Artisan Market payout", callback_url=settings.FLW_TRANSFER_CALLBACK_URL,
            )
            # POST acknowledgement is not evidence of settlement.
            _data, ident, state = validate_transfer(response, reference=authorized.reference, amount_kobo=authorized.amount_kobo, batch=authorized)
        except (FlutterwaveError, FlutterwaveUnknownError) as exc:
            rejected = definite_rejection(exc)
            return _record_submission(batch_id, B.FAILED if rejected else B.UNKNOWN, response=error_evidence(exc, **identity),
                                      code=str(sanitized_response({"code": exc.provider_code})["code"] or getattr(exc, "kind", "submission_rejected" if rejected else "submission_unconfirmed")))
        except PayoutEvidenceError as exc:
            return _record_submission(batch_id, B.UNKNOWN, response=sanitized_response(exc.response, **identity), code=exc.code)
        return _record_submission(batch_id, B.SUBMITTED, response=sanitized_response(response, **identity), ident=ident, provider_state=state)
    finally:
        _wallet_release(token)


@transaction.atomic
def _claim_reconciliation(batch_id, force=False):
    batch = PayoutBatch.objects.select_for_update().filter(pk=batch_id).first()
    now = timezone.now()
    if not batch or batch.status not in OUTSTANDING or not batch.submitted_at:
        return None
    if not force and (not batch.next_action_at or batch.next_action_at > now):
        return None
    if not force and batch.reconcile_checks >= MAX_RECONCILE_CHECKS:
        batch.next_action_at = None
        if batch.status == B.SUBMITTING:
            batch.status = B.UNKNOWN
        batch.failure_code = "reconcile_worker_interrupted"
        batch.failure_reason = "The reconciliation attempt ended before a result was recorded."
        batch.save(update_fields=["next_action_at", "status", "failure_code", "failure_reason"])
        _event(batch, _allocations(batch), "PAYOUT_REVIEW_REQUIRED", "reconcile-worker-interrupted", reason=batch.failure_code)
        _alert(batch, "reconciliation_checks_exhausted")
        return None
    batch.reconcile_checks += 1
    batch.next_action_at = now + timedelta(seconds=RECONCILE_LEASE_SECONDS)
    batch.save(update_fields=["reconcile_checks", "next_action_at"])
    return batch


def _settle(batch, rows, data, ident):
    # A later hold cannot undo an already executed bank transfer. Record the
    # true result and escalate the conflict rather than pretending it is unpaid.
    if eligible_sources(EscrowRelease.objects.filter(pk__in=[a.release_id for a in rows]), unallocated=False).count() != len(rows):
        _alert(batch, "provider_paid_after_source_became_ineligible")
    now = timezone.now()
    for row in rows:
        release, payment = row.release, row.release.payment
        if payment.ledger_entries.filter(event_type="PAYOUT_COMPLETED").exists():
            raise ValueError("source_already_settled")
        old_status = payment.status
        release.status, release.completed_at = EscrowRelease.Status.SUCCESSFUL, now
        # Legacy failed attempt details remain available in their original fields.
        release.save(update_fields=["status", "completed_at", "updated_at"])
        if old_status == EscrowPayment.Status.RELEASE_PENDING:
            payment.status, payment.released_at = EscrowPayment.Status.RELEASED, now
            payment.save(update_fields=["status", "released_at", "updated_at"])
        else:
            _alert(batch, "payment_state_conflicts_with_confirmed_transfer")
        record_financial_event(
            payment=payment, event_type="PAYOUT_COMPLETED", event_key=f"payment:{payment.pk}:payout-completed",
            status_before=old_status, status_after=payment.status, amount_kobo=row.amount_kobo,
            metadata={"release_id": str(release.pk), "batch_reference": batch.reference, "provider_transfer_id": ident},
        )
    try:
        fee = provider_amount(data.get("fee"))
        if fee != fee.quantize(Decimal("0.00000001")):
            raise PayoutEvidenceError("unusable_actual_fee")
        batch.provider_fee_ngn = fee
        record_financial_event(payment=rows[0].release.payment, event_type="PAYOUT_TRANSFER_FEE", event_key=f"batch:{batch.pk}:fee",
                               amount_kobo=int((fee * 100).to_integral_value(rounding=ROUND_HALF_UP)),
                               metadata={"batch_reference": batch.reference, "provider_fee_ngn": str(fee), "fee_bearer": "platform"})
        if fee * 100 > (batch.quoted_fee_kobo or 0):
            _alert(batch, "fee_exceeded_provider_quote")
    except PayoutEvidenceError:
        _alert(batch, "actual_fee_requires_statement_review")


@transaction.atomic
def _finish_reconciliation(snapshot, *, evidence=None, failure="", response=None):
    # Serialize with recovery/submission and use a revision to ignore a late GET.
    batch = PayoutBatch.objects.select_for_update().get(pk=snapshot.pk)
    if batch.status not in OUTSTANDING or batch.reconcile_checks != snapshot.reconcile_checks:
        return batch.status
    rows = _allocations(batch)
    if evidence:
        result, data, ident, provider_state = evidence
        response = sanitized_response(result, account_number=str(data.get("account_number") or ""),
                                      beneficiary_name=str(data.get("fullname") or data.get("full_name") or ""))
        if (batch.provider_transfer_id and batch.provider_transfer_id != ident) or PayoutBatch.objects.filter(
            provider_transfer_id=ident,
        ).exclude(pk=batch.pk).exists() or EscrowRelease.objects.filter(provider_transfer_id=ident).exists():
            failure, evidence = "transfer_id_already_used", None
    now = timezone.now()
    batch.reconciled_at = now
    batch.provider_response = {**batch.provider_response, "reconciliation": response}
    batch.failure_code = failure
    batch.failure_reason = "Provider outcome not confirmed." if failure else ""
    if evidence:
        batch.provider_transfer_id = ident
        batch.provider_status = provider_state[:50]
        if provider_state in SUCCESS:
            _lock_sources(rows)
            rows = _allocations(batch)
            try:
                with transaction.atomic():
                    assert_batch_consistent(batch, rows)
                    _settle(batch, rows, data, ident)
            except ValueError:
                batch.status, batch.failure_code = B.UNKNOWN, "settlement_ledger_conflict"
                batch.failure_reason = "Provider reports success; finance must reconcile a local ledger conflict. Do not send again."
                _alert(batch, "settlement_ledger_conflict")
            else:
                batch.status = B.SUCCESSFUL
        elif provider_state in FAILED:
            batch.status = B.FAILED
            batch.failure_code = "provider_confirmed_failure"
            batch.failure_reason = "The provider verified a failed transfer."
        elif provider_state in PROCESSING:
            batch.status = B.PROCESSING
        else:
            batch.status, batch.failure_code = B.UNKNOWN, "unrecognized_provider_state"
            batch.failure_reason = "Provider status is not recognized."
    else:
        # A timeout on a GET does not erase a known processing state. Identity
        # conflicts, on the other hand, always force manual review/unknown.
        if batch.status != B.PROCESSING or failure not in {"TIMEOUT", "CONNECTION_ERROR", "RATE_LIMIT", "SERVER_ERROR"}:
            batch.status = B.UNKNOWN
    final = batch.status in (B.SUCCESSFUL, B.FAILED)
    batch.completed_at = now if final else None
    batch.next_action_at = now + _delay(batch.reconcile_checks) if not final and batch.reconcile_checks < MAX_RECONCILE_CHECKS else None
    batch.save(update_fields=["reconciled_at", "provider_response", "status", "provider_transfer_id", "provider_status", "failure_code", "failure_reason", "completed_at", "next_action_at", "provider_fee_ngn"])
    _event(batch, rows, "PAYOUT_RECONCILED", f"reconcile:{batch.reconcile_checks}", provider_transfer_id=batch.provider_transfer_id,
           provider_status=batch.provider_status, code=batch.failure_code, provider_response=response)
    if final:
        state = "successful" if batch.status == B.SUCCESSFUL else "failed"
        _event(batch, rows, "PAYOUT_BATCH_SUCCESSFUL" if state == "successful" else "PAYOUT_BATCH_FAILED", state,
               provider_transfer_id=batch.provider_transfer_id)
        _batch_notice(batch, rows, state)
        if batch.status == B.FAILED:
            _alert(batch, "transfer_failed")
    elif not batch.next_action_at:
        _alert(batch, "reconciliation_checks_exhausted")
    return batch.status


def reconcile(batch_id, *, force=False):
    snapshot = _claim_reconciliation(batch_id, force=force)
    if not snapshot:
        return PayoutBatch.objects.filter(pk=batch_id).values_list("status", flat=True).first() or "NOT_FOUND"
    try:
        evidence = read_transfer(FlutterwaveClient(), reference=snapshot.reference, amount_kobo=snapshot.amount_kobo,
                                 transfer_id=snapshot.provider_transfer_id, batch=snapshot)
    except (FlutterwaveError, FlutterwaveUnknownError, PayoutEvidenceError) as exc:
        return _finish_reconciliation(snapshot, failure=getattr(exc, "code", getattr(exc, "kind", "lookup_rejected")),
                                      response=sanitized_response(exc.response) if isinstance(exc, PayoutEvidenceError) else error_evidence(exc))
    return _finish_reconciliation(snapshot, evidence=evidence, failure="" if evidence else "reference_not_found")
