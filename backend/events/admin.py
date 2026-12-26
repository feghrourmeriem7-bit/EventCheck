from django.contrib import admin

from .models import Event, Reservation, Ticket, TicketCategory


class TicketCategoryInline(admin.TabularInline):
    model = TicketCategory
    extra = 0
    fields = (
        "category_type",
        "total_quota",
        "created_at",
        "updated_at",
    )
    readonly_fields = ("created_at", "updated_at")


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
    inlines = (TicketCategoryInline,)


@admin.register(TicketCategory)
class TicketCategoryAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "event",
        "category_type",
        "total_quota",
        "created_at",
        "updated_at",
    )
    list_filter = ("category_type",)
    search_fields = ("event__title", "event__organizer__email")
    list_select_related = ("event",)


@admin.register(Reservation)
class ReservationAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "student",
        "event",
        "category",
        "status",
        "created_at",
        "cancelled_at",
    )
    list_filter = ("status", "created_at")
    search_fields = ("student__email", "event__title")
    list_select_related = ("student", "event", "category")
    date_hierarchy = "created_at"
    readonly_fields = ("id", "created_at", "updated_at")


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "public_id",
        "reservation",
        "status",
        "created_at",
        "used_at",
    )
    list_filter = ("status", "created_at")
    search_fields = (
        "public_id",
        "reservation__student__email",
        "reservation__event__title",
    )
    list_select_related = ("reservation",)
    date_hierarchy = "created_at"
    readonly_fields = ("id", "public_id", "created_at", "updated_at")
