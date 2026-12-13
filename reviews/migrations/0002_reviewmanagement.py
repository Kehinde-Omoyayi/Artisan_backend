import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("reviews", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ReviewManagement",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("status", models.CharField(choices=[("NEW", "New"), ("REVIEWED", "Reviewed"), ("FOLLOW_UP", "Needs follow-up"), ("IMPROVEMENT_REQUIRED", "Improvement required"), ("RESOLVED", "Resolved")], db_index=True, default="NEW", max_length=24)),
                ("internal_notes", models.TextField(blank=True, default="")),
                ("improvement_suggestion", models.TextField(blank=True, default="")),
                ("reviewed_at", models.DateTimeField(blank=True, null=True)),
                ("follow_up_at", models.DateTimeField(blank=True, null=True)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("assigned_to", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="artisan_review_work_items", to=settings.AUTH_USER_MODEL)),
                ("review", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="management", to="reviews.review")),
                ("reviewed_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="artisan_reviews_reviewed", to=settings.AUTH_USER_MODEL)),
                ("updated_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="artisan_review_work_items_updated", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "ordering": ["status", "-updated_at"],
                "indexes": [
                    models.Index(fields=["status", "-updated_at"], name="review_mgr_status_time_idx"),
                    models.Index(fields=["assigned_to", "status"], name="review_mgr_assignee_idx"),
                    models.Index(fields=["follow_up_at"], name="review_mgr_followup_idx"),
                ],
            },
        ),
    ]
