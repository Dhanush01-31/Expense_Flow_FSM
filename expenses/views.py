from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.core.exceptions import PermissionDenied
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db import models, transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django_fsm import TransitionNotAllowed, can_proceed, has_transition_perm

from .bulk_upload import (
    generate_pending_reviews_excel,
    generate_sample_template,
    process_bulk_expense_file,
    process_bulk_review_excel,
)
from .forms import (
    BulkReviewUploadForm,
    BulkUploadForm,
    ExpenseForm,
    LoginForm,
    RegistrationForm,
    ReviewForm,
)
from .management.commands.setup_demo import DEMO_USERS
from .models import Expense

User = get_user_model()

ROLE_DISPLAY_META = {
    "L1_Approver": ("Level 1", "Team Lead Review", "bg-primary-subtle text-primary border border-primary-subtle", ""),
    "L2_Approver": ("Level 2", "Dept Manager Review", "bg-primary-subtle text-primary border border-primary-subtle", ""),
    "L3_Approver": ("Level 3", "Director Review", "border", "background: #f3e8ff; color: #9333ea;"),
    "L4_Approver": ("Level 4", "VP / Executive Review", "border", "background: #fce7f3; color: #db2777;"),
    "Finance_Approver": ("Finance", "Final Disbursement Review", "bg-warning-subtle text-warning-emphasis border", ""),
}


def _describe_user_for_login(user, demo_passwords):
    """Build display metadata for a project user shown on the login page."""
    if user.is_superuser:
        badge, desc, badge_class, badge_style = (
            "Superuser",
            "System Administrator",
            "bg-danger-subtle text-danger border border-danger-subtle",
            "",
        )
    else:
        group_names = [g.name for g in user.groups.all()]
        matched = next((ROLE_DISPLAY_META[g] for g in group_names if g in ROLE_DISPLAY_META), None)
        badge, desc, badge_class, badge_style = matched or (
            "Claimant",
            "Submits claims",
            "bg-light text-secondary border",
            "",
        )
    return {
        "username": user.username,
        "badge": badge,
        "description": desc,
        "badge_class": badge_class,
        "badge_style": badge_style,
        "demo_password": demo_passwords.get(user.username),
    }


class ExpenseLoginView(LoginView):
    """Login view that lists existing project accounts for easy demo sign-in."""

    template_name = "registration/login.html"
    authentication_form = LoginForm

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        demo_passwords = {username: password for username, _, password, _ in DEMO_USERS}
        demo_passwords["admin"] = "admin1234"
        users = User.objects.filter(is_active=True).prefetch_related("groups").order_by("id")
        context["project_users"] = [_describe_user_for_login(u, demo_passwords) for u in users]
        return context


def register(request):
    if request.user.is_authenticated:
        return redirect("expense_list")
    form = RegistrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        login(request, user)
        messages.success(request, f"Welcome {user.username}! Your account has been created.")
        return redirect("expense_list")
    return render(request, "registration/register.html", {"form": form})


def quick_switch_user(request, username):
    """Dev helper to easily switch between demo accounts when learning the workflow."""
    if not request.user.is_authenticated and not request.session.get("is_testing", True):
        raise PermissionDenied
    target_user = get_object_or_404(User, username=username)
    login(request, target_user)
    messages.info(request, f"Switched active user to: {target_user.username}")
    return redirect(request.META.get("HTTP_REFERER", "expense_list"))


def get_user_pending_states(user) -> list[str]:
    """Returns the list of Expense states that the user is authorized to approve."""
    if not user.is_authenticated:
        return []
    if user.is_superuser:
        return Expense.ALL_PENDING_STATES

    states = []
    user_groups = set(user.groups.values_list("name", flat=True))
    if "L1_Approver" in user_groups:
        states.append(Expense.State.PENDING_L1)
    if "L2_Approver" in user_groups:
        states.append(Expense.State.PENDING_L2)
    if "L3_Approver" in user_groups:
        states.append(Expense.State.PENDING_L3)
    if "L4_Approver" in user_groups:
        states.append(Expense.State.PENDING_L4)
    if "Finance_Approver" in user_groups:
        states.append(Expense.State.PENDING_FN)
    return states


