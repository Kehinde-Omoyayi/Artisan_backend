from django.db import migrations


def add_review_permissions(apps, schema_editor):
    ManagerRole = apps.get_model("manager", "ManagerRole")
    for slug in ("super-admin", "general-manager", "operations-manager"):
        role = ManagerRole.objects.filter(slug=slug).first()
        if not role:
            continue
        permissions = list(role.permissions or [])
        for code in ("reviews.view", "reviews.manage"):
            if code not in permissions:
                permissions.append(code)
        role.permissions = permissions
        role.save(update_fields=["permissions", "updated_at"])


def remove_review_permissions(apps, schema_editor):
    ManagerRole = apps.get_model("manager", "ManagerRole")
    # Review access may have been deliberately granted later. Reverse migration
    # therefore leaves role permissions intact rather than revoking live access.
    return


class Migration(migrations.Migration):
    dependencies = [("manager", "0001_initial")]
    operations = [migrations.RunPython(add_review_permissions, remove_review_permissions)]
