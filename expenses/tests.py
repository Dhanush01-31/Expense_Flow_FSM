import io
from decimal import Decimal

import openpyxl
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from .models import BulkUploadLog, Claim

User = get_user_model()


def _make_xlsx_upload(filename, headers, rows):
    """Build an in-memory .xlsx SimpleUploadedFile for upload tests."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return SimpleUploadedFile(
        filename,
        buf.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


class BulkUploadClaimsAndProgressTests(TestCase):
    """Verify partial-save bulk claim creation, atomic decisions, and progress polling."""

    def setUp(self):
        cache.clear()
        self.employee_group, _ = Group.objects.get_or_create(name='Employee')
        self.manager_group, _ = Group.objects.get_or_create(name='Manager')

        self.employee = User.objects.create_user(username='emp1', password='pw')
        self.employee.groups.add(self.employee_group)

        self.other_employee = User.objects.create_user(username='emp2', password='pw')
        self.other_employee.groups.add(self.employee_group)

        self.manager = User.objects.create_user(username='mgr1', password='pw')
        self.manager.groups.add(self.manager_group)

    def test_partial_claim_upload_saves_valid_rows_and_shows_errors(self):
        self.client.force_login(self.employee)
        upload = _make_xlsx_upload(
            'mixed_claims.xlsx',
            ['claim_id', 'title', 'claim_types', 'amount', 'description'],
            [
                ['CLM-001', 'Team Lunch', 'Food', 45.50, 'Lunch with team'],
                ['CLM-002', '', 'Food', 20.00, 'Missing title'],
                ['CLM-003', 'Hotel Stay', 'Accommodation', 320.00, 'Client trip'],
                ['CLM-004', 'Invalid Category', 'Travel', 100.00, 'Unsupported type'],
                ['CLM-005', 'Office Paper', 'Office Use', 18.25, 'A4 reams'],
            ],
        )

        response = self.client.post(
            reverse('expenses:bulk_create_claims'),
            {'file': upload},
            follow=True,
        )

        self.assertRedirects(response, reverse('expenses:bulk_upload_errors'))
        self.assertEqual(Claim.objects.count(), 3)
        self.assertEqual(
            set(Claim.objects.values_list('title', flat=True)),
            {'Team Lunch', 'Hotel Stay', 'Office Paper'},
        )

        content = response.content.decode()
        self.assertIn('3 valid claim(s) saved.', content)
        self.assertIn('Partially Imported', content)
        self.assertIn('View Saved Claims (3)', content)
        self.assertIn('Title is mandatory.', content)
        self.assertIn('Invalid claim_types', content)

    def test_all_invalid_claims_saves_nothing_and_shows_errors(self):
        self.client.force_login(self.employee)
        upload = _make_xlsx_upload(
            'all_invalid.xlsx',
            ['claim_id', 'title', 'claim_types', 'amount', 'description'],
            [
                ['CLM-101', 'Bad Amount', 'Food', -10, 'Negative amount'],
                ['CLM-102', 'Missing Desc', 'Food', 25, ''],
            ],
        )

        response = self.client.post(
            reverse('expenses:bulk_create_claims'),
            {'file': upload},
            follow=True,
        )

        self.assertRedirects(response, reverse('expenses:bulk_upload_errors'))
        self.assertEqual(Claim.objects.count(), 0)
        content = response.content.decode()
        self.assertIn('No Claims Imported', content)
        self.assertIn('No claims were imported.', content)

    def test_all_valid_claims_redirects_to_my_claims(self):
        self.client.force_login(self.manager)
        upload = _make_xlsx_upload(
            'all_valid.xlsx',
            ['claim_id', 'title', 'claim_types', 'amount', 'description'],
            [
                ['CLM-201', 'Printer Toner', 'Office Use', 99.95, 'Laser toner'],
                ['CLM-202', 'Warehouse Labels', 'Inventory', 40.00, 'Shipping labels'],
            ],
        )

        response = self.client.post(
            reverse('expenses:bulk_create_claims'),
            {'file': upload},
        )

        self.assertRedirects(response, reverse('expenses:my_claims'))
        self.assertEqual(Claim.objects.count(), 2)
        self.assertTrue(
            all(
                status == Claim.Status.SUPERADMIN_PENDING
                for status in Claim.objects.values_list('status', flat=True)
            )
        )

    def test_ajax_upload_returns_json_and_tracks_user_scoped_progress(self):
        self.client.force_login(self.employee)
        upload = _make_xlsx_upload(
            'ajax_mixed.xlsx',
            ['claim_id', 'title', 'claim_types', 'amount', 'description'],
            [
                ['CLM-301', 'Valid Snack', 'Food', 15.00, 'Snacks'],
                ['CLM-302', 'Bad Row', 'Food', 'not-a-number', 'Broken amount'],
            ],
        )

        response = self.client.post(
            reverse('expenses:bulk_create_claims'),
            {'file': upload, 'upload_id': 'upload-abc-123'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['mode'], 'create')
        self.assertEqual(payload['redirect_url'], reverse('expenses:bulk_upload_errors'))
        self.assertEqual(payload['error_url'], reverse('expenses:bulk_upload_errors'))
        self.assertEqual(payload['primary_url'], reverse('expenses:my_claims'))
        self.assertEqual(payload['status_tone'], 'warning')
        self.assertEqual(
            payload['stats'],
            {
                'filename': 'ajax_mixed.xlsx',
                'total_rows': 2,
                'success_count': 1,
                'error_count': 1,
            },
        )
        self.assertEqual(Claim.objects.count(), 1)

        # Closing the modal without redirecting must not leak stale messages
        self.assertEqual(len(list(response.wsgi_request._messages)), 0)

        progress_resp = self.client.get(
            reverse('expenses:bulk_upload_progress'),
            {'upload_id': 'upload-abc-123'},
        )
        self.assertEqual(progress_resp.status_code, 200)
        progress = progress_resp.json()
        self.assertEqual(progress['phase'], 'done')
        self.assertEqual(progress['percent'], 100)
        self.assertEqual(progress['total'], 2)
        self.assertEqual(progress['valid_count'], 1)
        self.assertEqual(progress['error_count'], 1)

        # Another user must not read the first user's upload progress
        self.client.force_login(self.other_employee)
        other_resp = self.client.get(
            reverse('expenses:bulk_upload_progress'),
            {'upload_id': 'upload-abc-123'},
        )
        self.assertEqual(other_resp.status_code, 200)
        self.assertEqual(other_resp.json()['phase'], 'pending')
        self.assertEqual(other_resp.json()['percent'], 0)

        # Invalid upload_id returns HTTP 400
        bad_resp = self.client.get(
            reverse('expenses:bulk_upload_progress'),
            {'upload_id': '../invalid'},
        )
        self.assertEqual(bad_resp.status_code, 400)

    def test_ajax_early_error_returns_400_without_persisting_session_messages(self):
        self.client.force_login(self.employee)
        bad_file = SimpleUploadedFile('notes.txt', b'hello', content_type='text/plain')

        response = self.client.post(
            reverse('expenses:bulk_create_claims'),
            {'file': bad_file, 'upload_id': 'bad-ext-1'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['ok'])
        self.assertIn('.xlsx and .csv', response.json()['error'])

        # Next page load should not show a leftover error message from the AJAX 400
        get_page = self.client.get(reverse('expenses:bulk_create_claims'))
        self.assertNotIn('Only .xlsx and .csv files are allowed.', get_page.content.decode())

    def test_bulk_decisions_keeps_atomic_rollback_and_supports_ajax_progress(self):
        c1 = Claim.objects.create(
            claim_id='CLM-401',
            title='Valid Emp Claim',
            claim_types=Claim.ClaimTypes.FOOD,
            user=self.employee,
            amount=Decimal('50.00'),
            description='Lunch',
        )
        c2 = Claim.objects.create(
            claim_id='CLM-402',
            title='Manager Self Claim',
            claim_types=Claim.ClaimTypes.FOOD,
            user=self.manager,
            amount=Decimal('30.00'),
            description='Coffee',
        )

        self.client.force_login(self.manager)
        upload = _make_xlsx_upload(
            'decisions.xlsx',
            ['claim_id', 'actions'],
            [
                [c1.claim_id, 'Finance Pending'],
                [c2.claim_id, 'Finance Pending'],
            ],
        )

        with self.assertLogs('expenses', level='WARNING') as log_cm:
            response = self.client.post(
                reverse('expenses:manager_bulk_decisions'),
                {'file': upload, 'upload_id': 'decision-upload-1'},
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
        self.assertTrue(any('ROLLED BACK' in line for line in log_cm.output))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['mode'], 'decisions')
        self.assertEqual(payload['status_tone'], 'danger')
        self.assertEqual(payload['redirect_url'], reverse('expenses:bulk_upload_errors'))
        self.assertEqual(payload['error_url'], reverse('expenses:bulk_upload_errors'))
        self.assertIsNone(payload['primary_url'])
        self.assertEqual(payload['stats']['approved_count'], 0)
        self.assertEqual(payload['stats']['rejected_count'], 0)
        self.assertEqual(payload['stats']['error_count'], 1)

        c1.refresh_from_db()
        c2.refresh_from_db()
        self.assertEqual(c1.status, Claim.Status.MANAGER_PENDING)
        self.assertEqual(c2.status, Claim.Status.MANAGER_PENDING)

        errors_page = self.client.get(payload['redirect_url'])
        content = errors_page.content.decode()
        self.assertIn('No decisions were applied (rolled back).', content)
        self.assertIn('Rolled Back', content)

        log = BulkUploadLog.objects.get(user=self.manager)
        self.assertEqual(log.outcome, BulkUploadLog.Outcome.ROLLED_BACK)
        self.assertEqual(log.saved_count, 0)
        self.assertEqual(log.error_count, 1)

    def test_dashboard_cards_show_cumulative_bulk_upload_counts(self):
        self.client.force_login(self.employee)

        initial_resp = self.client.get(reverse('expenses:dashboard'))
        self.assertEqual(initial_resp.status_code, 200)
        self.assertEqual(initial_resp.context['bulk_upload_stats']['upload_count'], 0)
        self.assertEqual(initial_resp.context['bulk_upload_stats']['total_rows'], 0)
        self.assertEqual(initial_resp.context['bulk_upload_stats']['saved_rows'], 0)
        self.assertEqual(initial_resp.context['bulk_upload_stats']['error_rows'], 0)

        upload_1 = _make_xlsx_upload(
            'batch1.xlsx',
            ['claim_id', 'title', 'claim_types', 'amount', 'description'],
            [
                ['CLM-501', 'Taxi Fare', 'Others', 25.00, 'Airport cab'],
                ['CLM-502', '', 'Food', 10.00, 'Missing title'],
                ['CLM-503', 'Lunch', 'Food', 30.00, 'Team lunch'],
            ],
        )
        self.client.post(reverse('expenses:bulk_create_claims'), {'file': upload_1})

        upload_2 = _make_xlsx_upload(
            'batch2.xlsx',
            ['claim_id', 'title', 'claim_types', 'amount', 'description'],
            [
                ['CLM-504', 'Hotel', 'Accommodation', 200.00, 'Client hotel'],
                ['CLM-505', 'Markers', 'Office Use', 12.00, 'Whiteboard markers'],
            ],
        )
        self.client.post(reverse('expenses:bulk_create_claims'), {'file': upload_2})

        dash_resp = self.client.get(reverse('expenses:dashboard'))
        stats = dash_resp.context['bulk_upload_stats']
        self.assertEqual(stats['upload_count'], 2)
        self.assertEqual(stats['claims_uploads'], 2)
        self.assertEqual(stats['decision_uploads'], 0)
        self.assertEqual(stats['total_rows'], 5)
        self.assertEqual(stats['saved_rows'], 4)
        self.assertEqual(stats['error_rows'], 1)
        self.assertEqual(dash_resp.context['last_bulk_upload'].filename, 'batch2.xlsx')

        html = dash_resp.content.decode()
        self.assertIn('Bulk Upload Summary', html)
        self.assertIn('Total Bulk Uploads', html)
        self.assertIn('Claims: 2 · Decisions: 0', html)
        self.assertIn('batch2.xlsx', html)

        # Other user's dashboard counts remain isolated
        self.client.force_login(self.other_employee)
        other_dash = self.client.get(reverse('expenses:dashboard'))
        self.assertEqual(other_dash.context['bulk_upload_stats']['upload_count'], 0)

    def test_dashboard_includes_decision_upload_counts_and_skips(self):
        c1 = Claim.objects.create(
            claim_id='CLM-601',
            title='Emp Claim 1',
            claim_types=Claim.ClaimTypes.FOOD,
            user=self.employee,
            amount=Decimal('45.00'),
            description='Dinner',
        )
        self.client.force_login(self.manager)

        decision_file_1 = _make_xlsx_upload(
            'mgr_batch1.xlsx',
            ['claim_id', 'actions'],
            [[c1.claim_id, 'Finance Pending']],
        )
        with self.assertLogs('expenses', level='INFO'):
            self.client.post(
                reverse('expenses:manager_bulk_decisions'),
                {'file': decision_file_1},
            )

        # Re-upload the same file -> 1 skipped idempotent
        decision_file_2 = _make_xlsx_upload(
            'mgr_batch2.xlsx',
            ['claim_id', 'actions'],
            [[c1.claim_id, 'Finance Pending']],
        )
        with self.assertLogs('expenses', level='INFO'):
            self.client.post(
                reverse('expenses:manager_bulk_decisions'),
                {'file': decision_file_2},
            )

        dash_resp = self.client.get(reverse('expenses:dashboard'))
        stats = dash_resp.context['bulk_upload_stats']
        self.assertEqual(stats['upload_count'], 2)
        self.assertEqual(stats['decision_uploads'], 2)
        self.assertEqual(stats['total_rows'], 2)
        self.assertEqual(stats['saved_rows'], 1)
        self.assertEqual(stats['skipped_rows'], 1)
        self.assertEqual(stats['error_rows'], 0)
        self.assertIn('Skipped (already processed): 1', dash_resp.content.decode())

    def test_ajax_decisions_modal_returns_approved_and_rejected_counts(self):
        c1 = Claim.objects.create(
            claim_id='CLM-701',
            title='Approve Claim 1',
            claim_types=Claim.ClaimTypes.FOOD,
            user=self.employee,
            amount=Decimal('25.00'),
            description='Breakfast',
        )
        c2 = Claim.objects.create(
            claim_id='CLM-702',
            title='Approve Claim 2',
            claim_types=Claim.ClaimTypes.OTHERS,
            user=self.employee,
            amount=Decimal('35.00'),
            description='Cab',
        )
        c3 = Claim.objects.create(
            claim_id='CLM-703',
            title='Reject Claim 3',
            claim_types=Claim.ClaimTypes.OFFICE_USE,
            user=self.employee,
            amount=Decimal('60.00'),
            description='Personal mouse',
        )
        c4 = Claim.objects.create(
            claim_id='CLM-704',
            title='Already Approved Claim 4',
            claim_types=Claim.ClaimTypes.FOOD,
            user=self.employee,
            amount=Decimal('15.00'),
            description='Tea',
            status=Claim.Status.FINANCE_PENDING,
            manager_approval=self.manager,
        )

        self.client.force_login(self.manager)
        upload = _make_xlsx_upload(
            'mgr_mixed_decisions.xlsx',
            ['claim_id', 'actions'],
            [
                [c1.claim_id, 'Finance Pending'],
                [c2.claim_id, 'Finance Pending'],
                [c3.claim_id, 'Rejected'],
                [c4.claim_id, 'Finance Pending'],
            ],
        )

        with self.assertLogs('expenses', level='INFO'):
            resp = self.client.post(
                reverse('expenses:manager_bulk_decisions'),
                {'file': upload, 'upload_id': 'decision-counts-1'},
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )

        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['mode'], 'decisions')
        self.assertEqual(payload['status_tone'], 'success')
        self.assertIsNone(payload['error_url'])
        self.assertEqual(
            payload['primary_url'],
            reverse('expenses:manager_pending_list'),
        )
        self.assertEqual(
            payload['stats'],
            {
                'filename': 'mgr_mixed_decisions.xlsx',
                'total_rows': 4,
                'success_count': 3,
                'approved_count': 2,
                'rejected_count': 1,
                'skipped_count': 1,
                'error_count': 0,
            },
        )
        self.assertIn('2 approved, 1 rejected', payload['summary_text'])

        # Both upload pages render the shared Bootstrap result modal and blocking overlay
        create_html = self.client.get(reverse('expenses:bulk_create_claims')).content.decode()
        mgr_html = self.client.get(reverse('expenses:manager_pending_list')).content.decode()
        self.assertIn('id="bulkResultModal"', create_html)
        self.assertIn('id="bulkResultModal"', mgr_html)
        self.assertIn('id="bulkProcessingOverlay"', create_html)
        self.assertIn('id="bulkProcessingOverlay"', mgr_html)

    def test_bulk_decisions_uses_constant_queries_without_n_plus_one(self):
        claims = Claim.objects.bulk_create(
            [
                Claim(
                    claim_id=f'CLM-BATCH-{i:03d}',
                    title=f'Batch Claim {i}',
                    claim_types=Claim.ClaimTypes.FOOD,
                    user=self.employee,
                    amount=Decimal('20.00'),
                    description='Meal',
                )
                for i in range(50)
            ]
        )
        self.client.force_login(self.manager)
        upload = _make_xlsx_upload(
            'batch_50_decisions.xlsx',
            ['claim_id', 'actions'],
            [[c.claim_id, 'Finance Pending' if i % 2 == 0 else 'Rejected'] for i, c in enumerate(claims)],
        )

        with self.assertLogs('expenses', level='INFO'):
            with self.assertNumQueries(13):
                resp = self.client.post(
                    reverse('expenses:manager_bulk_decisions'),
                    {'file': upload},
                )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            Claim.objects.filter(status=Claim.Status.FINANCE_PENDING).count(),
            25,
        )
        self.assertEqual(
            Claim.objects.filter(status=Claim.Status.REJECTED).count(),
            25,
        )

    def test_download_claim_template_includes_claim_types_dropdown(self):
        self.client.force_login(self.employee)

        response = self.client.get(reverse('expenses:download_claim_template'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertIn('claim_upload_template.xlsx', response['Content-Disposition'])

        workbook = openpyxl.load_workbook(io.BytesIO(response.content))
        sheet = workbook['Claims']
        self.assertEqual(
            [cell.value for cell in sheet[1]],
            ['claim_id', 'title', 'claim_types', 'amount', 'description'],
        )
        self.assertEqual(sheet['A2'].value, 'CLM-001')
        self.assertEqual(sheet['C2'].value, Claim.ClaimTypes.FOOD.value)

        validations = sheet.data_validations.dataValidation
        self.assertEqual(len(validations), 1)
        dv = validations[0]
        self.assertEqual(dv.type, 'list')
        self.assertEqual(dv.formula1, f'"{",".join(Claim.ClaimTypes.values)}"')
        self.assertEqual(str(dv.sqref), 'C2:C1048576')
        self.assertTrue(dv.showInputMessage)
        self.assertTrue(dv.showErrorMessage)

        # Downloaded template can be uploaded directly back to bulk_create_claims
        template_upload = SimpleUploadedFile(
            'claim_upload_template.xlsx',
            response.content,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        upload_resp = self.client.post(
            reverse('expenses:bulk_create_claims'),
            {'file': template_upload},
        )
        self.assertRedirects(upload_resp, reverse('expenses:my_claims'))
        self.assertEqual(Claim.objects.count(), 1)
        created = Claim.objects.get()
        self.assertEqual(created.claim_id, 'CLM-001')
        self.assertEqual(created.claim_types, Claim.ClaimTypes.FOOD)

    def test_export_manager_pending_preserves_actions_dropdown(self):
        claim = Claim.objects.create(
            claim_id='CLM-EXP-1',
            title='Pending Claim',
            claim_types=Claim.ClaimTypes.FOOD,
            user=self.employee,
            amount=Decimal('25.00'),
            description='Lunch',
        )
        self.client.force_login(self.manager)

        response = self.client.get(reverse('expenses:export_manager_pending'))

        self.assertEqual(response.status_code, 200)
        workbook = openpyxl.load_workbook(io.BytesIO(response.content))
        sheet = workbook['Manager Pending']
        self.assertEqual(sheet['A2'].value, claim.claim_id)
        validations = sheet.data_validations.dataValidation
        self.assertEqual(len(validations), 1)
        dv = validations[0]
        self.assertEqual(dv.type, 'list')
        self.assertEqual(dv.formula1, '"Finance Pending,Rejected"')
        self.assertEqual(str(dv.sqref), 'I2')

    def test_single_claim_submit_requires_unique_claim_id(self):
        self.client.force_login(self.employee)

        missing_resp = self.client.post(
            reverse('expenses:claim_submit'),
            {
                'claim_id': '',
                'title': 'Team Coffee',
                'claim_types': Claim.ClaimTypes.FOOD,
                'amount': '12.50',
                'description': 'Morning coffee',
            },
        )
        self.assertEqual(missing_resp.status_code, 200)
        self.assertIn('Claim ID is required.', missing_resp.content.decode())
        self.assertEqual(Claim.objects.count(), 0)

        ok_resp = self.client.post(
            reverse('expenses:claim_submit'),
            {
                'claim_id': 'CLM-SINGLE-1',
                'title': 'Team Coffee',
                'claim_types': Claim.ClaimTypes.FOOD,
                'amount': '12.50',
                'description': 'Morning coffee',
            },
        )
        self.assertRedirects(ok_resp, reverse('expenses:dashboard'))
        self.assertEqual(Claim.objects.count(), 1)
        self.assertEqual(Claim.objects.get().claim_id, 'CLM-SINGLE-1')

        dup_resp = self.client.post(
            reverse('expenses:claim_submit'),
            {
                'claim_id': 'CLM-SINGLE-1',
                'title': 'Duplicate ID',
                'claim_types': Claim.ClaimTypes.FOOD,
                'amount': '10.00',
                'description': 'Should fail',
            },
        )
        self.assertEqual(dup_resp.status_code, 200)
        self.assertEqual(Claim.objects.count(), 1)

    def test_bulk_create_rejects_missing_duplicate_and_existing_claim_id(self):
        Claim.objects.create(
            claim_id='CLM-EXISTING',
            title='Existing Claim',
            claim_types=Claim.ClaimTypes.FOOD,
            user=self.employee,
            amount=Decimal('15.00'),
            description='Already in DB',
        )
        self.client.force_login(self.employee)
        upload = _make_xlsx_upload(
            'claim_id_errors.xlsx',
            ['claim_id', 'title', 'claim_types', 'amount', 'description'],
            [
                ['', 'Missing ID', 'Food', 10.00, 'No ID'],
                ['CLM-DUP', 'First Dup', 'Food', 20.00, 'Valid'],
                ['CLM-DUP', 'Second Dup', 'Food', 30.00, 'Duplicate in file'],
                ['CLM-EXISTING', 'Already Exists', 'Food', 40.00, 'Existing ID'],
            ],
        )

        resp = self.client.post(
            reverse('expenses:bulk_create_claims'),
            {'file': upload},
            follow=True,
        )
        self.assertRedirects(resp, reverse('expenses:bulk_upload_errors'))
        self.assertEqual(Claim.objects.count(), 2)
        html = resp.content.decode()
        self.assertIn('Claim ID is mandatory.', html)
        self.assertIn('Duplicate claim_id', html)
        self.assertIn('already exists.', html)

    def test_search_query_matches_claim_id(self):
        Claim.objects.create(
            claim_id='CLM-SEARCH-99',
            title='Client Dinner',
            claim_types=Claim.ClaimTypes.FOOD,
            user=self.employee,
            amount=Decimal('75.00'),
            description='Dinner meeting',
        )
        Claim.objects.create(
            claim_id='CLM-OTHER-11',
            title='Office Supplies',
            claim_types=Claim.ClaimTypes.OFFICE_USE,
            user=self.employee,
            amount=Decimal('25.00'),
            description='Pens and pads',
        )

        self.client.force_login(self.employee)
        my_resp = self.client.get(reverse('expenses:my_claims'), {'q': 'SEARCH-99'})
        self.assertEqual(my_resp.status_code, 200)
        self.assertEqual(
            [c.claim_id for c in my_resp.context['page_obj']],
            ['CLM-SEARCH-99'],
        )

        self.client.force_login(self.manager)
        mgr_resp = self.client.get(reverse('expenses:manager_pending_list'), {'q': 'CLM-OTHER-11'})
        self.assertEqual(mgr_resp.status_code, 200)
        self.assertEqual(
            [c.claim_id for c in mgr_resp.context['page_obj']],
            ['CLM-OTHER-11'],
        )

    def test_navbar_pending_review_counts_and_99_plus_cap(self):
        finance_group, _ = Group.objects.get_or_create(name='Finance Manager')
        superadmin_group, _ = Group.objects.get_or_create(name='Superadmin')

        finance_user = User.objects.create_user(username='fin1', password='pw')
        finance_user.groups.add(finance_group)

        superadmin_user = User.objects.create_user(username='sup1', password='pw')
        superadmin_user.groups.add(superadmin_group)

        Claim.objects.bulk_create(
            [
                Claim(
                    claim_id=f'CLM-MGR-{i:03d}',
                    title=f'Mgr Pending {i}',
                    claim_types=Claim.ClaimTypes.FOOD,
                    user=self.employee,
                    amount=Decimal('10.00'),
                    description='Meal',
                    status=Claim.Status.MANAGER_PENDING,
                )
                for i in range(100)
            ]
        )
        Claim.objects.create(
            claim_id='CLM-FIN-001',
            title='Finance Pending 1',
            claim_types=Claim.ClaimTypes.FOOD,
            user=self.employee,
            amount=Decimal('20.00'),
            description='Lunch',
            status=Claim.Status.FINANCE_PENDING,
            manager_approval=self.manager,
        )
        Claim.objects.create(
            claim_id='CLM-SUP-001',
            title='Superadmin Pending 1',
            claim_types=Claim.ClaimTypes.OTHERS,
            user=self.manager,
            amount=Decimal('30.00'),
            description='Travel',
            status=Claim.Status.SUPERADMIN_PENDING,
        )

        self.client.force_login(self.manager)
        mgr_dash = self.client.get(reverse('expenses:dashboard'))
        self.assertEqual(mgr_dash.context['manager_pending_count'], 100)
        self.assertIn('99+', mgr_dash.content.decode())

        self.client.force_login(finance_user)
        fin_dash = self.client.get(reverse('expenses:dashboard'))
        self.assertEqual(fin_dash.context['finance_pending_count'], 1)
        self.assertIn('>1<', fin_dash.content.decode().replace(' ', '').replace('\n', ''))

        self.client.force_login(superadmin_user)
        sup_dash = self.client.get(reverse('expenses:dashboard'))
        self.assertEqual(sup_dash.context['superadmin_pending_count'], 1)
        self.assertIn('>1<', sup_dash.content.decode().replace(' ', '').replace('\n', ''))
