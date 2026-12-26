from datetime import time

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db.models import Q
from django.utils.html import escape
from django.utils.safestring import mark_safe

from accounts.models import PartnerProgram, Role, User

from .models import (
    ClassAlert,
    ClassDocument,
    ClassRecord,
    ClassSession,
    IncidentReport,
    Pairing,
    PairingMessage,
    PairingStatus,
    Semester,
)


class FiveMinuteTimeWidget(forms.MultiWidget):
    def __init__(self, attrs=None):
        widgets = (
            forms.Select(choices=[(f"{hour:02d}", f"{hour:02d}") for hour in range(24)], attrs={"aria-label": "小時 / Hour"}),
            forms.Select(choices=[(f"{minute:02d}", f"{minute:02d}") for minute in range(0, 60, 5)], attrs={"aria-label": "分鐘 / Minute"}),
        )
        super().__init__(widgets, attrs)

    def decompress(self, value):
        if isinstance(value, time):
            return [f"{value.hour:02d}", f"{value.minute:02d}"]
        if isinstance(value, str) and ":" in value:
            hour, minute = value.split(":", 1)
            return [hour.zfill(2), minute[:2].zfill(2)]
        return ["09", "00"]


class FiveMinuteTimeField(forms.MultiValueField):
    widget = FiveMinuteTimeWidget

    def __init__(self, *args, **kwargs):
        fields = (forms.IntegerField(min_value=0, max_value=23), forms.IntegerField(min_value=0, max_value=55))
        super().__init__(fields=fields, require_all_fields=True, *args, **kwargs)

    def compress(self, values):
        if not values or len(values) != 2:
            raise forms.ValidationError("請選擇開始時間。 / Select a start time.")
        hour, minute = values
        if minute % 5:
            raise forms.ValidationError("分鐘須為 5 分鐘的倍數。 / Minutes must use five-minute increments.")
        return time(hour, minute)


class PairingChoiceField(forms.ModelChoiceField):
    """A pairing <select> labeled by the tutee's name, not Pairing.__str__() (which
    includes both usernames) — matched Tutor/Tutee shouldn't see each other's student ID
    even in the tutor's own scheduling dropdown (2026-09-10)."""

    def label_from_instance(self, obj):
        return f"{obj.tutee.bilingual_name} · {obj.semester}"


class SemesterChoiceField(forms.ModelChoiceField):
    """A semester <select> labeled with its partner program name, not bare Semester.__str__()
    (name_zh/name_en only) — two different programs' semesters can share the exact same name
    (e.g. both this term's NTNU and Maryland periods are named "115學年度第1學期"), which made
    ClassDocumentUploadForm's dropdown show identical-looking options with no way to tell them
    apart (2026-09-22, 使用者回報)."""

    def label_from_instance(self, obj):
        if obj.program:
            return f"{obj} · {obj.program.name_zh}"
        return f"{obj}（舊版共用期間 / Legacy shared period）"


class ScheduleClassForm(forms.Form):
    pairing = PairingChoiceField(label="學生 / Student", queryset=Pairing.objects.none())
    class_date = forms.DateField(label="上課日期 / Class date", widget=forms.DateInput(attrs={"type": "date"}))
    start_time = FiveMinuteTimeField(label="開始時間 / Start time")
    duration = forms.ChoiceField(label="時數 / Duration", choices=ClassSession.DURATION_CHOICES)
    repeat_weekly = forms.BooleanField(label="每週重複 / Repeat weekly", required=False)
    repeat_until = forms.DateField(
        label="重複至 / Repeat until", required=False, widget=forms.DateInput(attrs={"type": "date"})
    )

    def __init__(self, *args, tutor=None, **kwargs):
        super().__init__(*args, **kwargs)
        if tutor:
            self.fields["pairing"].queryset = Pairing.objects.filter(
                tutor=tutor, status=PairingStatus.ACTIVE
            ).select_related("tutee", "semester")

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("repeat_weekly") and not cleaned.get("repeat_until"):
            self.add_error("repeat_until", "每週重複時請選擇結束日期。 / Select an end date for weekly repeats.")
        return cleaned


