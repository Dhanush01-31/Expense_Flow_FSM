from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django_fsm import TransitionNotAllowed

from .models import Expense, ExpenseApprovalLog

User = get_user_model()


class MultiLevelExpenseFSMTests(TestCase):
    def setUp(self):
        # Create groups
        self.g_l1 = Group.objects.create(name="L1_Approver")
        self.g_l2 = Group.objects.create(name="L2_Approver")
        self.g_l3 = Group.objects.create(name="L3_Approver")
        self.g_l4 = Group.objects.create(name="L4_Approver")
        self.g_fn = Group.objects.create(name="Finance_Approver")

        # Create users
        self.employee = User.objects.create_user(username="emp1", password="pass1234")
        self.u_l1 = User.objects.create_user(username="lead_l1", password="pass1234", is_staff=True)
        self.u_l1.groups.add(self.g_l1)

        self.u_l2 = User.objects.create_user(username="mgr_l2", password="pass1234", is_staff=True)
        self.u_l2.groups.add(self.g_l2)

        self.u_l3 = User.objects.create_user(username="dir_l3", password="pass1234", is_staff=True)
        self.u_l3.groups.add(self.g_l3)

        self.u_l4 = User.objects.create_user(username="vp_l4", password="pass1234", is_staff=True)
        self.u_l4.groups.add(self.g_l4)

        self.u_fn = User.objects.create_user(username="fin_approver", password="pass1234", is_staff=True)
        self.u_fn.groups.add(self.g_fn)

        self.expense = Expense.objects.create(
            owner=self.employee,
            title="Conference Ticket",
            amount=Decimal("499.00"),
            category=Expense.Category.SOFTWARE,
            expense_date=date(2026, 11, 5),
            notes="Annual developer summit",
        )

    def test_direct_state_modification_is_blocked_by_fsm_field(self):
        """FSMField with protected=True must disallow direct assignment."""
        with self.assertRaises(AttributeError):
            self.expense.state = Expense.State.APPROVED

    def test_complete_happy_path_l1_to_fn_approval(self):
        """Verify full lifecycle: Draft -> L1 -> L2 -> L3 -> L4 -> Finance -> Approved."""
        self.assertEqual(self.expense.state, Expense.State.DRAFT)

        # 1. Submit
        self.expense.submit(user=self.employee)
        self.assertEqual(self.expense.state, Expense.State.PENDING_L1)

        # 2. L1 Approval
        self.expense.approve_l1(user=self.u_l1, comment="L1 looks good.")
        self.assertEqual(self.expense.state, Expense.State.PENDING_L2)

        # 3. L2 Approval
        self.expense.approve_l2(user=self.u_l2, comment="L2 approved.")
        self.assertEqual(self.expense.state, Expense.State.PENDING_L3)

        # 4. L3 Approval
        self.expense.approve_l3(user=self.u_l3, comment="L3 approved.")
        self.assertEqual(self.expense.state, Expense.State.PENDING_L4)

        # 5. L4 Approval
        self.expense.approve_l4(user=self.u_l4, comment="L4 approved.")
        self.assertEqual(self.expense.state, Expense.State.PENDING_FN)

        # 6. Finance Approval
        self.expense.approve_fn(user=self.u_fn, comment="Finance verified and approved for disbursement.")
        self.assertEqual(self.expense.state, Expense.State.APPROVED)

        # Check Audit Trail
        logs = list(self.expense.logs.all())
        self.assertEqual(len(logs), 6)
        self.assertEqual(logs[0].action, "Submitted Claim")
        self.assertEqual(logs[1].action, "L1 Approved")
        self.assertEqual(logs[2].action, "L2 Approved")
        self.assertEqual(logs[3].action, "L3 Approved")
        self.assertEqual(logs[4].action, "L4 Approved")
        self.assertEqual(logs[5].action, "Finance Approved")

    def test_illegal_step_skipping_raises_transition_not_allowed(self):
        """Cannot skip intermediate levels (e.g., L1 directly to FN)."""
        self.expense.submit(user=self.employee)
        self.assertEqual(self.expense.state, Expense.State.PENDING_L1)

        # Trying to call L3 or FN directly while still in PENDING_L1 must fail
        with self.assertRaises(TransitionNotAllowed):
            self.expense.approve_l3(user=self.u_l3)

        with self.assertRaises(TransitionNotAllowed):
            self.expense.approve_fn(user=self.u_fn)

    def test_reject_from_l3_stage(self):
        """A claim can be rejected at any level with a reason."""
        self.expense.submit(user=self.employee)
        self.expense.approve_l1(user=self.u_l1)
        self.expense.approve_l2(user=self.u_l2)
        self.assertEqual(self.expense.state, Expense.State.PENDING_L3)

        # L3 Director rejects
        self.expense.reject(user=self.u_l3, comment="Budget exceeded for Q4.")
        self.assertEqual(self.expense.state, Expense.State.REJECTED)

        last_log = self.expense.logs.last()
        self.assertIn("Rejected", last_log.action)
        self.assertEqual(last_log.comment, "Budget exceeded for Q4.")

    def test_send_back_to_draft_and_resubmit(self):
        """Reviewer can send claim back to draft; employee can re-submit."""
        self.expense.submit(user=self.employee)
        self.expense.send_back(user=self.u_l1, comment="Please attach invoice copy.")
        self.assertEqual(self.expense.state, Expense.State.DRAFT)

        # Employee edits notes and resubmits
        self.expense.notes = "Invoice attached."
        self.expense.submit(user=self.employee)
        self.assertEqual(self.expense.state, Expense.State.PENDING_L1)

    def test_approver_cannot_approve_their_own_expense(self):
        """Self-approval is forbidden even if employee is in the approver group."""
        self.u_l1_claimant = User.objects.create_user(username="lead_owner", password="pass1234")
        self.u_l1_claimant.groups.add(self.g_l1)

        own_expense = Expense.objects.create(
            owner=self.u_l1_claimant,
            title="Team Lunch",
            amount=Decimal("120.00"),
            category=Expense.Category.MEALS,
            expense_date=date(2026, 11, 5),
        )
        own_expense.submit(user=self.u_l1_claimant)
        own_expense.save()

        # Try to approve own claim via HTTP POST
        self.client.force_login(self.u_l1_claimant)
        response = self.client.post(
            reverse("expense_action", args=[own_expense.pk, "approve"]),
            {"comment": "I approve myself"},
        )
        self.assertEqual(response.status_code, 403)
        own_expense = Expense.objects.get(pk=own_expense.pk)
        self.assertEqual(own_expense.state, Expense.State.PENDING_L1)

    def test_view_post_transitions_via_http(self):
        """Test transitioning via web client views."""
        # 1. Employee submits
        self.client.force_login(self.employee)
        res = self.client.post(reverse("expense_action", args=[self.expense.pk, "submit"]))
        self.assertEqual(res.status_code, 302)
        self.expense = Expense.objects.get(pk=self.expense.pk)
        self.assertEqual(self.expense.state, Expense.State.PENDING_L1)

        # 2. L1 Approver approves
        self.client.force_login(self.u_l1)
        res = self.client.post(
            reverse("expense_action", args=[self.expense.pk, "approve"]),
            {"comment": "Looks good from team lead."},
        )
        self.assertEqual(res.status_code, 302)
        self.expense = Expense.objects.get(pk=self.expense.pk)
        self.assertEqual(self.expense.state, Expense.State.PENDING_L2)

        # 3. L1 Approver cannot approve L2
        res = self.client.post(
            reverse("expense_action", args=[self.expense.pk, "approve"]),
            {"comment": "Trying to bypass L2"},
        )
        self.assertEqual(res.status_code, 403)
        self.expense = Expense.objects.get(pk=self.expense.pk)
        self.assertEqual(self.expense.state, Expense.State.PENDING_L2)

        # 4. L2 Approver approves
        self.client.force_login(self.u_l2)
        res = self.client.post(
            reverse("expense_action", args=[self.expense.pk, "approve"]),
            {"comment": "Manager approved."},
        )
        self.assertEqual(res.status_code, 302)
        self.expense = Expense.objects.get(pk=self.expense.pk)
        self.assertEqual(self.expense.state, Expense.State.PENDING_L3)

    def test_registration_and_login_pages_render(self):
        """Verify registration and login pages render with Bootstrap and templates."""
        res_login = self.client.get(reverse("login"))
        self.assertEqual(res_login.status_code, 200)
        self.assertContains(res_login, "Pre-configured Demo Accounts")
        self.assertContains(res_login, "emp1")
        self.assertContains(res_login, "pass1234")
        self.assertContains(res_login, "lead_l1")

        res_reg = self.client.get(reverse("register"))
        self.assertEqual(res_reg.status_code, 200)
        self.assertContains(res_reg, "Create New Account")

    def test_bulk_upload_creates_and_submits_claims_via_fsm(self):
        """Bulk uploading valid CSV with submit_immediately=True transitions to PENDING_L1."""
        from io import BytesIO
        from django.core.files.uploadedfile import SimpleUploadedFile

        csv_content = (
            "Title,Amount,Category,Expense Date,Notes\n"
            "Server Rack,320.50,Supplies,2026-11-01,Datacenter rack\n"
            "Team Dinner,150.00,Meals,2026-11-02,Quarterly dinner\n"
        ).encode("utf-8")
        uploaded = SimpleUploadedFile("claims.csv", csv_content, content_type="text/csv")

        self.client.force_login(self.employee)
        response = self.client.post(
            reverse("bulk_expense_upload"),
            {"file": uploaded, "submit_immediately": True},
        )
        self.assertEqual(response.status_code, 200)

        # Verify claims created and transitioned
        claims = Expense.objects.filter(owner=self.employee).exclude(pk=self.expense.pk)
        self.assertEqual(claims.count(), 2)
        for claim in claims:
            self.assertEqual(claim.state, Expense.State.PENDING_L1)
            # FSM log was generated
            self.assertTrue(claim.logs.filter(action="Submitted Claim").exists())

    def test_bulk_upload_validation_errors_roll_back(self):
        """Invalid rows roll back atomic transaction and display line errors."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        # Row 2 has negative amount, row 3 has bad date
        csv_content = (
            "Title,Amount,Category,Expense Date,Notes\n"
            "Invalid Amount,-50.00,Other,2026-11-01,Test\n"
            "Invalid Date,100.00,Other,not-a-date,Test\n"
        ).encode("utf-8")
        uploaded = SimpleUploadedFile("invalid.csv", csv_content, content_type="text/csv")

        self.client.force_login(self.employee)
        response = self.client.post(
            reverse("bulk_expense_upload"),
            {"file": uploaded, "submit_immediately": True},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Validation Errors in Uploaded File")
        self.assertContains(response, "Row 2")
        self.assertContains(response, "Amount must be greater than 0.00")
        self.assertContains(response, "Row 3")
        self.assertContains(response, "Invalid date format")

        # No new claims were saved
        self.assertEqual(Expense.objects.filter(title="Invalid Amount").count(), 0)

    def test_download_sample_templates(self):
        """Verify sample CSV and Excel template downloads."""
        self.client.force_login(self.employee)

        # CSV template
        res_csv = self.client.get(reverse("download_sample_template", args=["csv"]))
        self.assertEqual(res_csv.status_code, 200)
        self.assertEqual(res_csv["Content-Type"], "text/csv")
        self.assertIn(b"Title,Amount,Category,Expense Date,Notes", res_csv.content)

        # Excel template
        res_xlsx = self.client.get(reverse("download_sample_template", args=["xlsx"]))
        self.assertEqual(res_xlsx.status_code, 200)
        self.assertEqual(
            res_xlsx["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        # Blank CSV template
        res_blank_csv = self.client.get(reverse("download_sample_template", args=["csv"]) + "?blank=true")
        self.assertEqual(res_blank_csv.status_code, 200)
        self.assertEqual(res_blank_csv.content.strip(), b"Title,Amount,Category,Expense Date,Notes")

    def test_download_pending_claims_excel_with_data_validation(self):
        """Approver can download their pending queue with an Action dropdown validation."""
        self.expense.submit(user=self.employee)
        self.expense.save()
        self.assertEqual(self.expense.state, Expense.State.PENDING_L1)

        self.client.force_login(self.u_l1)
        response = self.client.get(reverse("download_pending_claims_excel"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn("pending_claims_review_lead_l1.xlsx", response["Content-Disposition"])

    def test_bulk_review_upload_processes_approvals_and_rejections(self):
        """Batch review via Excel executes FSM transitions for Approved, Rejected, and Send Back."""
        import io
        from openpyxl import Workbook
        from django.core.files.uploadedfile import SimpleUploadedFile

        # Create 3 claims submitted to L1
        c1 = Expense.objects.create(
            owner=self.employee,
            title="Claim 1 - To Approve",
            amount=Decimal("100.00"),
            expense_date=date(2026, 11, 1),
        )
        c1.submit(user=self.employee)
        c1.save()

        c2 = Expense.objects.create(
            owner=self.employee,
            title="Claim 2 - To Reject",
            amount=Decimal("200.00"),
            expense_date=date(2026, 11, 2),
        )
        c2.submit(user=self.employee)
        c2.save()

        c3 = Expense.objects.create(
            owner=self.employee,
            title="Claim 3 - To Skip",
            amount=Decimal("300.00"),
            expense_date=date(2026, 11, 3),
        )
        c3.submit(user=self.employee)
        c3.save()

        # Create in-memory Excel file simulating approver's decisions
        wb = Workbook()
        ws = wb.active
        ws.append(["Claim ID", "Title", "Action", "Review Comment"])
        ws.append([c1.pk, c1.title, "Approved", "Batch approved by lead"])
        ws.append([c2.pk, c2.title, "Rejected", "Missing itemized bill"])
        ws.append([c3.pk, c3.title, None, None])  # Skipped

        excel_out = io.BytesIO()
        wb.save(excel_out)

        uploaded = SimpleUploadedFile(
            "decisions.xlsx",
            excel_out.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        self.client.force_login(self.u_l1)
        response = self.client.post(
            reverse("bulk_review_upload"),
            {"file": uploaded},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Batch review processed")

        # Verify claim 1 transitioned to PENDING_L2
        c1 = Expense.objects.get(pk=c1.pk)
        self.assertEqual(c1.state, Expense.State.PENDING_L2)
        self.assertTrue(c1.logs.filter(action="L1 Approved").exists())

        # Verify claim 2 transitioned to REJECTED
        c2 = Expense.objects.get(pk=c2.pk)
        self.assertEqual(c2.state, Expense.State.REJECTED)
        self.assertTrue(c2.logs.filter(comment="Missing itemized bill").exists())

        # Verify claim 3 remained PENDING_L1
        c3 = Expense.objects.get(pk=c3.pk)
        self.assertEqual(c3.state, Expense.State.PENDING_L1)

    def test_expense_list_pagination_and_active_tab_state(self):
        """Dashboard paginates claims (10 per page) and preserves active tab navigation."""
        # Create 25 additional claims for employee (total 26 with setUp)
        expenses = [
            Expense(
                owner=self.employee,
                title=f"Batch Expense #{i}",
                amount=Decimal(f"{10 + i}.00"),
                category=Expense.Category.MEALS,
                expense_date=date(2026, 11, 1),
                state=Expense.State.DRAFT,
            )
            for i in range(25)
        ]
        Expense.objects.bulk_create(expenses)

        self.client.force_login(self.employee)
        # Fetch page 2 of My Claims
        response = self.client.get(reverse("expense_list") + "?tab=myclaims&page_my=2")
        self.assertEqual(response.status_code, 200)

        # Context assertions
        page_my = response.context["page_my"]
        self.assertEqual(page_my.number, 2)
        self.assertEqual(page_my.paginator.num_pages, 3)
        self.assertEqual(page_my.paginator.count, 26)
        self.assertEqual(len(page_my.object_list), 10)
        self.assertEqual(response.context["active_tab"], "myclaims")

        # HTML assertions
        self.assertContains(response, 'Showing <strong>11</strong> to <strong>20</strong> of <strong>26</strong>')
        self.assertContains(response, 'href="?tab=myclaims&page_my=3"')

    def test_audit_log_pagination_in_detail_view(self):
        """Detail view paginates lifecycle audit logs when many entries are recorded."""
        # Create 12 audit log records
        logs = [
            ExpenseApprovalLog(
                expense=self.expense,
                actor=self.employee,
                action=f"Audit Event #{i}",
                from_state="draft",
                to_state="draft",
                comment=f"Iteration {i}",
            )
            for i in range(12)
        ]
        ExpenseApprovalLog.objects.bulk_create(logs)

        self.client.force_login(self.employee)
        response = self.client.get(reverse("expense_detail", args=[self.expense.pk]) + "?page_logs=2")
        self.assertEqual(response.status_code, 200)

        page_logs = response.context["page_logs"]
        self.assertEqual(page_logs.number, 2)
        self.assertEqual(page_logs.paginator.num_pages, 2)
        self.assertEqual(page_logs.paginator.count, 12)
        self.assertEqual(len(page_logs.object_list), 2)
        self.assertContains(response, 'Showing <strong>11</strong> to <strong>12</strong> of <strong>12</strong>')

    def test_bulk_create_optimization_with_instant_submit(self):
        """Bulk import uses bulk_create for expenses and audit logs efficiently."""
        import csv
        import io
        from django.core.files.uploadedfile import SimpleUploadedFile

        csv_file = io.StringIO()
        writer = csv.writer(csv_file)
        writer.writerow(["title", "amount", "category", "expense_date", "notes"])
        for i in range(15):
            writer.writerow([f"Bulk Item {i}", f"{20 + i}.50", "Travel", "2026-11-05", f"Bulk item note {i}"])
        uploaded = SimpleUploadedFile("claims_15.csv", csv_file.getvalue().encode("utf-8"), content_type="text/csv")

        self.client.force_login(self.employee)
        response = self.client.post(
            reverse("bulk_expense_upload"),
            {"file": uploaded, "submit_immediately": True},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "15 Claims Processed")

        # Verify all 15 created in PENDING_L1 with audit logs
        created_qs = Expense.objects.filter(title__startswith="Bulk Item ")
        self.assertEqual(created_qs.count(), 15)
        for exp in created_qs:
            self.assertEqual(exp.state, Expense.State.PENDING_L1)
            self.assertTrue(exp.logs.filter(action="Submitted Claim").exists())



