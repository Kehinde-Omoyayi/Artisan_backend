from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("manager", "0003_config_write_concurrency")]
    operations = [
        migrations.AlterField(
            model_name="campaign",
            name="status",
            field=models.CharField(choices=[("DRAFT", "Draft"), ("PENDING_APPROVAL", "Awaiting approval"), ("SCHEDULED", "Scheduled"), ("QUEUED", "Queued"), ("SENDING", "Sending"), ("DISPATCHING", "Dispatching"), ("COMPLETED", "Completed"), ("COMPLETED_WITH_FAILURES", "Completed with failures"), ("SENT", "Sent (legacy)"), ("CANCELLED", "Cancelled"), ("FAILED", "Failed")], db_index=True, default="DRAFT", max_length=30),
        ),
        migrations.AlterField(
            model_name="campaigndelivery",
            name="status",
            field=models.CharField(choices=[("QUEUED", "Queued"), ("DISPATCHED", "Queued for delivery"), ("SENDING", "Sending"), ("SENT", "Sent"), ("DELIVERED", "Delivered"), ("FAILED", "Failed"), ("SKIPPED", "Skipped (consent or suppression)")], db_index=True, default="QUEUED", max_length=10),
        ),
    ]
