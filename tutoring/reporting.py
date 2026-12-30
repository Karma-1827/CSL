from collections import defaultdict
from decimal import Decimal
from io import BytesIO, StringIO

from django.db.models import Q, Sum
from django.conf import settings
from django.utils import timezone

from accounts.models import PartnerProgram, Role

from .models import ClassSession, ClassSessionStatus, HourAdjustment
from .services import LEVEL_LABELS, class_is_valid


def user_has_hour_records(user):
    if user.role == Role.TUTOR:
        return True
    return bool(
        user.role == Role.TUTEE
        and user.roster_entry
        and user.roster_entry.program_id
        and user.roster_entry.program.tutee_can_download_hours
    )


def tutor_available_programs(tutor):
    """Distinct partner programs among a tutor's tutees or manual hour adjustments,
    restricted to those with a configured tutor-facing certificate template."""
    session_program_ids = ClassSession.objects.filter(pairing__tutor=tutor).values_list(
        "pairing__tutee__roster_entry__program_id", flat=True
    )
    adjustment_program_ids = HourAdjustment.objects.filter(user=tutor).values_list("program_id", flat=True)
    program_ids = set(session_program_ids) | set(adjustment_program_ids)
    return PartnerProgram.objects.filter(
        pk__in=program_ids
    ).exclude(tutor_certificate_filename="").order_by("name_zh")


def hour_adjustment_total(user, starts_on, ends_on, program=None):
    """Sum manually-credited hours whose semester fully falls within [starts_on, ends_on]."""
    rows = HourAdjustment.objects.filter(
        user=user, semester__starts_on__gte=starts_on, semester__ends_on__lte=ends_on,
    )
    if program is not None:
        rows = rows.filter(program=program)
    return rows.aggregate(total=Sum("hours"))["total"] or Decimal("0")


def valid_sessions_for_user(user, starts_on, ends_on, program=None):
    participant = Q(pairing__tutor=user) if user.role == Role.TUTOR else Q(pairing__tutee=user)
    rows = ClassSession.objects.filter(
        participant,
        status=ClassSessionStatus.SCHEDULED,
        class_date__range=(starts_on, ends_on),
    ).select_related(
        "pairing__semester", "pairing__tutor", "pairing__tutee", "pairing__tutee__tutee_profile"
    ).prefetch_related(
        "attendances", "class_records", "confirmations", "class_review"
    ).order_by("class_date", "start_time")
    if program is not None:
        rows = rows.filter(pairing__tutee__roster_entry__program=program)
    return [row for row in rows if class_is_valid(row, viewer=user)]


def hour_report_data(user, starts_on, ends_on, program=None):
    sessions = valid_sessions_for_user(user, starts_on, ends_on, program=program)
    sections = defaultdict(list)
    for session in sessions:
        own_record = next((r for r in session.class_records.all() if r.author_id == user.pk), None)
        counterpart = session.pairing.tutee if user.role == Role.TUTOR else session.pairing.tutor
        student_profile = getattr(session.pairing.tutee, "tutee_profile", None)
        sections[session.pairing.semester].append({
            "session": session,
            "counterpart": counterpart,
            "topic": own_record.topic if own_record else "",
            "student_nationality": student_profile.nationality if student_profile else "—",
            "student_level": LEVEL_LABELS.get(student_profile.overall_level, student_profile.overall_level) if student_profile else "—",
        })
    result = []
    for semester, rows in sorted(sections.items(), key=lambda item: item[0].starts_on):
        result.append({"semester": semester, "rows": rows, "subtotal": sum(r["session"].duration for r in rows)})
    session_total = sum(row.duration for row in sessions)
    adjustment_total = hour_adjustment_total(user, starts_on, ends_on, program=program)
    return {
        "user": user,
        "starts_on": starts_on,
        "ends_on": ends_on,
        "sections": result,
        "session_total": session_total,
        "adjustment_total": adjustment_total,
        "total": session_total + adjustment_total,
        "generated_at": timezone.localtime(),
    }


_CERTIFICATE_FONT_NAME = "CertificateLiSong"
_CERTIFICATE_BOLD_FONT_NAME = "CertificateLiSong-Bold"
_CERTIFICATE_ENGLISH_FONT_NAME = "CertificateHelveticaNeue"
_CERTIFICATE_ENGLISH_BOLD_FONT_NAME = "CertificateHelveticaNeue-Bold"


