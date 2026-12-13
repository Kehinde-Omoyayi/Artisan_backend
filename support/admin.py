from django.contrib import admin

from core.admin_registry import SafeProjectModelAdmin, register_missing_project_models

from .models import (
    SupportCase,
    SupportCaseEvent,
    SupportFinancialAction,
)


admin.site.register(SupportCase, SafeProjectModelAdmin)
admin.site.register(SupportCaseEvent, SafeProjectModelAdmin)
admin.site.register(SupportFinancialAction, SafeProjectModelAdmin)

register_missing_project_models("support")
