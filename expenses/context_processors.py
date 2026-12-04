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


def pending_manager_count(request):

    user = request.user

    if user and user.is_authenticated:

        manager_pending = Claim.objects.filter(status=Claim.Status.MANAGER_PENDING).count()

        return {'manager_pending':manager_pending}
    
    return {'manager_pending':0}



def pending_finance_count(request):

    user = request.user

    if user and user.is_authenticated:

        finance_pending = Claim.objects.filter(status = Claim.Status.FINANCE_PENDING).count()

        return {'finance_pending':finance_pending}
    
    return {'finance_pending':0}



def pending_superadmin_count(request):

    user = request.user

    if user and user.is_superuser:

        superuser_pending = Claim.objects.filter(status=Claim.Status.SUPERADMIN_PENDING)

        return {'superuser_pending':superuser_pending}
    
    return {'superuser_pending':0}