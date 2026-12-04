from django.db.models import Count, Q

from .models import Claim
from .roles import is_employee, is_finance_manager, is_manager, is_superadmin


def role_flags(request):
    """Expose role boolean flags to templates (group lookup is memoized per user)."""
    user = getattr(request, 'user', None)
    return {
        'is_manager_user': is_manager(user),
        'is_finance_manager_user': is_finance_manager(user),
        'is_employee_user': is_employee(user),
        'is_superadmin_user': is_superadmin(user),
    }


_EMPTY_COUNTS = {
    'total_count': 0,
    'approval_count': 0,
    'rejected_count': 0,
    'pending_count': 0,
    'manager_pending_count': 0,
    'finance_pending_count': 0,
    'superadmin_pending_count': 0,
}


def claim_counts(request):
    """Expose dashboard and sidebar claim counts using a single aggregate query."""
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return dict(_EMPTY_COUNTS)

    mine = Q(user=user)
    counts = Claim.objects.aggregate(
        total_count=Count('pk', filter=mine),
        approval_count=Count('pk', filter=mine & Q(status=Claim.Status.APPROVED)),
        rejected_count=Count('pk', filter=mine & Q(status=Claim.Status.REJECTED)),
        pending_count=Count(
            'pk',
            filter=mine
            & Q(status__in=[Claim.Status.MANAGER_PENDING, Claim.Status.FINANCE_PENDING]),
        ),
        manager_pending_count=Count('pk', filter=Q(status=Claim.Status.MANAGER_PENDING)),
        finance_pending_count=Count('pk', filter=Q(status=Claim.Status.FINANCE_PENDING)),
        superadmin_pending_count=Count('pk', filter=Q(status=Claim.Status.SUPERADMIN_PENDING)),
    )
    if not is_superadmin(user):
        counts['superadmin_pending_count'] = 0
    return counts
