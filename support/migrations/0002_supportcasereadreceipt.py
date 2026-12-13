from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("support", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="SupportCaseReadReceipt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("read_at", models.DateTimeField()),
                ("case", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="read_receipts", to="support.supportcase")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="support_case_read_receipts", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=("case", "user"), name="support_case_read_user_uniq")],
                "indexes": [models.Index(fields=["user", "read_at"], name="support_read_user_time_idx")],
            },
        ),
    ]
