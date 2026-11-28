"""Look up historical attempts without replaying them. Recovery always leaves an audit trail."""
import logging
import uuid
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from core.models import AuditLog

from .flutterwave import FlutterwaveClient, FlutterwaveError, FlutterwaveUnknownError
from .ledger import record_financial_event
from .models import EscrowPayment, EscrowRelease, PayoutAllocation, PayoutBatch, PaymentLedgerEntry
from .payout_eligibility import artisan_destination, documented_sources, has_hold, record_eligibility
from .payout_provider import (
    FAILED, PROCESSING, SUCCESS, PayoutEvidenceError, error_evidence, lookup_reference,
    read_transfer, sanitized_response, verify_no_provider_retries,
)
from .payouts import _allocations, _artisan_locked, _event, assert_batch_consistent

logger = logging.getLogger(__name__)
B = PayoutBatch.Status
R = EscrowRelease.Status
MAX_LEGACY_CHECKS = 8


def _require_operator(actor, note):
    if not actor or not actor.is_active or not actor.is_staff or not actor.is_superuser:
        raise ValueError("Active superuser approval is required.")
    note = str(note or "").strip()
    if not 8 <= len(note) <= 500:
        raise ValueError("Enter a documented review reason (8–500 characters).")
    return note


def _operator_log(actor, action, obj, note, **metadata):
    AuditLog.objects.create(actor=actor, action=action, resource_type=type(obj).__name__, resource_id=str(obj.pk),
                            metadata={"reason": note, **metadata})


def _legacy_exact_result(client, release):
    # Check both persisted references if they differ. Do not choose between two
    # transfers or assume an empty response proves that a timeout never sent.
    refs = list(dict.fromkeys([release.reference, release.provider_reference or release.reference]))
    found = {ref: lookup_reference(client, ref) for ref in refs}
    present = [(ref, ident) for ref, ident in found.items() if ident]
    if len(present) > 1:
        raise PayoutEvidenceError("legacy_reference_conflict")
    if present:
        ref, ident = present[0]
        if release.provider_transfer_id and str(release.provider_transfer_id) != ident:
            raise PayoutEvidenceError("legacy_transfer_id_conflict")
        return read_transfer(client, reference=ref, amount_kobo=release.amount_kobo, transfer_id=ident)
    if release.provider_transfer_id:
        return read_transfer(client, reference=refs[-1], amount_kobo=release.amount_kobo, transfer_id=release.provider_transfer_id)
    return None


def _legacy_minimum_rejection(release):
    # The old worker retained exact HTTP status/provider details for rejections.
    # With no transfer found, allow only locally evidenced minimum rejections,
    # not unknown/malformed/duplicate submissions or a free-text assertion.
    error = release.provider_payload.get("submission_error") if isinstance(release.provider_payload, dict) else None
    if not isinstance(error, dict) or error.get("http_status") not in (400, 422):
        return False
    message = f"{error.get('message', '')} {error.get('provider_code', '')}".casefold()
    return (
        0 < release.amount_kobo < 10_000 and not release.provider_transfer_id
        and any(word in message for word in ("minimum", "too low", "at least", "cannot be less", "below"))
        and ("amount" in message or "transfer" in message or "100" in message)
        and not any(word in message for word in ("duplicate", "timeout", "already"))
    )


@transaction.atomic
def _claim_legacy(release_id, actor):
    row = EscrowRelease.objects.select_for_update(of=("self",)).select_related("payment").filter(pk=release_id).first()
    if not row or row.status not in (R.SUBMITTED, R.FAILED) or row.legacy_recovered_at or row.payout_allocations.exists():
        return None
    now = timezone.now()
    if not actor and (row.legacy_checks >= MAX_LEGACY_CHECKS or (row.legacy_next_check_at and row.legacy_next_check_at > now)):
        return None
    row.legacy_checks += 1
    row.legacy_next_check_at = now + timedelta(seconds=210)
    row.save(update_fields=["legacy_checks", "legacy_next_check_at"])
    return row


