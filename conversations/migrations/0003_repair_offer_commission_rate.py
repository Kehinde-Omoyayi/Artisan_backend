
from django.db import migrations


def ensure_commission_rate_column(apps, schema_editor):
    Offer = apps.get_model("conversations", "Offer")

    field = Offer._meta.get_field("commission_rate")
    table = Offer._meta.db_table
    column = field.column

    connection = schema_editor.connection

    with connection.cursor() as cursor:
        tables = connection.introspection.table_names(cursor)

        if table not in tables:
            raise RuntimeError(
                f"Expected database table {table!r} does not exist."
            )

        description = (
            connection.introspection.get_table_description(
                cursor, table
            )
        )

        existing_columns = {item.name for item in description}

    if column not in existing_columns:
        schema_editor.add_field(Offer, field)


class Migration(migrations.Migration):

    dependencies = [
        ("conversations", "0002_initial"),
    ]

    operations = [
        migrations.RunPython(
            ensure_commission_rate_column,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