def _register_certificate_fonts():
    """Register the shared CJK/Latin font pair used by every PDF this module produces.

    Returns (font_name, bold_font_name, english_font_name, english_bold_font_name).
    """
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    font_name = _CERTIFICATE_FONT_NAME
    bold_font_name = _CERTIFICATE_BOLD_FONT_NAME
    english_font_name = _CERTIFICATE_ENGLISH_FONT_NAME
    english_bold_font_name = _CERTIFICATE_ENGLISH_BOLD_FONT_NAME
    font_dir = settings.BASE_DIR / "assets/fonts"
    chinese_regular = font_dir / "DFLiSongStd-W3.ttf"
    chinese_bold = font_dir / "DFLiSongStd-W7.ttf"
    english_font = font_dir / "Helvetica Neue Condensed Bold.ttf"
    # ReportLab cannot embed the CFF/PostScript outlines in the department's
    # original OTF files. The private deployment therefore provides converted
    # TrueType copies beside them. Open-licensed fallbacks keep source-only
    # installations and CI functional when those private assets are absent.
    if not chinese_regular.exists():
        chinese_regular = font_dir / "TW-Kai.ttf"
    if not chinese_bold.exists():
        chinese_bold = chinese_regular
    if english_font.exists():
        english_regular = english_font
        english_bold = english_font
    else:
        english_regular = font_dir / "LiberationSerif-Regular.ttf"
        english_bold = font_dir / "LiberationSerif-Bold.ttf"
    if font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(font_name, chinese_regular))
    if bold_font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(bold_font_name, chinese_bold))
    if english_font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(english_font_name, english_regular))
    if english_bold_font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(english_bold_font_name, english_bold))
    pdfmetrics.registerFontFamily(
        font_name,
        normal=font_name,
        bold=bold_font_name,
        italic=font_name,
        boldItalic=bold_font_name,
    )
    pdfmetrics.registerFontFamily(
        english_font_name,
        normal=english_font_name,
        bold=english_bold_font_name,
        italic=english_font_name,
        boldItalic=english_bold_font_name,
    )
    return font_name, bold_font_name, english_font_name, english_bold_font_name


def _restrict_copy_and_selection(pdf_bytes):
    """Best-effort "no copy / no text extraction" protection for every PDF this module
    produces (item 3 of MEETING_CHANGE_REQUIREMENTS_2026-08-04.md).

    This only sets a PDF permission flag honored by compliant readers — it is NOT real DRM.
    It cannot stop screenshots, OCR, re-typing, or tools that deliberately ignore permission
    flags (see pypdf's own docs; this is a property of the PDF encryption spec, not a pypdf
    limitation). No user/open password is set, so the file still opens directly; printing is
    still granted. The random owner password is generated per file and discarded immediately
    — nothing in this codebase ever needs to remove the restriction again.
    """
    from pypdf import PdfReader, PdfWriter
    from pypdf.constants import UserAccessPermissions
    import secrets

    reader = PdfReader(BytesIO(pdf_bytes))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(
        user_password="",
        owner_password=secrets.token_urlsafe(24),
        permissions_flag=UserAccessPermissions.PRINT | UserAccessPermissions.PRINT_TO_REPRESENTATION,
    )
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


DEFAULT_DETAIL_FIELDS = ("date", "nationality", "level", "hours")


def build_hours_pdf(data, *, version="summary", detail_fields=DEFAULT_DETAIL_FIELDS, program=None, language="zh"):
    """證明 PDF 入口。

    version="combined"(老師版,2026-12-30):第 1 頁摘要、第 2 頁起為時數明細(欄位固定);
    version="summary":只有摘要一頁(學生版);"detailed":只有明細(僅供測試與舊呼叫)。
    """
    if version != "combined":
        return _build_certificate_pdf(data, version=version, detail_fields=detail_fields, program=program, language=language)
    from pypdf import PdfReader, PdfWriter

    summary = _build_certificate_pdf(
        data, version="summary", detail_fields=detail_fields, program=program, language=language, restrict=False,
    )
    detailed = _build_certificate_pdf(
        data, version="detailed", detail_fields=detail_fields, program=program, language=language,
        page_offset=1, restrict=False,
    )
    writer = PdfWriter()
    for blob in (summary, detailed):
        for page in PdfReader(BytesIO(blob)).pages:
            writer.add_page(page)
    output = BytesIO()
    writer.write(output)
    return _restrict_copy_and_selection(output.getvalue())


def _build_certificate_pdf(data, *, version, detail_fields, program, language, page_offset=0, restrict=True):
    """新版證明版面在 tutoring/certificate_pdf.py(2026-12-30)。"""
    from .certificate_pdf import build_certificate_pdf

    return build_certificate_pdf(
        data, version=version, detail_fields=detail_fields, program=program, language=language,
        page_offset=page_offset, restrict=restrict,
    )


