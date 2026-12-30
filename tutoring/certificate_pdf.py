"""時數證明 PDF 版面(2026-12-30 新版)。

底圖是系辦提供的 `csl_template_v2.pdf`(酒紅邊框與右側直條,不含系名),系名 logo 由本檔疊上。
摘要頁(第 1 頁)為靠左排版:標題、「茲證明/本系…學生」姓名、期間「於…至…止 / From…To…」、
內文、單位與簽名線、發證日期;老師版第 2 頁起是時數細項表格(每頁 10 筆)。
簽名線只畫線,不放電子章或簽名(尚未提供,不得偽造)。內文文字沿用系主任確認的版本。
"""
from io import BytesIO
from xml.sax.saxutils import escape

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts.models import Role

PAGE_W, PAGE_H = 595.2756, 841.8898
# 底圖左邊紅線右緣約 4.2pt、右側酒紅直條左緣約 536.3pt,版面中線 = 270.3pt;內容左右各留約 27pt。
CENTER_X = 271.5
LEFT = 31.0
RIGHT = 509.6
# 摘要頁「茲證明…」與內文整組往右縮 1 個全形字(16pt);內文右界與左界對稱於底圖版面中線(270.5pt),
# 左右留白一致(各約 42pt)。
BODY_LEFT = LEFT + 16.0
BODY_RIGHT = 2 * 270.5 - BODY_LEFT
# 英文標題換成兩行後,英文版「This certifies that」以下整組往下移 12pt,與標題之間多留一點空隙。
EN_SHIFT = 12.0
CONTENT_W = RIGHT - LEFT
INK = "#151515"
TEMPLATE_MAROON = "#6A2935"  # 底圖右側直條的酒紅色(取樣自底圖)
SIGNATURE_LINE_TOP = 650.0  # 中文版簽名線離頁頂的位置(與「華語文教學系」同高)
SIGNATURE_LINE_SHIFT_LEFT = 6.0  # 簽名線往左移,與簽名筆跡(實際筆畫比圖片中心偏左約 6pt)置中
SIGNATURE_IMAGE_DROP = 23.0  # 簽名圖底部低於簽名線的距離(簽名圖往下移,線不動)
SIGNATURE_LINE_TOP_EN = 672.0  # 英文版簽名線(與「as a Second Language」同高)
ROWS_PER_PAGE = 10
TEMPLATE_NAME = "csl_template_v2.pdf"
LOGO_NAME = "csl_logo.png"

SERIF = "CertificateSerif"
SERIF_BOLD = "CertificateSerif-Bold"


def _register_serif_fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    font_dir = settings.BASE_DIR / "assets/fonts"
    for name, filename in ((SERIF, "LiberationSerif-Regular.ttf"), (SERIF_BOLD, "LiberationSerif-Bold.ttf")):
        if name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(name, font_dir / filename))


def _hours_text(value):
    value = str(value)
    return value[:-2] if value.endswith(".0") else value


def _ordinal(day):
    if 10 <= day % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def _is_cjk(char):
    return ord(char) >= 0x2E80


