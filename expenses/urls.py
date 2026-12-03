from django.urls import path

from . import views

app_name = 'expenses'

urlpatterns = [
    path('', views.dashboard_view, name='dashboard'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('claim-submit/', views.claim_submit_view, name='claim_submit'),
    path('bulk-create/', views.bulk_create_claims_view, name='bulk_create_claims'),
    path(
        'bulk-upload/progress/',
        views.bulk_upload_progress_view,
        name='bulk_upload_progress',
    ),
    path(
        'bulk-create/errors/',
        views.bulk_upload_errors_view,
        name='bulk_upload_errors',
    ),
    path(
        'bulk-create/download-template/',
        views.download_claim_template_view,
        name='download_claim_template',
    ),
    path('my-claims/', views.my_claims_view, name='my_claims'),
    path('approved-claims/', views.approved_claims_view, name='approved_claims'),
    path('rejected-claims/', views.rejected_claims_view, name='rejected_claims'),
    path(
        'manager-pending/',
        views.manager_pending_list_view,
        name='manager_pending_list',
    ),
    path(
        'manager-pending/export/',
        views.export_manager_pending_view,
        name='export_manager_pending',
    ),
    path(
        'manager-pending/upload-decisions/',
        views.manager_bulk_decisions_view,
        name='manager_bulk_decisions',
    ),
    path(
        'manager-pending/<int:pk>/approve/',
        views.manager_approve_claim_view,
        name='manager_approve_claim',
    ),
    path(
        'manager-pending/<int:pk>/reject/',
        views.manager_reject_claim_view,
        name='manager_reject_claim',
    ),
    path(
        'finance-pending/',
        views.finance_pending_list_view,
        name='finance_pending_list',
    ),
    path(
        'finance-pending/export/',
        views.export_finance_pending_view,
        name='export_finance_pending',
    ),
    path(
        'finance-pending/upload-decisions/',
        views.finance_bulk_decisions_view,
        name='finance_bulk_decisions',
    ),
    path(
        'finance-pending/<int:pk>/approve/',
        views.finance_approve_claim_view,
        name='finance_approve_claim',
    ),
    path(
        'finance-pending/<int:pk>/reject/',
        views.finance_reject_claim_view,
        name='finance_reject_claim',
    ),
    path(
        'superadmin-inspection/',
        views.superadmin_pending_list_view,
        name='superadmin_pending_list',
    ),
    path(
        'superadmin-inspection/export/',
        views.export_superadmin_pending_view,
        name='export_superadmin_pending',
    ),
    path(
        'superadmin-inspection/upload-decisions/',
        views.superadmin_bulk_decisions_view,
        name='superadmin_bulk_decisions',
    ),
    path(
        'superadmin-inspection/<int:pk>/approve/',
        views.superadmin_approve_claim_view,
        name='superadmin_approve_claim',
    ),
    path(
        'superadmin-inspection/<int:pk>/reject/',
        views.superadmin_reject_claim_view,
        name='superadmin_reject_claim',
    ),
]
