# Expense Management with django-fsm-2

A robust Django expense-management application using `django-fsm-2` (Django Finite State Machine) featuring a multi-tier approval pipeline.

---

## Workflow Architecture

```
Draft ──submit()──> Pending L1 ──approve_l1()──> Pending L2 ──approve_l2()──> Pending L3 ──approve_l3()──> Pending L4 ──approve_l4()──> Pending Finance ──approve_fn()──> Approved
  │                      │                             │                             │                             │                             │
  │                      ├───────────reject()──────────┼─────────────────────────────┼─────────────────────────────┼─────────────────────────────┴───────────> Rejected
  │                      │                             │                             │                             │                             │
  └<─────────────────────┴──────────send_back()────────┴─────────────────────────────┴─────────────────────────────┴─────────────────────────────┴─────────── (Back to Draft)
```

### States
1. **`draft`** &mdash; Initial state. Claimant creates, edits, and attaches justification.
2. **`pending_l1`** &mdash; Awaiting Level 1 (Team Lead) review.
3. **`pending_l2`** &mdash; Awaiting Level 2 (Department Head) review.
4. **`pending_l3`** &mdash; Awaiting Level 3 (Director) review.
5. **`pending_l4`** &mdash; Awaiting Level 4 (VP / Executive) review.
6. **`pending_fn`** &mdash; Awaiting Finance (FN) review & disbursement verification.
7. **`approved`** &mdash; Fully approved claim ready for payout.
8. **`rejected`** &mdash; Claim rejected at any stage with required feedback comments.

---

## Key django-fsm-2 Features Demonstrated

- **`FSMField(protected=True)`**: Blocks direct state assignment (`expense.state = "approved"` raises `AttributeError`). Transitions are strictly guarded.
- **`@transition(...)`**: Enforces strict lifecycle sources and targets. Attempting to skip levels (e.g. L1 to FN) raises `TransitionNotAllowed`.
- **Role-based Permissions (`permission=...`)**:
  - `can_submit_claim`: Only claim owner.
  - `can_approve_l1`: Users in `L1_Approver` group (cannot self-approve).
  - `can_approve_l2`: Users in `L2_Approver` group.
  - `can_approve_l3`: Users in `L3_Approver` group.
  - `can_approve_l4`: Users in `L4_Approver` group.
  - `can_approve_fn`: Users in `Finance_Approver` group.
- **Audit Trail (`ExpenseApprovalLog`)**: Immutable history capturing the actor, timestamp, previous state, new state, and review comments for every transition.
- **Visual Pipeline Stepper**: Bootstrap 5 progress stepper reflecting current status in real time.
- **Bulk Claims Upload with Pandas**: Import batches of claims via CSV or Excel (`.csv`, `.xlsx`). Automatically validates dates, amounts, categories, and immediately submits them into the `Pending L1` FSM workflow (or saves them as Draft). Downloadable sample templates included.

---

## Quick Setup & Demo

### 1. Setup Database & Pre-configured Demo Accounts
Run the setup command to automatically create approval groups and test accounts:

```powershell
.\.venv\Scripts\Activate.ps1
python manage.py migrate
python manage.py setup_demo
```

### 2. Demo Accounts (Password: `pass1234` for all)
| Username | Role | Responsibility |
|---|---|---|
| `emp1` | Regular Employee | Submits claims |
| `emp2` | Regular Employee | Submits claims |
| `l1_lead` | Level 1 Approver | Team Lead |
| `l2_manager` | Level 2 Approver | Department Head |
| `l3_director` | Level 3 Approver | Director |
| `l4_vp` | Level 4 Approver | Vice President |
| `finance_admin` | Finance Approver | Final disbursement |
| `admin` (pwd: `admin1234`) | Superuser | System Administrator |

> **Pro-Tip**: Use the **Switch Demo User** dropdown in the navigation bar to switch between claimant and approvers instantly without re-logging in.

### 3. Run the Development Server
```powershell
python manage.py runserver
```
Visit <http://127.0.0.1:8000/> to log in.

### 4. Bulk Upload Claims via Pandas
1. Click **Bulk Upload** in the navigation bar or dashboard (<http://127.0.0.1:8000/expenses/bulk-upload/>).
2. Download the sample CSV or Excel template.
3. Upload your file with columns: `Title`, `Amount`, `Category`, `Expense Date`, and optional `Notes`.
4. Choose whether to submit immediately for **Level 1 Review** (`Pending L1`) or import as `Draft`.
5. Pandas parses, type-checks, and validates each row inside an atomic transaction, generating FSM audit logs for submitted claims.

### 5. Approver Batch Review via Excel with Dropdown Actions
1. When signed in as an Approver (L1, L2, L3, L4, or Finance), the dashboard displays pending claims.
2. Click **Download for Excel Review (.xlsx)** (<http://127.0.0.1:8000/expenses/pending/download-excel/>).
3. The downloaded spreadsheet includes an **Action** column with an embedded Excel dropdown (`Approved`, `Rejected`, `Send Back`).
4. Select actions, optionally add review comments, and save.
5. Upload the file to **Bulk Review** (<http://127.0.0.1:8000/expenses/pending/bulk-review/>) to execute all FSM transitions in batch with audit trail logs.

---

## Running Automated Tests

```powershell
python manage.py test
```

Tests cover:
- State machine lifecycle (Draft &rarr; L1 &rarr; L2 &rarr; L3 &rarr; L4 &rarr; FN &rarr; Approved)
- Protection against direct state modification
- Illegal stage skipping rejection
- Role permission boundary checks (non-approvers and self-approvals blocked)
- Rejection and Send Back to Draft handling
- Full audit log tracking