def build_certificate_pdf(data, *, version, detail_fields, program, language, page_offset=0, restrict=True):
    from pypdf import PdfReader, PdfWriter
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_JUSTIFY
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Paragraph

    from .reporting import _register_certificate_fonts, _restrict_copy_and_selection

    if language not in {"zh", "en"}:
        raise ValidationError("證明語言不正確。 / Invalid certificate language.")
    is_zh = language == "zh"
    zh_font, zh_bold, _english_condensed, helvetica_neue = _register_certificate_fonts()
    _register_serif_fonts()

    user = data["user"]
    roster = user.roster_entry
    if user.role == Role.TUTEE:
        program = roster.program if roster else None
    if program is None:
        raise ValidationError("此合作計畫尚未設定，無法產生證明。 / No partner program is configured for this account.")
    if user.role == Role.TUTEE:
        template_name = program.tutee_certificate_filename
        title_zh, title_en = program.tutee_certificate_title_zh, program.tutee_certificate_title_en
        plan_zh, plan_en = program.tutee_certificate_plan_name, program.tutee_certificate_plan_name_en
        activity_zh, activity_en = program.tutee_certificate_activity_text, program.tutee_certificate_activity_text_en
    else:
        template_name = program.tutor_certificate_filename
        title_zh, title_en = program.tutor_certificate_title_zh, program.tutor_certificate_title_en
        plan_zh, plan_en = program.tutor_certificate_plan_name, program.tutor_certificate_plan_name_en
        activity_zh, activity_en = program.tutor_certificate_activity_text, program.tutor_certificate_activity_text_en
    if not template_name:
        raise ValidationError(
            "此合作計畫尚未設定證明模板，請聯絡系辦。 / This partner program has no certificate template configured."
        )
    is_ntnu_tutor = program.code == "NTNU" and user.role == Role.TUTOR
    is_maryland_tutor = program.code == "MARYLAND" and user.role == Role.TUTOR
    title = title_zh if is_zh else title_en
    # 師大老師版內文是寫死的特例,只驗標題;其他分支標題、計畫名稱、活動文字都要有(所選語言)。
    if is_ntnu_tutor:
        missing_content = False
    else:
        missing_content = not (plan_zh if is_zh else plan_en) or not (activity_zh if is_zh else activity_en)
    if not title or missing_content:
        raise ValidationError(
            "此合作計畫尚未設定所選語言的證明文案，請洽系辦設定。 / "
            "This partner program has no certificate text configured for the selected language yet."
        )
    resources = settings.BASE_DIR / "tutoring/resources/certificate_templates"
    template_path = resources / TEMPLATE_NAME
    logo_path = resources / LOGO_NAME

    starts_on, ends_on = data["starts_on"], data["ends_on"]
    total_hours = _hours_text(data["total"])
    generated_at = data["generated_at"]
    issue_date = timezone.localtime(generated_at).date() if timezone.is_aware(generated_at) else generated_at.date()

    # ---- 文字與字型工具 ----
    from reportlab.pdfbase import pdfmetrics

    glyph_tables = {helvetica_neue: pdfmetrics.getFont(helvetica_neue).face.charToGlyph}

    def font_for(char, bold):
        # 中文用儷宋 W7;英文與數字用系辦提供的 Helvetica Neue Condensed Bold(只有粗體一種);
        # 該字體沒有的字(例如越南文)才退回 Liberation Serif,避免姓名缺字。
        if _is_cjk(char):
            return zh_bold
        if ord(char) in glyph_tables[helvetica_neue]:
            return helvetica_neue
        return SERIF_BOLD

    def runs(text, bold):
        """把字串切成 (字型, 片段):中英文都用儷宋,缺字才退回 Liberation Serif。"""
        result = []
        for char in text:
            font = font_for(char, bold)
            if result and result[-1][0] == font:
                result[-1][1] += char
            else:
                result.append([font, char])
        return result

    def text_width(pdf, text, size, bold=False, char_space=0.0):
        return sum(pdf.stringWidth(part, font, size) for font, part in runs(text, bold)) + char_space * max(len(text) - 1, 0)

    def draw_text(pdf, x, top, text, size, *, bold=False, char_space=0.0, color=INK):
        """在 top(離頁面頂端的基線位置)畫一行混排文字,回傳寬度。"""
        pdf.setFillColor(colors.HexColor(color))
        cursor = x
        for font, part in runs(text, bold):
            obj = pdf.beginText(cursor, PAGE_H - top)
            obj.setFont(font, size)
            obj.setCharSpace(char_space)
            obj.textOut(part)
            pdf.drawText(obj)
            cursor += pdf.stringWidth(part, font, size) + char_space * len(part)
        return cursor - x

    def fit_size(pdf, text, size, max_width, bold=False, minimum=11):
        while size > minimum and text_width(pdf, text, size, bold) > max_width:
            size -= 0.5
        return size

    def draw_centered(pdf, cx, top, text, size, *, bold=False, char_space=0.0, color=INK):
        width = text_width(pdf, text, size, bold, char_space)
        draw_text(pdf, cx - width / 2, top, text, size, bold=bold, char_space=char_space, color=color)

    def draw_spread_title(pdf, text, cx, top):
        size = 34 if is_zh else 26
        # 英文標題在第一個「of」後換行(Certificate of / Mandarin Learning),共兩行;沒有 of 就維持一行。
        if not is_zh and " of " in text:
            first, rest = text.split(" of ", 1)
            lines = [(f"{first} of", top - 22), (rest, top + 10)]
        else:
            lines = [(text, top)]
        for line, baseline in lines:
            natural = text_width(pdf, line, size, True)
            target = 330 if is_zh else 470
            # 英文字體是窄體,字距拉太開會跟內文看起來像不同字體,所以英文標題只微調字距(最多 +1.2pt)。
            cap = size * 0.9 if is_zh else 1.2
            space = max(0.0, min(cap, (target - natural) / max(len(line) - 1, 1)))
            draw_centered(pdf, cx, baseline, line, size, bold=True, char_space=space)

    def markup(text, bold=True):
        """Paragraph 用的混排標記(每段都明確指定字型,避免 <b> 讓中文消失)。"""
        parts = []
        for font, part in runs(text, bold):
            parts.append(f'<font name="{font}">{escape(part)}</font>')
        return "".join(parts)

    def body_style(size, leading):
        return ParagraphStyle(
            "CertBody", fontName=zh_bold if is_zh else helvetica_neue, fontSize=size, leading=leading,
            alignment=TA_JUSTIFY, textColor=colors.HexColor(INK), wordWrap="CJK" if is_zh else None,
        )

    no_line_start = "，。、；：！？）」』》〉】,.;:!?)]}"
    no_line_end = "「『（《〈【([{"

    def wrap_zh(pdf, text, size, max_width):
        lines, current, width = [], "", 0.0
        for char in text:
            char_width = text_width(pdf, char, size, True)
            if current and width + char_width > max_width and char not in no_line_start:
                if current[-1] in no_line_end:
                    carry, current = current[-1], current[:-1]
                    lines.append(current)
                    current, width = carry, text_width(pdf, carry, size, True)
                else:
                    lines.append(current)
                    current, width = "", 0.0
            current += char
            width += char_width
        if current:
            lines.append(current)
        return lines

    def wrap_words(pdf, text, size, max_width):
        """依單字換行(單字本身過長時才逐字拆開)。"""
        lines, current = [], ""
        for word in text.split():
            candidate = f"{current} {word}".strip()
            if text_width(pdf, candidate, size, True) <= max_width:
                current = candidate
                continue
            if current:
                lines.append(current)
            current = word
            while text_width(pdf, current, size, True) > max_width and len(current) > 1:
                cut = len(current) - 1
                while cut > 1 and text_width(pdf, current[:cut], size, True) > max_width:
                    cut -= 1
                lines.append(current[:cut])
                current = current[cut:]
        if current:
            lines.append(current)
        return lines or [text]

    def draw_paragraph(pdf, html, baseline, size, leading, *, x=LEFT, width=CONTENT_W):
        """第一行基線落在 baseline(離頁頂),回傳最後一行的基線位置。"""
        paragraph = Paragraph(html, body_style(size, leading))
        _, height = paragraph.wrap(width, 400)
        paragraph.drawOn(pdf, x, PAGE_H - baseline + size - height)
        return baseline + height - leading

    def name_lines():
        if user.name_zh and user.name_en:
            return user.name_zh, user.name_en
        if user.name_zh:
            return user.name_zh, None
        if user.name_en:
            return user.name_en, None
        return user.bilingual_name, None

    def bold_number(value):
        return f'<font name="{helvetica_neue}">{escape(str(value))}</font>'

    # ---- 共用元素 ----
    def draw_logo(pdf):
        if logo_path.exists():
            width = 146.0
            height = width * 873 / 1030
            pdf.drawImage(ImageReader(str(logo_path)), CENTER_X - width / 2, PAGE_H - 52 - height, width=width, height=height, mask="auto")

    def draw_department_stamp(pdf, date_right_x):
        """系戳壓在發證日期右側(私有檔案,不進版控;缺檔就不畫)。"""
        stamp_path = settings.BASE_DIR / "assets/certificates/CSL stamp.png"
        if not stamp_path.exists():
            return
        width = 160.0
        height = width * 344 / 398
        pdf.drawImage(
            ImageReader(str(stamp_path)), date_right_x + 8 - width / 2, PAGE_H - 752 - height / 2,
            width=width, height=height, preserveAspectRatio=True, mask="auto",
        )

    def draw_issue_date(pdf):
        if is_zh:
            text = f"中華民國　{issue_date.year - 1911}　年　{issue_date.month:02d}　月　{issue_date.day}　日"
            char_space = 1.5
            draw_centered(pdf, CENTER_X, 777, text, 18, bold=True, char_space=char_space)
        else:
            text = f"{issue_date.strftime('%B')} {_ordinal(issue_date.day)}, {issue_date.year}"
            char_space = 0.3
            draw_centered(pdf, CENTER_X, 777, text, 18, bold=True, char_space=char_space)
        draw_department_stamp(pdf, CENTER_X + text_width(pdf, text, 18, True, char_space) / 2)

    def draw_org_and_signature_line(pdf):
        if is_zh:
            draw_centered(pdf, 132, 625, "國立臺灣師範大學", 21, bold=True)
            draw_centered(pdf, 132, 650, "華語文教學系", 21, bold=True)
        else:
            draw_centered(pdf, 126, 625, "NTNU", 26, bold=False, color=TEMPLATE_MAROON)
            draw_centered(pdf, 126, 650, "Department of Chinese", 15)
            draw_centered(pdf, 126, 672, "as a Second Language", 15)
        pdf.setStrokeColor(colors.HexColor("#333333"))
        pdf.setLineWidth(0.8)
        # 右端對齊內文右界(BODY_RIGHT),長度 240pt
        signature_top = SIGNATURE_LINE_TOP if is_zh else SIGNATURE_LINE_TOP_EN
        line_right = BODY_RIGHT - SIGNATURE_LINE_SHIFT_LEFT
        pdf.line(line_right - 240, PAGE_H - signature_top, line_right, PAGE_H - signature_top)
        # 主任簽名放在簽名線上(私有檔案,不進版控;缺檔就只留空白簽名線,供手簽)。
        signature_path = settings.BASE_DIR / "assets/certificates/director_signature.png"
        if signature_path.exists():
            sig_width = 230.0
            sig_height = sig_width * 172 / 364
            pdf.drawImage(
                ImageReader(str(signature_path)), BODY_RIGHT - 120 - sig_width / 2,
                PAGE_H - signature_top - SIGNATURE_IMAGE_DROP, width=sig_width, height=sig_height,
                preserveAspectRatio=True, mask="auto",
            )

    # ---- 摘要頁 ----
    def draw_summary(pdf):
        draw_logo(pdf)
        draw_spread_title(pdf, title, CENTER_X, 262 if is_zh else 258)
        primary, secondary = name_lines()
        if is_zh:
            opening = "茲證明"
            opening_width = draw_text(pdf, BODY_LEFT, 345, opening, 24, bold=True)
            name_x = BODY_LEFT + opening_width + 24
            draw_text(pdf, name_x, 345, primary, 24, bold=True)
            if secondary:
                draw_text(pdf, name_x, 371, secondary, 14)
            cursor = 425
            prefix = "於中華民國"
            prefix_width = text_width(pdf, prefix, 16, True)
            for index, day in enumerate((starts_on, ends_on)):
                numbers = f"　{day.year - 1911}　年　{day.month:02d}　月　{day.day}　日"
                if index == 0:
                    draw_text(pdf, BODY_LEFT, cursor, prefix, 16, bold=True)
                else:
                    draw_text(pdf, BODY_LEFT + prefix_width - text_width(pdf, "至", 16, True), cursor, "至", 16, bold=True)
                tail = "止，" if index == 1 else ""
                draw_text(pdf, BODY_LEFT + prefix_width, cursor, numbers + tail, 16, bold=True)
                cursor += 30
            if is_ntnu_tutor:
                body = f"於本校擔任國際生華語輔導老師，總計授課{total_hours}小時。"
            else:
                body = f"參與國立臺灣師範大學華語文教學系「{plan_zh}」，{activity_zh}共計{total_hours}小時。"
            # 中文內文自行斷行:標點不可在行首(多出的標點懸在行尾)、左括號不可在行尾。
            last_baseline = cursor
            zh_lines = wrap_zh(pdf, body, 16, BODY_RIGHT - BODY_LEFT)
            for line_index, line in enumerate(zh_lines):
                last_baseline = cursor + line_index * 31
                spread = 0.0
                natural = text_width(pdf, line, 16, True)
                if line_index < len(zh_lines) - 1 and len(line) > 1 and natural <= BODY_RIGHT - BODY_LEFT:
                    spread = (BODY_RIGHT - BODY_LEFT - natural) / (len(line) - 1)  # 兩端對齊,右緣與左緣留白一致
                draw_text(pdf, BODY_LEFT, last_baseline, line, 16, bold=True, char_space=spread)
            draw_text(pdf, BODY_LEFT, last_baseline + 40, "特此證明", 16, bold=True)
        else:
            draw_text(pdf, BODY_LEFT, 325 + EN_SHIFT, "This certifies that", 22)
            draw_text(pdf, BODY_LEFT, 362 + EN_SHIFT, primary, 24, bold=True)
            if secondary:
                draw_text(pdf, BODY_LEFT, 388 + EN_SHIFT, secondary, 14)
            cursor = 447 + EN_SHIFT
            for label, day in (("From", starts_on), ("To", ends_on)):
                draw_text(pdf, BODY_LEFT, cursor, label, 16)
                draw_text(pdf, BODY_LEFT + 66, cursor, f"{day.strftime('%B')} {day.day}, {day.year}", 16)
                cursor += 31
            hours_html = bold_number(total_hours)
            if is_ntnu_tutor:
                body = (
                    "served as a Mandarin tutor for international students at "
                    f"National Taiwan Normal University, completing a total of {hours_html} teaching hours."
                )
            else:
                if "{hours}" in activity_en:
                    clause = escape(activity_en).replace("{hours}", hours_html)
                else:
                    clause = f"{escape(activity_en)}, completing a total of {hours_html} hours."
                body = (
                    f"participated in the &#8220;{escape(plan_en)}&#8221; organized by the Department of "
                    f"Chinese as a Second Language, National Taiwan Normal University, {clause}"
                )
            draw_paragraph(pdf, body, cursor, 15, 28, x=BODY_LEFT, width=BODY_RIGHT - BODY_LEFT)
        draw_org_and_signature_line(pdf)
        draw_issue_date(pdf)

    # ---- 明細頁 ----
    field_labels = {
        "zh": {"date": "日期", "nationality": "學生國籍", "level": "學生程度", "hours": "時數"},
        "en": {"date": "Date", "nationality": "Nationality", "level": "Chinese level", "hours": "Hours"},
    }[language]
    field_weights = {"date": 140, "nationality": 120, "level": 120, "hours": 81}
    ordered_fields = [
        key for key in ("date", "nationality", "level", "hours")
        if key in detail_fields and not (key == "level" and is_maryland_tutor)
    ]
    if not ordered_fields:
        ordered_fields = [key for key in ("date", "hours")]
    detail_rows = []
    for section in data["sections"]:
        for row in section["rows"]:
            session = row["session"]
            values = {
                "date": session.class_date.strftime("%Y/%m/%d"),
                "nationality": row["student_nationality"],
                "level": row["student_level"],
                "hours": _hours_text(session.duration),
            }
            detail_rows.append([str(values[key]) for key in ordered_fields])
    chunks = [detail_rows[i:i + ROWS_PER_PAGE] for i in range(0, len(detail_rows), ROWS_PER_PAGE)] or [[]]

    def draw_detail(pdf, chunk, page_index, total_pages):
        detail_title = "輔導時數" if is_zh else "Tutoring Hours"
        draw_centered(pdf, CENTER_X, 91, detail_title, 30 if is_zh else 22, bold=True, char_space=8 if is_zh else 1.5)
        maroon_hex = "#6B2737"
        table_left_x, table_right_x = 53.0, 487.0
        card_w = table_right_x - table_left_x
        # 標題下裝飾線:酒紅細線中間夾一顆金色菱形(取自 logo 的金色)。
        rule_y = PAGE_H - 112
        pdf.setStrokeColor(colors.HexColor(maroon_hex)); pdf.setLineWidth(1.1)
        pdf.line(CENTER_X - 78, rule_y, CENTER_X - 9, rule_y)
        pdf.line(CENTER_X + 9, rule_y, CENTER_X + 78, rule_y)
        pdf.setFillColor(colors.HexColor("#E8B23A"))
        diamond = pdf.beginPath()
        diamond.moveTo(CENTER_X, rule_y + 4.5); diamond.lineTo(CENTER_X + 4.5, rule_y)
        diamond.lineTo(CENTER_X, rule_y - 4.5); diamond.lineTo(CENTER_X - 4.5, rule_y); diamond.close()
        pdf.drawPath(diamond, stroke=0, fill=1)

        # 資訊卡:姓名/學號/期間/總時數(2×2),小標籤在上、數值在下。
        primary, secondary = name_lines()
        name_width = card_w / 2 - 36
        name_value = f"{primary} / {secondary}" if secondary else primary
        if text_width(pdf, name_value, 15, True) <= name_width:
            name_rows = [name_value]  # 放得下就維持一行「中文 / 英文」
        else:
            # 放不下:字級維持 15pt 不縮小,中文名一行、英文名依寬度換行(單一姓名也依寬度換行)。
            name_rows = ([primary] if secondary else []) + wrap_words(pdf, secondary or primary, 15, name_width)
        labels = ("姓名", "學號", "期間", "總時數") if is_zh else ("Name", "ID", "Period", "Total hours")
        period_value = f"{starts_on.strftime('%Y/%m/%d')} – {ends_on.strftime('%Y/%m/%d')}"
        hours_value = f"{total_hours} 小時" if is_zh else f"{total_hours} hours"
        values = (None, user.username, period_value, hours_value)
        row_heights = (32.0 + 18.0 * len(name_rows), 50.0)
        card_top, card_h = 128.0, sum(row_heights)
        pdf.setFillColor(colors.HexColor("#F7EFF1")); pdf.setStrokeColor(colors.HexColor(maroon_hex)); pdf.setLineWidth(0.9)
        pdf.roundRect(table_left_x, PAGE_H - card_top - card_h, card_w, card_h, 6, stroke=1, fill=1)
        pdf.setStrokeColor(colors.HexColor("#D8C3C9")); pdf.setLineWidth(0.6)
        pdf.line(table_left_x + 14, PAGE_H - card_top - row_heights[0], table_right_x - 14, PAGE_H - card_top - row_heights[0])
        pdf.line(table_left_x + card_w / 2, PAGE_H - card_top - 12, table_left_x + card_w / 2, PAGE_H - card_top - card_h + 12)
        for index, (label, value) in enumerate(zip(labels, values)):
            col, row = index % 2, index // 2
            cell_x = table_left_x + 18 + col * card_w / 2
            label_top = card_top + 20 + (row_heights[0] if row else 0)
            draw_text(pdf, cell_x, label_top, label, 11, bold=True, color=maroon_hex)
            if value is None:
                for line_index, line in enumerate(name_rows):
                    draw_text(pdf, cell_x, label_top + 19 + 18 * line_index, line, 15, bold=True)
            else:
                size = fit_size(pdf, value, 15, card_w / 2 - 36, bold=True, minimum=9)
                draw_text(pdf, cell_x, label_top + 19, value, size, bold=True)
        extra = card_h - 100.0  # 姓名換行讓卡片變高時,頁碼與表格往下推
        page_text = (
            f"第{page_index + page_offset}頁，共{total_pages + page_offset}頁" if is_zh
            else f"Page {page_index + page_offset} of {total_pages + page_offset}"
        )
        page_width = text_width(pdf, page_text, 11, True)
        draw_text(pdf, table_right_x - page_width, 256 + extra, page_text, 11, bold=True, color=maroon_hex)

        table_left, table_width = 53.0, 434.0
        weight_sum = sum(field_weights[key] for key in ordered_fields)
        widths = [table_width * field_weights[key] / weight_sum for key in ordered_fields]
        header_h, row_h = 44.0, 40.0 - min(extra, 54.0) / 10  # 卡片變高時列高略縮,表格底部不碰到日期
        top = 270.0 + extra
        body = chunk if chunk else [None]
        heights = [header_h] + [row_h] * len(body)
        table_height = sum(heights)
        maroon = colors.HexColor("#6B2737")
        # 表頭:酒紅底白字;內容列:白/淡粉交錯,淡色細格線;外框用酒紅粗線(專業的表格樣式)。
        header_bottom = PAGE_H - top - header_h
        pdf.setFillColor(maroon)
        pdf.rect(table_left, header_bottom, table_width, header_h, stroke=0, fill=1)
        row_top = top + header_h
        for index, row in enumerate(body):
            if index % 2 == 1:
                pdf.setFillColor(colors.HexColor("#F7EFF1"))
                pdf.rect(table_left, PAGE_H - row_top - row_h, table_width, row_h, stroke=0, fill=1)
            row_top += row_h
        pdf.setStrokeColor(colors.HexColor("#D8C3C9")); pdf.setLineWidth(0.6)
        y = header_bottom
        for _ in body[:-1]:
            y -= row_h
            pdf.line(table_left, y, table_left + table_width, y)
        x = table_left
        vertical_bottom = top + table_height if chunk else top + header_h
        for w in widths[:-1]:
            x += w
            pdf.line(x, PAGE_H - top - header_h, x, PAGE_H - vertical_bottom)
        pdf.setStrokeColor(maroon); pdf.setLineWidth(1.6)
        pdf.rect(table_left, PAGE_H - top - table_height, table_width, table_height, stroke=1, fill=0)
        x = table_left
        for index, key in enumerate(ordered_fields):
            pdf.setFillColor(colors.white)
            width = text_width(pdf, field_labels[key], 13, True)
            draw_text(pdf, x + widths[index] / 2 - width / 2, top + header_h / 2 + 4.5, field_labels[key], 13, bold=True, color="#FFFFFF")
            x += widths[index]
        row_top = top + header_h
        for row in body:
            if row is None:
                empty = "此期間沒有有效時數紀錄 / No verified records" if is_zh else "No verified records for this period"
                draw_centered(pdf, table_left + table_width / 2, row_top + row_h / 2 + 4.5, empty, 12)
            else:
                x = table_left
                for index, value in enumerate(row):
                    size = fit_size(pdf, value, 12.5, widths[index] - 10, minimum=8)
                    draw_centered(pdf, x + widths[index] / 2, row_top + row_h / 2 + 4.5, value, size)
                    x += widths[index]
            row_top += row_h
        draw_issue_date(pdf)

    pages = [None] if version == "summary" else chunks
    overlay = BytesIO()
    pdf = canvas.Canvas(overlay, pagesize=(PAGE_W, PAGE_H))
    for index, chunk in enumerate(pages, start=1):
        if version == "summary":
            draw_summary(pdf)
        else:
            draw_detail(pdf, chunk, index, len(pages))
        pdf.showPage()
    pdf.save()
    overlay.seek(0)

    writer = PdfWriter()
    for overlay_page in PdfReader(overlay).pages:
        page = PdfReader(str(template_path)).pages[0]
        page.merge_page(overlay_page)
        writer.add_page(page)
    output = BytesIO()
    writer.write(output)
    return _restrict_copy_and_selection(output.getvalue()) if restrict else output.getvalue()
