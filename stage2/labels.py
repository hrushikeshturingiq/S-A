"""ONE place for plain-language wording of every internal code the user could otherwise see.

The user must never have to read a code like ``both_debit_and_credit``. The web UI (``frontend/labels.js``) fetches this
table from ``GET /api/labels``; exports and PDFs use ``label()`` directly. To add a code: add one line to ``LABELS``.

``label(code)`` never returns a raw snake_case code: unknown codes fall back to "Both debit and credit"-style text
(underscores -> spaces, first letter capitalised). Pattern codes (``covered_by_<rule>``, ``no_<role>_column``,
``in_<n>_case_accounts``, ``csv_encoding_<x>``, ``csv_delimiter_<x>``, ``reconciliation_<status>``) are handled in
``label()``. This file contains no document content.
"""
from __future__ import annotations

import re

# --------------------------------------------------------------------------------------------- reasons on rows / statements
_ROW = {
    "both_debit_and_credit": "The row shows both a debit and a credit amount; one of them may belong to a neighbouring row",
    "ambiguous_day_month": "The date could be read as day-month or month-day; check it against the statement",
    "day_month_swapped": "Day and month were swapped to make the date valid",
    "invalid_date": "The date could not be read as a valid date",
    "not_a_date": "The date cell does not look like a date",
    "unknown_month": "The month name in the date is not recognised",
    "date_missing": "The row has no date",
    "date_inherited": "The date is printed once per day; this row uses the date of the row above",
    "zero_amount": "The amount is zero",
    "amount_missing": "No amount could be read for this row",
    "balance_break": "The printed balance does not match the previous balance plus this transaction",
    "row_break": "The balance on this row does not follow from the previous row",
    "reconciliation_unchecked": "The balance of this row could not be checked",
    "reconciliation_break": "The balances do not add up (reconciliation break)",
    "reconciliation_ok": "The balances add up",
    "reconciliation_unchecked_statement": "The statement balances could not be checked",
    "transactions_need_review": "Some transactions need a manual check against the statement",
    "low_confidence": "The reading confidence for this row is low; check it against the statement",
    "direction_from_sign": "Debit or credit was decided from the minus sign of the amount",
    "direction_from_balance": "Debit or credit was decided from the change in balance",
    "irregular_grouping": "The amount has unusual digit grouping (for example commas in odd places)",
    "more_than_2_decimals": "The amount has more than two decimal places",
    "sign_conflicts_drcr": "The minus sign and the Dr/Cr marker disagree",
    "negative_sign": "The amount carries a minus sign",
    "schema_problem": "The row failed an internal consistency check",
    "narration_continues_next_page": "The narration continues on the next page and was joined",
    "narration_unparsed": "The narration could not be split into counterparty and reference",
    "channel_keyword_only": "The payment channel was guessed from a keyword only",
    "counterparty_key_from_alias": "The counterparty was matched to a name seen with the same UPI ID",
    "header_inherited": "The column headings were taken from the previous page",
    "no_header_found": "No column heading row was found in this table",
    "no_amount_column": "No amount column was found in this table",
    "no_narration_column": "No narration column was found in this table",
    "no_balance_column": "No balance column was found in this table",
    "no_date_column": "No date column was found in this table",
    "pending_amount": "The amount is on a following line of the row",
    "empty": "Empty",
    # statement level
    "statement_newest_first_reordered": "The statement lists the newest rows first; rows were put in date order",
    "opening_balance_derived": "The opening balance was worked out from the first row (it is not printed)",
    "closing_differs_from_last_row_balance": "The printed closing balance differs from the balance on the last row",
    "no_transactions_found": "No transactions were found in this file",
    "no_tables": "No table was found in this file",
    "no_file": "The file could not be found",
    "unmapped_table": "A table whose columns could not be recognised was skipped",
    "repeated_header": "Column headings repeated on a new page",
    "pre_header": "Lines above the column headings",
    "blank": "Blank rows",
    "opening_row": "Opening balance row",
    "closing_row": "Closing balance row",
    "page_total": "Page total row",
    "no_amount": "Rows without an amount",
    "row_breaks": "Rows whose balance does not follow",
    "unchecked_rows": "Rows that could not be checked",
}

