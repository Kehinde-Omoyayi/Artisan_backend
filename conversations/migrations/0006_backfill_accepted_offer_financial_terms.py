from decimal import Decimal, ROUND_HALF_UP

from django.db import migrations
from django.utils import timezone


def _current_values(PlatformConfigVersion, alias, at_time, version_rows=None):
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


def _customer_fee(amount_kobo, config):
    mode = config["fees.customer_fee_mode"]
    fixed = Decimal(str(config["fees.customer_fee_kobo"]))
    percent = Decimal(str(config["fees.customer_fee_percent"]))
    if mode == "PERCENTAGE":
        fee = Decimal(amount_kobo) * percent / Decimal("100")
    elif mode == "COMBINED":
        fee = fixed + Decimal(amount_kobo) * percent / Decimal("100")
    else:
        fee = fixed
    fee = int(fee.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    fee = max(fee, int(config["fees.min_fee_kobo"]))
    maximum = int(config["fees.max_fee_kobo"])
    if maximum:
        fee = min(fee, maximum)
    return max(0, fee)


def backfill_accepted_offer_snapshots(apps, schema_editor):
    alias = schema_editor.connection.alias
    Offer = apps.get_model("conversations", "Offer")
    PlatformConfigVersion = apps.get_model("manager", "PlatformConfigVersion")
    versions = list(PlatformConfigVersion.objects.using(alias).filter(
        key__in=[
            "fees.customer_fee_mode", "fees.customer_fee_kobo", "fees.customer_fee_percent",
            "fees.min_fee_kobo", "fees.max_fee_kobo", "fees.commission_rate",
            "fees.category_commission_overrides",
        ]
    ).order_by("effective_from", "version").values("key", "value", "effective_from", "expires_at"))
    rows = Offer.objects.using(alias).filter(status="ACCEPTED").select_related(
        "conversation__service_request__category"
    ).iterator(chunk_size=300)
    for offer in rows:
        # Offer.updated_at is written when the customer accepts it. Resolve the
        # manager configuration that was active then, not the value at migration time.
        config = _current_values(PlatformConfigVersion, alias, offer.updated_at, versions)
        overrides = config.get("fees.category_commission_overrides") or {}
        amount_kobo = int((Decimal(str(offer.total_amount)) * Decimal("100")).quantize(Decimal("1")))
        legacy_category_id = None
        try:
            category = offer.conversation.service_request.category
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
            commission = int((Decimal(amount_kobo) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        net = offer.artisan_net_kobo
        if net is None:
            net = amount_kobo - int(commission)
        fee = offer.customer_fee_kobo
        if fee is None:
            fee = _customer_fee(amount_kobo, config)
        updates = {}
        if offer.commission_rate is None:
            updates["commission_rate"] = rate
        if offer.platform_commission_kobo is None:
            updates["platform_commission_kobo"] = commission
        if offer.artisan_net_kobo is None:
            updates["artisan_net_kobo"] = net
        if offer.customer_fee_kobo is None:
            updates["customer_fee_kobo"] = fee
        if updates:
            Offer.objects.using(alias).filter(pk=offer.pk).update(**updates)


class Migration(migrations.Migration):
    dependencies = [
        ("conversations", "0005_offer_customer_fee_snapshot"),
        ("manager", "0003_config_write_concurrency"),
        ("home", "0003_service_category_pricing_id"),
    ]
    operations = [migrations.RunPython(backfill_accepted_offer_snapshots, migrations.RunPython.noop)]
