from decimal import Decimal, ROUND_HALF_UP

from django.db import migrations
from django.utils import timezone


def _config(PlatformConfigVersion, alias, at_time, version_rows=None):
    defaults = {
        "fees.customer_fee_mode": "FIXED",
        "fees.customer_fee_kobo": 15_000,
        "fees.customer_fee_percent": "0",
        "fees.min_fee_kobo": 0,
        "fees.max_fee_kobo": 0,
        "fees.commission_rate": "0.1000",
        "fees.category_commission_overrides": {},
    }
    if version_rows is None:
        version_rows = PlatformConfigVersion.objects.using(alias).filter(
            key__in=defaults, effective_from__lte=at_time
        ).exclude(expires_at__lte=at_time).order_by("key", "-effective_from", "-version")
        resolved = {}
        for row in version_rows:
            resolved.setdefault(row.key, row.value)
    else:
        resolved = {}
        for row in version_rows:
            if row["effective_from"] <= at_time and (row["expires_at"] is None or row["expires_at"] > at_time):
                resolved[row["key"]] = row["value"]
    defaults.update(resolved)
    return defaults


def _fee(amount_kobo, config):
    mode = config["fees.customer_fee_mode"]
    fixed = Decimal(str(config["fees.customer_fee_kobo"]))
    percent = Decimal(str(config["fees.customer_fee_percent"]))
    if mode == "PERCENTAGE":
        value = Decimal(amount_kobo) * percent / Decimal("100")
    elif mode == "COMBINED":
        value = fixed + Decimal(amount_kobo) * percent / Decimal("100")
    else:
        value = fixed
    value = int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    value = max(value, int(config["fees.min_fee_kobo"]))
    maximum = int(config["fees.max_fee_kobo"])
    if maximum:
        value = min(value, maximum)
    return max(0, value)


def backfill_accepted_addons(apps, schema_editor):
    alias = schema_editor.connection.alias
    AdditionalOffer = apps.get_model("booking", "BookingAdditionalOffer")
    PlatformConfigVersion = apps.get_model("manager", "PlatformConfigVersion")
    versions = list(PlatformConfigVersion.objects.using(alias).filter(
        key__in=[
            "fees.customer_fee_mode", "fees.customer_fee_kobo", "fees.customer_fee_percent",
            "fees.min_fee_kobo", "fees.max_fee_kobo", "fees.commission_rate",
            "fees.category_commission_overrides",
        ]
    ).order_by("effective_from", "version").values("key", "value", "effective_from", "expires_at"))
    rows = AdditionalOffer.objects.using(alias).filter(status="ACCEPTED").select_related(
        "order__booking__request__category"
    ).iterator(chunk_size=300)
    for offer in rows:
        # updated_at is changed when the accepted add-on offer is recorded.
        config = _config(PlatformConfigVersion, alias, offer.updated_at, versions)
        overrides = config.get("fees.category_commission_overrides") or {}
        amount = int((Decimal(str(offer.amount)) * Decimal("100")).quantize(Decimal("1")))
        legacy_category_id = None
        try:
            category = offer.order.booking.request.category
            category_id = category.pricing_id
            legacy_category_id = category.pk
        except Exception:
            category_id = None
        raw_rate = offer.commission_rate
        if raw_rate is None:
            raw_rate = overrides.get(str(category_id), overrides.get(str(legacy_category_id), config["fees.commission_rate"]))
        rate = Decimal(str(raw_rate))
        commission = offer.platform_commission_kobo
        if commission is None:
            commission = int((Decimal(amount) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        net = offer.artisan_net_kobo
        if net is None:
            net = amount - int(commission)
        fee = offer.customer_fee_kobo
        if fee is None:
            fee = _fee(amount, config)
        updates = {}
        if offer.customer_fee_kobo is None:
            updates["customer_fee_kobo"] = fee
        if offer.commission_rate is None:
            updates["commission_rate"] = rate
        if offer.platform_commission_kobo is None:
            updates["platform_commission_kobo"] = commission
        if offer.artisan_net_kobo is None:
            updates["artisan_net_kobo"] = net
        if updates:
            AdditionalOffer.objects.using(alias).filter(pk=offer.pk).update(**updates)


class Migration(migrations.Migration):
    dependencies = [
        ("booking", "0003_additional_offer_financial_snapshot"),
        ("manager", "0003_config_write_concurrency"),
        ("home", "0003_service_category_pricing_id"),
    ]
    operations = [migrations.RunPython(backfill_accepted_addons, migrations.RunPython.noop)]