# --------------------------------------------------------------------------------------------- Stage 1 (reading the file)
_STAGE1 = {
    "text_only_in_margin": "The page has text only in its margin, so it was read as a picture (OCR)",
    "image_covers_page": "A scanned image covers the page, so it was read as a picture (OCR)",
    "legacy_font": "The page uses an old non-Unicode font whose text layer cannot be trusted, so it was read as a picture (OCR)",
    "no_text": "The page has no text layer",
    "too_few_chars": "The page has too little text",
    "low_cleanliness": "The text layer looks garbled",
    "low_printable": "The text layer contains many unprintable characters",
    "low_wordlike": "The text layer does not look like real words",
    "text_layer_over_scan": "The page has a clean text layer on top of a scan; the text layer was used",
    "text_layer_sparse_page": "A short page; its text layer was used",
    "text_layer": "Read from the text layer",
    "needs_ocr": "Needs reading as a picture (OCR)",
    "ocr": "Read as a picture (OCR)",
    "rescan_required": "The scan quality is too low; please re-scan or ask for a better copy",
    "blur_low": "The image is blurred",
    "resolution_low": "The image resolution is too low",
    "dpi_low": "The scan resolution (dpi) is too low",
    "too_dark": "The image is too dark",
    "too_bright": "The image is too bright",
    "not_a_scan": "Not a scanned page, so image clean-up was not needed",
    "ocr_engine_error": "The text-recognition engine failed on this page",
    "ocr_engine_error_memory": "The text-recognition engine ran out of memory on this page",
    "ocr_retried_smaller_detection": "Text recognition was retried at lower detail after an error",
    "ocr_retry_smaller": "Text recognition was retried at lower detail after an error",
    "structure_engine_error": "The table-recognition engine failed on this page",
    "model_not_installed": "The recognition model for this script is not installed",
    "no_text_found": "No text was found on the page",
    "page_timeout": "The page took too long to read and was stopped",
    "damaged_page": "The page is damaged and could not be read",
    "worker_crashed": "The reading process stopped unexpectedly on this file",
    "worker_memory_limit": "The file needed more memory than allowed and was stopped",
    "extension_mismatch": "The file name ending does not match what the file really is",
    "unknown_extension": "The file name ending is not recognised",
    "empty_file": "The file is empty",
    "file_too_large": "The file is larger than the allowed size",
    "image_too_large": "The image is larger than the allowed size",
    "too_many_pages": "The file has more pages than allowed",
    "too_many_frames": "The image has more frames than allowed",
    "limit_exceeded": "A safety limit was exceeded",
    "unsupported_content": "The file type is not supported",
    "encrypted_pdf": "The PDF is password protected",
    "encrypted_workbook": "The Excel file is password protected",
    "encrypted_office": "The Office file is password protected",
    "needs_password": "A password is needed to open this file",
    "damaged_pdf": "The PDF is damaged",
    "damaged_image": "The image is damaged",
    "damaged_archive": "The compressed file is damaged",
    "damaged_workbook": "The Excel file is damaged",
    "damaged_csv": "The CSV file is damaged",
    "no_pages": "The file has no pages",
    "no_readable_pages": "None of the pages could be read",
    "opened_no_pages": "The file opened but has no pages",
    "pdf_repaired": "The PDF was damaged and was repaired before reading",
    "page_retry_rewritten": "A failed page was read again from a repaired copy",
    "image_repaired_truncated": "A cut-off image was repaired before reading",
    "image_decoded_by_fallback": "The image was opened with a backup method",
    "unsafe_archive": "The compressed file looks unsafe and was not opened",
    "hostile_content": "The file contains unsafe content and was not opened",
    "contains_macros": "The file contains macros (they were not run)",
    "external_links_ignored": "Links to other files were ignored",
    "hidden_sheets": "The workbook has hidden sheets (they were read)",
    "hidden_rows_or_cols": "The sheet has hidden rows or columns (they were read)",
    "merged_cells": "The sheet has merged cells",
    "formula_no_cached_value": "A formula has no saved result, so it is empty",
    "formulas_not_recalculated": "Formulas were not recalculated; saved values were used",
    "sheet_protected": "The sheet is protected",
    "chartsheet_not_read": "A chart sheet was not read",
    "xls_formatting_unavailable": "Formatting information is not available in this old Excel format",
    "excel_reader_not_installed": "Excel reading is not available on this computer",
    "excel_timeout": "The Excel file took too long to read",
    "too_many_sheets": "The workbook has more sheets than allowed",
    "too_many_rows": "The sheet has more rows than allowed",
    "too_many_cols": "The sheet has more columns than allowed",
    "too_many_cells": "The workbook has more cells than allowed",
    "csv_too_many_rows": "The CSV file has more rows than allowed",
    "csv_too_many_cols": "The CSV file has more columns than allowed",
    "csv_cell_too_long": "A cell in the CSV file is longer than allowed",
    "csv_no_data": "The CSV file has no data",
    "dpi_missing": "The image has no resolution (dpi) information",
    "dpi_out_of_range": "The image resolution (dpi) is out of the plausible range",
    "dpi_software_default": "The image resolution is only a software default (72 or 96 dpi)",
    "dpi_x_y_differ": "The horizontal and vertical resolution differ",
    "implied_size_implausible": "The page size implied by the resolution is implausible",
    "scanned_pdf": "Scanned PDF",
    "no_table_found": "No table was found on the page",
    "method_failed": "A table-reading method failed on this page",
    "stacked_lines_in_cell": "A table cell holds lines from different text rows; check it",
    "table_needs_review": "A table on this page needs a manual check",
    "page_needs_review": "This page needs a manual check",
    "empty_cell": "Empty cell",
    "no_pdf_source": "The PDF page is not available for this table method",
    "no_text_layer": "The page has no text layer for this table method",
    "not_applicable": "Not applicable",
    "gpu_not_available": "No usable graphics card was found",
    "paddle_cpu_build": "The installed recognition engine is the CPU-only build",
    "paddle_not_importable": "The recognition engine could not be loaded",
    "gpu_id_out_of_range": "The configured graphics card number does not exist",
    "gpu_init_failed": "The graphics card could not be started",
    "fell_back_to_cpu": "Fell back to the processor (CPU)",
    "ocr_low_confidence": "The text recognition confidence is low",
    "low_confidence_items": "Items with low reading confidence",
    "frozen": "Stopped",
}

