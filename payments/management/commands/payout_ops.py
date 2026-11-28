import json

from django.core.exceptions import ObjectDoesNotExist
from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Count, Sum

from core.models import AuditLog
from home.models import ArtisanProfile, CustomUser
from payments.earnings import summary
from payments.ledger import assert_payment_ledger_consistent
from payments.models import EscrowPayment, EscrowRelease, PayoutBatch
from payments.payout_recovery import _require_operator, inspect_legacy, recover_batch, resume_unsent
from payments.payouts import assert_batch_consistent, reconcile


class Command(BaseCommand):
    help = "Audit payout balances and review individual historical transfers without a manual send/force-paid option."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=("inventory", "balances", "audit", "inspect-legacy", "recover-legacy", "reconcile-batch", "recover-batch", "resume-unsent"))
        parser.add_argument("--id", dest="object_id", help="Release, batch, or artisan UUID (depending on action).")
        parser.add_argument("--actor", help="Email of the active superuser performing a provider review.")
        parser.add_argument("--reason", help="Document the finance/support ticket and reason, without personal bank data.")
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--offset", type=int, default=0)

    def _write(self, obj):
        self.stdout.write(json.dumps(obj, cls=DjangoJSONEncoder, ensure_ascii=False))

    def handle(self, *args, **opts):
        action = opts["action"]
        limit, offset = opts["limit"], opts["offset"]
        if not 1 <= limit <= 1000 or offset < 0:
            raise CommandError("Limit must be 1–1000 and offset nonnegative.")
        if action == "inventory":
            rows = EscrowRelease.objects.filter(status__in=(EscrowRelease.Status.FAILED, EscrowRelease.Status.SUBMITTED))
            self._write({"batches": list(PayoutBatch.objects.values("status").annotate(count=Count("pk"), amount_kobo=Sum("amount_kobo"))),
                         "legacy_count": rows.count(), "next_offset": offset + limit if rows.count() > offset + limit else None,
                         "legacy": list(rows.order_by("requested_at", "pk").values(
                             "id", "payment_id", "payment__booking_id", "payment__addon_order_id", "reference", "provider_transfer_id",
                             "status", "amount_kobo", "legacy_checks", "legacy_recovered_at",
                         )[offset:offset + limit])})
            return
        if action == "audit":
            failures = 0
            batches = PayoutBatch.objects.order_by("pk")[offset:offset + limit]
            for batch in batches.iterator():
                try:
                    assert_batch_consistent(batch)
                except ValueError as exc:
                    failures += 1
                    self._write({"batch": str(batch.pk), "error": str(exc)})
            payments = EscrowPayment.objects.order_by("pk")[offset:offset + limit]
            for payment in payments.iterator():
                try:
                    assert_payment_ledger_consistent(payment)
                except ValueError as exc:
                    failures += 1
                    self._write({"payment": str(payment.pk), "error": str(exc)})
            self._write({"failures": failures, "offset": offset, "max_rows_per_table": limit,
                         "next_offset": offset + limit if max(PayoutBatch.objects.count(), EscrowPayment.objects.count()) > offset + limit else None})
            if failures:
                raise CommandError("Ledger mismatches need finance review.")
            return
        object_id = opts["object_id"]
        if not object_id:
            raise CommandError("Specify --id.")
        try:
            if action == "balances":
                artisan = ArtisanProfile.objects.get(pk=object_id)
                self._write({"artisan": str(artisan.pk), **summary(artisan, limit=min(limit, 50), earnings_offset=offset, payouts_offset=offset)})
                return
            actor = CustomUser.objects.filter(email__iexact=opts["actor"] or "").first()
            note = _require_operator(actor, opts["reason"])
            if action in {"inspect-legacy", "recover-legacy"}:
                result = inspect_legacy(object_id, actor=actor, note=note, recover=action == "recover-legacy")
            elif action == "recover-batch":
                result = recover_batch(object_id, actor=actor, note=note)
            elif action == "resume-unsent":
                result = resume_unsent(object_id, actor=actor, note=note)
            else:
                batch = PayoutBatch.objects.get(pk=object_id)
                AuditLog.objects.create(actor=actor, action="PAYOUT_MANUAL_RECONCILIATION_REQUESTED", resource_type="PayoutBatch",
                                        resource_id=str(batch.pk), metadata={"reason": note, "reference": batch.reference})
                result = reconcile(batch.pk, force=True)
            self._write({"status": result, "id": object_id})
        except (ValueError, ObjectDoesNotExist) as exc:
            raise CommandError(str(exc)) from None
