from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.contrib.auth.models import Group

from .models import Expense


class BootstrapFormMixin:
    def apply_bootstrap_classes(self):
        for field in self.fields.values():
            css_class = "form-select" if isinstance(field.widget, forms.Select) else "form-control"
            current_classes = field.widget.attrs.get("class", "")
            if css_class not in current_classes:
                field.widget.attrs["class"] = f"{current_classes} {css_class}".strip()


class ExpenseForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Expense
        fields = ["title", "amount", "category", "expense_date", "notes"]
        widgets = {
            "expense_date": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 3, "placeholder": "Provide expense justification or details..."}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_bootstrap_classes()


class ReviewForm(BootstrapFormMixin, forms.Form):
    comment = forms.CharField(
        required=False,
        max_length=2000,
        widget=forms.Textarea(
            attrs={"rows": 3, "placeholder": "Enter review comments, approval note, or rejection reason..."}
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_bootstrap_classes()


class RegistrationForm(BootstrapFormMixin, UserCreationForm):
    ROLE_CHOICES = [
        ("employee", "Regular Employee (Submit Claims)"),
        ("L1_Approver", "Level 1 Approver (Team Lead)"),
        ("L2_Approver", "Level 2 Approver (Department Head)"),
        ("L3_Approver", "Level 3 Approver (Director)"),
        ("L4_Approver", "Level 4 Approver (VP / Executive)"),
        ("Finance_Approver", "Finance Approver (Reimbursement)"),
    ]

    email = forms.EmailField(required=True)
    role = forms.ChoiceField(choices=ROLE_CHOICES, required=True, initial="employee")

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username", "email", "role")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_bootstrap_classes()

    def save(self, commit=True):
        user = super().save(commit=False)
        role = self.cleaned_data.get("role")
        if role != "employee":
            user.is_staff = True
        if commit:
            user.save()
            if role != "employee":
                group, _ = Group.objects.get_or_create(name=role)
                user.groups.add(group)
        return user


class LoginForm(BootstrapFormMixin, AuthenticationForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_bootstrap_classes()


class BulkUploadForm(BootstrapFormMixin, forms.Form):
    file = forms.FileField(
        label="Select CSV or Excel File",
        help_text="Supported formats: .csv, .xlsx, .xls",
        widget=forms.ClearableFileInput(attrs={"accept": ".csv, .xlsx, .xls"}),
    )
    submit_immediately = forms.BooleanField(
        required=False,
        initial=True,
        label="Submit claims immediately for Level 1 Approval",
        help_text="If checked, claims will transition directly to 'Pending L1'. If unchecked, they will be saved as 'Draft'.",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_bootstrap_classes()


class BulkReviewUploadForm(BootstrapFormMixin, forms.Form):
    file = forms.FileField(
        label="Upload Decided Claims Excel File (.xlsx)",
        help_text="Select your completed pending review spreadsheet with 'Approved', 'Rejected', or 'Send Back' selected in the Action column.",
        widget=forms.ClearableFileInput(attrs={"accept": ".xlsx, .xls"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_bootstrap_classes()
