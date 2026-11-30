from django.contrib import admin

from .models import Reminder, ReminderRecipient


class ReminderRecipientInline(admin.TabularInline):
    model = ReminderRecipient
    extra = 0
    fields = ("member", "user", "notification", "email_status", "email_log", "emailed_at")
    readonly_fields = fields
    can_delete = False


@admin.register(Reminder)
class ReminderAdmin(admin.ModelAdmin):
    list_display = ("created_at", "project", "task", "kind", "trigger", "audience", "sent_by_user")
    list_filter = ("kind", "trigger", "audience")
    raw_id_fields = ("project", "task", "sent_by", "sent_by_user")
    inlines = [ReminderRecipientInline]
