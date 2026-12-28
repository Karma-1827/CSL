from django import forms
from datetime import time, timedelta

from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth import password_validation
from django.contrib.auth.hashers import make_password
from django.contrib.auth.forms import AuthenticationForm, SetPasswordForm
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from tutoring.models import (
    Gender,
    QualificationDocument,
    QualificationStatus,
    TuteeProfile,
    TutorProfile,
    validate_qualification_file,
)

from .models import (
    Announcement,
    NameCorrectionRequest,
    NameCorrectionSetting,
    DepartmentOralExamPassListType,
    EducationLevel,
    IdentityCategory,
    OralExamAnnouncement,
    OralExamRegistration,
    RegistrationDraft,
    Role,
    RosterEntry,
    SecurityQuestionAnswer,
    User,
)
from .throttle import any_throttled, clear_throttles, register_failures


def validate_email_no_control_characters(value):
    """2026-09-08 師大資中弱點掃描報告列出 `/profile/update/` 的 email 參數疑似可做
    SMTP header/MX 注入(見 docs/VULNERABILITY_SCAN_REPORT_2026-09-08_ACTION_PLAN.md)。
    Django 的內建 `EmailValidator` 正則與 `ProhibitNullCharactersValidator` 其實已經擋掉
    大部分注入嘗試(嵌入式 \\r\\n、NUL),但沒有明確拒絕其餘 ASCII 控制字元,行為也不夠
    明確可稽核。這裡在交給 Django 內建 Email 驗證的同時,額外明確擋下任何 ASCII 控制
    字元(0-31 與 127,含 \\r、\\n、NUL),作為縱深防護,並讓「拒絕控制字元」成為程式碼
    裡看得到、測得到的規則,而不是隱含依賴 Django 預設行為。"""
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValidationError("Email 不可包含控制字元。 / Email must not contain control characters.")


def client_ip(request):
    """The real client IP, honoring exactly `settings.TRUSTED_PROXY_COUNT` reverse-proxy
    hops (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md batch 5). Defaults to 0 — trust nothing
    in X-Forwarded-For and use the raw socket peer — so a bare dev server or a
    misconfigured deployment can't have this spoofed by a client-supplied header. With
    TRUSTED_PROXY_COUNT=1 (production, once deploy/nginx/mpts.conf.example is applied,
    which OVERWRITES X-Forwarded-For with the real client IP rather than appending to it),
    the single value nginx set is used.
    """
    trusted_hops = settings.TRUSTED_PROXY_COUNT
    if trusted_hops > 0:
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        hops = [value.strip() for value in forwarded.split(",") if value.strip()]
        if len(hops) >= trusted_hops:
            return hops[-trusted_hops]
    return request.META.get("REMOTE_ADDR") or None


def add_form_classes(form):
    for field in form.fields.values():
        if isinstance(field.widget, (forms.CheckboxSelectMultiple, forms.RadioSelect)):
            field.widget.attrs.setdefault("class", "choice-control")
        else:
            field.widget.attrs.setdefault("class", "form-control")
        field.error_messages["required"] = "此欄位為必填欄位"
    return form


