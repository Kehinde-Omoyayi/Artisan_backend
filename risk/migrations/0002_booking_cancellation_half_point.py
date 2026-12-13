from datetime import timedelta
from decimal import Decimal

from django.db import migrations, models


def attribute_existing_booking_events(apps, schema_editor):
    """Apply half-points only when legacy audit data identifies the actor.

    The former risk writer deliberately stored every booking event as
    non-attributable. BookingStatusHistory is the independent audit source for
    the cancellation actor. A single cancellation audit row is unambiguous; if
    a booking has been cancelled more than once, only a uniquely closest audit
    row within two minutes of the immutable risk-event timestamp is accepted.
    Otherwise the event remains UNKNOWN and contributes no points.
    """
    Event = apps.get_model("risk", "CustomerCancellationEvent")
    History = apps.get_model("booking", "BookingStatusHistory")
    database = schema_editor.connection.alias
    tolerance = timedelta(minutes=2)

    for event in Event.objects.using(database).all().iterator():
        # Older releases that already persisted the explicit flag are still
        # reliable, even if their status-history row was later removed.
        initiator = "CUSTOMER" if event.customer_attributable else "UNKNOWN"
        histories = list(
            History.objects.using(database)
            .filter(booking_id=event.booking_id, status="CANCELLED")
            .values("changed_by", "created_at")
        )
        if not event.customer_attributable and histories:
            ranked = sorted(
                (
                    abs((row["created_at"] - event.occurred_at).total_seconds()),
                    str(row["changed_by"] or "").upper(),
                )
                for row in histories
            )
            if len(histories) == 1:
                initiator = ranked[0][1]
            elif (
                ranked[0][0] <= tolerance.total_seconds()
                and (len(ranked) == 1 or ranked[0][0] < ranked[1][0])
            ):
                initiator = ranked[0][1]

        if initiator not in {"CUSTOMER", "ARTISAN", "ADMIN", "SYSTEM"}:
            initiator = "UNKNOWN"
        customer_cancelled = initiator == "CUSTOMER"
        event.initiated_by = initiator
        event.points = Decimal("0.50") if customer_cancelled else Decimal("0.00")
        event.customer_attributable = customer_cancelled
        event.save(
            using=database,
            update_fields=["initiated_by", "points", "customer_attributable"],
        )


def reverse_booking_event_attribution(apps, schema_editor):
    """Restore the legacy zero-point representation on migration rollback."""
    Event = apps.get_model("risk", "CustomerCancellationEvent")
    database = schema_editor.connection.alias
    Event.objects.using(database).update(
        initiated_by="UNKNOWN",
        customer_attributable=False,
        points=Decimal("0.00"),
    )


class Migration(migrations.Migration):
    dependencies = [
        ("risk", "0001_initial"),
        ("booking", "0002_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="customercancellationevent",
            name="initiated_by",
            field=models.CharField(
                choices=[
                    ("CUSTOMER", "Customer"),
                    ("ARTISAN", "Artisan"),
                    ("ADMIN", "Administrator"),
                    ("SYSTEM", "Platform/system"),
                    ("UNKNOWN", "Unknown legacy attribution"),
                ],
                default="UNKNOWN",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="customercancellationevent",
            name="points",
            field=models.DecimalField(
                decimal_places=2,
                default=Decimal("0.00"),
                max_digits=4,
            ),
        ),
        migrations.AlterField(
            model_name="customerriskprofile",
            name="event_points",
            field=models.DecimalField(
                decimal_places=2,
                default=Decimal("0.00"),
                max_digits=5,
            ),
        ),
        migrations.AlterField(
            model_name="customerriskprofile",
            name="manual_adjustment_points",
            field=models.DecimalField(
                decimal_places=2,
                default=Decimal("0.00"),
                max_digits=6,
            ),
        ),
        migrations.AlterField(
            model_name="customerriskprofile",
            name="cancellation_points",
            field=models.DecimalField(
                decimal_places=2,
                default=Decimal("0.00"),
                max_digits=4,
            ),
        ),
        migrations.AlterField(
            model_name="customerriskadjustment",
            name="previous_points",
            field=models.DecimalField(decimal_places=2, max_digits=4),
        ),
        migrations.AlterField(
            model_name="customerriskadjustment",
            name="new_points",
            field=models.DecimalField(decimal_places=2, max_digits=4),
        ),
        migrations.AlterField(
            model_name="customerriskadjustment",
            name="delta",
            field=models.DecimalField(decimal_places=2, max_digits=5),
        ),
        migrations.RunPython(
            attribute_existing_booking_events,
            reverse_booking_event_attribution,
        ),
    ]