# --------------------------------------------------------------------------------------------- channels and tags
_CHANNELS = {
    "CASH": "Cash",
    "CASH_DEPOSIT": "Cash deposit",
    "CASH_WITHDRAWAL": "Cash withdrawal",
    "CHEQUE": "Cheque", "CHQ": "Cheque",
    "NEFT": "NEFT transfer", "RTGS": "RTGS transfer", "IMPS": "IMPS transfer", "UPI": "UPI payment",
    "NACH": "NACH / auto-debit", "ATM": "ATM", "CARD": "Card payment", "POS": "Card payment (POS)",
    "INTERNAL": "Internal transfer", "WIRE": "Wire transfer", "TRANSFER": "Bank transfer",
    "INTEREST": "Interest", "CHARGES": "Bank charges", "ANY": "Any channel", "OTHER": "Other",
    "salary": "Salary", "loan_emi": "Loan instalment (EMI)",
}

# --------------------------------------------------------------------------------------------- risk leads, rules not run, rule types
_MISC = {
    "reconciliation_break": "The statement balances do not add up",
    "flagged": "Has rule flags",
    "statutory": "Statutory (based on a stated law or rule)",
    "heuristic": "Heuristic (an indicator, not a legal threshold)",
    "verified": "Verified against a primary source",
    "unverified": "Not yet verified against a primary source",
    "data_quality": "Data quality",
    "open": "Open", "explained": "Explained", "follow_up": "Follow up", "not_relevant": "Not relevant",
    "proposed": "Proposed", "accepted": "Accepted", "rejected": "Rejected",
    "same_vpa": "Same UPI ID", "same_account_ifsc": "Same account number and IFSC", "similar_name": "Similar name",
    "same_account_fifo": "Next debits in the same account, oldest money first",
    "transfer_link": "Transfer to another case account (matched by amount and date)",
    "ok": "OK", "break": "Break", "unchecked": "Unchecked",
    "needs_review": "Needs review", "needs_password": "Needs password",
    "high": "High", "medium": "Medium", "low": "Low", "info": "Information",
    "large": "Large amount", "cash": "Cash", "transfer": "Transfer", "shared_counterparty": "Common counterparty",
    "declared": "Declared link",
}

