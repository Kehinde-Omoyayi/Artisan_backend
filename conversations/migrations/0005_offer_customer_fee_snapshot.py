from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("conversations", "0004_repair_offer_commission_amounts")]
    operations = [
        migrations.AddField(
            model_name="offer",
            name="customer_fee_kobo",
            field=models.PositiveBigIntegerField(blank=True, editable=False, null=True),
        ),
    ]
