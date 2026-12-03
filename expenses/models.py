from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django_fsm import FSMField, transition


def is_in_group(user, group_name: str) -> bool:
    """Helper to check if a user belongs to a specific group."""
    if not user or not user.is_authenticated:
        return False
    return user.groups.filter(name=group_name).exists()


def can_submit_claim(instance, user) -> bool:
    """Only the owner (or superuser) can submit a draft claim."""
    if not user or not user.is_authenticated:
        return False
    return user == instance.owner or user.is_superuser


def can_approve_l1(instance, user) -> bool:
    """L1 Approver (Team Lead). Approvers cannot approve their own claim."""
    if not user or not user.is_authenticated or user == instance.owner:
        return False
    return is_in_group(user, "L1_Approver") or user.is_superuser


def can_approve_l2(instance, user) -> bool:
    """L2 Approver (Department Head)."""
    if not user or not user.is_authenticated or user == instance.owner:
        return False
    return is_in_group(user, "L2_Approver") or user.is_superuser


def can_approve_l3(instance, user) -> bool:
    """L3 Approver (Director)."""
    if not user or not user.is_authenticated or user == instance.owner:
        return False
    return is_in_group(user, "L3_Approver") or user.is_superuser


def can_approve_l4(instance, user) -> bool:
    """L4 Approver (VP / Executive)."""
    if not user or not user.is_authenticated or user == instance.owner:
        return False
    return is_in_group(user, "L4_Approver") or user.is_superuser


def can_approve_fn(instance, user) -> bool:
    """Finance (FN) Approver."""
    if not user or not user.is_authenticated or user == instance.owner:
        return False
    return is_in_group(user, "Finance_Approver") or user.is_superuser


def can_review_current_level(instance, user) -> bool:
    """
    Determines if the given user has the authority to reject or send back
    at the current state.
    """
    checkers = {
        Expense.State.PENDING_L1: can_approve_l1,
        Expense.State.PENDING_L2: can_approve_l2,
        Expense.State.PENDING_L3: can_approve_l3,
        Expense.State.PENDING_L4: can_approve_l4,
        Expense.State.PENDING_FN: can_approve_fn,
    }
    checker = checkers.get(instance.state)
    return checker(instance, user) if checker else False


