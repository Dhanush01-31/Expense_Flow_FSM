from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django_fsm import FSMField, FSMModelMixin, transition


class Claim(FSMModelMixin, models.Model):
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
    )
    def manager_approve(self, approver):
        """Record manager approval and move the claim to finance pending."""
        self.manager_approval = approver

    @transition(
        field=status,
        source=Status.MANAGER_PENDING,
        target=Status.REJECTED,
    )
    def manager_reject(self):
        """Reject a claim from the manager pending stage."""
        pass

    @transition(
        field=status,
        source=Status.FINANCE_PENDING,
        target=Status.APPROVED,
        conditions=[has_manager_approval],
    )
    def finance_approve(self, approver):
        """Record finance approval and transition the claim to Approved."""
        self.finance_approval = approver

    @transition(
        field=status,
        source=Status.FINANCE_PENDING,
        target=Status.REJECTED,
    )
    def finance_reject(self):
        """Reject a claim from the finance pending stage."""
        pass

    @transition(
        field=status,
        source=Status.SUPERADMIN_PENDING,
        target=Status.APPROVED,
    )
    def superadmin_approve(self, approver):
        """Record superadmin approval for manager or finance manager claims."""
        self.superadmin_approval = approver

    @transition(
        field=status,
        source=Status.SUPERADMIN_PENDING,
        target=Status.REJECTED,
    )
    def superadmin_reject(self):
        """Reject a claim from superadmin inspection."""
        pass
