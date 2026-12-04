import csv
import io
import logging
import math
import re
from decimal import Decimal, InvalidOperation

import openpyxl
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import OperationalError, connection, transaction
from django.db.models import Count, Q, Sum, prefetch_related_objects
from django.db.models.functions import Coalesce
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django_fsm import ConcurrentTransition, can_proceed, has_transition_perm
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from .forms import ClaimForm, LoginForm
from .models import BulkUploadLog, Claim
from .roles import is_finance_manager, is_manager, is_superadmin

logger = logging.getLogger(__name__)


class _BulkDecisionRollback(Exception):
    """Signal an atomic transaction rollback when bulk decision conflicts occur."""


_UPLOAD_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
_BULK_SESSION_KEYS = (
    'bulk_upload_errors',
    'bulk_upload_filename',
    'bulk_upload_back_url',
    'bulk_upload_back_label',
    'bulk_upload_summary',
)


def _is_ajax_request(request):
    """Return True when the request was initiated via XMLHttpRequest."""
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


def _bulk_ajax_response(
    *,
    mode,
    redirect_url,
    primary_url,
    primary_label,
    status_tone,
    title,
    summary_text,
    stats,
    stage='',
    error_url=None,
    error_label=None,
):
    """Build a standardized JSON response payload for the bulk upload result modal."""
    return JsonResponse(
        {
            'ok': True,
            'mode': mode,
            'stage': stage,
            'redirect_url': redirect_url,
            'primary_url': primary_url,
            'primary_label': primary_label,
            'error_url': error_url,
            'error_label': error_label,
            'status_tone': status_tone,
            'title': title,
            'summary_text': summary_text,
            'stats': stats,
        }
    )


def _clear_bulk_upload_session(request):
    """Remove any previous bulk upload errors and summary from the session."""
    for key in _BULK_SESSION_KEYS:
        request.session.pop(key, None)


def _build_progress_key(user_id, upload_id):
    """Return a user-scoped cache key for tracking bulk upload progress."""
    return f'bulk_upload_progress:{user_id}:{upload_id}'


def _set_upload_progress(
    user_id,
    upload_id,
    *,
    phase,
    percent,
    message,
    processed=0,
    total=0,
    valid_count=0,
    error_count=0,
):
    """Store upload progress state in Django's cache when a valid upload_id is given."""
    if not upload_id or not _UPLOAD_ID_RE.match(upload_id):
        return
    cache.set(
        _build_progress_key(user_id, upload_id),
        {
            'phase': phase,
            'percent': max(0, min(100, int(percent))),
            'message': message,
            'processed': processed,
            'total': total,
            'valid_count': valid_count,
            'error_count': error_count,
        },
        timeout=300,
    )


