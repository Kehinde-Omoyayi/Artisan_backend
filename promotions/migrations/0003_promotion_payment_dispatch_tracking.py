from django.db import migrations, models
from django.utils import timezone


def flag_legacy_pending_payments_for_reconciliation(apps, schema_editor):
    PromotionPayment = apps.get_model("promotions", "PromotionPayment")
    PromotionPayment.objects.filter(status="INITIALIZATION_PENDING").update(
        initialization_reconciliation_required=True,
        initialization_dispatch_error=(
            "Legacy payment predates durable Celery dispatch tracking. Reconcile its "
            "original provider reference before attempting another initialization."
        ),
        updated_at=timezone.now(),
    )


def unflag_legacy_pending_payments(apps, schema_editor):
    PromotionPayment = apps.get_model("promotions", "PromotionPayment")
    PromotionPayment.objects.filter(initialization_reconciliation_required=True).update(
        initialization_reconciliation_required=False,
        initialization_dispatch_error="",
        updated_at=timezone.now(),
    )


class Migration(migrations.Migration):
    dependencies = [
        ("promotions", "0002_seed_promotion_plans"),
    ]

    operations = [
        migrations.AddField(
            model_name="promotionpayment",
            name="initialization_task_id",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="promotionpayment",
            name="initialization_dispatch_attempts",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="promotionpayment",
            name="initialization_dispatch_started_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="promotionpayment",
            name="initialization_dispatched_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="promotionpayment",
            name="initialization_dispatch_error",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="promotionpayment",
            name="initialization_reconciliation_required",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="promotionpayment",
            name="initialization_worker_received_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(
            flag_legacy_pending_payments_for_reconciliation,
            unflag_legacy_pending_payments,
        ),
        migrations.AddField(
            model_name="promotionpayment",
            name="initialization_worker_finished_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
