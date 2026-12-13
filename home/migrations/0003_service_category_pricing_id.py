import uuid

from django.db import migrations, models


def populate_pricing_ids(apps, schema_editor):
    ServiceCategory = apps.get_model("home", "ServiceCategory")
    alias = schema_editor.connection.alias
    for category in ServiceCategory.objects.using(alias).filter(pricing_id__isnull=True).iterator(chunk_size=500):
        ServiceCategory.objects.using(alias).filter(pk=category.pk).update(pricing_id=uuid.uuid4())


class Migration(migrations.Migration):
    dependencies = [("home", "0002_artisanprofile_archive_reason_and_more")]

    operations = [
        migrations.AddField(
            model_name="servicecategory",
            name="pricing_id",
            field=models.UUIDField(null=True, editable=False),
        ),
        migrations.RunPython(populate_pricing_ids, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="servicecategory",
            name="pricing_id",
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
        ),
    ]
