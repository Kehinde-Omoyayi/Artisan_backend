from django.db import migrations


PLAN_DEFAULTS = {
    "INSTITUTION": "Institution Promotion",
    "AREA": "Area / Locality Promotion",
    "STATE": "State Promotion",
    "HOMEPAGE": "Homepage Feature",
}


def create_missing_plans(apps, schema_editor):
    PromotionPlan = apps.get_model("promotions", "PromotionPlan")
    for promotion_type, name in PLAN_DEFAULTS.items():
        PromotionPlan.objects.get_or_create(
            promotion_type=promotion_type,
            defaults={
                "name": name,
                "is_enabled": False,
                "price_kobo": 0,
                "currency": "NGN",
                "duration_days": 7,
                "refund_policy": "PRO_RATA",
                "terms_text": "",
                "version": 1,
            },
        )


class Migration(migrations.Migration):
    dependencies = [("promotions", "0001_initial")]

    operations = [
        migrations.RunPython(create_missing_plans, migrations.RunPython.noop),
    ]