class Expense(models.Model):
    class State(models.TextChoices):
        DRAFT = "draft", "Draft"
        PENDING_L1 = "pending_l1", "Pending L1 Approval"
        PENDING_L2 = "pending_l2", "Pending L2 Approval"
        PENDING_L3 = "pending_l3", "Pending L3 Approval"
        PENDING_L4 = "pending_l4", "Pending L4 Approval"
        PENDING_FN = "pending_fn", "Pending Finance Approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    ALL_PENDING_STATES = [
        State.PENDING_L1,
        State.PENDING_L2,
        State.PENDING_L3,
        State.PENDING_L4,
        State.PENDING_FN,
    ]

    class Category(models.TextChoices):
        TRAVEL = "travel", "Travel"
        MEALS = "meals", "Meals"
        SUPPLIES = "supplies", "Supplies"
        SOFTWARE = "software", "Software"
        OTHER = "other", "Other"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="expenses",
    )
    title = models.CharField(max_length=160)
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0.01)],
    )
    category = models.CharField(max_length=20, choices=Category.choices, default=Category.OTHER)
    expense_date = models.DateField()
    notes = models.TextField(blank=True)

    state = FSMField(
        default=State.DRAFT,
        choices=State.choices,
        protected=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-expense_date", "-created_at"]

    def __str__(self):
        return f"{self.title} - {self.amount} ({self.get_state_display()})"

    # --- FSM Transitions ---

    @transition(
        field=state,
        source=State.DRAFT,
        target=State.PENDING_L1,
        permission=can_submit_claim,
    )
    def submit(self, user):
        """Submit a draft expense claim for Level 1 review."""
        ExpenseApprovalLog.objects.create(
            expense=self,
            actor=user,
            action="Submitted Claim",
            from_state=Expense.State.DRAFT,
            to_state=Expense.State.PENDING_L1,
            comment="Submitted for L1 approval.",
        )

    @transition(
        field=state,
        source=State.PENDING_L1,
        target=State.PENDING_L2,
        permission=can_approve_l1,
    )
    def approve_l1(self, user, comment=""):
        """Level 1 Approver (Team Lead) approves and moves to L2."""
        ExpenseApprovalLog.objects.create(
            expense=self,
            actor=user,
            action="L1 Approved",
            from_state=Expense.State.PENDING_L1,
            to_state=Expense.State.PENDING_L2,
            comment=comment or "Approved at Level 1.",
        )

    @transition(
        field=state,
        source=State.PENDING_L2,
        target=State.PENDING_L3,
        permission=can_approve_l2,
    )
    def approve_l2(self, user, comment=""):
        """Level 2 Approver (Department Head) approves and moves to L3."""
        ExpenseApprovalLog.objects.create(
            expense=self,
            actor=user,
            action="L2 Approved",
            from_state=Expense.State.PENDING_L2,
            to_state=Expense.State.PENDING_L3,
            comment=comment or "Approved at Level 2.",
        )

    @transition(
        field=state,
        source=State.PENDING_L3,
        target=State.PENDING_L4,
        permission=can_approve_l3,
    )
    def approve_l3(self, user, comment=""):
        """Level 3 Approver (Director) approves and moves to L4."""
        ExpenseApprovalLog.objects.create(
            expense=self,
            actor=user,
            action="L3 Approved",
            from_state=Expense.State.PENDING_L3,
            to_state=Expense.State.PENDING_L4,
            comment=comment or "Approved at Level 3.",
        )

    @transition(
        field=state,
        source=State.PENDING_L4,
        target=State.PENDING_FN,
        permission=can_approve_l4,
    )
    def approve_l4(self, user, comment=""):
        """Level 4 Approver (VP / Executive) approves and moves to Finance."""
        ExpenseApprovalLog.objects.create(
            expense=self,
            actor=user,
            action="L4 Approved",
            from_state=Expense.State.PENDING_L4,
            to_state=Expense.State.PENDING_FN,
            comment=comment or "Approved at Level 4.",
        )

    @transition(
        field=state,
        source=State.PENDING_FN,
        target=State.APPROVED,
        permission=can_approve_fn,
    )
    def approve_fn(self, user, comment=""):
        """Finance (FN) Approver gives final approval for reimbursement."""
        ExpenseApprovalLog.objects.create(
            expense=self,
            actor=user,
            action="Finance Approved",
            from_state=Expense.State.PENDING_FN,
            to_state=Expense.State.APPROVED,
            comment=comment or "Approved by Finance.",
        )

    @transition(
        field=state,
        source=ALL_PENDING_STATES,
        target=State.REJECTED,
        permission=can_review_current_level,
    )
    def reject(self, user, comment):
        """Reject the claim from any pending level."""
        ExpenseApprovalLog.objects.create(
            expense=self,
            actor=user,
            action=f"Rejected at {self.get_state_display()}",
            from_state=self.state,
            to_state=Expense.State.REJECTED,
            comment=comment,
        )

    @transition(
        field=state,
        source=ALL_PENDING_STATES,
        target=State.DRAFT,
        permission=can_review_current_level,
    )
    def send_back(self, user, comment):
        """Send back to Draft so employee can amend and re-submit."""
        ExpenseApprovalLog.objects.create(
            expense=self,
            actor=user,
            action=f"Sent Back to Draft from {self.get_state_display()}",
            from_state=self.state,
            to_state=Expense.State.DRAFT,
            comment=comment,
        )

    # --- UI & Business Helpers ---

    def get_progress_step(self) -> int:
        """Returns integer step (0 to 6) for UI stepper display."""
        step_map = {
            self.State.DRAFT: 0,
            self.State.PENDING_L1: 1,
            self.State.PENDING_L2: 2,
            self.State.PENDING_L3: 3,
            self.State.PENDING_L4: 4,
            self.State.PENDING_FN: 5,
            self.State.APPROVED: 6,
            self.State.REJECTED: -1,
        }
        return step_map.get(self.state, 0)

    def current_required_group(self) -> str:
        """Name of the group required to approve the current pending state."""
        group_map = {
            self.State.PENDING_L1: "L1_Approver",
            self.State.PENDING_L2: "L2_Approver",
            self.State.PENDING_L3: "L3_Approver",
            self.State.PENDING_L4: "L4_Approver",
            self.State.PENDING_FN: "Finance_Approver",
        }
        return group_map.get(self.state, "")


class ExpenseApprovalLog(models.Model):
    """Immutable audit trail for all workflow transitions."""
    expense = models.ForeignKey(
        Expense,
        on_delete=models.CASCADE,
        related_name="logs",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="expense_actions",
    )
    action = models.CharField(max_length=80)
    from_state = models.CharField(max_length=32)
    to_state = models.CharField(max_length=32)
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        actor_name = self.actor.username if self.actor else "System"
        return f"{self.action} by {actor_name} at {self.created_at:%Y-%m-%d %H:%M}"
