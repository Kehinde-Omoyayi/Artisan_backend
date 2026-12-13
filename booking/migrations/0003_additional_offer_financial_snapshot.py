from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("booking", "0002_initial")]
    operations = [
        migrations.AddField(
            model_name="bookingadditionaloffer",
            name="customer_fee_kobo",
            field=models.PositiveBigIntegerField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="bookingadditionaloffer",
            name="commission_rate",
            field=models.DecimalField(blank=True, decimal_places=4, editable=False, max_digits=5, null=True),
        ),
        migrations.AddField(
            model_name="bookingadditionaloffer",
            name="platform_commission_kobo",
            field=models.PositiveBigIntegerField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="bookingadditionaloffer",
            name="artisan_net_kobo",
            field=models.PositiveBigIntegerField(blank=True, editable=False, null=True),
        ),
    ]
