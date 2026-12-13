import uuid

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0001_initial"),
        ("promotions", "0004_inventory_type_capacity_and_target_price_overrides"),
    ]

    operations = [
        migrations.CreateModel(
            name="PaymentReceiptEmail",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("receipt_number", models.CharField(max_length=48, unique=True)),
                ("recipient_email", models.EmailField(blank=True, max_length=254)),
                ("recipient_name", models.CharField(blank=True, max_length=160)),
                ("subject", models.CharField(max_length=255)),
                ("receipt_data", models.JSONField(blank=True, default=dict)),
                ("status", models.CharField(choices=[("PENDING", "Pending"), ("SENDING", "Sending"), ("SENT", "Sent"), ("FAILED", "Failed"), ("SKIPPED", "Skipped")], db_index=True, default="PENDING", max_length=12)),
                ("attempt_count", models.PositiveSmallIntegerField(default=0)),
                ("last_attempt_at", models.DateTimeField(blank=True, null=True)),
                ("next_attempt_at", models.DateTimeField(blank=True, db_index=True, null=True)),
                ("sent_at", models.DateTimeField(blank=True, null=True)),
                ("last_error", models.CharField(blank=True, default="", max_length=240)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("escrow_payment", models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="customer_receipt_email", to="payments.escrowpayment")),
                ("promotion_payment", models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="payer_receipt_email", to="promotions.promotionpayment")),
            ],
            options={"ordering": ["-created_at"]},
        ),
        migrations.AddConstraint(
            model_name="paymentreceiptemail",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(escrow_payment__isnull=False, promotion_payment__isnull=True)
                    | models.Q(escrow_payment__isnull=True, promotion_payment__isnull=False)
                ),
                name="payment_receipt_exactly_one_source",
            ),
        ),
        migrations.AddIndex(
            model_name="paymentreceiptemail",
            index=models.Index(fields=["status", "created_at"], name="payment_receipt_status_idx"),
        ),
    ]
