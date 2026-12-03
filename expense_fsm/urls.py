from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from expenses.views import ExpenseLoginView

urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/login/", ExpenseLoginView.as_view(), name="login"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("", include("expenses.urls")),
]
