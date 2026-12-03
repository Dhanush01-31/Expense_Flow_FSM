from django.contrib import admin

from .models import Expense, ExpenseApprovalLog


class ExpenseApprovalLogInLine(admin.TabularInline):
    model = ExpenseApprovalLog
    extra = 0
    can_delete = False
    readonly_fields = ("actor", "action", "from_state", "to_state", "comment", "created_at")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = ("title", "owner", "amount", "category", "expense_date", "state", "created_at")
    list_filter = ("state", "category", "expense_date")
    search_fields = ("title", "owner__username", "owner__email")
    readonly_fields = ("state", "created_at", "updated_at")
    inlines = [ExpenseApprovalLogInLine]


@admin.register(ExpenseApprovalLog)
class ExpenseApprovalLogAdmin(admin.ModelAdmin):
    list_display = ("expense", "actor", "action", "from_state", "to_state", "created_at")
    list_filter = ("action", "created_at")
    search_fields = ("expense__title", "actor__username", "comment")
    readonly_fields = ("expense", "actor", "action", "from_state", "to_state", "comment", "created_at")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
