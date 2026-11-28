
from django.db import migrations


def repair_offer_commission_columns(apps, schema_editor):
    Offer = apps.get_model("conversations", "Offer")
    connection = schema_editor.connection
    table = Offer._meta.db_table

    with connection.cursor() as cursor:
        tables = connection.introspection.table_names(cursor)

        if table not in tables:
            raise RuntimeError(
                f"Required table {table!r} does not exist."
            )

        existing_columns = {
            column.name
            for column in connection.introspection
            .get_table_description(cursor, table)
        }

    required_fields = (
        "platform_commission_kobo",
        "artisan_net_kobo",
    )

    for field_name in required_fields:
        field = Offer._meta.get_field(field_name)

        if field.column not in existing_columns:
            schema_editor.add_field(Offer, field)
            existing_columns.add(field.column)


class Migration(migrations.Migration):

    dependencies = [
        ("conversations", "0003_repair_offer_commission_rate"),
    ]

    operations = [
        migrations.RunPython(
            repair_offer_commission_columns,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
