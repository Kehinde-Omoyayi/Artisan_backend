from django.contrib import admin

from .models import *
from core.admin_registry import SafeProjectModelAdmin, register_missing_project_models

admin.site.register(Booking, SafeProjectModelAdmin)
admin.site.register(BookingStatusHistory, SafeProjectModelAdmin)


# Register all remaining concrete models owned by this application.
register_missing_project_models("booking")