class RescheduleClassForm(forms.Form):
    class_date = forms.DateField(label="新上課日期 / New class date", widget=forms.DateInput(attrs={"type": "date"}))
    start_time = FiveMinuteTimeField(label="新開始時間 / New start time")
    duration = forms.ChoiceField(label="時數 / Duration", choices=ClassSession.DURATION_CHOICES)
    scope = forms.ChoiceField(
        label="修改範圍 / Edit scope",
        choices=(("single", "只修改這堂 / This class only"), ("following", "這堂及之後 / This and following")),
    )

    def __init__(self, *args, session=None, **kwargs):
        super().__init__(*args, **kwargs)
        if session and not session.recurrence_group:
            self.fields["scope"].choices = (("single", "只修改這堂 / This class only"),)


MAX_EVIDENCE_LINKS = 5
MIN_EVIDENCE_LINKS = 1


class EvidenceLinksWidget(forms.Widget):
    """Renders one <input type="url"> per link, all sharing `name`, plus an "add" button.

    static/js/class-record-links.js clones/removes rows up to MAX_EVIDENCE_LINKS client-side
    (project convention: vanilla JS + data-* hooks, no frontend framework); the shared name
    lets value_from_datadict() collect the rows back into a list via QueryDict.getlist(),
    the same trick Django's own CheckboxSelectMultiple relies on.
    """

    def value_from_datadict(self, data, files, name):
        getter = getattr(data, "getlist", None)
        if getter:
            return getter(name)
        value = data.get(name)
        if isinstance(value, (list, tuple)):
            return list(value)
        return [value] if value else []

    def value_omitted_from_data(self, data, files, name):
        return False

    def render(self, name, value, attrs=None, renderer=None):
        links = value or [""]
        if not links:
            links = [""]
        rows = "".join(
            '<div class="evidence-link-row" data-evidence-link-row>'
            f'<input type="url" name="{name}" value="{escape(link)}" placeholder="https://..." data-evidence-link-input>'
            '<button type="button" class="button button-ghost button-small" data-evidence-link-remove>移除 <span>Remove</span></button>'
            "</div>"
            for link in links
        )
        return mark_safe(
            f'<div class="evidence-link-list" data-evidence-link-list data-max-links="{MAX_EVIDENCE_LINKS}">{rows}</div>'
            '<button type="button" class="button button-secondary button-small" data-evidence-link-add>'
            "+ 新增連結 <span>Add link</span></button>"
        )


class EvidenceLinksField(forms.Field):
    """1–5 https:// URLs (item 14). The "at least one" rule comes from the standard
    `required` empty-value check (an empty list is one of Field.empty_values) so it uses
    the project's usual "此欄位為必填欄位" message; only the max-count and per-link URL
    format get bespoke messages.
    """

    widget = EvidenceLinksWidget

    def to_python(self, value):
        if not value:
            return []
        return [item.strip() for item in value if item and item.strip()]

    def validate(self, value):
        super().validate(value)
        if len(value) > MAX_EVIDENCE_LINKS:
            raise ValidationError(
                f"最多只能提供 {MAX_EVIDENCE_LINKS} 個佐證連結。 / At most {MAX_EVIDENCE_LINKS} evidence links are allowed."
            )
        validate_https_url = URLValidator(schemes=["https"])
        for link in value:
            try:
                validate_https_url(link)
            except ValidationError:
                raise ValidationError(f"「{link}」不是合法的 https 網址。 / \"{link}\" is not a valid https:// URL.")