def login_view(request):
    """Render the centered card login view and authenticate users."""
    if request.user.is_authenticated:
        return redirect(settings.LOGIN_REDIRECT_URL)

    next_url = request.POST.get('next') or request.GET.get('next') or ''

    if request.method == 'POST':
        form = LoginForm(request, data=request.POST)
        if form.is_valid():
            login(request, form.get_user())
            if next_url and url_has_allowed_host_and_scheme(
                url=next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                return redirect(next_url)
            return redirect(settings.LOGIN_REDIRECT_URL)
    else:
        form = LoginForm(request)

    return render(
        request,
        'expenses/login.html',
        {'form': form, 'next': next_url},
    )


@require_POST
def logout_view(request):
    """Log out the user via POST and redirect to the login page."""
    logout(request)
    messages.info(request, 'You have been logged out.')
    return redirect(settings.LOGOUT_REDIRECT_URL)


def _apply_claim_search(queryset, search_query, *, include_user=True):
    """Filter a claim queryset by a case-insensitive search string."""
    search_filter = (
        Q(claim_id__icontains=search_query)
        | Q(title__icontains=search_query)
        | Q(claim_types__icontains=search_query)
        | Q(description__icontains=search_query)
        | Q(amount__icontains=search_query)
    )
    matching_statuses = [
        value
        for value, label in Claim.Status.choices
        if search_query.lower() in label.lower()
        or search_query.lower() in value.lower()
    ]
    if matching_statuses:
        search_filter |= Q(status__in=matching_statuses)
    if include_user:
        search_filter |= Q(user__username__icontains=search_query)
    return queryset.filter(search_filter)


def _filter_and_paginate_claims(request, queryset, *, include_user=True, per_page=10):
    """Apply search filtering on claim fields and return pagination context."""
    search_query = request.GET.get('q', '').strip()
    if search_query:
        queryset = _apply_claim_search(
            queryset,
            search_query,
            include_user=include_user,
        )

    paginator = Paginator(queryset, per_page)
    page_obj = paginator.get_page(request.GET.get('page'))
    elided_page_range = paginator.get_elided_page_range(
        page_obj.number,
        on_each_side=1,
        on_ends=1,
    )
    return {
        'page_obj': page_obj,
        'elided_page_range': elided_page_range,
        'search_query': search_query,
    }


@login_required
def dashboard_view(request):
    """Render the main authenticated dashboard with claim and bulk upload summaries."""
    user_claims = Claim.objects.filter(user=request.user)
    pagination_ctx = _filter_and_paginate_claims(
        request,
        user_claims,
        include_user=False,
        per_page=5,
    )
    bulk_logs = BulkUploadLog.objects.filter(user=request.user)
    bulk_upload_stats = bulk_logs.aggregate(
        upload_count=Count('id'),
        claims_uploads=Count(
            'id',
            filter=Q(upload_type=BulkUploadLog.UploadType.CLAIMS),
        ),
        decision_uploads=Count(
            'id',
            filter=Q(upload_type=BulkUploadLog.UploadType.DECISIONS),
        ),
        total_rows=Coalesce(Sum('total_rows'), 0),
        saved_rows=Coalesce(Sum('saved_count'), 0),
        skipped_rows=Coalesce(Sum('skipped_count'), 0),
        error_rows=Coalesce(Sum('error_count'), 0),
    )
    last_bulk_upload = bulk_logs.first()
    context = {
        'total_claims': user_claims.count(),
        'pending_claims': user_claims.filter(
            status__in=[
                Claim.Status.MANAGER_PENDING,
                Claim.Status.FINANCE_PENDING,
                Claim.Status.SUPERADMIN_PENDING,
            ]
        ).count(),
        'approved_claims': user_claims.filter(status=Claim.Status.APPROVED).count(),
        'rejected_claims': user_claims.filter(status=Claim.Status.REJECTED).count(),
        'bulk_upload_stats': bulk_upload_stats,
        'last_bulk_upload': last_bulk_upload,
        **pagination_ctx,
    }
    return render(request, 'expenses/dashboard.html', context)


@login_required
def claim_submit_view(request):
    """Handle expense claim submission and route initial FSM status by role."""
    claim_types = Claim.ClaimTypes.choices

    if request.method == 'POST':
        form = ClaimForm(request.POST)

        claim_id = request.POST.get('claim_id', '').strip()
        title = request.POST.get('title', '').strip()
        claim_type = request.POST.get('claim_types', '').strip()
        amount_raw = request.POST.get('amount', '').strip()
        description = request.POST.get('description', '').strip()

        if not claim_id and 'claim_id' not in form.errors:
            form.add_error('claim_id', 'Claim ID is required.')

        if not title and 'title' not in form.errors:
            form.add_error('title', 'Title is required.')

        if not claim_type:
            if 'claim_types' not in form.errors:
                form.add_error('claim_types', 'Claim type is required.')
        elif (
            claim_type not in Claim.ClaimTypes.values
            and 'claim_types' not in form.errors
        ):
            form.add_error('claim_types', 'Select a valid claim type.')

        if not amount_raw:
            if 'amount' not in form.errors:
                form.add_error('amount', 'Amount is required.')
        else:
            try:
                if Decimal(amount_raw) <= Decimal('0') and 'amount' not in form.errors:
                    form.add_error('amount', 'Amount must be greater than zero.')
            except InvalidOperation:
                if 'amount' not in form.errors:
                    form.add_error('amount', 'Enter a valid amount.')

        if not description and 'description' not in form.errors:
            form.add_error('description', 'Description is required.')

        if form.is_valid():
            claim = form.save(commit=False)
            claim.user = request.user
            if (is_manager(request.user) or is_finance_manager(request.user)) and not is_superadmin(request.user):
                claim.route_to_superadmin()
                messages.success(
                    request,
                    'Expense claim submitted for Superadmin inspection.',
                )
            else:
                messages.success(
                    request,
                    'Expense claim submitted for Manager approval.',
                )
            claim.save()
            return redirect('expenses:dashboard')

        messages.error(request, 'Please fill in all mandatory fields correctly.')
    else:
        form = ClaimForm()

    return render(
        request,
        'expenses/claim_submit.html',
        {'form': form, 'claim_types': claim_types},
    )


def _handle_claim_transition(
    request,
    pk,
    *,
    role_check,
    role_error_message,
    redirect_url_name,
    transition_attr,
    success_message,
    pass_user=True,
    is_rejection=False,
):
    """Validate role, self-approval rules, and FSM state before transitioning a claim."""
    if not role_check(request.user):
        messages.error(request, role_error_message)
        return redirect('expenses:dashboard')

    with transaction.atomic():
        claim = get_object_or_404(Claim.objects.select_for_update(), pk=pk)
        if claim.user == request.user:
            messages.error(request, 'You cannot review or approve your own claim.')
            return redirect(redirect_url_name)

        transition_method = getattr(claim, transition_attr)
        if not can_proceed(transition_method):
            messages.error(request, 'This claim cannot be processed in its current status.')
            return redirect(redirect_url_name)
        if not has_transition_perm(transition_method, request.user):
            messages.error(request, 'You do not have permission for this transition.')
            return redirect(redirect_url_name)

        try:
            if pass_user:
                transition_method(request.user)
            else:
                transition_method()
            claim.save()
        except ConcurrentTransition:
            messages.error(
                request,
                'This claim was updated concurrently by another reviewer. Please try again.',
            )
            return redirect(redirect_url_name)

    if is_rejection:
        messages.warning(request, success_message)
    else:
        messages.success(request, success_message)
    return redirect(redirect_url_name)


@login_required
def manager_pending_list_view(request):
    """Display claims waiting for Manager approval."""
    if not is_manager(request.user):
        messages.error(request, 'Only managers can access Manager Pending claims.')
        return redirect('expenses:dashboard')

    claims = Claim.objects.select_related('user').filter(
        status=Claim.Status.MANAGER_PENDING
    )
    context = _filter_and_paginate_claims(request, claims, include_user=True)
    return render(
        request,
        'expenses/manager_pending_list.html',
        context,
    )


@login_required
@require_POST
def manager_approve_claim_view(request, pk):
    """Approve a manager_pending claim and move it to finance_pending."""
    return _handle_claim_transition(
        request,
        pk,
        role_check=is_manager,
        role_error_message='Only managers can approve Manager Pending claims.',
        redirect_url_name='expenses:manager_pending_list',
        transition_attr='manager_approve',
        success_message='Claim approved by Manager and forwarded to Finance.',
    )


@login_required
@require_POST
def manager_reject_claim_view(request, pk):
    """Reject a manager_pending claim."""
    return _handle_claim_transition(
        request,
        pk,
        role_check=is_manager,
        role_error_message='Only managers can reject Manager Pending claims.',
        redirect_url_name='expenses:manager_pending_list',
        transition_attr='manager_reject',
        success_message='Claim rejected by Manager.',
        pass_user=False,
        is_rejection=True,
    )


@login_required
def finance_pending_list_view(request):
    """Display manager-approved claims waiting for Finance Manager approval."""
    if not is_finance_manager(request.user):
        messages.error(
            request,
            'Only finance managers can access Finance Pending claims.',
        )
        return redirect('expenses:dashboard')

    claims = Claim.objects.select_related('user', 'manager_approval').filter(
        status=Claim.Status.FINANCE_PENDING
    )
    context = _filter_and_paginate_claims(request, claims, include_user=True)
    return render(
        request,
        'expenses/finance_pending_list.html',
        context,
    )


@login_required
@require_POST
def finance_approve_claim_view(request, pk):
    """Approve a finance_pending claim and mark it Approved."""
    return _handle_claim_transition(
        request,
        pk,
        role_check=is_finance_manager,
        role_error_message='Only finance managers can approve Finance Pending claims.',
        redirect_url_name='expenses:finance_pending_list',
        transition_attr='finance_approve',
        success_message='Claim approved by Finance Manager.',
    )


@login_required
@require_POST
def finance_reject_claim_view(request, pk):
    """Reject a finance_pending claim."""
    return _handle_claim_transition(
        request,
        pk,
        role_check=is_finance_manager,
        role_error_message='Only finance managers can reject Finance Pending claims.',
        redirect_url_name='expenses:finance_pending_list',
        transition_attr='finance_reject',
        success_message='Claim rejected by Finance Manager.',
        pass_user=False,
        is_rejection=True,
    )


@login_required
def superadmin_pending_list_view(request):
    """Display claims submitted by managers or finance managers for Superadmin inspection."""
    if not is_superadmin(request.user):
        messages.error(request, 'Only Superadmin can access Superadmin Inspection.')
        return redirect('expenses:dashboard')

    claims = Claim.objects.select_related('user').filter(
        status=Claim.Status.SUPERADMIN_PENDING
    )
    context = _filter_and_paginate_claims(request, claims, include_user=True)
    return render(
        request,
        'expenses/superadmin_pending_list.html',
        context,
    )


@login_required
@require_POST
def superadmin_approve_claim_view(request, pk):
    """Approve a manager or finance manager claim during Superadmin inspection."""
    return _handle_claim_transition(
        request,
        pk,
        role_check=is_superadmin,
        role_error_message='Only Superadmin can approve claims under inspection.',
        redirect_url_name='expenses:superadmin_pending_list',
        transition_attr='superadmin_approve',
        success_message='Claim approved by Superadmin.',
    )


@login_required
@require_POST
def superadmin_reject_claim_view(request, pk):
    """Reject a manager or finance manager claim during Superadmin inspection."""
    return _handle_claim_transition(
        request,
        pk,
        role_check=is_superadmin,
        role_error_message='Only Superadmin can reject claims under inspection.',
        redirect_url_name='expenses:superadmin_pending_list',
        transition_attr='superadmin_reject',
        success_message='Claim rejected by Superadmin.',
        pass_user=False,
        is_rejection=True,
    )


@login_required
def my_claims_view(request):
    """Display all expense claims submitted by the logged-in user."""
    claims = Claim.objects.select_related(
        'manager_approval',
        'finance_approval',
        'superadmin_approval',
    ).filter(user=request.user)
    context = _filter_and_paginate_claims(request, claims, include_user=False)
    return render(
        request,
        'expenses/my_claims.html',
        context,
    )


def _is_reviewer_role(user):
    """Return True if the user is Superadmin, Manager, or Finance Manager."""
    return is_superadmin(user) or is_manager(user) or is_finance_manager(user)


@login_required
def approved_claims_view(request):
    """Display approved claims scoped dynamically to the logged-in reviewer role."""
    if not _is_reviewer_role(request.user):
        messages.error(
            request,
            'Only Superadmin, Manager, or Finance Manager can view Approved Claims.',
        )
        return redirect('expenses:dashboard')

    base_qs = Claim.objects.select_related(
        'user',
        'manager_approval',
        'finance_approval',
        'superadmin_approval',
    )

    if is_superadmin(request.user):
        claims = base_qs.filter(status=Claim.Status.APPROVED)
        role_scope = 'All approved claims across the organization'
    else:
        query = Q()
        if is_manager(request.user):
            query |= Q(manager_approval=request.user) & ~Q(status=Claim.Status.REJECTED)
        if is_finance_manager(request.user):
            query |= Q(finance_approval=request.user, status=Claim.Status.APPROVED)
        claims = base_qs.filter(query).distinct()
        role_scope = 'Claims approved by you'

    context = {
        'role_scope': role_scope,
        **_filter_and_paginate_claims(request, claims, include_user=True),
    }
    return render(
        request,
        'expenses/approved_claims.html',
        context,
    )


def _is_manager_stage_submitter(submitter):
    """Return True if claims from this submitter route through manager_pending."""
    return is_superadmin(submitter) or not (
        is_manager(submitter) or is_finance_manager(submitter)
    )


@login_required
def rejected_claims_view(request):
    """Display rejected claims scoped dynamically to the logged-in reviewer role."""
    if not _is_reviewer_role(request.user):
        messages.error(
            request,
            'Only Superadmin, Manager, or Finance Manager can view Rejected Claims.',
        )
        return redirect('expenses:dashboard')

    rejected_qs = (
        Claim.objects.select_related('user', 'manager_approval')
        .prefetch_related('user__groups')
        .filter(status=Claim.Status.REJECTED)
    )

    if is_superadmin(request.user):
        claims = rejected_qs
        role_scope = 'All rejected claims across the organization'
    else:
        user_is_manager = is_manager(request.user)
        user_is_finance = is_finance_manager(request.user)

        matching_ids = [
            claim.pk
            for claim in rejected_qs
            if (user_is_finance and claim.manager_approval_id is not None)
            or (
                user_is_manager
                and claim.manager_approval_id is None
                and _is_manager_stage_submitter(claim.user)
            )
        ]
        claims = Claim.objects.select_related('user', 'manager_approval').filter(
            pk__in=matching_ids
        )
        role_scope = 'Claims rejected at your review stage'

    context = {
        'role_scope': role_scope,
        **_filter_and_paginate_claims(request, claims, include_user=True),
    }
    return render(
        request,
        'expenses/rejected_claims.html',
        context,
    )


def _add_excel_dropdown(
    sheet,
    *,
    cell_range,
    options,
    prompt_title,
    error_title=None,
):
    """Attach an Excel list DataValidation dropdown to the given cell range."""
    options_list = list(options)
    options_text = ', '.join(options_list)
    dv = DataValidation(
        type='list',
        formula1=f'"{",".join(options_list)}"',
        allow_blank=True,
    )
    dv.promptTitle = prompt_title
    dv.prompt = f'Select one of: {options_text}'
    dv.showInputMessage = True
    dv.showErrorMessage = True
    if error_title:
        dv.errorTitle = error_title
        dv.error = f'Select one of: {options_text}'
    sheet.add_data_validation(dv)
    dv.add(cell_range)
    return dv


@login_required
def download_claim_template_view(request):
    """Generate and download an Excel template with highlighted mandatory columns."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = 'Claims'

    headers = ['claim_id', 'title', 'claim_types', 'amount', 'description']
    mandatory_fill = PatternFill(
        start_color='DC3545',
        end_color='DC3545',
        fill_type='solid',
    )
    mandatory_font = Font(color='FFFFFF', bold=True)

    for col_idx, header in enumerate(headers, start=1):
        cell = sheet.cell(row=1, column=col_idx, value=header)
        cell.fill = mandatory_fill
        cell.font = mandatory_font

    claim_type_choices = Claim.ClaimTypes.values
    sheet.append(['CLM-001', 'Client Lunch', Claim.ClaimTypes.FOOD.value, 45.50, 'Lunch meeting with client'])

    claim_type_col_letter = get_column_letter(headers.index('claim_types') + 1)
    _add_excel_dropdown(
        sheet,
        cell_range=f'{claim_type_col_letter}2:{claim_type_col_letter}1048576',
        options=claim_type_choices,
        prompt_title='Claim Type',
        error_title='Invalid Claim Type',
    )

    sheet.column_dimensions['A'].width = 18
    sheet.column_dimensions['B'].width = 25
    sheet.column_dimensions['C'].width = 20
    sheet.column_dimensions['D'].width = 15
    sheet.column_dimensions['E'].width = 40

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="claim_upload_template.xlsx"'
    workbook.save(response)
    return response


def _read_uploaded_rows(uploaded_file):
    """Read non-empty rows from .xlsx (streaming read_only) or .csv."""
    filename = uploaded_file.name.lower()
    uploaded_file.seek(0)

    if filename.endswith('.csv'):
        text = uploaded_file.read().decode('utf-8-sig')
        row_iter = csv.reader(io.StringIO(text))
        header_row = next(row_iter, None)
        if not header_row:
            return [], []
        headers = [str(col or '').strip().rstrip('*').strip().lower() for col in header_row]
        records = [
            {
                '_row': row_num,
                **dict(zip(headers, ['' if val is None else val for val in row])),
            }
            for row_num, row in enumerate(row_iter, start=2)
            if any(val is not None and str(val).strip() != '' for val in row)
        ]
        return headers, records

    workbook = openpyxl.load_workbook(uploaded_file, read_only=True, data_only=True)
    try:
        row_iter = workbook.active.iter_rows(values_only=True)
        header_row = next(row_iter, None)
        if not header_row:
            return [], []
        headers = [str(col or '').strip().rstrip('*').strip().lower() for col in header_row]
        records = [
            {
                '_row': row_num,
                **dict(zip(headers, ['' if val is None else val for val in row])),
            }
            for row_num, row in enumerate(row_iter, start=2)
            if any(val is not None and str(val).strip() != '' for val in row)
        ]
        return headers, records
    finally:
        workbook.close()


def _clean_cell_text(value):
    """Normalize blank/NaN spreadsheet cell values to trimmed strings."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ''
    return str(value).strip()


@login_required
def bulk_upload_progress_view(request):
    """Return live JSON progress for an in-flight bulk upload."""
    upload_id = request.GET.get('upload_id', '').strip()
    if not upload_id or not _UPLOAD_ID_RE.match(upload_id):
        return JsonResponse({'error': 'Invalid upload_id.'}, status=400)

    progress = cache.get(_build_progress_key(request.user.id, upload_id))
    if not progress:
        progress = {
            'phase': 'pending',
            'percent': 0,
            'message': 'Preparing upload...',
            'processed': 0,
            'total': 0,
            'valid_count': 0,
            'error_count': 0,
        }
    return JsonResponse(progress)


@login_required
def bulk_create_claims_view(request):
    """Bulk upload expense claims, saving valid rows and reporting invalid rows."""
    if request.method == 'POST':
        _clear_bulk_upload_session(request)
        is_ajax = _is_ajax_request(request)
        upload_id = request.POST.get('upload_id', '').strip()

        def _early_error(error_message):
            _set_upload_progress(
                request.user.id,
                upload_id,
                phase='error',
                percent=0,
                message=error_message,
            )
            if is_ajax:
                return JsonResponse(
                    {'ok': False, 'error': error_message},
                    status=400,
                )
            messages.error(request, error_message)
            return render(
                request,
                'expenses/bulk_create_claims.html',
                {'claim_types': Claim.ClaimTypes.values},
            )

        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            return _early_error('Please select an Excel (.xlsx) or CSV (.csv) file.')

        filename = uploaded_file.name.lower()
        if not (filename.endswith('.csv') or filename.endswith('.xlsx')):
            return _early_error('Only .xlsx and .csv files are allowed.')

        _set_upload_progress(
            request.user.id,
            upload_id,
            phase='reading',
            percent=32,
            message='Reading uploaded spreadsheet...',
        )
        try:
            columns, records = _read_uploaded_rows(uploaded_file)
        except Exception as exc:
            return _early_error(f'Could not read the uploaded file: {exc}')

        required_columns = ['claim_id', 'title', 'claim_types', 'amount', 'description']
        missing_columns = [col for col in required_columns if col not in columns]
        if missing_columns:
            return _early_error(
                f"Missing mandatory columns: {', '.join(missing_columns)}"
            )

        if not records:
            return _early_error('The uploaded file contains no claim rows.')

        prefetch_related_objects([request.user], 'groups')
        valid_types = {val.lower(): val for val in Claim.ClaimTypes.values}
        candidate_ids = {
            _clean_cell_text(row.get('claim_id'))
            for row in records
            if _clean_cell_text(row.get('claim_id'))
        }
        existing_claim_ids = set(
            Claim.objects.filter(claim_id__in=candidate_ids).values_list(
                'claim_id',
                flat=True,
            )
        )
        seen_claim_ids = set()
        route_superadmin = (
            is_manager(request.user) or is_finance_manager(request.user)
        ) and not is_superadmin(request.user)

        total_rows = len(records)
        progress_step = max(25, total_rows // 4)
        row_errors = []
        claims_to_create = []

        for idx, row in enumerate(records, start=1):
            excel_row = row['_row']
            claim_id = _clean_cell_text(row.get('claim_id'))
            title = _clean_cell_text(row.get('title'))
            raw_type = _clean_cell_text(row.get('claim_types'))
            raw_amount = _clean_cell_text(row.get('amount'))
            description = _clean_cell_text(row.get('description'))

            errors_for_row = []
            if not claim_id:
                errors_for_row.append('Claim ID is mandatory.')
            elif len(claim_id) > 50:
                errors_for_row.append('Claim ID must be 50 characters or fewer.')
            elif claim_id in seen_claim_ids:
                errors_for_row.append(f'Duplicate claim_id "{claim_id}" in uploaded file.')
            elif claim_id in existing_claim_ids:
                errors_for_row.append(f'Claim ID "{claim_id}" already exists.')
            else:
                seen_claim_ids.add(claim_id)

            if not title:
                errors_for_row.append('Title is mandatory.')

            claim_type = valid_types.get(raw_type.lower())
            if not raw_type:
                errors_for_row.append('Claim type is mandatory.')
            elif not claim_type:
                errors_for_row.append(f'Invalid claim_types "{raw_type}".')

            amount = None
            if not raw_amount:
                errors_for_row.append('Amount is mandatory.')
            else:
                try:
                    amount = Decimal(raw_amount)
                    if not amount.is_finite():
                        errors_for_row.append(f'Invalid amount "{raw_amount}".')
                    elif amount <= Decimal('0'):
                        errors_for_row.append('Amount must be greater than zero.')
                except InvalidOperation:
                    errors_for_row.append(f'Invalid amount "{raw_amount}".')

            if not description:
                errors_for_row.append('Description is mandatory.')

            if errors_for_row:
                row_errors.append(
                    {
                        'row': excel_row,
                        'claim_id': claim_id or '-',
                        'title': title or '-',
                        'claim_types': raw_type or '-',
                        'amount': raw_amount or '-',
                        'description': description or '-',
                        'errors': ' | '.join(errors_for_row),
                    }
                )
            else:
                claim = Claim(
                    claim_id=claim_id,
                    title=title,
                    claim_types=claim_type,
                    user=request.user,
                    amount=amount,
                    description=description,
                )
                if route_superadmin:
                    claim.route_to_superadmin()
                claims_to_create.append(claim)

            if idx == total_rows or (total_rows >= 20 and idx % progress_step == 0):
                _set_upload_progress(
                    request.user.id,
                    upload_id,
                    phase='validating',
                    percent=35 + int((idx / total_rows) * 50),
                    message=f'Validating row {idx} of {total_rows}...',
                    processed=idx,
                    total=total_rows,
                    valid_count=len(claims_to_create),
                    error_count=len(row_errors),
                )

        if claims_to_create:
            _set_upload_progress(
                request.user.id,
                upload_id,
                phase='saving',
                percent=90,
                message=f'Saving {len(claims_to_create)} valid claim(s)...',
                processed=total_rows,
                total=total_rows,
                valid_count=len(claims_to_create),
                error_count=len(row_errors),
            )
            with transaction.atomic():
                Claim.objects.bulk_create(claims_to_create, batch_size=500)

        BulkUploadLog.objects.create(
            user=request.user,
            upload_type=BulkUploadLog.UploadType.CLAIMS,
            filename=uploaded_file.name[:255],
            total_rows=total_rows,
            saved_count=len(claims_to_create),
            skipped_count=0,
            error_count=len(row_errors),
            outcome=(
                BulkUploadLog.Outcome.SUCCESS
                if not row_errors
                else (
                    BulkUploadLog.Outcome.PARTIAL
                    if claims_to_create
                    else BulkUploadLog.Outcome.FAILED
                )
            ),
        )

        if row_errors:
            upload_summary = {
                'mode': 'create',
                'filename': uploaded_file.name,
                'uploaded_by': request.user.get_username(),
                'timestamp': timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S'),
                'total_rows': total_rows,
                'created_count': len(claims_to_create),
                'error_count': len(row_errors),
                'outcome': (
                    'Partially Imported' if claims_to_create else 'No Claims Imported'
                ),
            }
            request.session['bulk_upload_errors'] = row_errors
            request.session['bulk_upload_filename'] = uploaded_file.name
            request.session['bulk_upload_back_url'] = reverse('expenses:bulk_create_claims')
            request.session['bulk_upload_back_label'] = 'Upload Corrected File'
            request.session['bulk_upload_summary'] = upload_summary

            if claims_to_create:
                done_message = (
                    f'{len(claims_to_create)} valid claim(s) saved. '
                    f'{len(row_errors)} row(s) had errors and were not imported.'
                )
                status_tone = 'warning'
                modal_title = 'Bulk Claim Upload Partially Imported'
                if not is_ajax:
                    messages.warning(request, done_message)
            else:
                done_message = (
                    f'No claims were imported. {len(row_errors)} row(s) had validation errors.'
                )
                status_tone = 'danger'
                modal_title = 'Bulk Claim Upload Failed'
                if not is_ajax:
                    messages.error(request, done_message)

            _set_upload_progress(
                request.user.id,
                upload_id,
                phase='done',
                percent=100,
                message=done_message,
                processed=total_rows,
                total=total_rows,
                valid_count=len(claims_to_create),
                error_count=len(row_errors),
            )
            target_url = reverse('expenses:bulk_upload_errors')
            if is_ajax:
                return _bulk_ajax_response(
                    mode='create',
                    redirect_url=target_url,
                    primary_url=(
                        reverse('expenses:my_claims') if claims_to_create else None
                    ),
                    primary_label=(
                        f'View Saved Claims ({len(claims_to_create)})'
                        if claims_to_create
                        else None
                    ),
                    error_url=target_url,
                    error_label=f'View Error Rows ({len(row_errors)})',
                    status_tone=status_tone,
                    title=modal_title,
                    summary_text=done_message,
                    stats={
                        'filename': uploaded_file.name,
                        'total_rows': total_rows,
                        'success_count': len(claims_to_create),
                        'error_count': len(row_errors),
                    },
                )
            return redirect(target_url)

        done_message = f'{len(claims_to_create)} claims uploaded successfully.'
        if not is_ajax:
            messages.success(request, done_message)
        _set_upload_progress(
            request.user.id,
            upload_id,
            phase='done',
            percent=100,
            message=done_message,
            processed=total_rows,
            total=total_rows,
            valid_count=len(claims_to_create),
            error_count=0,
        )
        target_url = reverse('expenses:my_claims')
        if is_ajax:
            return _bulk_ajax_response(
                mode='create',
                redirect_url=target_url,
                primary_url=target_url,
                primary_label='View My Claims',
                status_tone='success',
                title='Bulk Claim Upload Complete',
                summary_text=done_message,
                stats={
                    'filename': uploaded_file.name,
                    'total_rows': total_rows,
                    'success_count': len(claims_to_create),
                    'error_count': 0,
                },
            )
        return redirect(target_url)

    return render(
        request,
        'expenses/bulk_create_claims.html',
        {'claim_types': Claim.ClaimTypes.values},
    )


@login_required
def bulk_upload_errors_view(request):
    """Display paginated row-level validation errors from a bulk upload."""
    row_errors = request.session.get('bulk_upload_errors')
    if not row_errors:
        messages.info(request, 'No bulk upload validation errors to display.')
        return redirect('expenses:bulk_create_claims')

    search_query = request.GET.get('q', '').strip()
    filtered_errors = row_errors
    if search_query:
        q_lower = search_query.lower()
        filtered_errors = [
            item
            for item in row_errors
            if q_lower in str(item['row']).lower()
            or q_lower in item.get('claim_id', '').lower()
            or q_lower in item['title'].lower()
            or q_lower in item['claim_types'].lower()
            or q_lower in item['amount'].lower()
            or q_lower in item['description'].lower()
            or q_lower in item['errors'].lower()
        ]

    paginator = Paginator(filtered_errors, 10)
    page_obj = paginator.get_page(request.GET.get('page'))
    elided_page_range = paginator.get_elided_page_range(
        page_obj.number,
        on_each_side=1,
        on_ends=1,
    )

    return render(
        request,
        'expenses/bulk_upload_errors.html',
        {
            'page_obj': page_obj,
            'elided_page_range': elided_page_range,
            'search_query': search_query,
            'filename': request.session.get('bulk_upload_filename', ''),
            'upload_summary': request.session.get('bulk_upload_summary'),
            'back_url': request.session.get(
                'bulk_upload_back_url',
                reverse('expenses:bulk_create_claims'),
            ),
            'back_label': request.session.get(
                'bulk_upload_back_label',
                'Upload Corrected File',
            ),
        },
    )


def _export_pending_claims_excel(
    request,
    *,
    role_check,
    role_error_message,
    status,
    action_choices,
    filename,
    sheet_title,
    include_manager_approval=False,
):
    """Export actionable pending claims as an Excel file with an actions dropdown."""
    if not role_check(request.user):
        messages.error(request, role_error_message)
        return redirect('expenses:dashboard')

    claims = (
        Claim.objects.select_related('user', 'manager_approval')
        .filter(status=status)
        .exclude(user=request.user)
    )
    search_query = request.GET.get('q', '').strip()
    if search_query:
        claims = _apply_claim_search(claims, search_query, include_user=True)

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = sheet_title

    headers = [
        'claim_id',
        'title',
        'claim_types',
        'submitted_by',
        'amount',
        'description',
    ]
    if include_manager_approval:
        headers.append('manager_approval')
    headers.extend(['current_status', 'submitted_at', 'actions'])

    info_fill = PatternFill(
        start_color='212529',
        end_color='212529',
        fill_type='solid',
    )
    action_fill = PatternFill(
        start_color='0D6EFD',
        end_color='0D6EFD',
        fill_type='solid',
    )
    header_font = Font(color='FFFFFF', bold=True)

    for col_idx, header in enumerate(headers, start=1):
        cell = sheet.cell(row=1, column=col_idx, value=header)
        cell.fill = action_fill if header == 'actions' else info_fill
        cell.font = header_font

    for claim in claims:
        row = [
            claim.claim_id,
            claim.title,
            claim.get_claim_types_display(),
            claim.user.get_username(),
            float(claim.amount),
            claim.description,
        ]
        if include_manager_approval:
            row.append(
                claim.manager_approval.get_username()
                if claim.manager_approval
                else '-'
            )
        row.extend(
            [
                claim.get_status_display(),
                timezone.localtime(claim.created_at).strftime('%Y-%m-%d %H:%M'),
                '',
            ]
        )
        sheet.append(row)

    action_col_idx = len(headers)
    action_col_letter = get_column_letter(action_col_idx)
    max_row = max(sheet.max_row, 2)

    _add_excel_dropdown(
        sheet,
        cell_range=f'{action_col_letter}2:{action_col_letter}{max_row}',
        options=action_choices,
        prompt_title='Decision Action',
    )

    column_widths = {
        'claim_id': 18,
        'title': 26,
        'claim_types': 18,
        'submitted_by': 18,
        'amount': 14,
        'description': 38,
        'manager_approval': 20,
        'current_status': 22,
        'submitted_at': 20,
        'actions': 22,
    }
    for col_idx, header in enumerate(headers, start=1):
        sheet.column_dimensions[get_column_letter(col_idx)].width = column_widths[header]

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    workbook.save(response)
    return response


@login_required
def export_manager_pending_view(request):
    """Export manager_pending claims with Finance Pending / Rejected action choices."""
    return _export_pending_claims_excel(
        request,
        role_check=is_manager,
        role_error_message='Only managers can export Manager Pending claims.',
        status=Claim.Status.MANAGER_PENDING,
        action_choices=['Finance Pending', 'Rejected'],
        filename='manager_pending_claims.xlsx',
        sheet_title='Manager Pending',
    )


@login_required
def export_finance_pending_view(request):
    """Export finance_pending claims with Approved / Rejected action choices."""
    return _export_pending_claims_excel(
        request,
        role_check=is_finance_manager,
        role_error_message='Only finance managers can export Finance Pending claims.',
        status=Claim.Status.FINANCE_PENDING,
        action_choices=['Approved', 'Rejected'],
        filename='finance_pending_claims.xlsx',
        sheet_title='Finance Pending',
        include_manager_approval=True,
    )


@login_required
def export_superadmin_pending_view(request):
    """Export superadmin_pending claims with Approved / Rejected action choices."""
    return _export_pending_claims_excel(
        request,
        role_check=is_superadmin,
        role_error_message='Only Superadmin can export Superadmin Inspection claims.',
        status=Claim.Status.SUPERADMIN_PENDING,
        action_choices=['Approved', 'Rejected'],
        filename='superadmin_pending_claims.xlsx',
        sheet_title='Superadmin Inspection',
    )


def _is_idempotent_decision(claim, decision, user, stage):
    """Return True if the exact decision was already applied at this stage."""
    if stage == 'manager':
        if decision == 'approve':
            return (
                claim.status == Claim.Status.FINANCE_PENDING
                and claim.manager_approval_id == user.id
            )
        return (
            claim.status == Claim.Status.REJECTED
            and claim.manager_approval_id is None
            and _is_manager_stage_submitter(claim.user)
        )

    if stage == 'finance':
        if decision == 'approve':
            return (
                claim.status == Claim.Status.APPROVED
                and claim.finance_approval_id == user.id
            )
        return (
            claim.status == Claim.Status.REJECTED
            and claim.manager_approval_id is not None
        )

    if stage == 'superadmin':
        if decision == 'approve':
            return (
                claim.status == Claim.Status.APPROVED
                and claim.superadmin_approval_id == user.id
            )
        return (
            claim.status == Claim.Status.REJECTED
            and claim.manager_approval_id is None
            and not _is_manager_stage_submitter(claim.user)
        )

    return False


def _handle_bulk_decisions_upload(
    request,
    *,
    stage,
    role_check,
    role_error_message,
    redirect_url_name,
    back_label,
    expected_status,
    approve_values,
    reject_values,
    approve_transition,
    reject_transition,
    approval_field,
):
    """Process bulk decision uploads safely with row locking, idempotency, and bulk_update."""
    is_ajax = _is_ajax_request(request)
    upload_id = request.POST.get('upload_id', '').strip()

    def _early_error(error_message, target_name=redirect_url_name, status=400):
        _set_upload_progress(
            request.user.id,
            upload_id,
            phase='error',
            percent=0,
            message=error_message,
        )
        if is_ajax:
            return JsonResponse({'ok': False, 'error': error_message}, status=status)
        messages.error(request, error_message)
        return redirect(target_name)

    prefetch_related_objects([request.user], 'groups')
    if not role_check(request.user):
        return _early_error(role_error_message, target_name='expenses:dashboard', status=403)

    _clear_bulk_upload_session(request)

    uploaded_file = request.FILES.get('file')
    if not uploaded_file:
        return _early_error('Please select an Excel (.xlsx) or CSV (.csv) file.')

    filename = uploaded_file.name.lower()
    if not (filename.endswith('.csv') or filename.endswith('.xlsx')):
        return _early_error('Only .xlsx and .csv files are allowed.')

    _set_upload_progress(
        request.user.id,
        upload_id,
        phase='reading',
        percent=32,
        message='Reading decision spreadsheet...',
    )
    try:
        columns, records = _read_uploaded_rows(uploaded_file)
    except Exception as exc:
        return _early_error(f'Could not read the uploaded file: {exc}')

    if 'actions' not in columns and 'action' in columns:
        for row in records:
            row['actions'] = row.get('action')
        columns.append('actions')

    required_columns = ['claim_id', 'actions']
    missing_columns = [col for col in required_columns if col not in columns]
    if missing_columns:
        return _early_error(f"Missing required columns: {', '.join(missing_columns)}")

    row_errors = []
    parsed_rows = []
    seen_claim_ids = set()
    total_records = len(records)
    parse_step = max(25, total_records // 4) if total_records else 1

    for idx, row in enumerate(records, start=1):
        excel_row = row['_row']
        raw_action = _clean_cell_text(row.get('actions'))
        if raw_action:
            raw_id = _clean_cell_text(row.get('claim_id'))
            title = _clean_cell_text(row.get('title')) or '-'
            raw_amount = _clean_cell_text(row.get('amount')) or '-'

            row_issues = []
            claim_id = raw_id
            if not claim_id:
                row_issues.append('claim_id is required.')
            elif len(claim_id) > 50:
                row_issues.append('claim_id must be 50 characters or fewer.')
            elif claim_id in seen_claim_ids:
                row_issues.append(
                    f'Duplicate claim_id "{claim_id}" in uploaded file.'
                )
            else:
                seen_claim_ids.add(claim_id)

            action_key = raw_action.lower()
            decision = None
            if action_key in approve_values:
                decision = 'approve'
            elif action_key in reject_values:
                decision = 'reject'
            else:
                allowed_display = ', '.join(sorted(approve_values | reject_values))
                row_issues.append(
                    f'Invalid action "{raw_action}". Allowed: {allowed_display}.'
                )

            if row_issues:
                row_errors.append(
                    {
                        'row': excel_row,
                        'claim_id': claim_id or '-',
                        'title': title,
                        'claim_types': raw_action,
                        'amount': raw_amount,
                        'description': _clean_cell_text(row.get('current_status')) or '-',
                        'errors': ' | '.join(row_issues),
                    }
                )
            else:
                parsed_rows.append(
                    {
                        'row': excel_row,
                        'claim_id': claim_id,
                        'decision': decision,
                        'raw_action': raw_action,
                    }
                )

        if idx == total_records or (total_records >= 20 and idx % parse_step == 0):
            _set_upload_progress(
                request.user.id,
                upload_id,
                phase='parsing',
                percent=35 + int((idx / max(total_records, 1)) * 30),
                message=f'Parsing row {idx} of {total_records}...',
                processed=idx,
                total=total_records,
                valid_count=len(parsed_rows),
                error_count=len(row_errors),
            )

    if not parsed_rows and not row_errors:
        no_action_msg = 'No decisions were selected in the actions column.'
        if not is_ajax:
            messages.info(request, no_action_msg)
        _set_upload_progress(
            request.user.id,
            upload_id,
            phase='done',
            percent=100,
            message=no_action_msg,
        )
        target_url = reverse(redirect_url_name)
        if is_ajax:
            return _bulk_ajax_response(
                mode='decisions',
                stage=stage.title(),
                redirect_url=target_url,
                primary_url=target_url,
                primary_label='Refresh Pending List',
                status_tone='info',
                title='No Decisions Selected',
                summary_text=no_action_msg,
                stats={
                    'filename': uploaded_file.name,
                    'total_rows': 0,
                    'success_count': 0,
                    'approved_count': 0,
                    'rejected_count': 0,
                    'skipped_count': 0,
                    'error_count': 0,
                },
            )
        return redirect(target_url)

    claims_to_update = []
    approved_pks = []
    rejected_pks = []
    approved_target_status = None
    rejected_target_status = None
    approved_count = 0
    rejected_count = 0
    skipped_idempotent = 0
    total_action_rows = len(parsed_rows) + len(row_errors)

    _set_upload_progress(
        request.user.id,
        upload_id,
        phase='saving',
        percent=75,
        message=f'Validating FSM & updating {len(parsed_rows)} claim(s)...',
        processed=total_records,
        total=total_records,
        valid_count=len(parsed_rows),
        error_count=len(row_errors),
    )

    try:
        with transaction.atomic():
            # Fail fast instead of hanging until the Vercel timeout if rows are locked.
            # SET LOCAL is used because Neon's pooler ignores connection-level options.
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '10s'")
            claim_ids = sorted({item['claim_id'] for item in parsed_rows})
            claim_qs = Claim.objects.select_for_update(of=('self',)).filter(
                claim_id__in=claim_ids
            )
            if stage == 'superadmin':
                claim_qs = claim_qs.select_related('user').prefetch_related(
                    'user__groups'
                )
            locked_claims = {claim.claim_id: claim for claim in claim_qs}

            for item in parsed_rows:
                claim = locked_claims.get(item['claim_id'])
                if not claim:
                    row_errors.append(
                        {
                            'row': item['row'],
                            'claim_id': item['claim_id'],
                            'title': '-',
                            'claim_types': item['raw_action'],
                            'amount': '-',
                            'description': '-',
                            'errors': f'Claim "{item["claim_id"]}" does not exist.',
                        }
                    )
                    continue

                if _is_idempotent_decision(claim, item['decision'], request.user, stage):
                    skipped_idempotent += 1
                    continue

                transition_attr = (
                    approve_transition
                    if item['decision'] == 'approve'
                    else reject_transition
                )
                transition_method = getattr(claim, transition_attr)

                if not can_proceed(transition_method):
                    row_errors.append(
                        {
                            'row': item['row'],
                            'claim_id': claim.claim_id,
                            'title': claim.title,
                            'claim_types': item['raw_action'],
                            'amount': str(claim.amount),
                            'description': claim.get_status_display(),
                            'errors': (
                                f'State conflict: claim is currently "{claim.get_status_display()}", '
                                f'expected "{expected_status.label}".'
                            ),
                        }
                    )
                    continue

                if not has_transition_perm(transition_method, request.user):
                    row_errors.append(
                        {
                            'row': item['row'],
                            'claim_id': claim.claim_id,
                            'title': claim.title,
                            'claim_types': item['raw_action'],
                            'amount': str(claim.amount),
                            'description': claim.get_status_display(),
                            'errors': 'Permission denied for this FSM transition.',
                        }
                    )
                    continue

                if item['decision'] == 'approve':
                    transition_method(request.user)
                    approved_count += 1
                    approved_pks.append(claim.pk)
                    approved_target_status = claim.status
                else:
                    transition_method()
                    rejected_count += 1
                    rejected_pks.append(claim.pk)
                    rejected_target_status = claim.status
                claims_to_update.append(claim)

            if row_errors:
                raise _BulkDecisionRollback()

            if approved_pks:
                Claim.objects.filter(pk__in=approved_pks).update(
                    status=approved_target_status,
                    **{f'{approval_field}_id': request.user.pk},
                )
            if rejected_pks:
                Claim.objects.filter(pk__in=rejected_pks).update(
                    status=rejected_target_status,
                )
    except _BulkDecisionRollback:
        pass
    except OperationalError as exc:
        logger.warning(
            'Bulk decision upload lock timeout | stage=%s user=%s error=%s',
            stage,
            request.user.get_username(),
            exc,
        )
        return _early_error(
            'Some of these claims are being updated by another request right now. '
            'Nothing was changed. Please try the upload again in a moment.',
            status=409,
        )

    _set_upload_progress(
        request.user.id,
        upload_id,
        phase='finalizing',
        percent=90,
        message='Finalizing upload summary...',
        processed=total_action_rows,
        total=total_action_rows,
        valid_count=0 if row_errors else len(claims_to_update),
        error_count=len(row_errors),
    )

    upload_summary = {
        'filename': uploaded_file.name,
        'stage': stage.title(),
        'reviewed_by': request.user.get_username(),
        'timestamp': timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S'),
        'total_action_rows': total_action_rows,
        'updated_count': 0 if row_errors else len(claims_to_update),
        'approved_count': 0 if row_errors else approved_count,
        'rejected_count': 0 if row_errors else rejected_count,
        'skipped_count': skipped_idempotent,
        'error_count': len(row_errors),
        'outcome': 'Rolled Back' if row_errors else 'Committed',
    }
    request.session['bulk_upload_summary'] = upload_summary

    BulkUploadLog.objects.create(
        user=request.user,
        upload_type=BulkUploadLog.UploadType.DECISIONS,
        stage=stage,
        filename=uploaded_file.name[:255],
        total_rows=total_action_rows,
        saved_count=upload_summary['updated_count'],
        skipped_count=skipped_idempotent,
        error_count=len(row_errors),
        outcome=(
            BulkUploadLog.Outcome.ROLLED_BACK
            if row_errors
            else BulkUploadLog.Outcome.SUCCESS
        ),
    )

    if row_errors:
        logger.warning(
            'Bulk decision upload ROLLED BACK | stage=%s user=%s file=%s '
            'rows=%s skipped=%s errors=%s details=%s',
            upload_summary['stage'],
            upload_summary['reviewed_by'],
            upload_summary['filename'],
            upload_summary['total_action_rows'],
            upload_summary['skipped_count'],
            upload_summary['error_count'],
            [f"Row {err['row']}: {err['errors']}" for err in row_errors],
        )
        request.session['bulk_upload_errors'] = row_errors
        request.session['bulk_upload_filename'] = uploaded_file.name
        request.session['bulk_upload_back_url'] = reverse(redirect_url_name)
        request.session['bulk_upload_back_label'] = back_label
        done_message = (
            f'Rolled back: {len(row_errors)} row(s) had errors. '
            'No decisions were applied.'
        )
        _set_upload_progress(
            request.user.id,
            upload_id,
            phase='done',
            percent=100,
            message=done_message,
            processed=total_action_rows,
            total=total_action_rows,
            valid_count=0,
            error_count=len(row_errors),
        )
        target_url = reverse('expenses:bulk_upload_errors')
        if is_ajax:
            return _bulk_ajax_response(
                mode='decisions',
                stage=stage.title(),
                redirect_url=target_url,
                primary_url=None,
                primary_label=None,
                error_url=target_url,
                error_label=f'View Error Rows ({len(row_errors)})',
                status_tone='danger',
                title=f'{stage.title()} Bulk Decisions Rolled Back',
                summary_text=done_message,
                stats={
                    'filename': uploaded_file.name,
                    'total_rows': total_action_rows,
                    'success_count': 0,
                    'approved_count': 0,
                    'rejected_count': 0,
                    'skipped_count': skipped_idempotent,
                    'error_count': len(row_errors),
                },
            )
        return redirect(target_url)

    logger.info(
        'Bulk decision upload COMMITTED | stage=%s user=%s file=%s '
        'updated=%s approved=%s rejected=%s skipped=%s',
        upload_summary['stage'],
        upload_summary['reviewed_by'],
        upload_summary['filename'],
        upload_summary['updated_count'],
        upload_summary['approved_count'],
        upload_summary['rejected_count'],
        upload_summary['skipped_count'],
    )

    if claims_to_update:
        summary_parts = [
            f'{len(claims_to_update)} decision(s) applied '
            f'({approved_count} approved, {rejected_count} rejected).'
        ]
    else:
        summary_parts = ['0 new decisions applied.']
    if skipped_idempotent:
        summary_parts.append(f'{skipped_idempotent} already processed (skipped).')
    done_message = ' '.join(summary_parts)
    if not is_ajax:
        messages.success(request, done_message)
    _set_upload_progress(
        request.user.id,
        upload_id,
        phase='done',
        percent=100,
        message=done_message,
        processed=total_action_rows,
        total=total_action_rows,
        valid_count=len(claims_to_update),
        error_count=0,
    )
    target_url = reverse(redirect_url_name)
    if is_ajax:
        return _bulk_ajax_response(
            mode='decisions',
            stage=stage.title(),
            redirect_url=target_url,
            primary_url=target_url,
            primary_label='Refresh Pending List',
            status_tone='success',
            title=f'{stage.title()} Bulk Decisions Complete',
            summary_text=done_message,
            stats={
                'filename': uploaded_file.name,
                'total_rows': total_action_rows,
                'success_count': len(claims_to_update),
                'approved_count': approved_count,
                'rejected_count': rejected_count,
                'skipped_count': skipped_idempotent,
                'error_count': 0,
            },
        )
    return redirect(target_url)


@login_required
@require_POST
def manager_bulk_decisions_view(request):
    """Apply Manager decisions uploaded from Excel/CSV using bulk_update."""
    return _handle_bulk_decisions_upload(
        request,
        stage='manager',
        role_check=is_manager,
        role_error_message='Only managers can upload Manager Pending decisions.',
        redirect_url_name='expenses:manager_pending_list',
        back_label='Back to Manager Pending',
        expected_status=Claim.Status.MANAGER_PENDING,
        approve_values={'finance pending', 'finance_pending', 'approve'},
        reject_values={'rejected', 'reject'},
        approve_transition='manager_approve',
        reject_transition='manager_reject',
        approval_field='manager_approval',
    )


@login_required
@require_POST
def finance_bulk_decisions_view(request):
    """Apply Finance Manager decisions uploaded from Excel/CSV using bulk_update."""
    return _handle_bulk_decisions_upload(
        request,
        stage='finance',
        role_check=is_finance_manager,
        role_error_message='Only finance managers can upload Finance Pending decisions.',
        redirect_url_name='expenses:finance_pending_list',
        back_label='Back to Finance Pending',
        expected_status=Claim.Status.FINANCE_PENDING,
        approve_values={'approved', 'approve'},
        reject_values={'rejected', 'reject'},
        approve_transition='finance_approve',
        reject_transition='finance_reject',
        approval_field='finance_approval',
    )


@login_required
@require_POST
def superadmin_bulk_decisions_view(request):
    """Apply Superadmin inspection decisions uploaded from Excel/CSV using bulk_update."""
    return _handle_bulk_decisions_upload(
        request,
        stage='superadmin',
        role_check=is_superadmin,
        role_error_message='Only Superadmin can upload Superadmin Inspection decisions.',
        redirect_url_name='expenses:superadmin_pending_list',
        back_label='Back to Superadmin Inspection',
        expected_status=Claim.Status.SUPERADMIN_PENDING,
        approve_values={'approved', 'approve'},
        reject_values={'rejected', 'reject'},
        approve_transition='superadmin_approve',
        reject_transition='superadmin_reject',
        approval_field='superadmin_approval',
    )