def inspect_legacy(release_id, *, actor=None, note="", recover=False):
    if actor is not None or recover:
        note = _require_operator(actor, note)
    snapshot = _claim_legacy(release_id, actor)
    if not snapshot:
        return "NOT_CANDIDATE"
    evidence = None
    response = None
    code = "reference_not_found"
    retries_clear = False
    try:
        client = FlutterwaveClient()
        evidence = _legacy_exact_result(client, snapshot)
        if evidence:
            result, details, ident, code = evidence
            response = sanitized_response(result, account_number=str(details.get("account_number") or ""),
                                          beneficiary_name=str(details.get("full_name") or details.get("fullname") or ""))
            if recover and code in FAILED:
                verify_no_provider_retries(client, ident)
                retries_clear = True
    except (FlutterwaveError, FlutterwaveUnknownError, PayoutEvidenceError) as exc:
        evidence = None
        code, response = getattr(exc, "code", getattr(exc, "kind", "provider_lookup_failed")), error_evidence(exc)

    # Incoming payments, booking details and failed response payloads are never
    # rewritten as part of declaring a legacy earning recoverable.
    with transaction.atomic():
        from booking.models import Booking
        from services.models import ServiceRequest

        booking = Booking.objects.select_for_update(no_key=True).get(pk=snapshot.payment.booking_id)
        payment = EscrowPayment.objects.select_for_update(no_key=True).get(pk=snapshot.payment_id)
        artisan = _artisan_locked(snapshot.payment.artisan_id)
        row = EscrowRelease.objects.select_for_update().get(pk=snapshot.pk)
        ServiceRequest.objects.select_for_update(no_key=True).get(pk=booking.request_id)
        if row.legacy_checks != snapshot.legacy_checks or row.status != snapshot.status or row.legacy_recovered_at or row.payout_allocations.exists():
            return "ALREADY_HANDLED"
        local_ok = payment.status == EscrowPayment.Status.RELEASE_PENDING and documented_sources(
            EscrowRelease.objects.filter(pk=row.pk)
        ).exists()
        before = row.status
        outcome = "REVIEW_REQUIRED"
        row.legacy_next_check_at = timezone.now() + timedelta(seconds=min(1800, 120 * 2 ** min(row.legacy_checks, 4)))
        if evidence and code in SUCCESS:
            # The reference, ID, currency and exact amount have all been read
            # back from Flutterwave; a submitted/failed webhook alone cannot settle this.
            occupied = PayoutBatch.objects.filter(provider_transfer_id=ident).exists() or EscrowRelease.objects.filter(
                provider_transfer_id=ident
            ).exclude(pk=row.pk).exists()
            if local_ok and not occupied:
                now = timezone.now()
                row.status, row.completed_at = R.SUCCESSFUL, now
                row.provider_transfer_id = ident
                if not row.provider_reference:
                    row.provider_reference = str(details["reference"])
                if before == R.SUBMITTED:
                    row.provider_payload = response
                row.legacy_next_check_at = None
                row.save(update_fields=["status", "completed_at", "provider_transfer_id", "provider_reference", "provider_payload", "legacy_next_check_at", "updated_at"])
                payment.status, payment.released_at = EscrowPayment.Status.RELEASED, now
                payment.save(update_fields=["status", "released_at", "updated_at"])
                record_financial_event(payment=payment, event_type="PAYOUT_COMPLETED", event_key=f"payment:{payment.pk}:payout-completed",
                                       status_before=EscrowPayment.Status.RELEASE_PENDING, status_after=payment.status, amount_kobo=row.amount_kobo,
                                       metadata={"legacy_reference": row.reference, "provider_transfer_id": ident}, actor=actor)
                from notifications.events import notify_payout_successful
                transaction.on_commit(lambda: notify_payout_successful(payment), robust=True)
                outcome = "SUCCESSFUL"
        elif evidence and code in PROCESSING:
            outcome = "PROCESSING"
        elif evidence and code in FAILED:
            outcome = "CONFIRMED_FAILED"
            if row.status == R.SUBMITTED:
                row.status = R.FAILED
                row.provider_transfer_id = ident
                if not row.provider_reference:
                    row.provider_reference = str(details["reference"])
                row.failure_reason = "Flutterwave confirmed the legacy transfer failed."
                row.provider_payload = response
                row.save(update_fields=["status", "provider_transfer_id", "provider_reference", "failure_reason", "provider_payload", "updated_at"])
        elif code == "reference_not_found":
            outcome = "NOT_FOUND"
        if (recover and local_ok and row.status == R.FAILED and not has_hold(booking.request_id)
                and ((evidence and code in FAILED and retries_clear) or (outcome == "NOT_FOUND" and _legacy_minimum_rejection(row)))):
            row.legacy_recovered_at = timezone.now()
            row.legacy_next_check_at = None
            account, _ = artisan_destination(artisan)
            if account:
                record_eligibility(row)
            outcome = "RECOVERED"
            record_financial_event(payment=payment, event_type="PAYOUT_RECOVERY", event_key=f"release:{row.pk}:legacy-recovered",
                                   actor=actor, amount_kobo=row.amount_kobo, metadata={"reason": note, "original_reference": row.reference,
                                   "original_transfer_id": snapshot.provider_transfer_id, "provider_outcome": code})
        if row.status != R.SUBMITTED or row.legacy_checks >= MAX_LEGACY_CHECKS:
            row.legacy_next_check_at = None
        row.save(update_fields=["legacy_next_check_at", "legacy_recovered_at"])
        record_financial_event(payment=payment, event_type="PAYOUT_RECOVERY_INSPECTED" if actor else "PAYOUT_RECONCILED",
                               event_key=f"release:{row.pk}:legacy-check:{row.legacy_checks}", actor=actor, amount_kobo=row.amount_kobo,
                               metadata={"outcome": outcome, "reference": row.reference, "provider_state": code, "source_payable": local_ok,
                                         "provider_response": response, "reason": note, "original_status": before})
        if actor:
            _operator_log(actor, "LEGACY_PAYOUT_REVIEW", row, note, outcome=outcome, reference=row.reference)
        if outcome in {"REVIEW_REQUIRED", "NOT_FOUND"} or (row.legacy_checks == MAX_LEGACY_CHECKS and row.status == R.SUBMITTED):
            logger.warning("legacy_payout_attention release=%s outcome=%s checks=%s", row.pk, outcome, row.legacy_checks)
        if outcome == "RECOVERED":
            from .tasks import accumulate_artisan_payout
            transaction.on_commit(lambda: accumulate_artisan_payout.delay(str(artisan.pk)), robust=True)
        return outcome