class NewlineNormalizingTextarea(forms.Textarea):
    """2026-10-12(Tutor 回報):畫面上的即時字數(`static/js/character-count.js`,看
    `<textarea>.value.length`,換行只算 1 個字元)跟送出後伺服器端驗證算出來的字數
    不一致,顯示 500 字以內卻被擋下「至多包含 500 個字(目前為 511 個字)」。查明是
    瀏覽器送出表單時,依 HTML 規格會把 `<textarea>` 內容的換行正規化成 `\\r\\n`
    (每個換行多一個 `\\r`),但 Django 收到 `request.POST` 後不會反過來正規化回來,
    `len()` 直接把 `\\r`、`\\n`各算一個字元——使用者這次回報的 11 個字差距,剛好
    對應內容裡的 11 個換行(已用 Django test client 重現確認,見 commit)。修法是在
    `value_from_datadict()`(Django 表單驗證流程裡,比 `Field.clean()`/長度驗證器
    更早被呼叫的那一步)把 `\\r\\n`、單獨的 `\\r` 都正規化成 `\\n`,讓伺服器端驗證
    的字數跟畫面上本來就算對的即時字數一致——不是放寬字數上限,也不用改前端計數
    方式,前端原本的算法才是對的。"""

    def value_from_datadict(self, data, files, name):
        value = super().value_from_datadict(data, files, name)
        if isinstance(value, str):
            value = value.replace("\r\n", "\n").replace("\r", "\n")
        return value


class ClassRecordForm(forms.ModelForm):
    evidence_links = EvidenceLinksField(label="佐證連結 / Evidence links")

    class Meta:
        model = ClassRecord
        fields = (
            "location", "topic", "content", "materials_used", "individual_progress", "remarks",
            "attachment", "evidence_links",
        )
        widgets = {
            "content": NewlineNormalizingTextarea(attrs={"rows": 5, "maxlength": 500, "data-character-count": "500"}),
            "materials_used": NewlineNormalizingTextarea(attrs={"rows": 3, "maxlength": 200, "data-character-count": "200"}),
            "individual_progress": NewlineNormalizingTextarea(attrs={"rows": 5, "maxlength": 500, "data-character-count": "500"}),
            "remarks": NewlineNormalizingTextarea(attrs={"rows": 5, "maxlength": 500, "data-character-count": "500"}),
            "attachment": forms.FileInput(attrs={"accept": ".pdf,.jpg,.jpeg,.png"}),
        }

    def __init__(self, *args, author=None, **kwargs):
        super().__init__(*args, **kwargs)
        is_tutee_author = author is not None and author.role == Role.TUTEE
        if is_tutee_author:
            self.fields["evidence_links"].required = False
            self.fields["evidence_links"].label = "佐證連結 / Evidence links（選填 / Optional）"
            count_point = (
                '<span><b>1</b><span>上課時老師會拍攝實際授課照片，學生不需要自行拍照。可選擇提供 0–5 個可供對方及管理者查看的當次上課佐證連結（例如學習筆記、作業或錄影）。'
                '<small>Your teacher will take photos of the actual session, so you don\'t need to take photos yourself. You may optionally provide 0–5 accessible links showing evidence of this class (for example study notes, assignments, or recordings) for your partner and administrators to review.</small></span></span>'
            )
        else:
            count_point = (
                '<span><b>1</b><span>請提供 1–5 個可供對方及管理者查看的當次上課佐證連結，必須上傳實際授課照片、詳細教材等，作業或錄影可選填。'
                '<small>Provide 1–5 accessible links showing evidence of this class for your partner and administrators to review — photos of the actual teaching session and detailed materials are required, while assignments or recordings are optional.</small></span></span>'
            )
        self.fields["evidence_links"].help_text = mark_safe(
            '<span class="evidence-help-points">'
            f"{count_point}"
            '<span><b>2</b><span>請確認分享權限（共用檢視權限），確保對方及管理者可直接開啟查看。'
            '<small>Confirm that the link-sharing permissions allow your partner and administrators to open and view the evidence.</small></span></span>'
            '<span><b>3</b><span>請於本次實習／輔導階段結束後至少 10 天再刪除或下架；若查核時無法查看，該堂時數可能不予採計。'
            '<small>Keep the links available for at least 10 days after the practicum or tutoring stage ends. Hours may not be counted if the evidence cannot be reviewed.</small></span></span>'
            "</span>"
        )
        # Both participants now submit the same evidence-links field, but tutees may skip it
        # (see is_tutee_author above); the attachment model field remains only so historical
        # records created before this change stay readable.
        del self.fields["attachment"]