@login_required
def expense_list(request):
    user = request.user
    my_expenses_qs = Expense.objects.filter(owner=user)

    pending_states = get_user_pending_states(user)
    if user.is_superuser:
        pending_for_me_qs = Expense.objects.filter(state__in=pending_states)
    else:
        # Approvers should not approve their own claims
        pending_for_me_qs = Expense.objects.filter(state__in=pending_states).exclude(owner=user)

    all_expenses_qs = (
        Expense.objects.all()
        if (user.is_staff or user.is_superuser or user.groups.filter(name="Finance_Approver").exists())
        else None
    )

    pending_count = pending_for_me_qs.count()
    my_count = my_expenses_qs.count()
    all_count = all_expenses_qs.count() if all_expenses_qs is not None else 0

    # Determine which tab should be active
    requested_tab = request.GET.get("tab", "").strip().lower()
    valid_tabs = ["pending", "myclaims", "all"]
    if requested_tab in valid_tabs:
        active_tab = requested_tab
    else:
        active_tab = "pending" if pending_count > 0 else "myclaims"

    PAGE_SIZE = 10

    # 1. Paginate Pending Approver Queue
    paginator_pending = Paginator(pending_for_me_qs, PAGE_SIZE)
    page_pending_num = request.GET.get("page_pending", 1)
    try:
        page_pending = paginator_pending.page(page_pending_num)
    except (PageNotAnInteger, EmptyPage):
        page_pending = paginator_pending.page(1)

    # 2. Paginate My Claims
    paginator_my = Paginator(my_expenses_qs, PAGE_SIZE)
    page_my_num = request.GET.get("page_my", 1)
    try:
        page_my = paginator_my.page(page_my_num)
    except (PageNotAnInteger, EmptyPage):
        page_my = paginator_my.page(1)

    # 3. Paginate Organization Master Ledger (if authorized)
    page_all = None
    if all_expenses_qs is not None:
        paginator_all = Paginator(all_expenses_qs, PAGE_SIZE)
        page_all_num = request.GET.get("page_all", 1)
        try:
            page_all = paginator_all.page(page_all_num)
        except (PageNotAnInteger, EmptyPage):
            page_all = paginator_all.page(1)

    demo_accounts = [
        ("emp1", "Employee (Claimant)"),
        ("l1_lead", "L1 Approver (Team Lead)"),
        ("l2_manager", "L2 Approver (Dept Manager)"),
        ("l3_director", "L3 Approver (Director)"),
        ("l4_vp", "L4 Approver (VP)"),
        ("finance_admin", "Finance Approver (Reimbursement)"),
    ]

    approved_count = (
        Expense.objects.filter(state=Expense.State.APPROVED).count()
        if (user.is_staff or user.is_superuser or user.groups.filter(name="Finance_Approver").exists())
        else my_expenses_qs.filter(state=Expense.State.APPROVED).count()
    )

    context = {
        # Tab page objects (iterable like querysets)
        "pending_for_me": page_pending,
        "my_expenses": page_my,
        "all_expenses": page_all,
        "page_pending": page_pending,
        "page_my": page_my,
        "page_all": page_all,
        "pending_count": pending_count,
        "my_count": my_count,
        "all_count": all_count,
        "active_tab": active_tab,
        "approved_count": approved_count,
        "demo_accounts": demo_accounts,
    }
    return render(request, "expenses/list.html", context)


@login_required
def expense_create(request):
    form = ExpenseForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        expense = form.save(commit=False)
        expense.owner = request.user
        expense.save()
        messages.success(request, "Expense draft created successfully.")
        return redirect("expense_detail", pk=expense.pk)
    return render(request, "expenses/form.html", {"form": form, "heading": "New Expense Claim"})


@login_required
def expense_edit(request, pk):
    expense = get_object_or_404(Expense, pk=pk, owner=request.user)
    if expense.state != Expense.State.DRAFT:
        raise PermissionDenied("Only claims in Draft state can be edited.")
    form = ExpenseForm(request.POST or None, instance=expense)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Draft updated.")
        return redirect("expense_detail", pk=expense.pk)
    return render(
        request,
        "expenses/form.html",
        {"form": form, "heading": "Edit Expense Draft", "expense": expense},
    )


