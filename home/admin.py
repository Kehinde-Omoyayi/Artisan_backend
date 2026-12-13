
from urllib.parse import unquote

from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import (
    AdminPasswordChangeForm,
    UserChangeForm,
    UserCreationForm,
)
from django.core.exceptions import ValidationError
from django.http import Http404
from django.utils.html import escape
from django.utils.translation import gettext as _

from core.audit import audit_request_action
from .generic import revoke_all_sessions, suspend_user, unsuspend_user
from .models import *
from core.admin_registry import SafeProjectModelAdmin, register_missing_project_models


@admin.register(CustomerProfile)
class CustomerProfileAdmin(admin.ModelAdmin):
    list_display = ("account_record", "country", "state", "area", "created_at")
    search_fields = ("user__first_name", "user__last_name", "country", "state", "area")
    list_filter = ("country", "state", "gender")
    readonly_fields = ("created_at",)

    @admin.display(description="Account record")
    def account_record(self, obj):
        return f"Customer #{obj.user_id}"

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.register(Service, SafeProjectModelAdmin)
admin.site.register(ServiceCategory, SafeProjectModelAdmin)
admin.site.register(ArtisanService, SafeProjectModelAdmin)


@admin.register(Locations)
class LocationsAdmin(admin.ModelAdmin):
    list_display = ("country", "state", "area")
    list_filter = ("country", "state")
    search_fields = ("country", "state", "area")


@admin.register(ArtisanProfile)
class ArtisanProfileAdmin(admin.ModelAdmin):
    list_display = (
        "business_name",
        "user_id",
        "profile_status",
        "is_archived",
        "archived_at",
        "average_rating",
    )

    list_filter = (
        "profile_status",
        "is_archived",
        "social_media_1_platform",
        "social_media_2_platform",
    )

    search_fields = (
        "business_name",
        "user__first_name",
        "user__last_name",
    )

    actions = ("archive_artisans", "restore_artisans")

    fieldsets = [
        ("Profile", {
            "fields": (
                "user",
                "business_name",
                "bio",
                "years_experience",
                "profile_photo",
                "profile_status",
            )
        }),
        ("Registered location", {
            "fields": ("country", "state", "area")
        }),
        ("Professional links", {
            "fields": (
                "social_media_1_platform",
                "social_media_1_url",
                "social_media_2_platform",
                "social_media_2_url",
                "portfolio_url",
            )
        }),
        ("Marketplace metrics", {
            "fields": (
                "average_rating",
                "completion_rate",
                "cancellation_rate",
                "created_at",
                "updated_at",
            )
        }),
        ("Archive management", {
            "fields": (
                "is_archived",
                "archived_at",
                "archived_by",
                "archive_reason",
            )
        }),
    ]

    readonly_fields = (
        "average_rating",
        "completion_rate",
        "cancellation_rate",
        "created_at",
        "updated_at",
        "is_archived",
        "archived_at",
        "archived_by",
        "archive_reason",
    )

    @admin.action(description="Archive selected artisans")
    def archive_artisans(self, request, queryset):
        archived = 0

        for artisan in queryset:
            if artisan.is_archived:
                continue

            artisan.archive(
                actor=request.user,
                reason="Archived by administrator",
            )

            self.log_change(
                request,
                artisan,
                "Artisan archived. Historical conversations and financial records retained.",
            )

            audit_request_action(
                request=request,
                action="ADMIN_ARTISAN_ARCHIVED",
                resource_type="ArtisanProfile",
                resource_id=str(artisan.pk),
                metadata={"origin": "django_admin"},
            )

            archived += 1

        self.message_user(
            request,
            f"Archived {archived} artisan profile(s).",
            level=messages.SUCCESS,
        )

    @admin.action(description="Restore selected archived artisans")
    def restore_artisans(self, request, queryset):
        restored = 0

        for artisan in queryset:
            if not artisan.is_archived:
                continue

            artisan.restore()

            self.log_change(
                request,
                artisan,
                "Artisan restored from archive.",
            )

            audit_request_action(
                request=request,
                action="ADMIN_ARTISAN_RESTORED",
                resource_type="ArtisanProfile",
                resource_id=str(artisan.pk),
                metadata={"origin": "django_admin"},
            )

            restored += 1

        self.message_user(
            request,
            f"Restored {restored} artisan profile(s).",
            level=messages.SUCCESS,
        )

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Institution)
class InstitutionAdmin(admin.ModelAdmin):
    list_display = ("name", "campus", "abbreviation", "location", "is_active")
    list_filter = ("is_active", "location__country", "location__state")
    search_fields = (
        "name",
        "campus",
        "abbreviation",
        "location__area",
        "location__state",
        "location__country",
    )
    autocomplete_fields = ("location",)


class CustomUserCreationForm(UserCreationForm):
    class Meta:
        model = CustomUser
        fields = ("email", "first_name", "last_name")

    def clean_email(self):
        email = self.cleaned_data["email"].strip().casefold()

        if CustomUser.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(
                "A user with this email already exists."
            )

        return email


class CustomUserChangeForm(UserChangeForm):
    class Meta:
        model = CustomUser
        fields = "__all__"