_NOT_IMPLEMENTED = {
    "needs_account_type_npo": "Needs to know the account belongs to a non-profit organisation, which a statement does not say",
    "not_visible_in_statement": "Cannot be seen in a bank statement",
    "judgement_only": "Needs human judgement; cannot be decided from transactions",
    "no_wire_channel_in_statements": "Needs cross-border wire details, which these statements do not show",
    "needs_purpose_of_payment": "Needs the purpose of the payment, which a statement does not contain",
    "process_rule_not_transaction_rule": "A procedure the bank or firm must follow, not something visible in transactions",
    "needs_kyc_records": "Needs customer KYC records, which a bank statement does not contain",
    "needs_dd_identification": "Needs details of who the demand draft was bought for",
    "needs_loan_identification": "Needs to know which receipts or payments are loans or deposits",
    "needs_explanations_from_assessee": "Needs the account holder's explanation of the credit",
    "needs_declared_income_case_input": "Needs the declared income to be loaded as a case input (Case inputs page)",
    "depositor_not_in_statement": "Needs the name of the person who deposited the cash, which the statement does not show",
    "location_not_parsed": "Needs the branch or ATM location, which is not read from the statement yet",
    "after_money_map": "Covered by the layered-chain view in the fund flow map",
    "pending": "Not built yet",
}


def _fallback(code: str) -> str:
    s = re.sub(r"[_\s]+", " ", str(code)).strip()
    return (s[:1].upper() + s[1:]) if s else ""


LABELS: dict[str, str] = {**_ROW, **_STAGE1, **_CHANNELS, **_MISC, **_NOT_IMPLEMENTED}


def label(code, rule_titles: dict | None = None) -> str:
    """Plain-language text for any code; never returns raw snake_case."""
    if code is None or code == "":
        return ""
    c = str(code)
    if c in LABELS:
        return LABELS[c]
    m = re.fullmatch(r"covered_by_(.+)", c)
    if m:
        t = (rule_titles or {}).get(m.group(1))
        return f"Covered by the rule '{t}'" if t else "Covered by another rule that is run"
    m = re.fullmatch(r"no_(\w+)_column", c)
    if m:
        return f"No {m.group(1).replace('_', ' ')} column was found in this table"
    m = re.fullmatch(r"in_(\d+)_case_accounts", c)
    if m:
        return f"Appears in {m.group(1)} case accounts"
    m = re.fullmatch(r"csv_encoding_(\w+)", c)
    if m:
        return f"CSV text encoding: {m.group(1).replace('_', '-')}"
    m = re.fullmatch(r"csv_delimiter_(\w+)", c)
    if m:
        return f"CSV separator: {m.group(1)}"
    m = re.fullmatch(r"reconciliation_(\w+)", c)
    if m:
        return f"Reconciliation: {m.group(1).replace('_', ' ')}"
    # a rule id: use its catalogue title when known
    if rule_titles and c in rule_titles:
        return rule_titles[c]
    return _fallback(c)


def not_implemented_reasons() -> set[str]:
    """Reason codes that stage2.rules can emit for a rule that is not run (used by tests)."""
    from stage2.rules import NOT_IMPLEMENTED
    return set(NOT_IMPLEMENTED.values()) | {"pending"}
