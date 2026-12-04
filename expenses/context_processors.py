from .roles import is_employee, is_finance_manager, is_manager, is_superadmin
from .models import Claim
from django.db.models import Count, Q

def role_flags(request):
    """Expose role boolean flags to templates."""
    user = getattr(request, 'user', None)
    return {
        'is_manager_user': is_manager(user),
        'is_finance_manager_user': is_finance_manager(user),
        'is_employee_user': is_employee(user),
        'is_superadmin_user': is_superadmin(user),
    }


def Total_count(request):
    """Expose total count of expenses to templates."""
    user = request.user

    if (user and user.is_authenticated):
        total_count = Claim.objects.filter(user=user).count()
        return {'total_count':total_count}
    return {'total_count':0}


def Approved_count(request):

    user = request.user

    if user and user.is_authenticated:

        approval_count = Claim.objects.filter(user=user,status=Claim.Status.APPROVED).count()

        return {'approval_count':approval_count}
    
    return {'approval_count':0}

def Rejected_count(request):

    user = request.user

    if user and user.is_authenticated:

        rejected_count = Claim.objects.filter(user=request.user,status = Claim.Status.REJECTED).count()

        return {'rejected_count':rejected_count}
    
    return {'rejected_count':0}

def Pending_count(request):

    user =request.user

    if user and user.is_authenticated:

        pending_count = Claim.objects.filter(Q(status=Claim.Status.MANAGER_PENDING) | Q(status=Claim.Status.FINANCE_PENDING),user=user).count() 

        return {'pending_count':pending_count}
    
    return {'pending_count':0}


def pending_review_counts(request):
    """Expose pending review counts for Manager, Finance Manager, and Superadmin navlinks."""
    defaults = {
        'manager_pending_count': 0,
        'finance_pending_count': 0,
        'superadmin_pending_count': 0,
    }
    user = getattr(request, 'user', None)
    if not (user and user.is_authenticated):
        return defaults

    need_manager = is_manager(user)
    need_finance = is_finance_manager(user)
    need_superadmin = is_superadmin(user)
    if not (need_manager or need_finance or need_superadmin):
        return defaults

    counts_by_status = dict(
        Claim.objects.filter(
            status__in=[
                Claim.Status.MANAGER_PENDING,
                Claim.Status.FINANCE_PENDING,
                Claim.Status.SUPERADMIN_PENDING,
            ]
        )
        .order_by()
        .values('status')
        .annotate(total=Count('id'))
        .values_list('status', 'total')
    )
    return {
        'manager_pending_count': counts_by_status.get(Claim.Status.MANAGER_PENDING, 0) if need_manager else 0,
        'finance_pending_count': counts_by_status.get(Claim.Status.FINANCE_PENDING, 0) if need_finance else 0,
        'superadmin_pending_count': counts_by_status.get(Claim.Status.SUPERADMIN_PENDING, 0) if need_superadmin else 0,
    }