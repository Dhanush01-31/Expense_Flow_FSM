import csv
import io
import math
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django_fsm import TransitionNotAllowed

from .models import Expense, ExpenseApprovalLog


REQUIRED_COLUMNS = ["title", "amount", "expense_date"]
COLUMN_MAPPING = {
    "title": "title",
    "expense title": "title",
    "claim title": "title",
    "amount": "amount",
    "claim amount": "amount",
    "category": "category",
    "expense category": "category",
    "expense_date": "expense_date",
    "date": "expense_date",
    "expense date": "expense_date",
    "notes": "notes",
    "justification": "notes",
    "description": "notes",
}

VALID_CATEGORIES = {cat.value.lower(): cat.value for cat in Expense.Category}


XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%m-%d-%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%d %b %Y",
    "%d %B %Y",
    "%d-%b-%Y",
    "%b %d, %Y",
    "%B %d, %Y",
)


# --------------------------------------------------------------------------- #
# Tabular I/O helpers (pure Python: csv + openpyxl, no compiled dependencies)
# --------------------------------------------------------------------------- #

def is_blank(value) -> bool:
    """True for None, empty/whitespace strings and float NaN."""
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def _rows_from_matrix(matrix) -> tuple[list[str], list[tuple[int, dict]]]:
    """
    Convert a header row + data rows into (headers, [(sheet_row_number, row_dict)]).
    Completely empty rows are skipped; row numbers are 1-indexed with the header on row 1.
    """
    iterator = iter(matrix)
    header_row = next(iterator, None)
    if header_row is None:
        return [], []

    headers = ["" if is_blank(h) else str(h) for h in header_row]
    # Drop trailing unnamed columns
    while headers and not headers[-1]:
        headers.pop()

    rows = []
    for row_num, values in enumerate(iterator, start=2):
        values = list(values)
        if all(is_blank(v) for v in values):
            continue
        row = {}
        for col_idx, header in enumerate(headers):
            if not header or header in row:
                continue
            row[header] = values[col_idx] if col_idx < len(values) else None
        rows.append((row_num, row))
    return headers, rows


def read_tabular_file(file_obj) -> tuple[list[str], list[tuple[int, dict]]]:
    """
    Read an uploaded .csv or .xlsx file.
    Returns (headers, [(sheet_row_number, {header: value})]).
    Raises ValueError for unsupported formats.
    """
    file_name = getattr(file_obj, "name", "").lower()

    if file_name.endswith(".xlsx"):
        from openpyxl import load_workbook

        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        wb = load_workbook(io.BytesIO(file_obj.read()), read_only=True, data_only=True)
        try:
            ws = wb.worksheets[0]
            return _rows_from_matrix(ws.iter_rows(values_only=True))
        finally:
            wb.close()

    if file_name.endswith(".xls"):
        raise ValueError(
            "Legacy .xls files are not supported. Please re-save the file as .xlsx or .csv."
        )

    if file_name.endswith(".csv"):
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        raw = file_obj.read()
        if isinstance(raw, bytes):
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("cp1252", errors="replace")
        else:
            text = raw
        return _rows_from_matrix(csv.reader(io.StringIO(text, newline="")))

    raise ValueError("Unsupported file format. Please upload a .csv or .xlsx Excel file.")