class BilingualAuthenticationForm(AuthenticationForm):
    username = forms.CharField(
        label="學號 / Student ID",
        widget=forms.TextInput(attrs={"autocomplete": "username", "placeholder": "請輸入學號 / Enter student ID"}),
    )
    password = forms.CharField(
        label="密碼 / Password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password", "placeholder": "請輸入密碼 / Enter password"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_form_classes(self)

    def clean_username(self):
        submitted = self.cleaned_data["username"].strip()
        canonical = (
            User.objects.filter(username__iexact=submitted)
            .order_by("pk")
            .values_list("username", flat=True)
            .first()
        )
        return canonical or submitted

    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if user.account_status != "ACTIVE":
            raise ValidationError("此帳號目前已停用。 / This account is currently suspended.", code="inactive")

    def get_invalid_login_error(self):
        return ValidationError(
            "學號或密碼不正確。 / The student ID or password is incorrect.", code="invalid_login"
        )

    def _throttle_keys(self, username):
        """Two layers (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md batch 5): an IP+username
        key with a tight limit catches repeated guesses from one source, and a
        username-only key with a looser limit catches a slow attack spread across many
        IPs against the same account. Keeping the IP+username key means two different
        accounts behind the same NAT/shared IP never lock each other out — each has its
        own counter."""
        normalized = username.strip().upper()
        return [
            (f"login:{client_ip(self.request)}:{normalized}", 5),
            (f"login_id:{normalized}", 20),
        ]

    def clean(self):
        username = self.cleaned_data.get("username")
        if not username:
            return super().clean()
        keys = self._throttle_keys(username)
        if any_throttled(keys):
            raise ValidationError(
                "嘗試次數過多，請 15 分鐘後再試。 / Too many attempts. Please try again in 15 minutes.",
                code="throttled",
            )
        key_names = [key for key, _limit in keys]
        try:
            cleaned = super().clean()
        except ValidationError:
            register_failures(key_names)
            raise
        clear_throttles(key_names)
        return cleaned


class ThrottledAdminAuthenticationForm(AdminAuthenticationForm):
    """Applies the same shared IP+username throttle as BilingualAuthenticationForm to the
    Django Admin login (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md batch 4 item 6). Django
    Admin's own login view bypasses the main site's throttle entirely by default, which
    would let /system-admin/ credentials be brute-forced without any rate limit as long as
    the URL is reachable, ahead of the Nginx/VPN restriction planned for the real VM. Uses
    a separate cache key prefix ("admin_login") from the main site's ("login") rather than
    sharing counters — the two account pools barely overlap, since only is_staff accounts
    can ever pass AdminAuthenticationForm.confirm_login_allowed().
    """

    def _throttle_keys(self, username):
        normalized = username.strip().upper()
        return [
            (f"admin_login:{client_ip(self.request)}:{normalized}", 5),
            (f"admin_login_id:{normalized}", 20),
        ]

    def clean(self):
        username = self.cleaned_data.get("username")
        if not username:
            return super().clean()
        keys = self._throttle_keys(username)
        if any_throttled(keys):
            raise ValidationError(
                "嘗試次數過多，請 15 分鐘後再試。 / Too many attempts. Please try again in 15 minutes.",
                code="throttled",
            )
        key_names = [key for key, _limit in keys]
        try:
            cleaned = super().clean()
        except ValidationError:
            register_failures(key_names)
            raise
        clear_throttles(key_names)
        return cleaned


DAYS = [
    ("MON", "星期一 / Monday"),
    ("TUE", "星期二 / Tuesday"),
    ("WED", "星期三 / Wednesday"),
    ("THU", "星期四 / Thursday"),
    ("FRI", "星期五 / Friday"),
]
TIME_SLOTS = [
    ("09:00-11:00", "09:00–11:00"),
    ("11:00-13:00", "11:00–13:00"),
    ("13:00-15:00", "13:00–15:00"),
    ("15:00-17:00", "15:00–17:00"),
    ("17:00-19:00", "17:00–19:00"),
    ("OTHER", "其他 / Other"),
]
SKILL_CHOICES = [
    ("LISTENING", "聽力 / Listening"),
    ("SPEAKING", "口說 / Speaking"),
    ("READING", "閱讀 / Reading"),
    ("WRITING", "寫作 / Writing"),
]
LEVEL_CHOICES = [(number, str(number)) for number in range(1, 6)]
GENDER_CHOICES = [
    ("", "請選擇 / Select"),
    (Gender.MALE, "男 / Male"),
    (Gender.FEMALE, "女 / Female"),
    (Gender.NON_BINARY, "非二元 / Non-binary"),
]
OVERALL_LEVEL_CHOICES = [
    ("UNKNOWN", "不知道 / Unknown"),
    ("N", "TOCFL N"),
    ("A1", "TOCFL A1"),
    ("A2", "TOCFL A2"),
    ("B1", "TOCFL B1"),
    ("B2", "TOCFL B2"),
    ("C1", "TOCFL C1"),
    ("C2", "TOCFL C2"),
    *[(f"HSK{level}", f"HSK {level}") for level in range(1, 10)],
]


REGISTRATION_IDENTITY_CHOICES = [
    ("", "請選擇身分別 / Select identity"),
    (IdentityCategory.LOCAL, "本地生 / Domestic student"),
    (IdentityCategory.OVERSEAS, "僑生 / Overseas Chinese student"),
    (IdentityCategory.HONG_KONG_MACAO, "港澳生 / Hong Kong and Macao student"),
    (IdentityCategory.MAINLAND, "陸生 / Mainland Chinese student"),
    (IdentityCategory.INTERNATIONAL, "外籍生 / International student"),
    ("MARYLAND", "馬里蘭學生 / Maryland student"),
]


def roster_registration_identity(roster):
    if roster.role == Role.TUTEE and roster.program_id and roster.program.code == "MARYLAND":
        return "MARYLAND"
    return roster.identity_category


PASSWORD_RULES_HELP_TEXT = (
    "密碼需至少 10 個字元，混合大寫與小寫字母、數字、特殊符號，不可是常見密碼，也不可與您的學號、姓名或 Email 太相似。\n"
    "Your password must be at least 10 characters, mixing uppercase and lowercase letters, digits, and "
    "special symbols; it cannot be a common password or too similar to your student ID, name, or email."
)


class RegistrationLookupForm(forms.Form):
    student_id = forms.CharField(
        label="學號 / Student ID",
        max_length=24,
        widget=forms.TextInput(attrs={"autocomplete": "username", "placeholder": "例如 / Example: 612840001"}),
    )
    registration_identity = forms.ChoiceField(
        label="身分別 / Identity",
        choices=REGISTRATION_IDENTITY_CHOICES,
    )
    password1 = forms.CharField(
        label="設定密碼 / Create password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=PASSWORD_RULES_HELP_TEXT,
    )
    password2 = forms.CharField(
        label="再次輸入密碼 / Confirm password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def __init__(self, *args, request=None, **kwargs):
        self.request = request
        super().__init__(*args, **kwargs)
        add_form_classes(self)

    def _throttle_key(self):
        return f"roster_lookup:{client_ip(self.request)}"

    def clean_student_id(self):
        student_id = self.cleaned_data["student_id"].strip().upper()
        # Roster-lookup throttle (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md batch 5 item
        # "名冊查詢限制"): keyed by IP only, not by the submitted ID — the risk here isn't
        # repeated guesses against one account, it's enumerating many different student
        # IDs to see which ones exist, so the limit has to apply across whatever ID is
        # tried each time.
        throttle_key = self._throttle_key()
        if any_throttled([(throttle_key, 10)]):
            raise ValidationError(
                "嘗試次數過多，請 15 分鐘後再試。 / Too many attempts. Please try again in 15 minutes.",
                code="throttled",
            )
        try:
            roster = RosterEntry.objects.get(student_id=student_id, is_enabled=True)
        except RosterEntry.DoesNotExist:
            register_failures([throttle_key])
            raise ValidationError(
                "找不到註冊學號，請聯絡系辦。\nStudent ID not found. Please contact the department office."
            )
        if roster.is_claimed or User.objects.filter(username=student_id).exists():
            register_failures([throttle_key])
            raise ValidationError("此學號已完成註冊。 / This student ID has already been registered.")
        if roster.role not in {Role.TUTOR, Role.TUTEE}:
            register_failures([throttle_key])
            raise ValidationError("此名冊身分無法公開註冊。 / This roster role cannot register here.")
        self.roster = roster
        return student_id

    def clean(self):
        cleaned = super().clean()
        roster = getattr(self, "roster", None)
        selected_identity = cleaned.get("registration_identity")
        if roster and selected_identity:
            if selected_identity != roster_registration_identity(roster):
                register_failures([self._throttle_key()])
                self.add_error(
                    "registration_identity",
                    "學號與身分別不符，請重新確認或聯絡系辦。\n"
                    "The student ID and identity do not match. Please check again or contact the department office.",
                )
            else:
                clear_throttles([self._throttle_key()])
        password1 = cleaned.get("password1")
        password2 = cleaned.get("password2")
        if password1 and password2:
            if password1 != password2:
                self.add_error("password2", "兩次密碼不一致。 / The two passwords do not match.")
            else:
                provisional = User(username=cleaned.get("student_id", ""))
                try:
                    password_validation.validate_password(password1, provisional)
                except ValidationError as error:
                    self.add_error("password1", error)
        return cleaned

    def save_draft(self):
        draft, _ = RegistrationDraft.objects.update_or_create(
            roster_entry=self.roster,
            defaults={
                "password_hash": make_password(self.cleaned_data["password1"]),
                "expires_at": timezone.now() + timedelta(minutes=30),
            },
        )
        return draft


class NewlineNormalizingTextarea(forms.Textarea):
    """2026-10-12(Tutor 回報,見 `tutoring/forms.py` 同名類別的完整說明):瀏覽器送出
    表單時會把 `<textarea>` 內容的換行正規化成 `\\r\\n`,但畫面上的即時字數
    (`static/js/character-count.js`)看的是換行只算 1 個字元的 DOM `.value.length`,
    造成伺服器端驗證算出的字數比畫面顯示多(每個換行多 1 個字元),使用者在還沒達到
    畫面顯示的上限前就被擋下。這裡刻意跟 `tutoring/forms.py` 各自維護一份一樣的
    小型 widget,不跨 app 互相匯入(兩個 app 的 forms.py 之間沒有既有的匯入慣例,
    為這麼小的輔助類別新增跨 app 依賴不值得),修法本身完全相同。"""

    def value_from_datadict(self, data, files, name):
        value = super().value_from_datadict(data, files, name)
        if isinstance(value, str):
            value = value.replace("\r\n", "\n").replace("\r", "\n")
        return value


class BaseRoleRegistrationForm(forms.Form):
    name_zh = forms.CharField(label="中文姓名 / Chinese name", max_length=100)
    name_en = forms.CharField(label="英文姓名 / English name", max_length=150, required=False)
    identity_category = forms.ChoiceField(label="身份別 / Identity category", choices=IdentityCategory.choices)
    phone = forms.CharField(label="電話（選填） / Phone (optional)", max_length=30, required=False)
    email = forms.EmailField(label="Email", max_length=254, validators=[validate_email_no_control_characters])
    gender = forms.ChoiceField(label="性別 / Gender", choices=GENDER_CHOICES)
    native_language = forms.CharField(
        label="母語 / Native language",
        max_length=80,
        widget=forms.Select(
            attrs={"data-profile-options": "language"},
            choices=[("", "請選擇母語 / Select native language")],
        ),
    )
    nationality = forms.CharField(
        label="國籍 / Nationality",
        max_length=80,
        widget=forms.Select(
            attrs={"data-profile-options": "region"},
            choices=[("", "請選擇國籍 / Select nationality")],
        ),
    )
    department = forms.CharField(label="系所 / Department", max_length=150)
    question_1 = forms.ChoiceField(label="安全問題一 / Security question 1", choices=SecurityQuestionAnswer.ACTIVE_QUESTION_CHOICES)
    answer_1 = forms.CharField(label="答案一 / Answer 1", min_length=3, widget=forms.PasswordInput(attrs={"autocomplete": "off"}))
    question_2 = forms.ChoiceField(label="安全問題二 / Security question 2", choices=SecurityQuestionAnswer.ACTIVE_QUESTION_CHOICES)
    answer_2 = forms.CharField(label="答案二 / Answer 2", min_length=3, widget=forms.PasswordInput(attrs={"autocomplete": "off"}))
    question_3 = forms.ChoiceField(label="安全問題三 / Security question 3", choices=SecurityQuestionAnswer.ACTIVE_QUESTION_CHOICES)
    answer_3 = forms.CharField(label="答案三 / Answer 3", min_length=3, widget=forms.PasswordInput(attrs={"autocomplete": "off"}))
    agree = forms.BooleanField(
        label="我確認資料正確，並同意依系統目的使用。 / I confirm the information and consent to its use for this system."
    )

    expected_role = None

    def __init__(self, *args, roster, draft, **kwargs):
        self.roster = roster
        self.draft = draft
        initial = kwargs.pop("initial", {})
        if roster.name_zh:
            initial.setdefault("name_zh", roster.name_zh)
        if roster.name_en:
            initial.setdefault("name_en", roster.name_en)
        if roster.identity_category:
            initial.setdefault("identity_category", roster.identity_category)
        kwargs["initial"] = initial
        super().__init__(*args, **kwargs)
        add_form_classes(self)
        if roster.identity_category:
            self.fields["identity_category"].disabled = True
            self.fields["identity_category"].help_text = (
                "身分別已由系辦名冊確認，如需更正請聯絡系辦。\n"
                "Your identity has been verified from the department roster. "
                "Contact the department office if it needs correction."
            )
        if self.is_bound:
            self.fields["native_language"].widget.attrs["data-current-value"] = self.data.get("native_language", "")
            self.fields["nationality"].widget.attrs["data-current-value"] = self.data.get("nationality", "")
        self.fields["agree"].widget.attrs["class"] = "form-check-input"
        for field_name in ("question_1", "question_2", "question_3"):
            self.fields[field_name].initial = field_name.replace("question_", "Q")
        if roster.role != self.expected_role:
            raise ValueError("Registration form role does not match roster role")

    def clean(self):
        cleaned = super().clean()
        seen_questions = set()
        for index in range(1, 4):
            field_name = f"question_{index}"
            question = cleaned.get(field_name)
            if question and question in seen_questions:
                self.add_error(
                    field_name,
                    "安全問題不可重複，請選擇不同題目。 / Security questions must be different.",
                )
            elif question:
                seen_questions.add(question)
        return cleaned

    def create_user(self):
        roster = RosterEntry.objects.select_for_update().get(pk=self.roster.pk)
        if roster.is_claimed or User.objects.filter(username=roster.student_id).exists():
            raise ValidationError("此學號已完成註冊。 / This student ID has already been registered.")
        if self.draft.is_expired or self.draft.roster_entry_id != roster.pk:
            raise ValidationError("註冊資料已逾時，請重新開始。 / Registration expired. Please start again.")
        roster.name_zh = self.cleaned_data["name_zh"]
        roster.name_en = self.cleaned_data.get("name_en", "")
        roster.identity_category = self.cleaned_data["identity_category"]
        if "education_level" in self.cleaned_data:
            roster.education_level = self.cleaned_data["education_level"]
        roster.full_clean()
        roster.save()
        user = User(
            username=roster.student_id,
            password=self.draft.password_hash,
            role=roster.role,
            roster_entry=roster,
            name_zh=roster.name_zh,
            name_en=roster.name_en,
            phone=self.cleaned_data["phone"],
            email=self.cleaned_data["email"],
        )
        user.save()
        questions = SecurityQuestionAnswer(
            user=user,
            question_1=self.cleaned_data["question_1"],
            question_2=self.cleaned_data["question_2"],
            question_3=self.cleaned_data["question_3"],
        )
        questions.set_answers([self.cleaned_data["answer_1"], self.cleaned_data["answer_2"], self.cleaned_data["answer_3"]])
        questions.save()
        roster.claimed_at = timezone.now()
        roster.save(update_fields=["claimed_at", "updated_at"])
        return user


class TutorRegistrationForm(BaseRoleRegistrationForm):
    expected_role = Role.TUTOR
    name_en = forms.CharField(label="英文姓名 / English name", max_length=150)
    education_level = forms.ChoiceField(
        label="學制 / Degree level",
        choices=[("", "請選擇 / Select")]
        + [choice for choice in EducationLevel.choices if choice[0] != EducationLevel.NOT_APPLICABLE],
    )
    level_listening = forms.TypedChoiceField(label="聽力 / Listening", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    level_speaking = forms.TypedChoiceField(label="口說 / Speaking", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    level_reading = forms.TypedChoiceField(label="閱讀 / Reading", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    level_writing = forms.TypedChoiceField(label="寫作 / Writing", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    teaching_notes = forms.CharField(
        label="教學簡介 / Teaching notes", required=False, max_length=500,
        widget=NewlineNormalizingTextarea(attrs={"rows": 4, "maxlength": 500, "data-character-count": "500"}),
    )
    available_days = forms.MultipleChoiceField(
        label="可配合星期 / Available days", choices=DAYS, widget=forms.CheckboxSelectMultiple
    )
    available_time_slots = forms.MultipleChoiceField(
        label="可配合時段 / Available time slots", choices=TIME_SLOTS, widget=forms.CheckboxSelectMultiple
    )
    qualification_file = forms.FileField(
        label="口語能力證明 / Oral proficiency document",
        required=False,
        validators=[validate_qualification_file],
        widget=forms.ClearableFileInput(attrs={"accept": ".pdf,.jpg,.jpeg,.png"}),
        help_text="PDF、JPG、PNG，最大 1 MB。\nPDF, JPG, or PNG, up to 1 MB.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.roster.education_level != EducationLevel.NOT_APPLICABLE:
            self.fields["education_level"].initial = self.roster.education_level

    @transaction.atomic
    def save(self):
        user = self.create_user()
        TutorProfile.objects.create(
            tutor=user,
            gender=self.cleaned_data["gender"],
            native_language=self.cleaned_data["native_language"],
            nationality=self.cleaned_data["nationality"],
            department=self.cleaned_data["department"],
            level_listening=self.cleaned_data["level_listening"],
            level_speaking=self.cleaned_data["level_speaking"],
            level_reading=self.cleaned_data["level_reading"],
            level_writing=self.cleaned_data["level_writing"],
            teaching_notes=self.cleaned_data["teaching_notes"],
            available_days=self.cleaned_data["available_days"],
            available_time_slots=self.cleaned_data["available_time_slots"],
        )
        upload = self.cleaned_data.get("qualification_file")
        if upload:
            QualificationDocument.objects.create(
                tutor=user,
                file=upload,
                original_filename=upload.name,
                status=QualificationStatus.PENDING,
            )
        self.draft.delete()
        return user


class TuteeRegistrationForm(BaseRoleRegistrationForm):
    expected_role = Role.TUTEE
    name_zh = forms.CharField(
        label="中文姓名（選填） / Chinese name (optional)", max_length=100, required=False
    )
    name_en = forms.CharField(label="英文姓名 / English name", max_length=150)
    overall_level = forms.ChoiceField(
        label="整體華語程度 / Overall Chinese level",
        choices=OVERALL_LEVEL_CHOICES,
    )
    learning_duration = forms.ChoiceField(
        label="華語學習時間 / Learning duration",
        choices=[
            ("", "請選擇學習時間 / Select learning duration"),
            ("LT_3_MONTHS", "3 個月以下 / Less than 3 months"),
            ("3_TO_6_MONTHS", "3 個月～半年 / 3–6 months"),
            ("6_TO_12_MONTHS", "半年～1 年 / 6–12 months"),
            ("1_TO_2_YEARS", "1～2 年 / 1–2 years"),
            ("GT_2_YEARS", "2 年以上 / More than 2 years"),
        ],
    )
    level_listening = forms.TypedChoiceField(label="聽力 / Listening", choices=LEVEL_CHOICES, coerce=int, initial=3, widget=forms.RadioSelect)
    level_speaking = forms.TypedChoiceField(label="口說 / Speaking", choices=LEVEL_CHOICES, coerce=int, initial=3, widget=forms.RadioSelect)
    level_reading = forms.TypedChoiceField(label="閱讀 / Reading", choices=LEVEL_CHOICES, coerce=int, initial=3, widget=forms.RadioSelect)
    level_writing = forms.TypedChoiceField(label="寫作 / Writing", choices=LEVEL_CHOICES, coerce=int, initial=3, widget=forms.RadioSelect)
    target_skills = forms.MultipleChoiceField(
        label="希望加強項目 / Skills to improve", choices=SKILL_CHOICES, widget=forms.CheckboxSelectMultiple
    )
    skills_to_improve = forms.CharField(
        label="學習需求說明 / Learning needs", required=False, widget=forms.Textarea(attrs={"rows": 4})
    )
    preferred_days = forms.MultipleChoiceField(
        label="偏好星期 / Preferred days", choices=DAYS, widget=forms.CheckboxSelectMultiple
    )
    preferred_time_slots = forms.MultipleChoiceField(
        label="偏好時段 / Preferred time slots", choices=TIME_SLOTS, widget=forms.CheckboxSelectMultiple
    )

    @transaction.atomic
    def save(self):
        user = self.create_user()
        TuteeProfile.objects.create(
            tutee=user,
            gender=self.cleaned_data["gender"],
            native_language=self.cleaned_data["native_language"],
            nationality=self.cleaned_data["nationality"],
            department=self.cleaned_data["department"],
            overall_level=self.cleaned_data["overall_level"],
            learning_duration=self.cleaned_data["learning_duration"],
            level_listening=self.cleaned_data["level_listening"],
            level_speaking=self.cleaned_data["level_speaking"],
            level_reading=self.cleaned_data["level_reading"],
            level_writing=self.cleaned_data["level_writing"],
            target_skills=self.cleaned_data["target_skills"],
            skills_to_improve=self.cleaned_data["skills_to_improve"],
            preferred_days=self.cleaned_data["preferred_days"],
            preferred_time_slots=self.cleaned_data["preferred_time_slots"],
        )
        self.draft.delete()
        return user


class RecoveryLookupForm(forms.Form):
    student_id = forms.CharField(label="學號 / Student ID", max_length=24)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_form_classes(self)

    def clean_student_id(self):
        return self.cleaned_data["student_id"].strip().upper()


class RecoveryVerificationForm(forms.Form):
    answer_1 = forms.CharField(widget=forms.PasswordInput(attrs={"autocomplete": "off"}))
    answer_2 = forms.CharField(widget=forms.PasswordInput(attrs={"autocomplete": "off"}))
    answer_3 = forms.CharField(widget=forms.PasswordInput(attrs={"autocomplete": "off"}))

    def __init__(self, *args, questions, **kwargs):
        self.questions = questions
        super().__init__(*args, **kwargs)
        self.fields["answer_1"].label = questions.get_question_1_display()
        self.fields["answer_2"].label = questions.get_question_2_display()
        self.fields["answer_3"].label = questions.get_question_3_display()
        for field in self.fields.values():
            field.widget.attrs["placeholder"] = "請輸入答案 / Enter answer"
        add_form_classes(self)


class BilingualSetPasswordForm(SetPasswordForm):
    new_password1 = forms.CharField(
        label="新密碼 / New password", strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=PASSWORD_RULES_HELP_TEXT,
    )
    new_password2 = forms.CharField(
        label="再次輸入新密碼 / Confirm new password", strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"})
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_form_classes(self)


class QualificationUploadForm(forms.ModelForm):
    class Meta:
        model = QualificationDocument
        fields = ["file", "tutor_note"]
        widgets = {
            "file": forms.ClearableFileInput(attrs={
                "accept": ".pdf,.jpg,.jpeg,.png",
                # Lets static/js/file-size-check.js reject an oversized file before it's
                # ever uploaded (封測老師端回饋 P1-01, 2026-09): a 40 MB PDF used to sit
                # uploading for a while before the server's 1 MB check finally rejected
                # it. The number here must stay in sync with validate_qualification_file()
                # in tutoring/models.py — that server-side check is the real enforcement,
                # this is just an early, friendlier warning.
                "data-max-file-bytes": "1000000",
                "data-max-file-size-label": "1 MB",
            }),
            "tutor_note": NewlineNormalizingTextarea(attrs={"rows": 2, "maxlength": 300}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_form_classes(self)
        self.fields["file"].help_text = "PDF、JPG、PNG，最大 1 MB。\nPDF, JPG, or PNG, up to 1 MB."
        self.fields["tutor_note"].required = False
        self.fields["tutor_note"].label = "留言給審核人員（選填） / Note to reviewer (optional)"
        self.fields["tutor_note"].help_text = (
            "例如證明文件的取得時間或補充說明，最多 300 字。\n"
            "e.g. when you obtained the document, or other context — up to 300 characters."
        )


class TutorProfileEditForm(forms.Form):
    phone = forms.CharField(label="電話（選填） / Phone (optional)", max_length=30, required=False)
    email = forms.EmailField(label="Email", max_length=254, validators=[validate_email_no_control_characters])
    gender = forms.ChoiceField(label="性別 / Gender", choices=GENDER_CHOICES)
    native_language = forms.CharField(
        label="母語 / Native language",
        max_length=80,
        widget=forms.Select(
            attrs={"data-profile-options": "language"},
            choices=[("", "請選擇母語 / Select native language")],
        ),
    )
    nationality = forms.CharField(
        label="國籍 / Nationality",
        max_length=80,
        widget=forms.Select(
            attrs={"data-profile-options": "region"},
            choices=[("", "請選擇國籍 / Select nationality")],
        ),
    )
    department = forms.CharField(label="系所 / Department", max_length=150)
    level_listening = forms.TypedChoiceField(label="聽力 / Listening", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    level_speaking = forms.TypedChoiceField(label="口說 / Speaking", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    level_reading = forms.TypedChoiceField(label="閱讀 / Reading", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    level_writing = forms.TypedChoiceField(label="寫作 / Writing", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    teaching_notes = forms.CharField(
        label="教學簡介 / Teaching notes", required=False, max_length=500,
        widget=NewlineNormalizingTextarea(attrs={"rows": 4, "maxlength": 500, "data-character-count": "500"}),
    )
    available_days = forms.MultipleChoiceField(
        label="可配合星期 / Available days", choices=DAYS, widget=forms.CheckboxSelectMultiple
    )
    available_time_slots = forms.MultipleChoiceField(
        label="可配合時段 / Available time slots", choices=TIME_SLOTS, widget=forms.CheckboxSelectMultiple
    )

    profile_fields = (
        "gender", "native_language", "nationality", "department",
        "level_listening", "level_speaking", "level_reading", "level_writing",
        "teaching_notes", "available_days", "available_time_slots",
    )

    def __init__(self, *args, profile, user, **kwargs):
        self.profile_instance = profile
        self.user = user
        kwargs.setdefault(
            "initial",
            {
                "phone": user.phone,
                "email": user.email,
                **{name: getattr(profile, name) for name in self.profile_fields},
            },
        )
        super().__init__(*args, **kwargs)
        add_form_classes(self)
        current_language = self.data.get("native_language") if self.is_bound else self.initial.get("native_language")
        current_nationality = self.data.get("nationality") if self.is_bound else self.initial.get("nationality")
        self.fields["native_language"].widget.attrs["data-current-value"] = current_language or ""
        self.fields["nationality"].widget.attrs["data-current-value"] = current_nationality or ""

    def save(self):
        changed = []
        user_fields = []
        for field_name in ("phone", "email"):
            if getattr(self.user, field_name) != self.cleaned_data[field_name]:
                changed.append(field_name)
                user_fields.append(field_name)
                setattr(self.user, field_name, self.cleaned_data[field_name])
        if user_fields:
            self.user.save(update_fields=user_fields)
        for field_name in self.profile_fields:
            if getattr(self.profile_instance, field_name) != self.cleaned_data[field_name]:
                changed.append(field_name)
                setattr(self.profile_instance, field_name, self.cleaned_data[field_name])
        if changed:
            self.profile_instance.full_clean()
            self.profile_instance.save()
        return changed


class TuteeProfileEditForm(forms.Form):
    phone = forms.CharField(label="電話（選填） / Phone (optional)", max_length=30, required=False)
    email = forms.EmailField(label="Email", max_length=254, validators=[validate_email_no_control_characters])
    gender = forms.ChoiceField(label="性別 / Gender", choices=GENDER_CHOICES)
    native_language = forms.CharField(
        label="母語 / Native language",
        max_length=80,
        widget=forms.Select(
            attrs={"data-profile-options": "language"},
            choices=[("", "請選擇母語 / Select native language")],
        ),
    )
    nationality = forms.CharField(
        label="國籍 / Nationality",
        max_length=80,
        widget=forms.Select(
            attrs={"data-profile-options": "region"},
            choices=[("", "請選擇國籍 / Select nationality")],
        ),
    )
    department = forms.CharField(label="系所 / Department", max_length=150)
    overall_level = forms.ChoiceField(
        label="整體華語程度 / Overall Chinese level",
        choices=OVERALL_LEVEL_CHOICES,
    )
    learning_duration = forms.ChoiceField(
        label="華語學習時間 / Learning duration",
        choices=[
            ("", "請選擇學習時間 / Select learning duration"),
            ("LT_3_MONTHS", "3 個月以下 / Less than 3 months"),
            ("3_TO_6_MONTHS", "3 個月～半年 / 3–6 months"),
            ("6_TO_12_MONTHS", "半年～1 年 / 6–12 months"),
            ("1_TO_2_YEARS", "1～2 年 / 1–2 years"),
            ("GT_2_YEARS", "2 年以上 / More than 2 years"),
        ],
    )
    level_listening = forms.TypedChoiceField(label="聽力 / Listening", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    level_speaking = forms.TypedChoiceField(label="口說 / Speaking", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    level_reading = forms.TypedChoiceField(label="閱讀 / Reading", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    level_writing = forms.TypedChoiceField(label="寫作 / Writing", choices=LEVEL_CHOICES, coerce=int, widget=forms.RadioSelect)
    target_skills = forms.MultipleChoiceField(
        label="希望加強項目 / Skills to improve", choices=SKILL_CHOICES, widget=forms.CheckboxSelectMultiple
    )
    skills_to_improve = forms.CharField(
        label="學習需求說明 / Learning needs", required=False, widget=forms.Textarea(attrs={"rows": 4})
    )
    preferred_days = forms.MultipleChoiceField(
        label="偏好星期 / Preferred days", choices=DAYS, widget=forms.CheckboxSelectMultiple
    )
    preferred_time_slots = forms.MultipleChoiceField(
        label="偏好時段 / Preferred time slots", choices=TIME_SLOTS, widget=forms.CheckboxSelectMultiple
    )

    profile_fields = (
        "gender", "native_language", "nationality", "department",
        "overall_level", "learning_duration",
        "level_listening", "level_speaking", "level_reading", "level_writing",
        "target_skills", "skills_to_improve", "preferred_days", "preferred_time_slots",
    )

    def __init__(self, *args, profile, user, **kwargs):
        self.profile_instance = profile
        self.user = user
        kwargs.setdefault(
            "initial",
            {
                "phone": user.phone,
                "email": user.email,
                **{name: getattr(profile, name) for name in self.profile_fields},
            },
        )
        super().__init__(*args, **kwargs)
        add_form_classes(self)
        current_language = self.data.get("native_language") if self.is_bound else self.initial.get("native_language")
        current_nationality = self.data.get("nationality") if self.is_bound else self.initial.get("nationality")
        self.fields["native_language"].widget.attrs["data-current-value"] = current_language or ""
        self.fields["nationality"].widget.attrs["data-current-value"] = current_nationality or ""

    def save(self):
        changed = []
        user_fields = []
        for field_name in ("phone", "email"):
            if getattr(self.user, field_name) != self.cleaned_data[field_name]:
                changed.append(field_name)
                user_fields.append(field_name)
                setattr(self.user, field_name, self.cleaned_data[field_name])
        if user_fields:
            self.user.save(update_fields=user_fields)
        for field_name in self.profile_fields:
            if getattr(self.profile_instance, field_name) != self.cleaned_data[field_name]:
                changed.append(field_name)
                setattr(self.profile_instance, field_name, self.cleaned_data[field_name])
        if changed:
            self.profile_instance.full_clean()
            self.profile_instance.save()
        return changed


class AdminProfileEditForm(forms.Form):
    """Self-service profile edit for Admin accounts (2026-09-09): unlike Tutor/Tutee,
    Admin has no roster-driven name, so without this an admin's bilingual_name() falls
    back to their bare username everywhere review/resolution attribution is shown
    (qualification review, pairing release, class alert, incident report, makeup review,
    hour adjustment). Password is optional here — leaving both fields blank keeps the
    current password unchanged, matching how re-saving name/email shouldn't force a
    password change every time."""

    name_zh = forms.CharField(label="中文姓名 / Chinese name", max_length=100)
    name_en = forms.CharField(label="英文姓名 / English name", max_length=150, required=False)
    email = forms.EmailField(
        label="Email", max_length=254, required=False, validators=[validate_email_no_control_characters]
    )
    new_password1 = forms.CharField(
        label="新密碼 / New password",
        required=False, strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=(
            "1. 密碼需至少 10 個字元，混合大寫與小寫字母、數字、特殊符號。\n"
            "1. Must be at least 10 characters, mixing uppercase and lowercase letters, digits, and special symbols.\n"
            "2. 選填欄位，留空表示不修改密碼。\n"
            "2. Optional — leave both fields blank to keep your current password."
        ),
    )
    new_password2 = forms.CharField(
        label="再次輸入新密碼 / Confirm new password", required=False, strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def __init__(self, *args, user, **kwargs):
        self.user = user
        kwargs.setdefault("initial", {"name_zh": user.name_zh, "name_en": user.name_en, "email": user.email})
        super().__init__(*args, **kwargs)
        add_form_classes(self)

    def clean(self):
        cleaned = super().clean()
        password1 = cleaned.get("new_password1")
        password2 = cleaned.get("new_password2")
        if password1 or password2:
            if password1 != password2:
                self.add_error("new_password2", "兩次密碼不一致。 / The two passwords do not match.")
            elif password1:
                try:
                    password_validation.validate_password(password1, self.user)
                except ValidationError as error:
                    self.add_error("new_password1", error)
        return cleaned

    def save(self):
        changed = []
        for field_name in ("name_zh", "name_en", "email"):
            value = self.cleaned_data.get(field_name, "")
            if getattr(self.user, field_name) != value:
                changed.append(field_name)
                setattr(self.user, field_name, value)
        password_changed = bool(self.cleaned_data.get("new_password1"))
        if password_changed:
            self.user.set_password(self.cleaned_data["new_password1"])
        if changed or password_changed:
            self.user.save()
        return changed, password_changed


class RosterImportForm(forms.Form):
    file = forms.FileField(widget=forms.ClearableFileInput(attrs={"accept": ".csv,.xlsx"}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_form_classes(self)
        self.fields["file"].help_text = "CSV 或 Excel（.xlsx），需含標題列。\nCSV or Excel (.xlsx), with a header row."

    def clean_file(self):
        upload = self.cleaned_data["file"]
        name = upload.name.lower()
        if not (name.endswith(".csv") or name.endswith(".xlsx")):
            raise ValidationError("僅支援 .csv 或 .xlsx 檔案。 / Only .csv or .xlsx files are supported.")
        return upload


class OralExamPassListImportForm(forms.Form):
    # 2026-09-24(使用者要求):馬里蘭計畫的口語能力資格依據是修課名單,不是語音考試,
    # 提示文字需要跟 NTNU 分開;預設維持既有的「語音通過」語意,不影響既有操作習慣。
    list_type = forms.ChoiceField(
        label="名單類型 / List type",
        choices=DepartmentOralExamPassListType.choices,
        initial=DepartmentOralExamPassListType.ORAL_EXAM_PASS,
    )
    file = forms.FileField(label="檔案 / File", widget=forms.ClearableFileInput(attrs={"accept": ".xlsx"}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_form_classes(self)
        self.fields["file"].help_text = (
            "NTNU 用「碩士生修業概況一覽表」，或馬里蘭用系辦提供的修課名單（.xlsx）。\n"
            "The department's graduate progress tracking sheet (NTNU), or the Maryland course "
            "roster (.xlsx)."
        )

    def clean_file(self):
        upload = self.cleaned_data["file"]
        if not upload.name.lower().endswith(".xlsx"):
            raise ValidationError("僅支援 .xlsx 檔案。 / Only .xlsx files are supported.")
        return upload


class AnnouncementForm(forms.ModelForm):
    class Meta:
        model = Announcement
        fields = ["content", "content_en", "display_order", "is_active"]
        widgets = {
            "content": forms.Textarea(attrs={"rows": 3}),
            "content_en": forms.Textarea(attrs={"rows": 3}),
        }
        labels = {
            "content": "中文公告內容 / Chinese content",
            "content_en": "英文公告內容 / English content",
            "display_order": "顯示順序（數字越小越前面） / Display order (lower shows first)",
            "is_active": "顯示中 / Active",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_form_classes(self)
        # 2026-09-25(使用者要求「內容加上英文」):公告是給全體 Tutor/Tutee 看的正式
        # 系辦公告,比照全站雙語 UI 的既有慣例,中英文皆為必填(不同於 4.9/4.6 節列出的
        # 其餘「使用者自由填寫的備註類」欄位刻意維持單一語言)。
        self.fields["content_en"].required = True


class OralExamAnnouncementForm(forms.ModelForm):
    class Meta:
        model = OralExamAnnouncement
        fields = [
            "exam_date", "registration_deadline",
            "attachment_year_1", "attachment_year_2", "attachment_year_3",
        ]
        widgets = {
            "exam_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "registration_deadline": forms.DateTimeInput(
                attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
            ),
            "attachment_year_1": forms.NumberInput(attrs={"placeholder": "2024"}),
            "attachment_year_2": forms.NumberInput(attrs={"placeholder": "2025"}),
            "attachment_year_3": forms.NumberInput(attrs={"placeholder": "2026"}),
        }
        labels = {
            "exam_date": "考試日期 / Exam date",
            "registration_deadline": "報名截止時間 / Registration deadline",
            "attachment_year_1": "附件年份 1 / Attachment year 1",
            "attachment_year_2": "附件年份 2 / Attachment year 2",
            "attachment_year_3": "附件年份 3 / Attachment year 3",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_form_classes(self)
        # 2026-10-06:比照 SemesterSettingsForm 既有的教訓,HTML5 datetime-local 的值要
        # 明確設定 input_formats 才認得瀏覽器送回來的 "%Y-%m-%dT%H:%M" 字串,否則編輯
        # 既有紀錄時這欄會顯示空白(瀏覽器認不出 Django 預設 locale 格式)。
        self.fields["registration_deadline"].input_formats = ["%Y-%m-%dT%H:%M"]
        # 2026-10-06(使用者要求「附件年份，可以輸入三個年份」):三組年份各自選填,不是
        # 「有填第一組才能填第二組」這種連續性要求——Admin 可能只有 1 或 2 年的歷年
        # 考題,不強迫三格都填。
        for field_name in ["attachment_year_1", "attachment_year_2", "attachment_year_3"]:
            self.fields[field_name].required = False


class OralExamTimeSlotWidget(forms.MultiWidget):
    """2026-10-06(使用者先要求「時段選擇限制在8-17點」,接著要求「選時段的分鐘，能不能
    只列0、5、10、15、20...55」):比照既有 `tutoring/forms.py::FiveMinuteTimeWidget`
    的小時+分鐘兩個 `<select>` 做法(不是原生 `<input type="time">`,那個只能靠
    min/max/step 這幾個瀏覽器行為不一致的屬性做,不如下拉選單直接把合法選項列出來
    直覺),但小時只列 8–16(口試時間限 8:00–17:00,最後一個時段最晚從 16:30 開始,
    17 點整不可能是合法的開始時間,所以不放進下拉選單)。**這仍然只是前端操作上的
    限制**:小時=16 時,分鐘下拉選單還是會列出 35/40/.../55 這些會讓時段超過 17:00
    的選項(兩個 `<select>` 彼此獨立,沒辦法依小時動態篩選分鐘選項),真正的邊界把關
    在 `OralExamRegistrationForm.clean()`。"""

    def __init__(self, attrs=None):
        widgets = (
            forms.Select(choices=[(f"{hour:02d}", f"{hour:02d}") for hour in range(8, 17)], attrs={"aria-label": "小時 / Hour"}),
            forms.Select(choices=[(f"{minute:02d}", f"{minute:02d}") for minute in range(0, 60, 5)], attrs={"aria-label": "分鐘 / Minute"}),
        )
        super().__init__(widgets, attrs)

    def decompress(self, value):
        if isinstance(value, time):
            return [f"{value.hour:02d}", f"{value.minute:02d}"]
        if isinstance(value, str) and ":" in value:
            hour, minute = value.split(":", 1)
            return [hour.zfill(2), minute[:2].zfill(2)]
        return ["08", "00"]


class OralExamTimeSlotField(forms.MultiValueField):
    widget = OralExamTimeSlotWidget

    def __init__(self, *args, **kwargs):
        fields = (forms.IntegerField(min_value=8, max_value=16), forms.IntegerField(min_value=0, max_value=55))
        super().__init__(fields=fields, require_all_fields=True, *args, **kwargs)

    def compress(self, values):
        if not values or len(values) != 2:
            raise ValidationError("請選擇可口試時段。 / Select an available time slot.")
        hour, minute = values
        if minute % 5:
            raise ValidationError("分鐘須為 5 分鐘的倍數。 / Minutes must use five-minute increments.")
        return time(hour, minute)


class OralExamRegistrationForm(forms.ModelForm):
    """Tutor 報名線上口語考試用的表單(2026-10-06 新增,使用者要求「選3個時間段」+
    「上傳檔案(繳費紀錄)」)。三個時段改用 `OralExamTimeSlotField`(小時+分鐘兩個
    `<select>`,見上方),不是原生 `<input type="time">`;小時下拉已經限制在 8–16,
    分鐘已經限制在 0/5/10/.../55,但這些都只是前端操作上的限制,`clean()` 仍會在
    伺服器端重新檢查範圍(最後一個時段最晚從 16:30 開始)與三個時段是否互不相同,
    不能只靠前端限制。"""

    time_slot_1 = OralExamTimeSlotField(label="可口試時段 1 / Available time slot 1")
    time_slot_2 = OralExamTimeSlotField(label="可口試時段 2 / Available time slot 2")
    time_slot_3 = OralExamTimeSlotField(label="可口試時段 3 / Available time slot 3")

    class Meta:
        model = OralExamRegistration
        fields = ["time_slot_1", "time_slot_2", "time_slot_3", "payment_proof"]
        labels = {
            "payment_proof": "繳費紀錄 / Payment proof",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_form_classes(self)

    def clean(self):
        cleaned_data = super().clean()
        slots = [cleaned_data.get(f"time_slot_{i}") for i in (1, 2, 3)]
        if not all(slots):
            return cleaned_data
        # 2026-10-06(公告原文「口試時間限8-17時之間，請至少告知3個30分鐘時段」):小時
        # 範圍(8–16)跟分鐘的 5 分鐘間隔已經由 OralExamTimeSlotField 自己擋下,這裡只
        # 剩「小時=16 時,分鐘超過 30 會讓這 30 分鐘的時段跨過 17:00」這個下拉選單
        # 擋不住的邊界情況需要另外檢查。
        for slot in slots:
            if slot > time(16, 30):
                raise ValidationError(
                    "時段須在 8:00–17:00 之間（最後一個時段最晚從 16:30 開始）。 / "
                    "Time slots must fall between 8:00 and 17:00 (the last slot must start by 16:30)."
                )
        if len(set(slots)) != 3:
            raise ValidationError("請選擇三個不同的時段。 / Please choose three distinct time slots.")
        return cleaned_data


class NameCorrectionRequestForm(forms.ModelForm):
    """老師提交姓名更正申請。原姓名一律由伺服器從帳號資料抓,表單只收更正後的姓名。"""

    class Meta:
        model = NameCorrectionRequest
        fields = (
            "contact_email", "correct_zh", "corrected_name_zh", "correct_en", "corrected_name_en",
            "doc_passport", "doc_health_card", "doc_residence_permit", "doc_id_card",
        )
        widgets = {
            "corrected_name_zh": forms.TextInput(attrs={"maxlength": 100, "autocomplete": "off"}),
            "corrected_name_en": forms.TextInput(attrs={"maxlength": 100, "autocomplete": "off"}),
            "contact_email": forms.EmailInput(attrs={"maxlength": 254}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def _clean_name(self, field):
        value = " ".join((self.cleaned_data.get(field) or "").split())
        if any(ord(char) < 32 for char in value):
            raise ValidationError("姓名含有不允許的字元。 / The name contains invalid characters.")
        return value

    def clean_corrected_name_zh(self):
        return self._clean_name("corrected_name_zh")

    def clean_corrected_name_en(self):
        return self._clean_name("corrected_name_en")

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("correct_zh") and not cleaned.get("correct_en"):
            raise ValidationError("請至少選擇一個更正項目。 / Select at least one item to correct.")
        for flag, field, current, label in (
            ("correct_zh", "corrected_name_zh", getattr(self.user, "name_zh", ""), "中文姓名 / Chinese name"),
            ("correct_en", "corrected_name_en", getattr(self.user, "name_en", ""), "英文姓名 / English name"),
        ):
            if cleaned.get(flag):
                value = cleaned.get(field, "")
                if not value:
                    self.add_error(field, f"請填寫更正後的{label}。 / Enter the corrected {label}.")
                elif value == (current or ""):
                    self.add_error(field, f"更正後的{label}與目前登錄相同。 / The corrected {label} is the same as the current one.")
            else:
                cleaned[field] = ""
        if not any(cleaned.get(key) for key in ("doc_passport", "doc_health_card", "doc_residence_permit", "doc_id_card")):
            raise ValidationError("請至少勾選一種紙本檢附證件。 / Select at least one document you will attach.")
        return cleaned


class NameCorrectionSettingForm(forms.ModelForm):
    class Meta:
        model = NameCorrectionSetting
        fields = ("opens_at", "closes_at")
        widgets = {
            "opens_at": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
            "closes_at": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.required = True
            field.input_formats = ["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"]

    def clean(self):
        cleaned = super().clean()
        opens, closes = cleaned.get("opens_at"), cleaned.get("closes_at")
        if opens and closes and closes <= opens:
            raise ValidationError("截止時間必須晚於開放時間。 / The closing time must be after the opening time.")
        return cleaned
