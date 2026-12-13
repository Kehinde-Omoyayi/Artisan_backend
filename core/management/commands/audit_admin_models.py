"""List project-owned Django models and report Admin registration completeness."""
import json

from django.apps import apps
from django.contrib import admin
from django.core.management.base import BaseCommand, CommandError

from core.admin_registry import PROJECT_APP_LABELS, READ_ONLY_MODELS, discover_project_models


class Command(BaseCommand):
    help = "Audit every project-owned model against the active Django Admin registry."

    def add_arguments(self, parser):
        parser.add_argument("--format", choices=("text", "json"), default="text")
        parser.add_argument("--strict", action="store_true", help="Exit with an error if any registration is missing.")

    def handle(self, *args, **options):
        inventory = discover_project_models()
        missing = [row for row in inventory if not row["registered"]]
        app_summaries = []
        auto_created = []
        for label in PROJECT_APP_LABELS:
            config = apps.get_app_config(label)
            owned = [row for row in inventory if row["app_label"] == label]
            intermediary = [
                model._meta.label
                for model in config.get_models(include_auto_created=True, include_swapped=False)
                if model._meta.auto_created
            ]
            auto_created.extend(intermediary)
            app_summaries.append({
                "app": label,
                "model_count": len(owned),
                "registered_count": sum(row["registered"] for row in owned),
                "missing_count": sum(not row["registered"] for row in owned),
                "models": [row["model"] for row in owned],
                "auto_created_intermediaries_excluded": intermediary,
            })

        payload = {
            "project_apps_inspected": len(PROJECT_APP_LABELS),
            "custom_models_discovered": len(inventory),
            "registered_models": len(inventory) - len(missing),
            "missing_models": len(missing),
            "read_only_models": [f"{app}.{name}" for app, name in sorted(READ_ONLY_MODELS)],
            "auto_created_intermediary_models_excluded": sorted(auto_created),
            "third_party_apps_excluded": [
                "django.contrib.*", "rest_framework", "drf_spectacular", "django_filters",
                "rest_framework_simplejwt.token_blacklist",
            ],
            "applications": app_summaries,
            "missing": [f"{row['app_label']}.{row['model']}" for row in missing],
        }

        if options["format"] == "json":
            self.stdout.write(json.dumps(payload, indent=2, sort_keys=True))
        else:
            self.stdout.write(f"Project applications inspected: {payload['project_apps_inspected']}")
            self.stdout.write(f"Custom models discovered: {payload['custom_models_discovered']}")
            self.stdout.write(f"Registered: {payload['registered_models']} | Missing: {payload['missing_models']}")
            for app_info in app_summaries:
                self.stdout.write(
                    f"\n{app_info['app']}: {app_info['registered_count']}/{app_info['model_count']} registered"
                )
                for name in app_info["models"]:
                    state = "REGISTERED" if next(
                        row["registered"] for row in inventory
                        if row["app_label"] == app_info["app"] and row["model"] == name
                    ) else "MISSING"
                    self.stdout.write(f"  {state}: {name}")
            if auto_created:
                self.stdout.write("\nAuto-created M2M intermediary tables intentionally excluded:")
                for name in sorted(auto_created):
                    self.stdout.write(f"  EXCLUDED: {name}")
            self.stdout.write("\nThird-party applications are outside the project-model registration scope.")
        if options["strict"] and missing:
            raise CommandError(f"{len(missing)} project models are missing from Django Admin.")