@login_required
def expense_detail(request, pk):
    user = request.user
    # Visibility: Owner, Superuser, Staff, or anyone in the approver groups can view
    if user.is_staff or user.is_superuser or user.groups.exists():
        expense = get_object_or_404(Expense, pk=pk)
    else:
        expense = get_object_or_404(Expense, pk=pk, owner=user)
    
    # try:
    #     expense.state = Expense.State.PENDING_L2
    # except TransitionNotAllowed as e:
    #     messages.error(request, f"Error determining expense state: {str(e)}")
    #     return redirect("expense_list")
    
    # Ensure state is an Enum instance
    # Determine available transition actions for the current user
    can_submit = can_proceed(expense.submit) and has_transition_perm(expense.submit, user)

    # Map current state to the corresponding approve method
    approve_method_map = {
        Expense.State.PENDING_L1: (expense.approve_l1, "Approve (L1 -> L2)"),
        Expense.State.PENDING_L2: (expense.approve_l2, "Approve (L2 -> L3)"),
        Expense.State.PENDING_L3: (expense.approve_l3, "Approve (L3 -> L4)"),
        Expense.State.PENDING_L4: (expense.approve_l4, "Approve (L4 -> Finance)"),
        Expense.State.PENDING_FN: (expense.approve_fn, "Final Approval (Finance)"),
    }

    current_approve_info = approve_method_map.get(expense.state)
    can_approve = False
    approve_label = ""
    if current_approve_info:
        method, label = current_approve_info
        can_approve = can_proceed(method) and has_transition_perm(method, user)
        approve_label = label

    can_reject = can_proceed(expense.reject) and has_transition_perm(expense.reject, user)
    can_send_back = can_proceed(expense.send_back) and has_transition_perm(expense.send_back, user)

    logs_qs = expense.logs.select_related("actor").all()
    logs_count = logs_qs.count()

    paginator_logs = Paginator(logs_qs, 10)
    page_logs_num = request.GET.get("page_logs", 1)
    try:
        page_logs = paginator_logs.page(page_logs_num)
    except (PageNotAnInteger, EmptyPage):
        page_logs = paginator_logs.page(1)

    context = {
        "expense": expense,
        "logs": logs_qs,
        "page_logs": page_logs,
        "logs_count": logs_count,
        "review_form": ReviewForm(),
        "can_submit": can_submit,
        "can_approve": can_approve,
        "approve_label": approve_label,
        "can_reject": can_reject,
        "can_send_back": can_send_back,
    }
    return render(request, "expenses/detail.html", context)


@login_required
@require_POST
def expense_action(request, pk, action):
    allowed_actions = {"submit", "approve", "reject", "send_back"}
    if action not in allowed_actions:
        raise PermissionDenied("Invalid action requested.")

    review_form = ReviewForm(request.POST)
    comment = ""
    if review_form.is_valid():
        comment = review_form.cleaned_data.get("comment", "")

    if action in {"reject", "send_back"} and not comment.strip():
        messages.error(request, "A comment is required when rejecting or sending back a claim.")
        return redirect("expense_detail", pk=pk)

    try:
        with transaction.atomic():
            expense = Expense.objects.select_for_update().get(pk=pk)

            if action == "submit":
                if not (can_proceed(expense.submit) and has_transition_perm(expense.submit, request.user)):
                    raise PermissionDenied("You do not have permission to submit this claim.")
                expense.submit(user=request.user)
                msg = "Claim submitted for Level 1 (Team Lead) review."

            elif action == "approve":
                approve_dispatch = {
                    Expense.State.PENDING_L1: (expense.approve_l1, "Level 1 approval completed. Claim forwarded to L2."),
                    Expense.State.PENDING_L2: (expense.approve_l2, "Level 2 approval completed. Claim forwarded to L3."),
                    Expense.State.PENDING_L3: (expense.approve_l3, "Level 3 approval completed. Claim forwarded to L4."),
                    Expense.State.PENDING_L4: (expense.approve_l4, "Level 4 approval completed. Claim forwarded to Finance."),
                    Expense.State.PENDING_FN: (expense.approve_fn, "Finance approval completed! Expense is approved for payment."),
                }
                entry = approve_dispatch.get(expense.state)
                if not entry:
                    raise PermissionDenied("This claim is not in an approvable state.")
                method, success_text = entry
                if not (can_proceed(method) and has_transition_perm(method, request.user)):
                    raise PermissionDenied("You are not authorized to approve at this level.")
                method(user=request.user, comment=comment)
                msg = success_text

            elif action == "reject":
                if not (can_proceed(expense.reject) and has_transition_perm(expense.reject, request.user)):
                    raise PermissionDenied("You are not authorized to reject this claim.")
                expense.reject(user=request.user, comment=comment)
                msg = "Expense claim rejected."

            elif action == "send_back":
                if not (can_proceed(expense.send_back) and has_transition_perm(expense.send_back, request.user)):
                    raise PermissionDenied("You are not authorized to send this claim back.")
                expense.send_back(user=request.user, comment=comment)
                msg = "Expense claim sent back to Draft for revisions."

            expense.save()
            messages.success(request, msg)

    except TransitionNotAllowed:
        messages.error(request, "This transition is not allowed from the current state.")

    return redirect("expense_detail", pk=pk)