EXPORT_COLUMNS = (
    ("student_id", "學號 Student ID", 13),
    ("name_zh", "中文姓名", 13),
    ("name_en", "英文姓名", 16),
    ("email", "Email", 28),
    ("role", "身分 Role", 14),
    ("semester", "學期 Semester", 14),
    ("date", "日期 Date", 12),
    ("time", "時間 Time", 9),
    ("hours", "時數 Hours", 9),
    ("counterpart_id", "對方學號", 12),
    ("counterpart", "輔導對象", 18),
    ("status", "狀態 Status", 15),
)
EXPORT_FIELD_KEYS = tuple(key for key, _header, _width in EXPORT_COLUMNS)
EXPORT_HEADERS = [header for _key, header, _width in EXPORT_COLUMNS]

_SPREADSHEET_FORMULA_PREFIXES = ("=", "+", "-", "@")


def _spreadsheet_safe_value(value):
    """Neutralize CSV/Excel formula injection (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md
    batch 6 item 2): a cell that starts with =, +, -, or @ is interpreted as a formula by
    Excel/LibreOffice/Google Sheets when the export is opened, so a crafted student ID or
    name (e.g. "=HYPERLINK(...)") could run arbitrary formulas — including data
    exfiltration — on whoever opens the file. Prefixing a leading apostrophe is the
    standard escape both applications already understand as "force literal text"; it also
    stops openpyxl's own Cell.value setter from auto-detecting the string as a formula
    (which it does purely based on a leading "="), so this one prefix protects CSV and
    XLSX identically.
    """
    text = str(value)
    if text.startswith(_SPREADSHEET_FORMULA_PREFIXES):
        return "'" + text
    return text


def _spreadsheet_safe_rows(rows):
    return [[_spreadsheet_safe_value(value) for value in row] for row in rows]


def normalize_export_fields(fields=None):
    """Return valid export field keys in the system-defined column order."""
    if fields is None:
        return list(EXPORT_FIELD_KEYS)
    requested = set(fields)
    return [key for key in EXPORT_FIELD_KEYS if key in requested]


def _export_schema(fields=None):
    selected = normalize_export_fields(fields)
    return [(key, header, width) for key, header, width in EXPORT_COLUMNS if key in selected]


# 這些欄位的值會因每一堂課而不同;一個都沒勾時,匯出改成「一人(每學期)一列」。
EXPORT_SESSION_FIELD_KEYS = frozenset({"date", "time", "hours", "counterpart_id", "counterpart", "status"})


def _export_rows(users, *, starts_on=None, ends_on=None, fields=None, program=None, roster_entries=()):
    selected_fields = normalize_export_fields(fields)
    compact = not (set(selected_fields) & EXPORT_SESSION_FIELD_KEYS)
    rows = []
    for user in users:
        seen_rows = set()
        participant = Q(pairing__tutor=user) if user.role == Role.TUTOR else Q(pairing__tutee=user)
        sessions = ClassSession.objects.filter(participant).select_related(
            "pairing__semester", "pairing__tutor", "pairing__tutee",
            "pairing__tutee__roster_entry__program",
        ).prefetch_related("attendances", "class_records", "confirmations", "class_review")
        if program is not None:
            sessions = sessions.filter(pairing__tutee__roster_entry__program=program)
        if starts_on:
            sessions = sessions.filter(class_date__gte=starts_on)
        if ends_on:
            sessions = sessions.filter(class_date__lte=ends_on)
        for session in sessions:
            counterpart = session.pairing.tutee if user.role == Role.TUTOR else session.pairing.tutor
            values = {
                "student_id": user.username,
                "name_zh": user.name_zh,
                "name_en": user.name_en,
                "email": user.email,
                "role": user.get_role_display(),
                "semester": session.pairing.semester.name_zh,
                "date": str(session.class_date),
                "time": session.start_time.strftime("%H:%M"),
                "hours": str(session.duration),
                "counterpart_id": counterpart.username,
                "counterpart": counterpart.bilingual_name,
                "status": "有效 / Verified" if class_is_valid(session) else "未成立 / Incomplete",
            }
            row = [values[key] for key in selected_fields]
            if compact:
                if tuple(row) in seen_rows:
                    continue
                seen_rows.add(tuple(row))
            rows.append(row)
        if not sessions.exists():
            values = {key: "" for key in EXPORT_FIELD_KEYS}
            values.update({
                "student_id": user.username,
                "name_zh": user.name_zh,
                "name_en": user.name_en,
                "email": user.email,
                "role": user.get_role_display(),
                "status": "尚無課程 / No classes",
            })
            rows.append([values[key] for key in selected_fields])
    # 尚未註冊的名冊人員沒有帳號,也沒有 Email 與課程,只能列出名冊上已知的資料。
    for entry in roster_entries:
        values = {key: "" for key in EXPORT_FIELD_KEYS}
        values.update({
            "student_id": entry.student_id,
            "name_zh": entry.name_zh,
            "name_en": entry.name_en,
            "role": entry.get_role_display(),
            "status": "尚未註冊 / Not registered",
        })
        rows.append([values[key] for key in selected_fields])
    return rows