def recover_batch(batch_id, *, actor, note):
    """Retire only an unsent or definitively unpaid batch's claims, never a settled claim."""
    note = _require_operator(actor, note)
    snapshot = PayoutBatch.objects.get(pk=batch_id)
    if snapshot.status not in (B.FAILED, B.READY) or snapshot.recovered_at:
        raise ValueError("Only an unsent or definitively failed payout can be recovered; reconcile unknowns first.")
    if snapshot.status == B.READY and snapshot.submitted_at:
        raise ValueError("Submission history needs investigation.")
    evidence = None
    problem = ""
    if snapshot.status == B.FAILED:
        try:
            client = FlutterwaveClient()
            evidence = read_transfer(client, reference=snapshot.reference, amount_kobo=snapshot.amount_kobo,
                                     transfer_id=snapshot.provider_transfer_id, search_first=True, batch=snapshot)
            if evidence:
                if evidence[3] not in FAILED:
                    raise PayoutEvidenceError("provider_did_not_confirm_nonpayment")
                verify_no_provider_retries(client, evidence[2])
            elif snapshot.provider_transfer_id or not (snapshot.provider_response.get("submission") or {}).get("http_status") in {400, 401, 403, 422}:
                raise PayoutEvidenceError("missing_definite_rejection_evidence")
        except (FlutterwaveError, FlutterwaveUnknownError, PayoutEvidenceError) as exc:
            problem = getattr(exc, "code", getattr(exc, "kind", "provider_recovery_lookup_failed"))
    with transaction.atomic():
        batch = PayoutBatch.objects.select_for_update().get(pk=batch_id)
        if batch.status != snapshot.status or batch.recovered_at or batch.submitted_at != snapshot.submitted_at:
            raise ValueError("Payout changed during review; review the latest state.")
        rows = assert_batch_consistent(batch)
        audit_key = uuid.uuid4().hex
        _operator_log(actor, "PAYOUT_BATCH_RECOVERY_REVIEW", batch, note, reference=batch.reference, outcome=problem or "NO_TRANSFER_CONFIRMED")
        _event(batch, rows, "PAYOUT_RECOVERY_INSPECTED", f"recovery-review:{audit_key}", actor=actor,
               reason=note, code=problem, provider_evidence=sanitized_response(evidence[0]) if evidence else None)
        if problem:
            return "REVIEW_REQUIRED"
        now = timezone.now()
        if batch.status == B.READY:
            batch.status = B.CANCELLED
            batch.completed_at = now
        batch.recovered_at = now
        batch.next_action_at = None
        batch.save(update_fields=["status", "completed_at", "recovered_at", "next_action_at"])
        PayoutAllocation.objects.filter(batch=batch, retired_at__isnull=True).update(retired_at=now)
        _event(batch, rows, "PAYOUT_RECOVERY", "allocations-retired", actor=actor, reason=note)
        from .tasks import accumulate_artisan_payout
        transaction.on_commit(lambda: accumulate_artisan_payout.delay(str(batch.artisan_id)), robust=True)
        return "RECOVERED"


@transaction.atomic
def resume_unsent(batch_id, *, actor, note):
    note = _require_operator(actor, note)
    batch = PayoutBatch.objects.select_for_update().get(pk=batch_id)
    if batch.status != B.READY or batch.submitted_at:
        raise ValueError("Only an unsent payout can resume its preflight.")
    batch.next_action_at = timezone.now()
    batch.preflight_checks = 0
    batch.save(update_fields=["preflight_checks", "next_action_at"])
    _operator_log(actor, "PAYOUT_PREFLIGHT_RESUMED", batch, note)
    _event(batch, _allocations(batch), "PAYOUT_PREFLIGHT_RESUMED", f"preflight-resumed:{uuid.uuid4().hex}", actor=actor, reason=note)
    return "READY"
