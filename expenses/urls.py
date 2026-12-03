from django.urls import path

from . import views

urlpatterns = [
    path("accounts/register/", views.register, name="register"),
    path("switch-user/<str:username>/", views.quick_switch_user, name="quick_switch_user"),
    path("", views.expense_list, name="expense_list"),
    path("expenses/new/", views.expense_create, name="expense_create"),
    path("expenses/bulk-upload/", views.bulk_expense_upload, name="bulk_expense_upload"),
    path("expenses/bulk-upload/template/<str:file_format>/", views.download_sample_template, name="download_sample_template"),
    path("expenses/pending/download-excel/", views.download_pending_claims_excel, name="download_pending_claims_excel"),
    path("expenses/pending/bulk-review/", views.bulk_review_upload, name="bulk_review_upload"),
    path("expenses/<int:pk>/", views.expense_detail, name="expense_detail"),
    path("expenses/<int:pk>/edit/", views.expense_edit, name="expense_edit"),
    path("expenses/<int:pk>/<str:action>/", views.expense_action, name="expense_action"),
]
