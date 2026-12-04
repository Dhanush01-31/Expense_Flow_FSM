MANAGER_GROUP_NAMES = {'manager', 'manage'}
FINANCE_MANAGER_GROUP_NAMES = {'finance manager', 'finance'}
EMPLOYEE_GROUP_NAMES = {'employee'}
SUPERADMIN_GROUP_NAMES = {'superadmin', 'super admin'}


def _normalized_group_names(user):
    """Return normalized group names for an authenticated user."""
    if not user or not user.is_authenticated:
        return set()
    # Memoize on the user instance so role checks run one query per request, not one each.
    cached = getattr(user, '_normalized_group_names_cache', None)
    if cached is None:
        cached = {
            group.name.strip().lower().replace('_', ' ').replace('-', ' ')
            for group in user.groups.all()
        }
        user._normalized_group_names_cache = cached
    return cached


def is_manager(user):
    """Return True if the user belongs to the Manager group."""
    return bool(_normalized_group_names(user) & MANAGER_GROUP_NAMES)


def is_finance_manager(user):
    """Return True if the user belongs to the Finance Manager group."""
    return bool(_normalized_group_names(user) & FINANCE_MANAGER_GROUP_NAMES)


def is_employee(user):
    """Return True if the user belongs to the Employee group."""
    return bool(_normalized_group_names(user) & EMPLOYEE_GROUP_NAMES)


def is_superadmin(user):
    """Return True if the user is a superuser or belongs to the Superadmin group."""
    return bool(
        user
        and user.is_authenticated
        and (
            user.is_superuser
            or bool(_normalized_group_names(user) & SUPERADMIN_GROUP_NAMES)
        )
    )
