from django.db import migrations, models


def backfill_campaign_names(apps, schema_editor):
    Campaign = apps.get_model("manager", "Campaign")
    for campaign in Campaign.objects.filter(name="").iterator():
        campaign.name = campaign.title
        campaign.save(update_fields=["name"])


class Migration(migrations.Migration):
    dependencies = [("manager", "0004_campaign_delivery_processing_states")]
    operations = [
        migrations.AddField(
            model_name="campaign",
            name="name",
            field=models.CharField(blank=True, default="", max_length=140),
        ),
        migrations.RunPython(backfill_campaign_names, migrations.RunPython.noop),
    ]
