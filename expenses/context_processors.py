from .roles import is_employee, is_finance_manager, is_manager, is_superadmin


def role_flags(request):
    """Expose role boolean flags to templates."""
    user = getattr(request, 'user', None)
    return {
        'is_manager_user': is_manager(user),
        'is_finance_manager_user': is_finance_manager(user),
        'is_employee_user': is_employee(user),
        'is_superadmin_user': is_superadmin(user),
    }
