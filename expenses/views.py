import csv
import io
import math
from decimal import Decimal, InvalidOperation

import openpyxl
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django_fsm import can_proceed
from openpyxl.styles import Font, PatternFill

from .forms import ClaimForm, LoginForm
from .models import Claim
from .roles import is_finance_manager, is_manager, is_superadmin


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


def _filter_and_paginate_claims(request, queryset, *, include_user=True, per_page=10):
    """Apply search filtering on claim fields and return pagination context."""
    search_query = request.GET.get('q', '').strip()
    if search_query:
        search_filter = (
            Q(title__icontains=search_query)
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
        queryset = queryset.filter(search_filter)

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
    """Render the main authenticated dashboard with the user's claim summary."""
    user_claims = Claim.objects.filter(user=request.user)
    pagination_ctx = _filter_and_paginate_claims(
        request,
        user_claims,
        include_user=False,
        per_page=5,
    )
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
        **pagination_ctx,
    }
    return render(request, 'expenses/dashboard.html', context)


@login_required
def claim_submit_view(request):
    """Handle expense claim submission and route initial FSM status by role."""
    claim_types = Claim.ClaimTypes.choices

    if request.method == 'POST':
        form = ClaimForm(request.POST)

        title = request.POST.get('title', '').strip()
        claim_type = request.POST.get('claim_types', '').strip()
        amount_raw = request.POST.get('amount', '').strip()
        description = request.POST.get('description', '').strip()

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

    claim = get_object_or_404(Claim, pk=pk)
    if claim.user == request.user:
        messages.error(request, 'You cannot review or approve your own claim.')
        return redirect(redirect_url_name)

    transition_method = getattr(claim, transition_attr)
    if not can_proceed(transition_method):
        messages.error(request, 'This claim cannot be processed in its current status.')
        return redirect(redirect_url_name)

    if pass_user:
        transition_method(request.user)
    else:
        transition_method()
    claim.save()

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


@login_required
def download_claim_template_view(request):
    """Generate and download an Excel template with highlighted mandatory columns."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = 'Claims'

    headers = ['title', 'claim_types', 'amount', 'description']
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

    sheet.append(['Client Lunch', 'Food', 45.50, 'Lunch meeting with client'])

    sheet.column_dimensions['A'].width = 25
    sheet.column_dimensions['B'].width = 20
    sheet.column_dimensions['C'].width = 15
    sheet.column_dimensions['D'].width = 40

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="claim_upload_template.xlsx"'
    workbook.save(response)
    return response


def _read_uploaded_rows(uploaded_file):
    """Read rows from .xlsx or .csv using pandas+openpyxl with openpyxl/csv fallback."""
    filename = uploaded_file.name.lower()
    uploaded_file.seek(0)
    try:
        import pandas as pd

        if filename.endswith('.csv'):
            df = pd.read_csv(uploaded_file)
        else:
            df = pd.read_excel(uploaded_file, engine='openpyxl')
        df.columns = [str(col).strip().rstrip('*').strip().lower() for col in df.columns]
        df = df.dropna(how='all')
        records = [
            {'_row': int(idx) + 2, **row}
            for idx, row in df.iterrows()
        ]
        return list(df.columns), records
    except (ImportError, AttributeError):
        uploaded_file.seek(0)
        if filename.endswith('.csv'):
            text = uploaded_file.read().decode('utf-8-sig')
            rows = list(csv.reader(io.StringIO(text)))
        else:
            workbook = openpyxl.load_workbook(uploaded_file, data_only=True)
            rows = list(workbook.active.iter_rows(values_only=True))

        if not rows:
            return [], []
        headers = [str(col or '').strip().rstrip('*').strip().lower() for col in rows[0]]
        records = [
            {
                '_row': row_num,
                **dict(zip(headers, ['' if val is None else val for val in row])),
            }
            for row_num, row in enumerate(rows[1:], start=2)
            if any(val is not None and str(val).strip() != '' for val in row)
        ]
        return headers, records


def _clean_cell_text(value):
    """Normalize blank/NaN spreadsheet cell values to trimmed strings."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ''
    return str(value).strip()


@login_required
def bulk_create_claims_view(request):
    """Bulk upload expense claims from an Excel (.xlsx) or CSV (.csv) file."""
    if request.method == 'POST':
        request.session.pop('bulk_upload_errors', None)
        request.session.pop('bulk_upload_filename', None)

        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            messages.error(request, 'Please select an Excel (.xlsx) or CSV (.csv) file.')
            return render(
                request,
                'expenses/bulk_create_claims.html',
                {'claim_types': Claim.ClaimTypes.values},
            )

        filename = uploaded_file.name.lower()
        if not (filename.endswith('.csv') or filename.endswith('.xlsx')):
            messages.error(request, 'Only .xlsx and .csv files are allowed.')
            return render(
                request,
                'expenses/bulk_create_claims.html',
                {'claim_types': Claim.ClaimTypes.values},
            )

        try:
            columns, records = _read_uploaded_rows(uploaded_file)
        except Exception as exc:
            messages.error(request, f'Could not read the uploaded file: {exc}')
            return render(
                request,
                'expenses/bulk_create_claims.html',
                {'claim_types': Claim.ClaimTypes.values},
            )

        required_columns = ['title', 'claim_types', 'amount', 'description']
        missing_columns = [col for col in required_columns if col not in columns]
        if missing_columns:
            messages.error(
                request,
                f"Missing mandatory columns: {', '.join(missing_columns)}",
            )
            return render(
                request,
                'expenses/bulk_create_claims.html',
                {'claim_types': Claim.ClaimTypes.values},
            )

        if not records:
            messages.error(request, 'The uploaded file contains no claim rows.')
            return render(
                request,
                'expenses/bulk_create_claims.html',
                {'claim_types': Claim.ClaimTypes.values},
            )

        valid_types = {val.lower(): val for val in Claim.ClaimTypes.values}
        route_superadmin = (
            is_manager(request.user) or is_finance_manager(request.user)
        ) and not is_superadmin(request.user)

        row_errors = []
        claims_to_create = []
        for row in records:
            excel_row = row['_row']
            title = _clean_cell_text(row.get('title'))
            raw_type = _clean_cell_text(row.get('claim_types'))
            raw_amount = _clean_cell_text(row.get('amount'))
            description = _clean_cell_text(row.get('description'))

            errors_for_row = []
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
                    if amount <= Decimal('0'):
                        errors_for_row.append('Amount must be greater than zero.')
                except InvalidOperation:
                    errors_for_row.append(f'Invalid amount "{raw_amount}".')

            if not description:
                errors_for_row.append('Description is mandatory.')

            if errors_for_row:
                row_errors.append(
                    {
                        'row': excel_row,
                        'title': title or '-',
                        'claim_types': raw_type or '-',
                        'amount': raw_amount or '-',
                        'description': description or '-',
                        'errors': ' | '.join(errors_for_row),
                    }
                )
                continue

            claim = Claim(
                title=title,
                claim_types=claim_type,
                user=request.user,
                amount=amount,
                description=description,
            )
            if route_superadmin:
                claim.route_to_superadmin()
            claims_to_create.append(claim)

        if row_errors:
            request.session['bulk_upload_errors'] = row_errors
            request.session['bulk_upload_filename'] = uploaded_file.name
            return redirect('expenses:bulk_upload_errors')

        Claim.objects.bulk_create(claims_to_create, batch_size=500)
        messages.success(
            request,
            f'{len(claims_to_create)} claims uploaded successfully.',
        )
        return redirect('expenses:my_claims')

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
        },
    )