class ClassAlertForm(forms.ModelForm):
    class Meta:
        model = ClassAlert
        fields = ("reason", "note")
        widgets = {"note": forms.Textarea(attrs={"rows": 3})}


class StandaloneIncidentReportForm(forms.ModelForm):
    """Filed from the "異常回報 / Incident reports" dashboard tab (2026-09-10), not tied
    to a specific class's detail page.

    2026-09-11(使用者要求):完全拿掉課程欄位——跟當堂課有關的問題已有 ClassAlert
    (課堂通報)可用,異常回報保留給其餘所有情境,兩者定位不重疊,不需要在這裡選課程或配對。"""

    class Meta:
        model = IncidentReport
        fields = ("category", "content", "attachment")
        widgets = {
            "content": forms.Textarea(attrs={"rows": 3}),
            "attachment": forms.ClearableFileInput(
                attrs={
                    "accept": ".pdf,.jpg,.jpeg,.png",
                    "data-max-file-bytes": "1000000",
                    "data-max-file-size-label": "1 MB",
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["attachment"].help_text = "PDF、JPG、PNG，最大 1 MB。\nPDF, JPG, or PNG, up to 1 MB."


class MakeupReasonForm(forms.Form):
    reason = forms.CharField(
        label="補登原因 / Reason for makeup entry",
        widget=forms.Textarea(attrs={"rows": 3}),
        min_length=5,
    )


class SemesterSettingsForm(forms.ModelForm):
    """Admin edit form. `program` stays optional here so existing legacy (program=None)
    periods can still be renamed/rescheduled without being forced to retroactively pick a
    program — see Semester.program's docstring-comment in models.py."""

    class Meta:
        model = Semester
        fields = ("name_zh", "name_en", "starts_on", "ends_on", "makeup_extended_until", "is_active", "program")
        widgets = {
            "starts_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "ends_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "makeup_extended_until": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["program"].required = False
        self.fields["program"].empty_label = "（沿用舊版共用期間，不指定計畫） / (legacy shared period, no program)"


class SemesterCreateForm(forms.ModelForm):
    """Admin creation form: new semesters are enabled automatically. Unlike the edit form,
    `program` is required — new periods should always be scoped to a partner program going
    forward (see MEETING_CHANGE_REQUIREMENTS_2026-08-04.md item 15)."""

    class Meta:
        model = Semester
        fields = ("name_zh", "name_en", "starts_on", "ends_on", "program")
        widgets = {
            "starts_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "ends_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["program"].required = True
        self.fields["program"].queryset = PartnerProgram.objects.filter(is_active=True).order_by("name_zh")


class ClassDocumentUploadForm(forms.ModelForm):
    """Admin dashboard upload/edit form for ClassDocument (see CLAUDE.md 4.10). `file` stays
    required at the model level, but Django's FileField already falls back to the existing
    upload when editing an instance and no new file is submitted, so re-uploading isn't
    required just to change a title or toggle `is_active` — same behavior already relied on
    by QualificationUploadForm's re-submission flow."""

    class Meta:
        model = ClassDocument
        fields = ("program", "semester", "title_zh", "title_en", "file", "is_active")
        widgets = {"is_active": forms.CheckboxInput()}
        field_classes = {"semester": SemesterChoiceField}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["program"].queryset = PartnerProgram.objects.filter(
            class_documents_enabled=True
        ).order_by("name_zh")
        self.fields["semester"].required = False
        self.fields["semester"].queryset = Semester.objects.order_by("-starts_on")
        self.fields["semester"].empty_label = "（適用所有學期） / (Applies to every semester)"

    def clean(self):
        cleaned_data = super().clean()
        program = cleaned_data.get("program")
        semester = cleaned_data.get("semester")
        if program and semester and semester.program_id and semester.program_id != program.pk:
            self.add_error(
                "semester",
                "所選學期屬於其他合作計畫，請重新選擇。 / "
                "The selected semester belongs to a different partner program.",
            )
        return cleaned_data


class PairingMessageForm(forms.ModelForm):
    class Meta:
        model = PairingMessage
        fields = ("body",)
        widgets = {
            "body": forms.Textarea(attrs={
                "rows": 3,
                "maxlength": 2000,
                "placeholder": "輸入訊息… / Write a message…",
            })
        }


class ProgramCodeSelect(forms.Select):
    """每個選項帶上 data-program-code,讓前端依計畫隱藏不適用的明細欄位(馬里蘭不列學生程度)。"""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        instance = getattr(value, "instance", None)
        if instance is not None:
            option["attrs"]["data-program-code"] = instance.code
        return option


class HoursDownloadForm(forms.Form):
    MODE_CHOICES = (("semester", "選擇學期 / Semester"), ("range", "自訂日期 / Date range"))
    VERSION_CHOICES = (("summary", "摘要版 / Summary"), ("detailed", "詳細版 / Detailed"))
    DETAIL_FIELD_CHOICES = (
        ("date", "日期 / Date"),
        ("nationality", "學生國籍 / Student nationality"),
        ("level", "學生程度 / Student level"),
        ("hours", "時數 / Hours"),
    )
    mode = forms.ChoiceField(label="下載方式 / Download mode", choices=MODE_CHOICES)
    semester = forms.ModelChoiceField(
        label="學期 / Semester", queryset=Semester.objects.none(), required=False
    )
    starts_on = forms.DateField(
        label="開始日期 / Start date", required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    ends_on = forms.DateField(
        label="截至日期 / End date", required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    LANGUAGE_CHOICES = (("zh", "中文版 / Chinese"), ("en", "英文版 / English"))
    language = forms.ChoiceField(
        label="證明語言 / Certificate language",
        choices=LANGUAGE_CHOICES,
        initial="zh",
        widget=forms.Select,
    )
    version = forms.ChoiceField(
        label="證明版本 / Certificate version",
        choices=VERSION_CHOICES,
        initial="summary",
        widget=forms.RadioSelect,
    )
    detail_fields = forms.MultipleChoiceField(
        label="詳細版顯示欄位 / Detailed fields",
        choices=DETAIL_FIELD_CHOICES,
        initial=["date", "nationality", "level", "hours"],
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    program = forms.ModelChoiceField(
        label="實習計劃 / Practicum program",
        queryset=None,
        required=False,
        widget=ProgramCodeSelect,
        error_messages={"required": "請選擇實習計劃。 / Select a practicum program."},
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        downloadable_ids = [row.pk for row in Semester.objects.all() if row.is_hours_downloadable]
        self.fields["semester"].queryset = Semester.objects.filter(pk__in=downloadable_ids).order_by("-starts_on")
        if user and user.role == Role.TUTOR:
            # 2026-12-26:師大外籍生老師與馬里蘭老師不會重疊,實習計劃固定為老師自己的計畫,不給選。
            from .services import user_program

            own_program = user_program(user)
            self.fields["program"].queryset = PartnerProgram.objects.filter(pk=own_program.pk if own_program else None)
            self.fields["program"].empty_label = None
            self.fields["program"].initial = own_program.pk if own_program else None
            self.fields["program"].disabled = True
            self.fields["program"].required = False
        else:
            del self.fields["program"]
        # 學生一律只用摘要版(2026-12-24 使用者要求):不提供版本與欄位選項,伺服器端也忽略送來的值。
        self.summary_only = bool(user and user.role == Role.TUTEE)
        if self.summary_only:
            del self.fields["version"]
            del self.fields["detail_fields"]

    def _certificate_program(self, cleaned):
        """證明所屬的合作計畫:老師看所選計畫,學生固定用自己名冊的計畫。"""
        if self.user and self.user.role == Role.TUTOR:
            return cleaned.get("program")
        roster = getattr(self.user, "roster_entry", None)
        return roster.program if roster and roster.program_id else None

    def clean(self):
        cleaned = super().clean()
        if self.summary_only:
            cleaned["version"] = "summary"
            cleaned["detail_fields"] = []
        program = self._certificate_program(cleaned)
        mode = cleaned.get("mode")
        if mode == "semester":
            semester = cleaned.get("semester")
            if not semester:
                self.add_error("semester", "請選擇學期。 / Select a semester.")
            elif not semester.is_hours_downloadable:
                self.add_error("semester", "此學期尚未開放下載。 / This semester is not available yet.")
            elif program is not None and semester.program_id not in {None, program.pk}:
                # 2026-12-26:學期的日期範圍不得拿來算別的計畫的時數,否則該計畫的學期還沒開放也能下載。
                self.add_error("semester", "此學期不屬於所選的合作計畫。 / This semester does not belong to the selected program.")
            elif semester:
                cleaned["starts_on"], cleaned["ends_on"] = semester.starts_on, semester.ends_on
        elif mode == "range":
            start, end = cleaned.get("starts_on"), cleaned.get("ends_on")
            if not start:
                self.add_error("starts_on", "請選擇開始日期。 / Select a start date.")
            if not end:
                self.add_error("ends_on", "請選擇截至日期。 / Select an end date.")
            if start and end and start > end:
                self.add_error("ends_on", "截至日期不可早於開始日期。 / End date cannot precede start date.")
            if start and end:
                overlapping = Semester.objects.filter(starts_on__lte=end, ends_on__gte=start)
                if program is not None:
                    # 只看該計畫的學期(與舊版共用學期);別的計畫學期的開放時間不影響這份證明。
                    overlapping = overlapping.filter(Q(program=program) | Q(program__isnull=True))
                blocked = [row for row in overlapping if not row.is_hours_downloadable]
                if blocked:
                    names = "、".join(row.name_zh for row in blocked)
                    self.add_error(
                        "ends_on",
                        f"日期範圍包含尚未開放下載的學期：{names}。 / The range includes unavailable semesters.",
                    )
        if cleaned.get("version") == "detailed" and not cleaned.get("detail_fields"):
            self.add_error("detail_fields", "詳細版請至少選擇一個欄位。 / Select at least one detailed field.")
        return cleaned


class AdminPairingForm(forms.Form):
    """Admin manual pairing (item 12): picks tutor, tutee, and period directly, no invitation."""

    tutor = forms.ModelChoiceField(
        label="Tutor",
        queryset=User.objects.filter(role=Role.TUTOR, is_active=True).order_by("username"),
    )
    tutee = forms.ModelChoiceField(
        label="Tutee",
        queryset=User.objects.filter(role=Role.TUTEE, is_active=True).order_by("username"),
    )
    semester = SemesterChoiceField(
        label="學期 / 期間 (Semester / period)",
        queryset=Semester.objects.filter(is_active=True).select_related("program").order_by("-starts_on"),
    )


class MatchingExclusionUserChoiceField(forms.ModelChoiceField):
    """Show both the person's name and student ID in the Admin-only exclusion form."""

    def label_from_instance(self, obj):
        return f"{obj.bilingual_name}（{obj.username}）"


class AdminMatchingExclusionForm(forms.Form):
    semester = SemesterChoiceField(
        label="學期 / Semester",
        queryset=Semester.objects.filter(is_active=True).select_related("program").order_by("-starts_on"),
    )
    tutor = MatchingExclusionUserChoiceField(
        label="老師 / Tutor",
        queryset=User.objects.filter(role=Role.TUTOR, is_active=True).order_by("username"),
        widget=forms.Select(
            attrs={
                "data-searchable-user-select": "",
                "data-search-label": "搜尋老師 / Search tutors",
                "data-search-placeholder": "輸入老師姓名或學號 / Enter a tutor name or student ID",
            }
        ),
    )
    tutee = MatchingExclusionUserChoiceField(
        label="學生 / Tutee",
        queryset=User.objects.filter(role=Role.TUTEE, is_active=True).order_by("username"),
        widget=forms.Select(
            attrs={
                "data-searchable-user-select": "",
                "data-search-label": "搜尋學生 / Search students",
                "data-search-placeholder": "輸入學生姓名或學號 / Enter a student name or student ID",
            }
        ),
    )
    reason = forms.CharField(
        label="內部原因 / Internal reason",
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="僅管理員可見，不會顯示給老師或學生。 / Visible to administrators only.",
    )
