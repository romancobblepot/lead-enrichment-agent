"""CSV and XLSX export. Lead text comes from third parties, so formula prefixes are neutralised."""
from __future__ import annotations

import csv
import io
import re

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill

COLUMNS = [
    ("Score", "score", 8), ("Name", "name", 24), ("Title", "title", 30), ("Segment", "segment", 28),
    ("Company", "company", 32), ("Email", "email", 32), ("Phone (practice)", "phone", 18),
    ("City", "city", 16), ("State", "state", 14), ("Website", "website", 30), ("LinkedIn", "linkedin", 34),
    ("Seniority", "seniority", 12), ("Employees", "employees", 11), ("Revenue", "revenue", 14),
    ("Founded", "founded", 9), ("Industry", "industry", 24), ("NAICS", "naics", 18), ("SIC", "sic", 14),
    ("Email status", "email_status", 14), ("Why this score", "breakdown", 80), ("Found", "found_at", 22),
]


def safe(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, list):
        value = " ".join(str(v) for v in value)
    text = ILLEGAL_CHARACTERS_RE.sub("", str(value))
    if text.startswith(("=", "+", "-", "@", "\t", "\r")) and not re.fullmatch(r"\+[\d\s().-]+", text):
        return "'" + text
    return text


def rows(leads: list[dict]) -> list[list]:
    out = []
    for lead in leads:
        flat = {**lead.get("data", {}), **{k: v for k, v in lead.items() if k != "data"}}
        out.append([safe(flat.get(key)) for _, key, _ in COLUMNS])
    return out


def to_csv(leads: list[dict]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([c[0] for c in COLUMNS])
    writer.writerows(rows(leads))
    return buffer.getvalue().encode("utf-8-sig")


def to_xlsx(leads: list[dict]) -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = "Leads"
    sheet.append([c[0] for c in COLUMNS])
    for row in rows(leads):
        sheet.append(row)
    for index, (_, _, width) in enumerate(COLUMNS, start=1):
        cell = sheet.cell(row=1, column=index)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E3D")
        cell.alignment = Alignment(vertical="center")
        sheet.column_dimensions[cell.column_letter].width = width
    sheet.freeze_panes = "C2"
    sheet.auto_filter.ref = sheet.dimensions
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()