@login_required
def bulk_expense_upload(request):
    """Bulk upload expense claims from CSV or Excel."""
    result = None
    form = BulkUploadForm(request.POST or None, request.FILES or None)

    if request.method == "POST" and form.is_valid():
        uploaded_file = form.cleaned_data["file"]
        submit_immediately = form.cleaned_data["submit_immediately"]

        result = process_bulk_expense_file(
            file_obj=uploaded_file,
            user=request.user,
            submit_immediately=submit_immediately,
            atomic=True,
        )

        if result["success"]:
            created_count = len(result["created_expenses"])
            mode_text = (
                "submitted for Level 1 (Team Lead) approval"
                if submit_immediately
                else "saved as Draft"
            )
            messages.success(
                request,
                f"Successfully uploaded and {mode_text} {created_count} expense claim{'' if created_count == 1 else 's'}!",
            )
        else:
            messages.error(
                request,
                result.get("error_message") or "Errors occurred during bulk processing. Please review below.",
            )

    return render(
        request,
        "expenses/bulk_upload.html",
        {"form": form, "result": result},
    )


@login_required
def download_sample_template(request, file_format):
    """Download a ready-to-fill template (CSV or Excel) for bulk claims upload."""
    fmt = "xlsx" if file_format.lower() in ("xlsx", "excel") else "csv"
    is_blank = request.GET.get("blank", "false").lower() in ("true", "1", "yes") or request.GET.get("type") == "blank"
    data, content_type, filename = generate_sample_template(file_format=fmt, blank=is_blank)
    response = HttpResponse(data, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
def download_pending_claims_excel(request):
    """
    Download pending claims for the logged-in approver as an Excel file (.xlsx)
    with an 'Action' column that has an embedded dropdown for [Approved, Rejected, Send Back].
    """
    pending_states = get_user_pending_states(request.user)
    if not pending_states:
        messages.warning(request, "You do not have an approver role assigned to review claims.")
        return redirect("expense_list")

    if request.user.is_superuser:
        pending_claims = Expense.objects.filter(state__in=pending_states)
    else:
        pending_claims = Expense.objects.filter(state__in=pending_states).exclude(owner=request.user)

    if not pending_claims.exists():
        messages.info(request, "You have no pending claims waiting for your approval right now.")
        return redirect("expense_list")

    data, content_type, filename = generate_pending_reviews_excel(pending_claims, request.user)
    response = HttpResponse(data, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
def bulk_review_upload(request):
    """
    Upload an Excel file with completed 'Action' decisions (Approved, Rejected, Send Back)
    and execute batch transitions via django-fsm-2.
    """
    result = None
    form = BulkReviewUploadForm(request.POST or None, request.FILES or None)

    pending_states = get_user_pending_states(request.user)
    pending_count = (
        Expense.objects.filter(state__in=pending_states)
        if request.user.is_superuser
        else Expense.objects.filter(state__in=pending_states).exclude(owner=request.user)
    ).count()

    if request.method == "POST" and form.is_valid():
        uploaded_file = form.cleaned_data["file"]
        result = process_bulk_review_excel(file_obj=uploaded_file, reviewer_user=request.user)

        total_actions = len(result["approved"]) + len(result["rejected"]) + len(result["sent_back"])
        if total_actions > 0:
            messages.success(
                request,
                f"Batch review processed: {len(result['approved'])} approved, "
                f"{len(result['rejected'])} rejected, {len(result['sent_back'])} sent back to Draft.",
            )
        elif result.get("errors"):
            messages.error(request, "Some errors occurred while processing your decisions. See details below.")
        else:
            messages.info(request, "File processed, but no actions were marked (all claims were skipped or blank).")

    return render(
        request,
        "expenses/bulk_review.html",
        {
            "form": form,
            "result": result,
            "pending_count": pending_count,
        },
    )


