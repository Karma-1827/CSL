"""姓名更正申請表 PDF(2026-12-28):依系辦助教提供的紙本版面,由伺服器疊字產生,可印出簽名後送系辦。

只提供已填版(帶入送出的申請資料);不提供空白版。簽名與日期永遠留白,
必須由申請人親筆填寫。這裡不蓋章、不代簽。"""
from io import BytesIO

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from tutoring.reporting import _register_certificate_fonts

_WEEKDAYS = "一二三四五六日"


def _roc_deadline(moment):
    """2027-01-07 17:00 → 116年1月7日(四)17:00前"""
    return f"{moment.year - 1911}年{moment.month}月{moment.day}日（{_WEEKDAYS[moment.weekday()]}）{moment:%H:%M}前"


def _checkbox(pdf, x, y, checked, size=9):
    pdf.setLineWidth(0.8)
    pdf.rect(x, y - 1.5, size, size, stroke=1, fill=0)
    if checked:
        pdf.setLineWidth(1.4)
        pdf.line(x + 1.8, y + 3.2, x + 3.9, y + 1.2)
        pdf.line(x + 3.9, y + 1.2, x + size - 1.5, y + size - 3.2)
        pdf.setLineWidth(0.8)


def build_name_correction_pdf(*, correction=None, semester_name="", closes_at=None):
    font, bold, _english, _english_bold = _register_certificate_fonts()
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.setTitle("MPTS 姓名更正申請表")
    width, height = A4
    left, right = 50, width - 50
    center = width / 2

    pdf.setFont(font, 11)
    pdf.drawCentredString(center, height - 62, "國立臺灣師範大學華語文教學系")
    pdf.setFont(bold, 18)
    pdf.drawCentredString(center, height - 92, "MPTS 姓名更正申請表")
    if semester_name:
        pdf.setFont(font, 10.5)
        pdf.setFillGray(0.35)
        pdf.drawCentredString(center, height - 112, semester_name)
        pdf.setFillGray(0)

    def label_line(y, label, value="", line_to=None):
        pdf.setFont(bold, 11)
        pdf.drawString(left, y, label)
        x = left + pdf.stringWidth(label, bold, 11) + 4
        if value:
            pdf.setFont(font, 11)
            pdf.drawString(x, y, value)
        else:
            pdf.setLineWidth(0.7)
            pdf.line(x, y - 2, line_to or x + 150, y - 2)

    y = height - 148
    label_line(y, "學號：", correction.student_id if correction else "", left + 160)
    y -= 30
    label_line(y, "聯絡電子郵件：", (correction.contact_email or "—") if correction else "", left + 230)

    y -= 32
    pdf.setFont(bold, 11)
    pdf.drawString(left, y, "更正項目：")
    x = left + pdf.stringWidth("更正項目：", bold, 11) + 6
    for label, checked in (("中文姓名", correction and correction.correct_zh), ("英文姓名", correction and correction.correct_en)):
        _checkbox(pdf, x, y, bool(checked))
        pdf.setFont(font, 11)
        pdf.drawString(x + 14, y, label)
        x += 14 + pdf.stringWidth(label, font, 11) + 22

    # 表格
    top = y - 20
    row_h = 34
    columns = [left, left + 130, left + 130 + 168, right]
    rows = [("姓名欄位", "系統原登錄姓名", "更正後姓名")]
    if correction:
        rows.append((
            "中文姓名",
            correction.original_name_zh or "—" if correction.correct_zh else "不更正",
            correction.corrected_name_zh if correction.correct_zh else "不更正",
        ))
        rows.append((
            "英文姓名",
            correction.original_name_en or "—" if correction.correct_en else "不更正",
            correction.corrected_name_en if correction.correct_en else "不更正",
        ))
    else:
        rows += [("中文姓名", "", ""), ("英文姓名", "", "")]
    pdf.setLineWidth(0.8)
    pdf.rect(left, top - row_h * 3, right - left, row_h * 3, stroke=1, fill=0)
    for i in (1, 2):
        pdf.line(left, top - row_h * i, right, top - row_h * i)
    for cx in columns[1:-1]:
        pdf.line(cx, top, cx, top - row_h * 3)
    for r, row in enumerate(rows):
        text_y = top - row_h * r - row_h / 2 - 4
        for c, value in enumerate(row):
            pdf.setFont(bold if (r == 0 or c == 0) else font, 11)
            max_w = columns[c + 1] - columns[c] - 20
            size = 11
            while value and pdf.stringWidth(value, font, size) > max_w and size > 7:
                size -= 0.5
            pdf.setFont(bold if (r == 0 or c == 0) else font, size)
            pdf.drawString(columns[c] + 10, text_y, value)

    y = top - row_h * 3 - 28
    pdf.setFont(bold, 11)
    pdf.drawString(left, y, "檢附證件影本：")
    x = left + pdf.stringWidth("檢附證件影本：", bold, 11) + 6
    for label, checked in (
        ("護照", correction and correction.doc_passport),
        ("健保卡", correction and correction.doc_health_card),
        ("居留證", correction and correction.doc_residence_permit),
        ("身分證", correction and correction.doc_id_card),
    ):
        _checkbox(pdf, x, y, bool(checked))
        pdf.setFont(font, 11)
        pdf.drawString(x + 14, y, label)
        x += 14 + pdf.stringWidth(label, font, 11) + 22

    y -= 30
    pdf.setFont(font, 10.5)
    pdf.drawString(left, y, "本人確認上述資料與所附證件相符，並申請更正 MPTS 系統之姓名資料。")
    y -= 32
    label_line(y, "申請人親筆簽名：", "", left + 200)
    y -= 32
    pdf.setFont(bold, 11)
    pdf.drawString(left, y, "申請日期：")
    x = left + pdf.stringWidth("申請日期：", bold, 11) + 2
    pdf.setFont(font, 11)
    for part in ("民國", "年", "月", "日"):
        pdf.drawString(x, y, part)
        x += pdf.stringWidth(part, font, 11) + (36 if part != "日" else 0)

    y -= 22
    pdf.setLineWidth(0.5)
    pdf.setStrokeGray(0.6)
    pdf.line(left, y, right, y)
    pdf.setStrokeGray(0)
    y -= 20
    notes = []
    if closes_at is not None:
        notes.append(("繳件期限：", _roc_deadline(closes_at)))
    notes.append(("繳件地點：", "華語文教學系辦公室（博愛樓10樓1001室）。"))
    for label, text in notes:
        pdf.setFont(bold, 10.5)
        pdf.drawString(left, y, label)
        pdf.setFont(font, 10.5)
        pdf.drawString(left + pdf.stringWidth(label, bold, 10.5), y, text)
        y -= 17
    pdf.setFont(font, 10.5)
    pdf.drawString(left, y, "請將申請表列印並親筆簽名，檢附足以證明申請更正姓名的證件影本，一併送交系辦。")
    pdf.showPage()
    pdf.save()
    return buffer.getvalue()