def parse_date_value(value) -> date:
    """Parse a date from an Excel cell (datetime/date/serial number) or a text value."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        from openpyxl.utils.datetime import from_excel

        converted = from_excel(value)
        return converted.date() if isinstance(converted, datetime) else converted

    text = str(value).strip()
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        pass
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date: {value!r}")


def normalize_row_columns(row: dict) -> dict:
    """Normalize and rename column names to match Expense model fields."""
    normalized = {}
    for col, value in row.items():
        clean_name = str(col).strip().lower().replace("_", " ")
        standard_name = COLUMN_MAPPING.get(clean_name, clean_name.replace(" ", "_"))
        normalized.setdefault(standard_name, value)
    return normalized


def normalize_headers(headers: list[str]) -> list[str]:
    return list(normalize_row_columns({h: None for h in headers if h}).keys())


def parse_and_validate_row(row: dict, row_idx: int) -> tuple[dict | None, list[str]]:
    """Validate a single row from the uploaded file."""
    errors = []

    # 1. Title validation
    raw_title = row.get("title")
    if is_blank(raw_title):
        errors.append("Title is required.")
        title = ""
    else:
        title = str(raw_title).strip()
        if len(title) > 160:
            errors.append("Title exceeds maximum length of 160 characters.")

    # 2. Amount validation
    raw_amount = row.get("amount")
    amount = None
    if is_blank(raw_amount):
        errors.append("Amount is required.")
    else:
        try:
            clean_amount = str(raw_amount).replace("$", "").replace(",", "").strip()
            amount = Decimal(clean_amount).quantize(Decimal("0.01"))
            if not amount.is_finite():
                raise InvalidOperation
            if amount <= Decimal("0.00"):
                errors.append("Amount must be greater than 0.00.")
        except (InvalidOperation, ValueError):
            amount = None
            errors.append(f"Invalid amount value: '{raw_amount}'.")

    # 3. Category validation
    raw_category = row.get("category", "")
    if is_blank(raw_category):
        category = Expense.Category.OTHER
    else:
        cleaned_cat = str(raw_category).strip().lower()
        category = VALID_CATEGORIES.get(cleaned_cat, Expense.Category.OTHER)

    # 4. Expense date validation
    raw_date = row.get("expense_date")
    parsed_date = None
    if is_blank(raw_date):
        errors.append("Expense date is required.")
    else:
        try:
            parsed_date = parse_date_value(raw_date)
        except Exception:
            errors.append(f"Invalid date format: '{raw_date}'. Use YYYY-MM-DD.")

    # 5. Notes
    raw_notes = row.get("notes", "")
    notes = "" if is_blank(raw_notes) else str(raw_notes).strip()

    if errors:
        return None, errors

    return {
        "title": title,
        "amount": amount,
        "category": category,
        "expense_date": parsed_date,
        "notes": notes,
    }, []


def process_bulk_expense_file(
    file_obj,
    user,
    submit_immediately: bool = True,
    atomic: bool = True,
) -> dict:
    """
    Parse an uploaded CSV/Excel file and create Expense records.
    If submit_immediately is True, triggers the FSM submit() transition into PENDING_L1.
    """
    try:
        headers, raw_rows = read_tabular_file(file_obj)
    except ValueError as exc:
        return {
            "success": False,
            "error_message": str(exc),
            "created_expenses": [],
            "failed_rows": [],
        }
    except Exception as exc:
        return {
            "success": False,
            "error_message": f"Failed to parse file: {str(exc)}",
            "created_expenses": [],
            "failed_rows": [],
        }

    if not raw_rows:
        return {
            "success": False,
            "error_message": "The uploaded file contains no data.",
            "created_expenses": [],
            "failed_rows": [],
        }

    # Normalize column headers
    normalized_headers = normalize_headers(headers)

    missing_cols = [col for col in REQUIRED_COLUMNS if col not in normalized_headers]
    if missing_cols:
        return {
            "success": False,
            "error_message": f"Missing required columns: {', '.join(missing_cols)}. File must have Title, Amount, and Expense Date.",
            "created_expenses": [],
            "failed_rows": [],
        }

    validated_items = []
    failed_rows = []

    for excel_row_num, raw_row in raw_rows:  # header is row 1
        row = normalize_row_columns(raw_row)
        data, errors = parse_and_validate_row(row, excel_row_num)
        if errors:
            raw_title = row.get("title")
            failed_rows.append({
                "row": excel_row_num,
                "title": "" if is_blank(raw_title) else str(raw_title),
                "errors": errors,
            })
        else:
            validated_items.append((excel_row_num, data))

    # If atomic mode is requested and there are errors, reject all
    if atomic and failed_rows:
        return {
            "success": False,
            "error_message": f"{len(failed_rows)} row(s) failed validation. No expenses were imported.",
            "created_expenses": [],
            "failed_rows": failed_rows,
        }

    created_expenses = []

    try:
        with transaction.atomic():
            target_state = Expense.State.PENDING_L1 if submit_immediately else Expense.State.DRAFT
            expenses_to_create = [
                Expense(
                    owner=user,
                    title=item_data["title"],
                    amount=item_data["amount"],
                    category=item_data["category"],
                    expense_date=item_data["expense_date"],
                    notes=item_data["notes"],
                    state=target_state,
                )
                for _, item_data in validated_items
            ]

            created_expenses = Expense.objects.bulk_create(expenses_to_create, batch_size=1000)

            if submit_immediately:
                logs_to_create = [
                    ExpenseApprovalLog(
                        expense=exp,
                        actor=user,
                        action="Submitted Claim",
                        from_state=Expense.State.DRAFT,
                        to_state=Expense.State.PENDING_L1,
                        comment="Submitted for L1 approval (Bulk Import).",
                    )
                    for exp in created_expenses
                ]
                ExpenseApprovalLog.objects.bulk_create(logs_to_create, batch_size=1000)

    except (TransitionNotAllowed, ValidationError, Exception) as exc:
        return {
            "success": False,
            "error_message": f"Database transaction failed: {str(exc)}",
            "created_expenses": [],
            "failed_rows": failed_rows,
        }

    return {
        "success": True,
        "error_message": None,
        "created_expenses": created_expenses,
        "failed_rows": failed_rows,
    }


def _thin_border():
    from openpyxl.styles import Border, Side

    side = Side(style="thin", color="CBD5E1")
    return Border(left=side, right=side, top=side, bottom=side)


def _workbook_bytes(wb) -> bytes:
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def generate_sample_template(file_format: str = "csv", blank: bool = False) -> tuple[bytes, str, str]:
    """
    Generate a sample or blank CSV / Excel file for users to download as a bulk upload template.
    Returns (bytes_data, content_type, filename).
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    columns = ["Title", "Amount", "Category", "Expense Date", "Notes"]

    if blank:
        sample_rows = []
        file_prefix = "expense_claims_blank_template"
    else:
        sample_rows = [
            ["Roundtrip flight to Client HQ", 350.00, "Travel", "2026-11-01", "Quarterly business review on-site"],
            ["Client Onboarding Dinner", 85.50, "Meals", "2026-11-02", "Dinner with client stakeholders"],
            ["Ergonomic Monitor & USB-C Cable", 69.99, "Supplies", "2026-11-03", "Hardware accessories for workstation"],
            ["Cloud IDE Annual Subscription", 120.00, "Software", "2026-11-04", "Developer team cloud tooling fee"],
            ["Taxi commute to regional office", 24.50, "Travel", "2026-11-05", "Taxi receipt attached"],
        ]
        file_prefix = "expense_claims_sample_template"

    if file_format.lower() not in ("xlsx", "excel"):
        csv_buffer = io.StringIO()
        writer = csv.writer(csv_buffer, lineterminator="\n")
        writer.writerow(columns)
        for row in sample_rows:
            writer.writerow([f"{v:.2f}" if isinstance(v, float) else v for v in row])
        return csv_buffer.getvalue().encode("utf-8"), "text/csv", f"{file_prefix}.csv"

    wb = Workbook()

    # 1. Main Claims sheet
    ws_claims = wb.active
    ws_claims.title = "Expense Claims"
    ws_claims.append(columns)
    for row in sample_rows:
        ws_claims.append(row)

    header_font = Font(name="Segoe UI", size=11, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    thin_border = _thin_border()

    ws_claims.row_dimensions[1].height = 28
    for cell in ws_claims[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = thin_border

    col_widths = {"A": 36, "B": 16, "C": 18, "D": 18, "E": 45}
    for col_letter, width in col_widths.items():
        ws_claims.column_dimensions[col_letter].width = width

    if sample_rows:
        for row in ws_claims.iter_rows(min_row=2, max_row=len(sample_rows) + 1):
            for cell in row:
                cell.border = thin_border
                cell.font = Font(name="Segoe UI", size=10)
                if cell.column_letter == "B":
                    cell.number_format = "$#,##0.00"
                    cell.alignment = Alignment(horizontal="right")
                elif cell.column_letter in ("C", "D"):
                    cell.alignment = Alignment(horizontal="center")

    # 2. Instructions & Categories sheet
    ws_inst = wb.create_sheet("Instructions & Categories")
    ws_inst.append(["Field / Topic", "Requirement", "Format & Instructions"])
    instructions = [
        ("Title", "Required", "Short descriptive summary of claim (up to 160 characters)"),
        ("Amount", "Required", "Positive decimal amount greater than 0.00 (e.g. 150.50)"),
        ("Category", "Optional", "One of: Travel, Meals, Supplies, Software, Other (defaults to Other)"),
        ("Expense Date", "Required", "Date of expense in YYYY-MM-DD format (or standard Excel date)"),
        ("Notes", "Optional", "Any justification, notes, or memo"),
        ("Allowed Category: Travel", "Choice", "Flights, train tickets, cabs, hotels, and fuel"),
        ("Allowed Category: Meals", "Choice", "Business dining, client lunches, catering"),
        ("Allowed Category: Supplies", "Choice", "Office equipment, monitors, stationery, hardware"),
        ("Allowed Category: Software", "Choice", "SaaS software, licenses, cloud subscriptions"),
        ("Allowed Category: Other", "Choice", "Any other qualifying corporate expense"),
        ("Workflow Note", "Info", "Submitting with 'Submit immediately' routes directly to Level 1 Approval (Team Lead)"),
    ]
    for row in instructions:
        ws_inst.append(row)

    ws_inst.row_dimensions[1].height = 28
    for cell in ws_inst[1]:
        cell.font = header_font
        cell.fill = PatternFill(start_color="334155", end_color="334155", fill_type="solid")
        cell.alignment = Alignment(horizontal="center", vertical="center")

    ws_inst.column_dimensions["A"].width = 28
    ws_inst.column_dimensions["B"].width = 16
    ws_inst.column_dimensions["C"].width = 65

    return _workbook_bytes(wb), XLSX_CONTENT_TYPE, f"{file_prefix}.xlsx"


def generate_pending_reviews_excel(expenses_queryset, reviewer_user) -> tuple[bytes, str, str]:
    """
    Export the pending claims for the current approver into an Excel spreadsheet (.xlsx),
    with an 'Action' column that has an embedded dropdown for [Approved, Rejected, Send Back].
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    columns = [
        "Claim ID", "Title", "Claimant", "Amount ($)", "Category",
        "Expense Date", "Current State", "Review Comment", "Action",
    ]
    rows = [
        [
            exp.pk,
            exp.title,
            exp.owner.username,
            float(exp.amount),
            exp.get_category_display(),
            exp.expense_date.strftime("%Y-%m-%d"),
            exp.get_state_display(),
            None,  # Review Comment
            None,  # Action - filled by reviewer via dropdown
        ]
        for exp in expenses_queryset
    ]

    wb = Workbook()
    ws = wb.active
    ws.title = "Pending Approvals"
    ws.append(columns)
    for row in rows:
        ws.append(row)

    # Styles
    header_font = Font(name="Segoe UI", size=11, bold=True, color="FFFFFF")
    standard_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    action_fill = PatternFill(start_color="B45309", end_color="B45309", fill_type="solid")  # Amber/Orange
    thin_border = _thin_border()

    ws.row_dimensions[1].height = 28

    # Style headers
    for cell in ws[1]:
        cell.font = header_font
        cell.border = thin_border
        cell.alignment = Alignment(horizontal="center", vertical="center")
        if cell.value == "Action":
            cell.fill = action_fill
            cell.value = "Action (Select Below)"
        else:
            cell.fill = standard_fill

    col_widths = {
        "A": 12,  # Claim ID
        "B": 32,  # Title
        "C": 18,  # Claimant
        "D": 15,  # Amount
        "E": 16,  # Category
        "F": 16,  # Expense Date
        "G": 24,  # Current State
        "H": 35,  # Review Comment
        "I": 24,  # Action
    }
    for col_letter, width in col_widths.items():
        ws.column_dimensions[col_letter].width = width

    # Style data rows
    max_row = max(len(rows) + 1, 2)
    for row in ws.iter_rows(min_row=2, max_row=max_row, max_col=len(columns)):
        for cell in row:
            cell.border = thin_border
            cell.font = Font(name="Segoe UI", size=10)
            if cell.column_letter == "A":
                cell.alignment = Alignment(horizontal="center")
            elif cell.column_letter == "D":
                cell.number_format = "$#,##0.00"
                cell.alignment = Alignment(horizontal="right")
            elif cell.column_letter in ("E", "F"):
                cell.alignment = Alignment(horizontal="center")

    # Data Validation dropdown for the Action column (Column I)
    dv = DataValidation(
        type="list",
        formula1='"Approved,Rejected,Send Back"',
        allow_blank=True,
    )
    dv.error = "Please select either Approved, Rejected, or Send Back from the dropdown."
    dv.errorTitle = "Invalid Decision Action"
    dv.prompt = "Choose Approved, Rejected, or Send Back"
    dv.promptTitle = "Approval Action"
    ws.add_data_validation(dv)

    validation_end_row = max(len(rows) + 20, 100)
    dv.add(f"I2:I{validation_end_row}")

    filename = f"pending_claims_review_{reviewer_user.username}.xlsx"
    return _workbook_bytes(wb), XLSX_CONTENT_TYPE, filename



def process_bulk_review_excel(file_obj, reviewer_user) -> dict:
    """
    Process an uploaded Excel file where the reviewer has selected
    'Approved', 'Rejected', or 'Send Back' in the 'Action' column.
    Executes the corresponding django-fsm-2 transitions with audit logs.
    """
    from django_fsm import can_proceed, has_transition_perm

    file_name = getattr(file_obj, "name", "").lower()
    if not file_name.endswith(".xlsx"):
        return {
            "success": False,
            "error_message": "Unsupported file format. Please upload an Excel (.xlsx) file.",
            "approved": [],
            "rejected": [],
            "sent_back": [],
            "skipped": [],
            "errors": [],
        }

    try:
        headers, raw_rows = read_tabular_file(file_obj)
    except Exception as exc:
        return {
            "success": False,
            "error_message": f"Could not read Excel file: {str(exc)}",
            "approved": [],
            "rejected": [],
            "sent_back": [],
            "skipped": [],
            "errors": [],
        }

    if not raw_rows:
        return {
            "success": False,
            "error_message": "The uploaded spreadsheet contains no data rows.",
            "approved": [],
            "rejected": [],
            "sent_back": [],
            "skipped": [],
            "errors": [],
        }

    # Normalize column names
    col_map = {}
    for col in headers:
        if not col:
            continue
        clean = str(col).strip().lower().replace("_", " ")
        if "claim id" in clean or clean == "id":
            col_map[col] = "claim_id"
        elif "action" in clean:
            col_map[col] = "action"
        elif "comment" in clean or "note" in clean:
            col_map[col] = "comment"
        elif "title" in clean:
            col_map[col] = "title"

    mapped_columns = set(col_map.values())
    if "claim_id" not in mapped_columns or "action" not in mapped_columns:
        return {
            "success": False,
            "error_message": "Required columns 'Claim ID' and 'Action' were not found in the spreadsheet.",
            "approved": [],
            "rejected": [],
            "sent_back": [],
            "skipped": [],
            "errors": [],
        }

    approved = []
    rejected = []
    sent_back = []
    skipped = []
    errors = []

    for excel_row_num, raw_row in raw_rows:
        row = {}
        for col, value in raw_row.items():
            key = col_map.get(col)
            if key and key not in row:
                row[key] = value

        raw_id = row.get("claim_id")
        raw_action = row.get("action")
        raw_comment = row.get("comment", "")
        comment = "" if is_blank(raw_comment) else str(raw_comment).strip()

        # If ID is missing or blank, skip
        if is_blank(raw_id):
            continue

        try:
            id_value = Decimal(str(raw_id).strip())
            if id_value != id_value.to_integral_value():
                raise ValueError
            claim_id = int(id_value)
        except (InvalidOperation, ValueError, TypeError):
            errors.append({
                "row": excel_row_num,
                "id": str(raw_id),
                "error": f"Invalid Claim ID: '{raw_id}' is not an integer.",
            })
            continue

        # If Action is empty / NaN / blank, skip without error (reviewer didn't touch it)
        if is_blank(raw_action) or str(raw_action).strip() in ("-", "None"):
            skipped.append({
                "row": excel_row_num,
                "id": claim_id,
                "reason": "No action specified (blank).",
            })
            continue

        action_str = str(raw_action).strip().lower()

        # Retrieve and lock expense
        try:
            with transaction.atomic():
                try:
                    expense = Expense.objects.select_for_update().get(pk=claim_id)
                except Expense.DoesNotExist:
                    errors.append({
                        "row": excel_row_num,
                        "id": claim_id,
                        "error": f"Claim #{claim_id} does not exist.",
                    })
                    continue

                # 1. ACTION: APPROVE
                if "approve" in action_str:
                    approve_dispatch = {
                        Expense.State.PENDING_L1: (expense.approve_l1, "L1 Approved"),
                        Expense.State.PENDING_L2: (expense.approve_l2, "L2 Approved"),
                        Expense.State.PENDING_L3: (expense.approve_l3, "L3 Approved"),
                        Expense.State.PENDING_L4: (expense.approve_l4, "L4 Approved"),
                        Expense.State.PENDING_FN: (expense.approve_fn, "Finance Approved"),
                    }
                    entry = approve_dispatch.get(expense.state)
                    if not entry:
                        errors.append({
                            "row": excel_row_num,
                            "id": claim_id,
                            "error": f"Claim #{claim_id} is in state '{expense.get_state_display()}' and cannot be approved.",
                        })
                        continue

                    method, transition_label = entry
                    if not (can_proceed(method) and has_transition_perm(method, reviewer_user)):
                        errors.append({
                            "row": excel_row_num,
                            "id": claim_id,
                            "error": f"You do not have permission to approve Claim #{claim_id} at state '{expense.get_state_display()}'.",
                        })
                        continue

                    method(user=reviewer_user, comment=comment or f"Bulk approved via Excel by {reviewer_user.username}")
                    expense.save()
                    approved.append({
                        "row": excel_row_num,
                        "id": claim_id,
                        "title": expense.title,
                        "new_state": expense.get_state_display(),
                        "comment": comment,
                    })

                # 2. ACTION: REJECT
                elif "reject" in action_str:
                    if not (can_proceed(expense.reject) and has_transition_perm(expense.reject, reviewer_user)):
                        errors.append({
                            "row": excel_row_num,
                            "id": claim_id,
                            "error": f"You do not have permission to reject Claim #{claim_id} at current state.",
                        })
                        continue

                    reject_comment = comment or f"Bulk rejected via Excel by {reviewer_user.username}"
                    expense.reject(user=reviewer_user, comment=reject_comment)
                    expense.save()
                    rejected.append({
                        "row": excel_row_num,
                        "id": claim_id,
                        "title": expense.title,
                        "comment": reject_comment,
                    })

                # 3. ACTION: SEND BACK
                elif "send" in action_str or "back" in action_str:
                    if not (can_proceed(expense.send_back) and has_transition_perm(expense.send_back, reviewer_user)):
                        errors.append({
                            "row": excel_row_num,
                            "id": claim_id,
                            "error": f"You do not have permission to send Claim #{claim_id} back to Draft.",
                        })
                        continue

                    sendback_comment = comment or f"Bulk sent back to Draft via Excel by {reviewer_user.username}"
                    expense.send_back(user=reviewer_user, comment=sendback_comment)
                    expense.save()
                    sent_back.append({
                        "row": excel_row_num,
                        "id": claim_id,
                        "title": expense.title,
                        "comment": sendback_comment,
                    })

                else:
                    errors.append({
                        "row": excel_row_num,
                        "id": claim_id,
                        "error": f"Unrecognized action '{raw_action}'. Choose Approved, Rejected, or Send Back.",
                    })

        except TransitionNotAllowed as t_err:
            errors.append({
                "row": excel_row_num,
                "id": claim_id,
                "error": f"Transition not allowed from current state: {str(t_err)}",
            })
        except Exception as exc:
            errors.append({
                "row": excel_row_num,
                "id": claim_id,
                "error": f"Failed to process: {str(exc)}",
            })

    return {
        "success": True if (approved or rejected or sent_back) and not errors else (False if errors and not (approved or rejected) else True),
        "approved": approved,
        "rejected": rejected,
        "sent_back": sent_back,
        "skipped": skipped,
        "errors": errors,
        "error_message": f"{len(errors)} error(s) encountered." if errors else None,
    }