def build_excel_xlsx(users, *, starts_on=None, ends_on=None, fields=None, program=None, roster_entries=()):
    """Create a real .xlsx workbook (openpyxl) with the same columns as build_excel_xml()."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    schema = _export_schema(fields)
    headers = [header for _key, header, _width in schema]
    rows = _export_rows(
        users, starts_on=starts_on, ends_on=ends_on,
        fields=[key for key, _header, _width in schema], program=program,
        roster_entries=roster_entries,
    )
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "輔導資料"
    worksheet.append(headers)
    for row in _spreadsheet_safe_rows(rows):
        worksheet.append(row)
    header_fill = PatternFill(start_color="0F4C75", end_color="0F4C75", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    header_alignment = Alignment(horizontal="center", vertical="center")
    for header_cell in worksheet[1]:
        header_cell.fill = header_fill
        header_cell.font = header_font
        header_cell.alignment = header_alignment
    for row_cells in worksheet.iter_rows(min_row=2):
        for data_cell in row_cells:
            data_cell.alignment = Alignment(vertical="top", wrap_text=True)
    for index, (_key, _header, width) in enumerate(schema, start=1):
        worksheet.column_dimensions[get_column_letter(index)].width = width
    worksheet.freeze_panes = "A2"
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def build_export_csv(users, *, starts_on=None, ends_on=None, fields=None, program=None, roster_entries=()):
    """Create a CSV export with the same columns as build_excel_xlsx().

    Written with a UTF-8 BOM so Excel on Windows opens the Chinese headers/content correctly.
    """
    import codecs
    import csv as csv_module

    schema = _export_schema(fields)
    headers = [header for _key, header, _width in schema]
    rows = _export_rows(
        users, starts_on=starts_on, ends_on=ends_on,
        fields=[key for key, _header, _width in schema], program=program,
        roster_entries=roster_entries,
    )
    buffer = StringIO()
    writer = csv_module.writer(buffer)
    writer.writerow(headers)
    writer.writerows(_spreadsheet_safe_rows(rows))
    return codecs.BOM_UTF8 + buffer.getvalue().encode("utf-8")


def build_export_pdf(users, *, starts_on=None, ends_on=None, fields=None, program=None, roster_entries=()):
    """Administrative report with the same columns as build_excel_xlsx()/build_export_csv().

    This is a plain data table for internal review, not a personal certificate — it reuses the
    certificate module's registered CJK/Latin fonts but has none of the certificate's formal
    layout. reportlab's platypus SimpleDocTemplate handles pagination automatically since the
    row count is unbounded (unlike the fixed-length certificate detail table).
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font_name, _bold_font_name, _english_font_name, _english_bold_font_name = _register_certificate_fonts()

    schema = _export_schema(fields)
    headers = [header for _key, header, _width in schema]
    rows = _export_rows(
        users, starts_on=starts_on, ends_on=ends_on,
        fields=[key for key, _header, _width in schema], program=program,
        roster_entries=roster_entries,
    )
    header_style = ParagraphStyle("ExportHeader", fontName=font_name, fontSize=8.5, leading=11, textColor=colors.white)
    cell_style = ParagraphStyle("ExportCell", fontName=font_name, fontSize=8, leading=10)
    title_style = ParagraphStyle("ExportTitle", fontName=font_name, fontSize=14, leading=18)

    header_row = [Paragraph(header, header_style) for header in headers]
    if rows:
        body_rows = [[Paragraph(str(value), cell_style) for value in row] for row in rows]
    else:
        body_rows = [
            [Paragraph("沒有符合條件的資料 / No matching data", cell_style)] + [""] * (len(headers) - 1)
        ]
    table = Table([header_row] + body_rows, repeatRows=1)
    table_style = [
        ("FONTNAME", (0, 0), (-1, -1), font_name),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F4C75")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CCCCCC")),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]
    for row_index in range(1, len(body_rows) + 1):
        if row_index % 2 == 0:
            table_style.append(("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#F5F5F5")))
    table.setStyle(TableStyle(table_style))

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=landscape(A4),
        topMargin=15 * mm, bottomMargin=15 * mm, leftMargin=10 * mm, rightMargin=10 * mm,
    )
    generated_at = timezone.localtime().strftime("%Y-%m-%d %H:%M")
    doc.build([
        Paragraph("華語實習暨輔導系統 資料匯出 / MPTS Data Export", title_style),
        Paragraph(f"匯出時間 / Generated at: {generated_at}", cell_style),
        Spacer(1, 8),
        table,
    ])
    return _restrict_copy_and_selection(buffer.getvalue())
