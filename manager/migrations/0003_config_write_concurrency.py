from django.db import migrations, models


def backfill_expected_versions(apps, schema_editor):
    ConfigChangeRequest = apps.get_model("manager", "ConfigChangeRequest")
    PlatformConfigVersion = apps.get_model("manager", "PlatformConfigVersion")
    alias = schema_editor.connection.alias
    pending = ConfigChangeRequest.objects.using(alias).filter(status="PENDING")
    keys = set(pending.values_list("key", flat=True))
    latest = {}
    for row in PlatformConfigVersion.objects.using(alias).filter(key__in=keys).values("key", "version"):
        latest[row["key"]] = max(latest.get(row["key"], 0), row["version"])
    for request in pending.iterator():
        request.expected_version = latest.get(request.key, 0)
        request.save(update_fields=["expected_version"])


class Migration(migrations.Migration):
    dependencies = [("manager", "0002_review_permissions")]

    operations = [
        migrations.CreateModel(
            name="PlatformConfigLock",
            fields=[
                ("key", models.CharField(max_length=80, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "verbose_name": "Platform configuration lock",
                "verbose_name_plural": "Platform configuration locks",
            },
        ),
        migrations.AddField(
            model_name="configchangerequest",
            name="expected_version",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.RunPython(backfill_expected_versions, migrations.RunPython.noop),
    ]
