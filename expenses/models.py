from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django_fsm import ConcurrentTransitionMixin, FSMField, transition

from .roles import is_finance_manager, is_manager, is_superadmin


class Claim(ConcurrentTransitionMixin, models.Model):
    """Expense claim tracked with a finite-state machine status workflow."""

    class Status(models.TextChoices):
        MANAGER_PENDING = 'manager_pending', 'Manager Pending'
        FINANCE_PENDING = 'finance_pending', 'Finance Pending'
        SUPERADMIN_PENDING = 'superadmin_pending', 'Superadmin Inspection'
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'

    class ClaimTypes(models.TextChoices):
        FOOD = 'Food', 'Food'
        ACCOMMODATION = 'Accommodation', 'Accommodation'
        OFFICE_USE = 'Office Use', 'Office Use'
        INVENTORY = 'Inventory', 'Inventory'
        OTHERS = 'Others', 'Others'

    claim_id = models.CharField(max_length=50, unique=True)
    title = models.CharField(max_length=255)
    claim_types = models.CharField(
        max_length=50,
        choices=ClaimTypes.choices,
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='claims',
    )
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    description = models.TextField()
    status = FSMField(
        default=Status.MANAGER_PENDING,
        choices=Status.choices,
        max_length=30,
        protected=True,
    )
    manager_approval = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='manager_approved_claims',
    )
    finance_approval = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='finance_approved_claims',
    )
    superadmin_approval = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='superadmin_approved_claims',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.title} ({self.get_status_display()})'

    def has_manager_approval(self):
        """Return True once a manager has approved the claim."""
        return self.manager_approval is not None

    def can_manager_review(self, user):
        """Return True if the user is a Manager and not the claim owner."""
        return self.user_id != getattr(user, 'id', None) and is_manager(user)

    def can_finance_review(self, user):
        """Return True if the user is a Finance Manager and not the claim owner."""
        return self.user_id != getattr(user, 'id', None) and is_finance_manager(user)

    def can_superadmin_review(self, user):
        """Return True if the user is a Superadmin and not the claim owner."""
        return self.user_id != getattr(user, 'id', None) and is_superadmin(user)

    @transition(
        field=status,
        source=Status.MANAGER_PENDING,
        target=Status.SUPERADMIN_PENDING,
    )
    def route_to_superadmin(self):
        """Route manager or finance manager claims to superadmin inspection."""
        pass

    @transition(
        field=status,
        source=Status.MANAGER_PENDING,
        target=Status.FINANCE_PENDING,
        permission=can_manager_review,
    )
    def manager_approve(self, approver):
        """Record manager approval and move the claim to finance pending."""
        self.manager_approval = approver

    @transition(
        field=status,
        source=Status.MANAGER_PENDING,
        target=Status.REJECTED,
        permission=can_manager_review,
    )
    def manager_reject(self):
        """Reject a claim from the manager pending stage."""
        pass

    @transition(
        field=status,
        source=Status.FINANCE_PENDING,
        target=Status.APPROVED,
        conditions=[has_manager_approval],
        permission=can_finance_review,
    )
    def finance_approve(self, approver):
        """Record finance approval and transition the claim to Approved."""
        self.finance_approval = approver

    @transition(
        field=status,
        source=Status.FINANCE_PENDING,
        target=Status.REJECTED,
        permission=can_finance_review,
    )
    def finance_reject(self):
        """Reject a claim from the finance pending stage."""
        pass

    @transition(
        field=status,
        source=Status.SUPERADMIN_PENDING,
        target=Status.APPROVED,
        permission=can_superadmin_review,
    )
    def superadmin_approve(self, approver):
        """Record superadmin approval for manager or finance manager claims."""
        self.superadmin_approval = approver

    @transition(
        field=status,
        source=Status.SUPERADMIN_PENDING,
        target=Status.REJECTED,
        permission=can_superadmin_review,
    )
    def superadmin_reject(self):
        """Reject a claim from superadmin inspection."""
        pass


class BulkUploadLog(models.Model):
    """Persistent audit record for cumulative bulk claim and decision uploads."""

    class UploadType(models.TextChoices):
        CLAIMS = 'claims', 'Bulk Claims'
        DECISIONS = 'decisions', 'Bulk Decisions'

    class Outcome(models.TextChoices):
        SUCCESS = 'success', 'Success'
        PARTIAL = 'partial', 'Partially Imported'
        ROLLED_BACK = 'rolled_back', 'Rolled Back'
        FAILED = 'failed', 'Failed'

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='bulk_upload_logs',
    )
    upload_type = models.CharField(
        max_length=20,
        choices=UploadType.choices,
    )
    stage = models.CharField(max_length=30, blank=True)
    filename = models.CharField(max_length=255)
    total_rows = models.PositiveIntegerField(default=0)
    saved_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(default=0)
    error_count = models.PositiveIntegerField(default=0)
    outcome = models.CharField(
        max_length=20,
        choices=Outcome.choices,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.filename} ({self.get_outcome_display()})'