@admin.register(CustomUser)
class CustomUserAdmin(UserAdmin):
    """Account administration without physical user deletion."""

    form = CustomUserChangeForm
    add_form = CustomUserCreationForm
    change_password_form = AdminPasswordChangeForm

    ordering = ("email",)

    list_display = (
        "email",
        "first_name",
        "last_name",
        "is_active",
        "is_deleted",
        "is_staff",
        "security_status",
    )

    list_filter = (
        "is_active",
        "is_deleted",
        "is_staff",
        "is_superuser",
        "security_status",
    )

    search_fields = ("email", "first_name", "last_name")

    actions = (
        "anonymize_customer_accounts",
        "suspend_users",
        "unsuspend_users",
    )

    filter_horizontal = ("groups", "user_permissions")

    fieldsets = (
        (None, {
            "fields": ("email",)
        }),
        (_("Personal information"), {
            "fields": (
                "first_name",
                "last_name",
                "phone_number",
            )
        }),
        (_("Account state"), {
            "fields": (
                "is_active",
                "security_status",
                "email_verified",
                "password_changed_at",
                "token_version",
                "is_deleted",
                "deleted_at",
                "deleted_by",
                "deletion_reason",
            )
        }),
        (_("Django privilege metadata (read only)"), {
            "fields": (
                "is_staff",
                "is_superuser",
                "groups",
                "user_permissions",
            )
        }),
        (_("Important dates"), {
            "fields": (
                "last_login",
                "created_at",
                "updated_at",
            )
        }),
    )

    add_fieldsets = (
        (None, {
            "classes": ("wide",),
            "fields": (
                "email",
                "first_name",
                "last_name",
                "password1",
                "password2",
            ),
        }),
    )

    readonly_fields = (
        "is_active",
        "security_status",
        "email_verified",
        "password_changed_at",
        "token_version",
        "is_deleted",
        "deleted_at",
        "deleted_by",
        "deletion_reason",
        "is_staff",
        "is_superuser",
        "groups",
        "user_permissions",
        "last_login",
        "created_at",
        "updated_at",
    )

    def has_module_permission(self, request):
        return bool(request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return bool(request.user.is_superuser)

    def has_add_permission(self, request):
        return bool(request.user.is_superuser)

    def has_change_permission(self, request, obj=None):
        return bool(request.user.is_superuser)

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))

        if obj and obj.is_deleted:
            readonly.extend((
                "email",
                "first_name",
                "last_name",
                "phone_number",
            ))

        return tuple(dict.fromkeys(readonly))

    @admin.action(
        description="Anonymise selected customer accounts and revoke sessions"
    )
    def anonymize_customer_accounts(self, request, queryset):
        processed = 0
        skipped = 0

        for user in queryset:
            if user.is_staff or user.is_superuser or user.is_deleted:
                skipped += 1
                continue

            if not CustomerProfile.objects.filter(user_id=user.pk).exists():
                skipped += 1
                continue

            try:
                user.anonymize_customer_account(
                    actor=request.user,
                    reason="Customer account deletion processed by administrator",
                )

                revoke_all_sessions(user)

                self.log_change(
                    request,
                    user,
                    "Customer account anonymised. Historical conversations, risk records and financial records retained.",
                )

                audit_request_action(
                    request=request,
                    action="ADMIN_CUSTOMER_ACCOUNT_ANONYMIZED",
                    resource_type="CustomUser",
                    resource_id=str(user.pk),
                    metadata={"origin": "django_admin"},
                )

                processed += 1

            except ValidationError as exc:
                skipped += 1
                self.message_user(
                    request,
                    f"Could not anonymise account {user.pk}: {exc}",
                    level=messages.WARNING,
                )

        self.message_user(
            request,
            f"Anonymised {processed} customer account(s). "
            f"Skipped {skipped} account(s).",
            level=messages.SUCCESS if processed else messages.WARNING,
        )

    @admin.action(description="Suspend selected accounts and revoke sessions")
    def suspend_users(self, request, queryset):
        changed = 0

        for user in queryset:
            if user.is_superuser or user.is_deleted:
                continue

            suspend_user(user)

            self.log_change(
                request,
                user,
                "Suspended account; revoked marketplace sessions and pending security challenges.",
            )

            audit_request_action(
                request=request,
                action="ADMIN_USER_SUSPENDED",
                resource_type="CustomUser",
                resource_id=str(user.pk),
                metadata={"origin": "django_admin"},
            )

            changed += 1

        self.message_user(
            request,
            f"Suspended {changed} account(s).",
            level=messages.SUCCESS,
        )

    @admin.action(description="Restore suspended accounts and revoke old sessions")
    def unsuspend_users(self, request, queryset):
        changed = 0

        for user in queryset:
            # A deleted account must never be reactivated by this action.
            if user.is_deleted:
                continue

            unsuspend_user(user)

            self.log_change(
                request,
                user,
                "Restored account; revoked old marketplace sessions and pending security challenges.",
            )

            audit_request_action(
                request=request,
                action="ADMIN_USER_RESTORED",
                resource_type="CustomUser",
                resource_id=str(user.pk),
                metadata={"origin": "django_admin"},
            )

            changed += 1

        self.message_user(
            request,
            f"Restored {changed} account(s).",
            level=messages.SUCCESS,
        )

    def user_change_password(self, request, id, form_url=""):
        user = self.get_object(request, unquote(str(id)))
        old_password = user.password if user is not None else None

        if user is None and request.method != "POST":
            raise Http404(
                _("User with primary key %(key)r does not exist.")
                % {"key": escape(id)}
            )

        response = super().user_change_password(request, id, form_url)

        if request.method == "POST" and user is not None:
            user.refresh_from_db()

            if user.password != old_password:
                revoke_all_sessions(user)

                from .generic import _invalidate_staff_challenges

                _invalidate_staff_challenges(user)

                request.session.pop("admin_mfa_authenticated_at", None)
                request.session.pop("admin_mfa_user_id", None)
                request.session.modified = True

                audit_request_action(
                    request=request,
                    action="ADMIN_USER_PASSWORD_CHANGED",
                    resource_type="CustomUser",
                    resource_id=str(user.pk),
                    metadata={"origin": "django_admin"},
                )

        return response


# Register all remaining concrete models owned by this application.
register_missing_project_models("home")
