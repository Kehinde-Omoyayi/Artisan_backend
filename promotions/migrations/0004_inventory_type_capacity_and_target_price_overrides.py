import uuid
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
from django.db.models import Count, Q


def seed_inventory_type_configs(apps, schema_editor):
    Config = apps.get_model("promotions", "PromotionInventoryTypeConfig")
    Inventory = apps.get_model("promotions", "PromotionInventory")
    for kind in ("INSTITUTION", "AREA", "STATE"):
        existing = (Inventory.objects.filter(promotion_type=kind)
                    .values("capacity").annotate(total=Count("pk"))
                    .order_by("-total", "capacity").first())
        capacity = existing["capacity"] if existing else 20
        Config.objects.get_or_create(promotion_type=kind, defaults={"capacity_per_target": capacity, "is_active": True})


class Migration(migrations.Migration):
    dependencies = [
        ("promotions", "0003_promotion_payment_dispatch_tracking"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("home", "0003_service_category_pricing_id"),
    ]
    operations = [
        migrations.CreateModel(
            name="PromotionInventoryTypeConfig",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("promotion_type", models.CharField(choices=[("INSTITUTION", "Institution Promotion"), ("AREA", "Area Promotion"), ("STATE", "State Promotion"), ("HOMEPAGE", "Homepage Feature")], max_length=20, unique=True)),
                ("capacity_per_target", models.PositiveIntegerField(default=20)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("updated_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="promotion_inventory_configs_updated", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["promotion_type"]},
        ),
        migrations.AddConstraint(
            model_name="promotioninventorytypeconfig",
            constraint=models.CheckConstraint(condition=Q(promotion_type__in=["INSTITUTION", "AREA", "STATE"]), name="promo_inv_type_ck"),
        ),
        migrations.CreateModel(
            name="PromotionTargetPriceOverride",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("promotion_type", models.CharField(choices=[("INSTITUTION", "Institution Promotion"), ("AREA", "Area Promotion"), ("STATE", "State Promotion"), ("HOMEPAGE", "Homepage Feature")], max_length=20)),
                ("target_key", models.CharField(max_length=320, unique=True)),
                ("state_country", models.CharField(blank=True, default="", max_length=100)),
                ("state_name", models.CharField(blank=True, default="", max_length=100)),
                ("price_kobo", models.PositiveBigIntegerField()),
                ("currency", models.CharField(default="NGN", max_length=3)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("area_location", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="promotion_price_overrides", to="home.locations")),
                ("institution", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="promotion_price_overrides", to="home.institution")),
                ("updated_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="promotion_target_prices_updated", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["promotion_type", "target_key"]},
        ),
        migrations.AddConstraint(
            model_name="promotiontargetpriceoverride",
            constraint=models.CheckConstraint(condition=Q(currency="NGN"), name="promo_price_ngn_ck"),
        ),
        migrations.AddConstraint(
            model_name="promotiontargetpriceoverride",
            constraint=models.CheckConstraint(condition=(Q(promotion_type="INSTITUTION", institution__isnull=False, area_location__isnull=True, state_country="", state_name="") | Q(promotion_type="AREA", institution__isnull=True, area_location__isnull=False, state_country="", state_name="") | (Q(promotion_type="STATE", institution__isnull=True, area_location__isnull=True) & ~Q(state_country="") & ~Q(state_name=""))), name="promo_price_target_ck"),
        ),
        migrations.RunPython(seed_inventory_type_configs, migrations.RunPython.noop),
    ]
