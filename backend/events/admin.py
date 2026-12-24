from django.contrib import admin

from .models import Event


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "organizer",
        "start_date",
        "end_date",
        "status",
        "is_outdoor",
    )
    list_filter = ("status", "is_outdoor")
    search_fields = ("title", "location", "city", "organizer__email")
    date_hierarchy = "start_date"
