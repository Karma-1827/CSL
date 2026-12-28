from datetime import datetime, time, timedelta
from pathlib import Path
import uuid

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from accounts.models import PartnerProgram, Role, User


MAX_IMAGE_DIMENSION_PX = 6000
MAX_PDF_PAGES = 500
_OOXML_EXTENSIONS = {".docx", ".pptx", ".xlsx"}
_LEGACY_OFFICE_EXTENSIONS = {".doc", ".ppt", ".xls"}
_OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _validate_image_content(upload):
    """Batch 6 item 1 (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md): reject anything that
    isn't actually a decodable image, not just files with a .jpg/.png extension — e.g. an
    HTML or script file renamed to bypass the extension check. Also caps resolution as a
    decompression-bomb guard, on top of Pillow's own built-in MAX_IMAGE_PIXELS warning
    threshold, since a small file can still declare an enormous pixel count.
    """
    from PIL import Image, UnidentifiedImageError

    upload.seek(0)
    try:
        with Image.open(upload) as image:
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError) as error:
        raise ValidationError(
            "圖片檔案已損毀或不是有效的圖片。 / The image file is corrupted or not a valid image."
        ) from error
    finally:
        upload.seek(0)
    # verify() leaves the Image object unusable for further reads, so reopen fresh to
    # check dimensions (verify() alone doesn't expose a reliable, always-populated .size).
    with Image.open(upload) as image:
        width, height = image.size
    upload.seek(0)
    if width > MAX_IMAGE_DIMENSION_PX or height > MAX_IMAGE_DIMENSION_PX:
        raise ValidationError(
            f"圖片尺寸過大，長寬不可超過 {MAX_IMAGE_DIMENSION_PX}px。 / "
            f"Image dimensions must not exceed {MAX_IMAGE_DIMENSION_PX}px."
        )


def _validate_pdf_content(upload):
    """Checks the file header and that pypdf can actually parse it and enumerate its
    pages. This is a best-effort check, not a sandboxed parse: a maliciously crafted PDF
    could still make pypdf spend excessive CPU/memory while resolving its page tree before
    this function's own page-count check ever runs. Full protection would need parsing in
    an isolated, resource-limited subprocess, which is out of scope here (no VM/process
    isolation infrastructure exists yet) — the size cap on all three upload types (500 KB
    to 10 MB) bounds how much a legitimate file can contain and limits how elaborate such
    an attack payload can be.
    """
    upload.seek(0)
    header = upload.read(5)
    upload.seek(0)
    if header != b"%PDF-":
        raise ValidationError("檔案不是有效的 PDF。 / The file is not a valid PDF.")
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        page_count = len(PdfReader(upload).pages)
    except (PdfReadError, ValueError, OSError) as error:
        raise ValidationError(
            "PDF 檔案已損毀或無法解析。 / The PDF file is corrupted or unreadable."
        ) from error
    finally:
        upload.seek(0)
    if page_count > MAX_PDF_PAGES:
        raise ValidationError(
            f"PDF 頁數不可超過 {MAX_PDF_PAGES} 頁。 / The PDF must not exceed {MAX_PDF_PAGES} pages."
        )


def _validate_office_content(upload, extension):
    """OOXML formats (.docx/.pptx/.xlsx) are ZIP archives with a required manifest entry;
    legacy formats (.doc/.ppt/.xls) are OLE2 compound files with a fixed magic header.
    Checking these catches a renamed non-Office file even though, unlike PDF/image, this
    doesn't fully validate the internal document structure.
    """
    import zipfile

    upload.seek(0)
    if extension in _OOXML_EXTENSIONS:
        try:
            with zipfile.ZipFile(upload) as archive:
                names = archive.namelist()
        except zipfile.BadZipFile as error:
            raise ValidationError(
                "檔案不是有效的 Office 文件。 / The file is not a valid Office document."
            ) from error
        finally:
            upload.seek(0)
        if "[Content_Types].xml" not in names:
            raise ValidationError("檔案不是有效的 Office 文件。 / The file is not a valid Office document.")
    else:
        header = upload.read(8)
        upload.seek(0)
        if header != _OLE_SIGNATURE:
            raise ValidationError("檔案不是有效的 Office 文件。 / The file is not a valid Office document.")


def _validate_upload(upload, *, max_bytes, size_label, allowed_extensions=None, allowed_label="PDF、JPG、PNG"):
    allowed = allowed_extensions or {".pdf", ".jpg", ".jpeg", ".png"}
    extension = Path(upload.name).suffix.lower()
    if extension not in allowed:
        raise ValidationError(f"僅接受 {allowed_label}。 / Only {allowed_label} files are accepted.")
    if upload.size > max_bytes:
        raise ValidationError(f"檔案不可超過 {size_label}。 / File size must not exceed {size_label}.")
    if extension in {".jpg", ".jpeg", ".png"}:
        _validate_image_content(upload)
    elif extension == ".pdf":
        _validate_pdf_content(upload)
    elif extension in _OOXML_EXTENSIONS | _LEGACY_OFFICE_EXTENSIONS:
        _validate_office_content(upload, extension)


def validate_qualification_file(upload):
    _validate_upload(upload, max_bytes=1_000_000, size_label="1 MB")


def validate_class_record_attachment(upload):
    _validate_upload(upload, max_bytes=500_000, size_label="500 KB")


def validate_class_document_file(upload):
    _validate_upload(
        upload, max_bytes=10_000_000, size_label="10 MB",
        allowed_extensions={".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".jpg", ".jpeg", ".png"},
        allowed_label="PDF、Word、PowerPoint、Excel、JPG、PNG",
    )


def _uuid_upload_path(directory, filename):
    """Randomize the on-disk filename for newly uploaded private files (batch 3,
    docs/VULNERABILITY_SCAN_IMPROVEMENTS.md) so stored paths aren't predictable/
    enumerable from the original filename. The human-readable original name is kept
    separately (original_filename / original_attachment_filename) for display and
    Content-Disposition; historical rows saved before this change keep their old,
    name-derived paths untouched since this only affects new saves going forward.
    """
    extension = Path(filename).suffix.lower()
    return f"{directory}/{timezone.now():%Y/%m}/{uuid.uuid4().hex}{extension}"


def qualification_upload_to(instance, filename):
    return _uuid_upload_path("qualifications", filename)


def class_record_attachment_upload_to(instance, filename):
    return _uuid_upload_path("class_record_attachments", filename)


def incident_report_attachment_upload_to(instance, filename):
    return _uuid_upload_path("incident_report_attachments", filename)


def class_document_upload_to(instance, filename):
    return _uuid_upload_path("class_documents", filename)


class QualificationStatus(models.TextChoices):
    NOT_SUBMITTED = "NOT_SUBMITTED", "未提交 / Not submitted"
    PENDING = "PENDING", "待審核 / Pending review"
    APPROVED = "APPROVED", "已通過 / Approved"
    REJECTED = "REJECTED", "未通過 / Rejected"


class QualificationDocument(models.Model):
    tutor = models.OneToOneField(User, on_delete=models.CASCADE, related_name="qualification")
    file = models.FileField(
        "口語能力證明 / Oral proficiency document",
        upload_to=qualification_upload_to,
        validators=[validate_qualification_file],
        # 2026-12-01:老師以線上口試取得資格、沒有上傳過證明檔時,管理員在考試名單按通過/未通過會建立一筆
        # 沒有檔案的紀錄(`original_filename` 標示「線上口試」);一般上傳流程仍然必填(表單層把關)。
        blank=True,
    )
    original_filename = models.CharField(max_length=255)
    status = models.CharField(max_length=16, choices=QualificationStatus.choices, default=QualificationStatus.PENDING)
    tutor_note = models.TextField("上傳說明 / Note to reviewer", blank=True)
    review_note = models.TextField("審核備註 / Review note", blank=True)
    reviewed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="reviewed_qualifications"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = "口語能力證明 / Oral proficiency document"
        verbose_name_plural = "口語能力證明 / Oral proficiency documents"

    def clean(self):
        if self.tutor_id and self.tutor.role != Role.TUTOR:
            raise ValidationError("只有 Tutor 可以提交口語能力證明。 / Only tutors may submit oral proficiency documents.")


class Semester(models.Model):
    name_zh = models.CharField("學期名稱 / Semester name", max_length=80)
    name_en = models.CharField("英文名稱 / English name", max_length=100)
    starts_on = models.DateField("開始日期 / Start date")
    ends_on = models.DateField("結束日期 / End date")
    is_active = models.BooleanField("啟用 / Enabled", default=True)
    # 只延長簽到與課堂紀錄的補登期限;排課範圍、學期狀態與證明開放時間仍看 ends_on。
    makeup_extended_until = models.DateField(
        "補登延長至 / Makeup extended until", null=True, blank=True,
        help_text="選填。只延長補簽到與補課堂紀錄(至當天 23:59),不開放排課。 / "
                  "Optional. Extends late check-ins and records only (until 23:59); no new scheduling.",
    )
    # 只影響證明下載開放時間(當天 00:00 起);空白則為結束後第 3 天。
    hours_download_opens_at = models.DateTimeField(
        "證明開放下載時間 / Certificate download opens at", null=True, blank=True,
        help_text="選填。指定後,證明從該時間起開放;空白則於學期結束後第 3 天 00:00 開放。 / "
                  "Optional. Certificates open at this time; blank = 00:00 three days after the end date.",
    )
    # NULL = legacy shared period, predating per-program scoping (2026-08). Kept so existing
    # Semester rows and every Pairing/ClassSession that already references them keep working
    # without a data migration. New periods created going forward should always set a program;
    # the create/edit forms enforce this even though the model field itself stays optional to
    # preserve that legacy path (see CLAUDE.md 4.2 and MEETING_CHANGE_REQUIREMENTS item 15).
    program = models.ForeignKey(
        PartnerProgram, on_delete=models.PROTECT, null=True, blank=True,
        related_name="semesters", verbose_name="合作計畫 / Partner program",
    )

    class Meta:
        ordering = ["-starts_on"]
        verbose_name = "學期 / Semester"
        verbose_name_plural = "學期 / Semesters"
        constraints = []

    def clean(self):
        if self.starts_on and self.ends_on and self.starts_on > self.ends_on:
            raise ValidationError("學期結束日不可早於開始日。 / End date cannot be before start date.")
        if self.makeup_extended_until and self.ends_on and self.makeup_extended_until <= self.ends_on:
            raise ValidationError("補登延長日須晚於學期結束日。 / The makeup extension must be after the end date.")
        if self.is_active and self.starts_on and self.ends_on:
            overlap = Semester.objects.filter(
                is_active=True, program=self.program, starts_on__lte=self.ends_on, ends_on__gte=self.starts_on
            ).exclude(pk=self.pk)
            if overlap.exists():
                raise ValidationError(
                    "同一合作計畫的啟用期間不可重疊。 / Enabled periods for the same program cannot overlap."
                )

    @property
    def lifecycle_status(self):
        if not self.is_active:
            return "DISABLED"
        today = timezone.localdate()
        if today < self.starts_on:
            return "FUTURE"
        if today > self.ends_on:
            return "PAST"
        return "CURRENT"

    @property
    def makeup_deadline_at(self):
        last_day = self.ends_on + timedelta(days=1)
        if self.makeup_extended_until:
            last_day = max(last_day, self.makeup_extended_until)
        value = datetime.combine(last_day, time(23, 59, 59))
        return timezone.make_aware(value, timezone.get_current_timezone())

    @property
    def hours_download_at(self):
        if self.hours_download_opens_at:
            return self.hours_download_opens_at
        value = datetime.combine(self.ends_on + timedelta(days=3), time.min)
        return timezone.make_aware(value, timezone.get_current_timezone())

    @property
    def is_hours_downloadable(self):
        return timezone.now() >= self.hours_download_at

    def __str__(self):
        return f"{self.name_zh} / {self.name_en}"


class Gender(models.TextChoices):
    MALE = "MALE", "男 / Male"
    FEMALE = "FEMALE", "女 / Female"
    NON_BINARY = "NON_BINARY", "非二元 / Non-binary"
    PREFER_NOT_TO_SAY = "UNDISCLOSED", "不願透露 / Prefer not to say"


class TutorProfile(models.Model):
    tutor = models.OneToOneField(User, on_delete=models.CASCADE, related_name="tutor_profile")
    gender = models.CharField("性別 / Gender", max_length=16, choices=Gender.choices)
    native_language = models.CharField("母語 / Native language", max_length=80)
    nationality = models.CharField("國籍 / Nationality", max_length=80)
    department = models.CharField("系所 / Department", max_length=150, default="華語文教學系")
    level_listening = models.PositiveSmallIntegerField("聽力教學 / Listening", default=0)
    level_speaking = models.PositiveSmallIntegerField("口說教學 / Speaking", default=0)
    level_reading = models.PositiveSmallIntegerField("閱讀教學 / Reading", default=0)
    level_writing = models.PositiveSmallIntegerField("寫作教學 / Writing", default=0)
    teaching_notes = models.TextField("教學簡介 / Teaching notes", max_length=500, blank=True)
    available_days = models.JSONField("可配合星期 / Available days", default=list)
    available_time_slots = models.JSONField("可配合時段 / Available time slots", default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Tutor 個人檔案 / Tutor profile"
        verbose_name_plural = "Tutor 個人檔案 / Tutor profiles"

    def clean(self):
        if self.tutor_id and self.tutor.role != Role.TUTOR:
            raise ValidationError("只有 Tutor 可以建立 Tutor 檔案。 / Only tutors may have a tutor profile.")
        scores = [self.level_listening, self.level_speaking, self.level_reading, self.level_writing]
        if any(score < 0 or score > 5 for score in scores):
            raise ValidationError("能力自評須介於 0 到 5。 / Skill ratings must be between 0 and 5.")


class TuteeProfile(models.Model):
    tutee = models.OneToOneField(User, on_delete=models.CASCADE, related_name="tutee_profile")
    gender = models.CharField("性別 / Gender", max_length=16, choices=Gender.choices)
    native_language = models.CharField("母語 / Native language", max_length=80)
    nationality = models.CharField("國籍 / Nationality", max_length=80)
    department = models.CharField("系所 / Department", max_length=150)
    overall_level = models.CharField("整體華語程度 / Overall Chinese level", max_length=50)
    learning_duration = models.CharField("華語學習時間 / Learning duration", max_length=80, blank=True)
    level_listening = models.PositiveSmallIntegerField("聽力 / Listening", default=3)
    level_speaking = models.PositiveSmallIntegerField("口說 / Speaking", default=3)
    level_reading = models.PositiveSmallIntegerField("閱讀 / Reading", default=3)
    level_writing = models.PositiveSmallIntegerField("寫作 / Writing", default=3)
    target_skills = models.JSONField("希望加強項目 / Target skills", default=list)
    skills_to_improve = models.TextField("學習需求 / Learning needs", blank=True)
    preferred_days = models.JSONField("偏好星期 / Preferred days", default=list)
    preferred_time_slots = models.JSONField("偏好時段 / Preferred time slots", default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Tutee 個人檔案 / Tutee profile"
        verbose_name_plural = "Tutee 個人檔案 / Tutee profiles"

    def clean(self):
        if self.tutee_id and self.tutee.role != Role.TUTEE:
            raise ValidationError("只有 Tutee 可以建立 Tutee 檔案。 / Only tutees may have a tutee profile.")
        scores = [self.level_listening, self.level_speaking, self.level_reading, self.level_writing]
        if any(score < 1 or score > 5 for score in scores):
            raise ValidationError("能力自評須介於 1 到 5。 / Skill ratings must be between 1 and 5.")


class InvitationStatus(models.TextChoices):
    PENDING = "PENDING", "等待回覆 / Pending"
    ACCEPTED = "ACCEPTED", "已接受 / Accepted"
    REJECTED = "REJECTED", "已拒絕 / Declined"
    CANCELLED = "CANCELLED", "已取消 / Cancelled"
    EXPIRED = "EXPIRED", "已過期 / Expired"


class PairingStatus(models.TextChoices):
    ACTIVE = "ACTIVE", "輔導中 / Active"
    ENDED = "ENDED", "已結束 / Ended"


class MatchingInvitation(models.Model):
    semester = models.ForeignKey(Semester, on_delete=models.PROTECT, related_name="matching_invitations")
    tutor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="tutor_invitations")
    tutee = models.ForeignKey(User, on_delete=models.PROTECT, related_name="tutee_invitations")
    initiated_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="sent_matching_invitations")
    status = models.CharField(max_length=12, choices=InvitationStatus.choices, default=InvitationStatus.PENDING)
    expires_at = models.DateTimeField("邀請到期時間 / Invitation expiry")
    responded_at = models.DateTimeField("回覆時間 / Responded at", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "配對邀請 / Matching invitation"
        verbose_name_plural = "配對邀請 / Matching invitations"
        constraints = [
            models.UniqueConstraint(
                fields=["semester", "tutor", "tutee"],
                condition=Q(status=InvitationStatus.PENDING),
                name="unique_pending_invitation_per_pair",
            )
        ]

    def clean(self):
        if self.tutor_id and self.tutor.role != Role.TUTOR:
            raise ValidationError({"tutor": "邀請的 Tutor 身分不正確。 / Invalid tutor role."})
        if self.tutee_id and self.tutee.role != Role.TUTEE:
            raise ValidationError({"tutee": "邀請的 Tutee 身分不正確。 / Invalid tutee role."})
        if self.initiated_by_id and self.initiated_by_id not in {self.tutor_id, self.tutee_id}:
            raise ValidationError({"initiated_by": "發起人必須是邀請雙方之一。 / Initiator must be one of the participants."})


class Pairing(models.Model):
    semester = models.ForeignKey(Semester, on_delete=models.PROTECT, related_name="pairings")
    tutor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="tutor_pairings")
    tutee = models.ForeignKey(User, on_delete=models.PROTECT, related_name="tutee_pairings")
    invitation = models.OneToOneField(
        MatchingInvitation, on_delete=models.PROTECT, related_name="pairing", null=True, blank=True
    )
    status = models.CharField(max_length=8, choices=PairingStatus.choices, default=PairingStatus.ACTIVE)
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    end_reason = models.CharField("結束原因 / End reason", max_length=80, blank=True)
    # Set only for pairings created directly by Admin (see tutoring/services.py::
    # create_admin_pairing(), MEETING_CHANGE_REQUIREMENTS_2026-08-04.md item 12). NULL for the
    # ordinary invite/accept flow — this field's only purpose is to mark "Admin built this
    # pairing without going through mutual invitation", per the requirement doc.
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="admin_created_pairings",
        verbose_name="Admin 建立者 / Created by (admin)",
    )

    class Meta:
        ordering = ["-started_at"]
        verbose_name = "輔導配對 / Pairing"
        verbose_name_plural = "輔導配對 / Pairings"
        constraints = [
            models.UniqueConstraint(
                fields=["semester", "tutor", "tutee"],
                name="unique_pair_per_semester",
            ),
            models.UniqueConstraint(
                fields=["semester", "tutee"],
                condition=Q(status=PairingStatus.ACTIVE),
                name="one_active_tutor_per_tutee_semester",
            ),
        ]

    def clean(self):
        if self.tutor_id and self.tutor.role != Role.TUTOR:
            raise ValidationError({"tutor": "配對的 Tutor 身分不正確。 / Invalid tutor role."})
        if self.tutee_id and self.tutee.role != Role.TUTEE:
            raise ValidationError({"tutee": "配對的 Tutee 身分不正確。 / Invalid tutee role."})

    def __str__(self):
        return f"{self.semester}: {self.tutor.username} - {self.tutee.username}"

    @property
    def pending_release_request(self):
        return self.release_requests.filter(status=PairingReleaseStatus.PENDING).first()


class MatchingExclusion(models.Model):
    """Admin-managed, semester-scoped exclusion between one Tutor and one Tutee.

    Exclusions are deliberately retained after revocation so the department can audit
    who created/removed a rule and why.  They are not user-facing: Tutor/Tutee candidate
    lists simply omit the other participant.
    """

    semester = models.ForeignKey(Semester, on_delete=models.PROTECT, related_name="matching_exclusions")
    tutor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="tutor_matching_exclusions")
    tutee = models.ForeignKey(User, on_delete=models.PROTECT, related_name="tutee_matching_exclusions")
    reason = models.TextField("內部原因 / Internal reason", max_length=500)
    is_active = models.BooleanField("生效中 / Active", default=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name="created_matching_exclusions",
        verbose_name="建立者 / Created by",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="revoked_matching_exclusions",
        verbose_name="解除者 / Revoked by",
    )
    revoked_at = models.DateTimeField("解除時間 / Revoked at", null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "配對排除 / Matching exclusion"
        verbose_name_plural = "配對排除 / Matching exclusions"
        constraints = [
            models.UniqueConstraint(
                fields=["semester", "tutor", "tutee"],
                condition=Q(is_active=True),
                name="unique_active_matching_exclusion",
            )
        ]

    def clean(self):
        if self.tutor_id and self.tutor.role != Role.TUTOR:
            raise ValidationError({"tutor": "排除對象的 Tutor 身分不正確。 / Invalid tutor role."})
        if self.tutee_id and self.tutee.role != Role.TUTEE:
            raise ValidationError({"tutee": "排除對象的 Tutee 身分不正確。 / Invalid tutee role."})
        if self.created_by_id and self.created_by.role != Role.ADMIN:
            raise ValidationError({"created_by": "建立者必須是管理員。 / Creator must be an administrator."})
        if self.revoked_by_id and self.revoked_by.role != Role.ADMIN:
            raise ValidationError({"revoked_by": "解除者必須是管理員。 / Revoker must be an administrator."})


class PairingMessage(models.Model):
    pairing = models.ForeignKey(Pairing, on_delete=models.PROTECT, related_name="messages")
    sender = models.ForeignKey(User, on_delete=models.PROTECT, related_name="sent_pairing_messages")
    body = models.TextField("訊息 / Message", max_length=2000)
    read_at = models.DateTimeField("閱讀時間 / Read at", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        verbose_name = "配對私訊 / Pairing message"
        verbose_name_plural = "配對私訊 / Pairing messages"
        indexes = [models.Index(fields=["pairing", "created_at"])]

    def clean(self):
        if self.pairing_id and self.sender_id not in {self.pairing.tutor_id, self.pairing.tutee_id}:
            raise ValidationError("私訊者必須是配對雙方之一。 / The sender must belong to the pairing.")

    def __str__(self):
        return f"{self.pairing} · {self.sender.username} · {self.created_at:%Y-%m-%d %H:%M}"


class PairingReleaseReason(models.TextChoices):
    NO_SHOW = "NO_SHOW", "老師或學生未出席 / Teacher or student repeatedly absent"
    UNREACHABLE = "UNREACHABLE", "老師或學生失去聯絡 / Teacher or student unreachable"
    SCHEDULE_CONFLICT = "SCHEDULE_CONFLICT", "雙方時間無法配合 / Schedule conflict"
    CONDUCT = "CONDUCT", "態度或行為問題 / Conduct or behavior concern"
    OTHER = "OTHER", "其他原因 / Other"


class PairingReleaseStatus(models.TextChoices):
    PENDING = "PENDING", "等待管理員處理 / Pending admin review"
    APPROVED = "APPROVED", "管理員已通過 / Approved by admin"
    AUTO_APPROVED = "AUTO_APPROVED", "系統自動解除 / Automatically released"
    REJECTED = "REJECTED", "管理員未通過 / Rejected by admin"


class PairingReleaseRequest(models.Model):
    pairing = models.ForeignKey(Pairing, on_delete=models.PROTECT, related_name="release_requests")
    requested_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="pairing_release_requests")
    reason = models.CharField("解除原因 / Release reason", max_length=24, choices=PairingReleaseReason.choices)
    reason_note = models.TextField("申請說明 / Request note", blank=True)
    status = models.CharField(
        "處理狀態 / Review status",
        max_length=16,
        choices=PairingReleaseStatus.choices,
        default=PairingReleaseStatus.PENDING,
    )
    auto_resolve_at = models.DateTimeField("自動解除時間 / Automatic release time", null=True, blank=True)
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_pairing_release_requests",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField("審核備註 / Review note", blank=True)
    counterpart_acknowledged_at = models.DateTimeField(
        "對方已讀時間 / Counterpart acknowledged at", null=True, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "解除配對申請 / Pairing release request"
        verbose_name_plural = "解除配對申請 / Pairing release requests"
        constraints = [
            models.UniqueConstraint(
                fields=["pairing"],
                condition=Q(status=PairingReleaseStatus.PENDING),
                name="one_pending_release_request_per_pairing",
            )
        ]

    @property
    def is_auto_eligible(self):
        return self.reason in {
            PairingReleaseReason.NO_SHOW,
            PairingReleaseReason.UNREACHABLE,
            PairingReleaseReason.SCHEDULE_CONFLICT,
        }

    @property
    def counterpart(self):
        """The other party in the pairing — whoever did not submit this request."""
        return self.pairing.tutee if self.requested_by_id == self.pairing.tutor_id else self.pairing.tutor

    @property
    def is_sensitive_reason(self):
        """CONDUCT and OTHER are masked from the counterpart (2026-09-10, user-requested
        after discussion with the department office): telling someone "the other person
        filed for release over your conduct" can be hurtful or provoke conflict before an
        admin has even looked at it, so both are shown to the counterpart as a generic
        "其他原因 / Other" with the free-text note withheld — only NO_SHOW/UNREACHABLE/
        SCHEDULE_CONFLICT (factual, non-accusatory reasons) are shown as-is."""
        return self.reason in {PairingReleaseReason.CONDUCT, PairingReleaseReason.OTHER}

    @property
    def counterpart_reason_display(self):
        if self.is_sensitive_reason:
            return PairingReleaseReason.OTHER.label
        return self.get_reason_display()

    def clean(self):
        if self.requested_by_id and self.pairing_id:
            if self.requested_by_id not in {self.pairing.tutor_id, self.pairing.tutee_id}:
                raise ValidationError("申請人必須是配對雙方之一。 / Requester must be one of the paired users.")

    def __str__(self):
        return f"{self.pairing} · {self.get_reason_display()}"


class ClassSessionStatus(models.TextChoices):
    SCHEDULED = "SCHEDULED", "已排課 / Scheduled"
    CANCELLED = "CANCELLED", "已取消 / Cancelled"


class ClassSession(models.Model):
    DURATION_CHOICES = [
        (0.5, "0.5 小時 / hour"),
        (1, "1 小時 / hour"),
        (1.5, "1.5 小時 / hours"),
        (2, "2 小時 / hours"),
    ]

    pairing = models.ForeignKey(Pairing, on_delete=models.PROTECT, related_name="class_sessions")
    class_date = models.DateField("上課日期 / Class date")
    start_time = models.TimeField("開始時間 / Start time")
    duration = models.DecimalField(
        "時數 / Duration", max_digits=2, decimal_places=1, choices=DURATION_CHOICES
    )
    recurrence_group = models.UUIDField(null=True, blank=True, db_index=True)
    status = models.CharField(max_length=12, choices=ClassSessionStatus.choices, default=ClassSessionStatus.SCHEDULED)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="created_class_sessions")
    cancellation_reason = models.TextField("取消原因 / Cancellation reason", blank=True)
    cancelled_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="cancelled_class_sessions"
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["class_date", "start_time"]
        verbose_name = "課程 / Class session"
        verbose_name_plural = "課程 / Class sessions"
        constraints = [
            models.CheckConstraint(
                condition=Q(duration__in=[0.5, 1, 1.5, 2]), name="valid_class_session_duration"
            )
        ]

    @property
    def starts_at(self):
        value = datetime.combine(self.class_date, self.start_time)
        return timezone.make_aware(value, timezone.get_current_timezone())

    @property
    def ends_at(self):
        return self.starts_at + timedelta(hours=float(self.duration))

    @property
    def week_starts_on(self):
        return self.class_date - timedelta(days=self.class_date.weekday())

    def clean(self):
        if self.pairing_id:
            if self.class_date < self.pairing.semester.starts_on or self.class_date > self.pairing.semester.ends_on:
                raise ValidationError("上課日期須在本學期內。 / The class date must be within the semester.")
            if self.created_by_id and self.created_by_id != self.pairing.tutor_id:
                raise ValidationError("只有配對老師可以排課。 / Only the paired teacher may schedule classes.")

    def __str__(self):
        return f"{self.class_date} {self.start_time:%H:%M} · {self.pairing}"


class Attendance(models.Model):
    session = models.ForeignKey(ClassSession, on_delete=models.CASCADE, related_name="attendances")
    participant = models.ForeignKey(User, on_delete=models.PROTECT, related_name="class_attendances")
    signed_at = models.DateTimeField()
    is_makeup = models.BooleanField("補簽到 / Makeup check-in", default=False)
    makeup_reason = models.TextField("補登原因 / Makeup reason", blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "participant"], name="one_attendance_per_person")]


class ClassRecord(models.Model):
    session = models.ForeignKey(ClassSession, on_delete=models.CASCADE, related_name="class_records")
    author = models.ForeignKey(User, on_delete=models.PROTECT, related_name="class_records")
    location = models.CharField("上課地點 / Location", max_length=150)
    topic = models.CharField("本次教學目標 / Teaching goal for this session", max_length=200)
    content = models.TextField("本日教學範圍與完整流程 / Today's teaching scope and complete process", max_length=500)
    reflection = models.TextField("學習成果與回饋 / Outcome and reflection")
    materials_used = models.TextField(
        "使用之教材、教具及設備 / Materials, teaching aids, and equipment used", max_length=200, default="",
    )
    individual_progress = models.TextField(
        "個別學習情形 / Individual learning progress", max_length=500, default="",
    )
    remarks = models.TextField(
        "心得回饋或針對個別學習情況之改善方法 / Reflections and feedback, or improvement methods for individual learning",
        max_length=500, blank=True,
    )
    attachment = models.FileField(
        "附件 / Attachment",
        upload_to=class_record_attachment_upload_to,
        blank=True,
        validators=[validate_class_record_attachment],
    )
    original_attachment_filename = models.CharField(max_length=255, blank=True)
    evidence_links = models.JSONField(
        "佐證連結 / Evidence links", default=list, blank=True,
        help_text="雙方課堂紀錄皆使用佐證連結。 / Evidence links are required for both participants.",
    )
    submitted_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_makeup = models.BooleanField("補課堂紀錄 / Makeup class record", default=False)
    makeup_reason = models.TextField("補登原因 / Makeup reason", blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "author"], name="one_record_per_person")]

    def save(self, *args, **kwargs):
        if self.attachment and not self.attachment._committed and not self.original_attachment_filename:
            self.original_attachment_filename = Path(self.attachment.name).name
        super().save(*args, **kwargs)

    @property
    def attachment_filename(self):
        if not self.attachment:
            return ""
        return self.original_attachment_filename or Path(self.attachment.name).name


class ClassRecordRevision(models.Model):
    """2026-10-05(使用者回報助教困惑:同一堂課被要求重新審核兩次,不知道學生到底改了什麼):
    append-only 的課堂紀錄編輯快照,比照 `ClassReviewDecision` 同一種「目前欄位會被覆蓋,
    需要另一張表才能回溯歷程」的做法——`ClassRecord` 本身每次編輯都是 `update_or_create()`
    直接覆寫,`submit_class_record()` 每次成功儲存(含第一次建立)都會在這裡多留一筆當時
    的完整內容快照,畫面上把連續兩筆快照放在一起就能看出「編輯前/編輯後」差在哪裡,不需要
    額外的 diff 邏輯。只從部署後開始累積,部署前已經發生的編輯歷程無法回溯(跟
    `ClassReviewDecision` 的既有限制一致)。"""

    record = models.ForeignKey(ClassRecord, on_delete=models.CASCADE, related_name="revisions")
    author = models.ForeignKey(User, on_delete=models.PROTECT, related_name="class_record_revisions")
    location = models.CharField(max_length=150)
    topic = models.CharField(max_length=200)
    content = models.TextField(max_length=500)
    materials_used = models.TextField(max_length=200, blank=True, default="")
    individual_progress = models.TextField(max_length=500, blank=True, default="")
    remarks = models.TextField(max_length=500, blank=True)
    evidence_links = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class ConfirmationStatus(models.TextChoices):
    CONFIRMED = "CONFIRMED", "確認無誤 / Confirmed"
    REVISION = "REVISION", "請對方修改 / Revision requested"
    ISSUE = "ISSUE", "回報問題 / Report issue"


class ClassConfirmation(models.Model):
    session = models.ForeignKey(ClassSession, on_delete=models.CASCADE, related_name="confirmations")
    reviewer = models.ForeignKey(User, on_delete=models.PROTECT, related_name="class_confirmations")
    subject = models.ForeignKey(User, on_delete=models.PROTECT, related_name="received_class_confirmations")
    attendance_confirmed = models.BooleanField(default=False)
    record_confirmed = models.BooleanField(default=False)
    status = models.CharField(max_length=12, choices=ConfirmationStatus.choices)
    note = models.TextField("說明 / Note", blank=True)
    confirmed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "reviewer"], name="one_confirmation_per_reviewer")]


class ClassReviewStatus(models.TextChoices):
    WAITING = "WAITING", "等待雙方確認 / Waiting for mutual confirmation"
    PENDING = "PENDING", "等待管理員核准 / Waiting for admin approval"
    APPROVED = "APPROVED", "通過 / Approved"
    REJECTED = "REJECTED", "未通過 / Rejected"
    # 2026-10-01(使用者要求):跟「未通過」(終局、不會再採計)區分開來——這個狀態代表
    # 課堂紀錄還有地方需要補正,不是定案。**2026-10-19 起,老師/學生修改後不再重新進入
    # 互相確認流程**(只有第一次送出才需要雙方確認,見 `tutoring/services.py::
    # submit_class_record()`),補正後會直接退回 PENDING 讓管理員重新審核最新內容。
    REVISE = "REVISE", "待補正 / Revise"
    # 2026-11-01(使用者要求):單堂課累計 5 次待補正後,管理員下一次審核可選「請聯繫系辦」,
    # 老師端鎖定不能再送審(學生仍可編輯),管理員解鎖後回到 REVISE 讓老師補交最後一次。
    CONTACT_OFFICE = "CONTACT", "聯繫管理員 / Contact admin"


class ClassReview(models.Model):
    """Every class session now needs admin approval on top of mutual confirmation to
    count as valid hours (2026-09-10, user-requested), not just late/makeup ones as
    before — see CLAUDE.md 4.6. Kept as a plain OneToOne (not merged into ClassSession)
    so the review lifecycle, reviewer, and note stay separate from the session itself."""

    session = models.OneToOneField(ClassSession, on_delete=models.CASCADE, related_name="class_review")
    status = models.CharField(max_length=12, choices=ClassReviewStatus.choices, default=ClassReviewStatus.WAITING)
    reviewed_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="reviewed_class_sessions"
    )
    review_note = models.TextField("審核意見 / Review comments", blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    # 2026-10-21(使用者要求「待補正下方增加放置區,有問題的課堂移到這區,開會時一起討論」):
    # 純 Admin 內部的整理標記,不是新的審核狀態——status 仍是 PENDING,老師/學生端看到的
    # 一律還是「等待管理員核准」。只有 status==PENDING 時才有意義,離開 PENDING(做出決定、
    # 或編輯紀錄使確認筆數變動)時由 services 清掉。
    discussion_flagged_at = models.DateTimeField(null=True, blank=True)
    discussion_flagged_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # 2026-11-01(使用者要求):管理員解鎖「聯繫管理員」後,課程仍留在該區塊直到下一次審核決定,
    # 老師補交後在卡片上顯示紅點(比照待討論)。底層 status 照常流轉(REVISE→PENDING)。
    contact_unlocked_at = models.DateTimeField(null=True, blank=True)
    # 2026-12-23(系主任指示,馬里蘭許同學學伴未完成確認):只認列老師一方的課程。旗標為真時,
    # 老師簽到+課堂紀錄齊全即進「等待管理員核准」,核准後只計入老師的有效時數;學生端不承認、
    # 不計時數。只能由 Admin 在 Django Admin 或資料修正時設定,老師/學生畫面沒有入口。
    tutor_side_only = models.BooleanField("僅認列老師端 / Credit tutor side only", default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def is_in_contact_block(self):
        return self.status == ClassReviewStatus.CONTACT_OFFICE or (
            self.contact_unlocked_at is not None
            and self.status in {ClassReviewStatus.REVISE, ClassReviewStatus.PENDING, ClassReviewStatus.WAITING}
        )

    @property
    def is_on_discussion(self):
        return self.status == ClassReviewStatus.PENDING and self.discussion_flagged_at is not None


class ClassReviewDecision(models.Model):
    """2026-10-01(使用者要求「如果是通過/待補正也要接列出所有審核紀錄」):append-only 的
    審核歷史紀錄。ClassReview 本身只存「目前這一次決定」的單一欄位組合(status/review_note/
    reviewed_by/reviewed_at),每次重新審核(REVISE 後補正重審、撤回後再審)都會被覆蓋或清空,
    過去寫過的意見因此永久消失,Admin 無法回溯「這堂課前後總共被要求補正幾次、每次說了什
    麼」。這張表在每次 review_class_session() 成功時額外寫入一筆快照,不受 ClassReview
    本身重置/撤回影響,專門用於畫面上列出完整審核歷程。"""

    review = models.ForeignKey(ClassReview, on_delete=models.CASCADE, related_name="decisions")
    status = models.CharField(max_length=12, choices=ClassReviewStatus.choices)
    note = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="class_review_decisions")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class ClassAlertStatus(models.TextChoices):
    ACTIVE = "ACTIVE", "待處理 / Active"
    CANCELLED = "CANCELLED", "已取消 / Cancelled"
    RESOLVED = "RESOLVED", "已紀錄 / Logged"


class ClassAlertReason(models.TextChoices):
    CANNOT_REACH = "CANNOT_REACH", "聯絡不到對方 / Cannot reach the other participant"
    ABSENT = "ABSENT", "對方未出席 / The other participant is absent"
    SCHEDULE_ISSUE = "SCHEDULE_ISSUE", "上課時間或地點有問題 / Schedule or location issue"
    OTHER = "OTHER", "其他緊急狀況 / Other urgent issue"


class ClassAlert(models.Model):
    session = models.ForeignKey(ClassSession, on_delete=models.CASCADE, related_name="class_alerts")
    reporter = models.ForeignKey(User, on_delete=models.PROTECT, related_name="reported_class_alerts")
    subject = models.ForeignKey(User, on_delete=models.PROTECT, related_name="received_class_alerts")
    reason = models.CharField("通報原因 / Alert reason", max_length=20, choices=ClassAlertReason.choices)
    note = models.TextField("通報說明 / Alert note", blank=True)
    status = models.CharField(max_length=12, choices=ClassAlertStatus.choices, default=ClassAlertStatus.ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="resolved_class_alerts"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_note = models.TextField("紀錄備註 / Log note", blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "reporter"],
                condition=Q(status=ClassAlertStatus.ACTIVE),
                name="one_active_class_alert_per_reporter",
            )
        ]
        verbose_name = "課堂通報 / Class alert"
        verbose_name_plural = "課堂通報 / Class alerts"


class IncidentReportStatus(models.TextChoices):
    PENDING = "PENDING", "待處理 / Pending"
    RESOLVED = "RESOLVED", "已紀錄 / Logged"


class IncidentReportCategory(models.TextChoices):
    STUDENT_ABSENT = "STUDENT_ABSENT", "學生缺席 / Student absent"
    TUTOR_ABSENT = "TUTOR_ABSENT", "老師缺席 / Tutor absent"
    VENUE_ISSUE = "VENUE_ISSUE", "場地問題 / Venue issue"
    LEARNING_PROGRESS = "LEARNING_PROGRESS", "學習進度問題 / Learning progress issue"
    SAFETY = "SAFETY", "人身安全 / Safety concern"
    SYSTEM_ISSUE = "SYSTEM_ISSUE", "系統問題 / System issue"
    OTHER = "OTHER", "其他 / Other"


class IncidentReport(models.Model):
    # 2026-09-11(使用者要求):不綁定任何課程——跟當堂課有關的問題已有 ClassAlert(課堂通報)
    # 可用,異常回報保留給其餘所有情境;兩者定位不重疊,不需要在這裡再放一個可選的課程欄位。
    # 同理也不綁定「配對」:使用者明確表示不需要指定對象,完全自由填寫分類與內容。
    reporter = models.ForeignKey(User, on_delete=models.PROTECT, related_name="reported_incident_reports")
    category = models.CharField("分類 / Category", max_length=20, choices=IncidentReportCategory.choices)
    content = models.TextField("回報內容 / Report content")
    attachment = models.FileField(
        "附件（選填） / Attachment (optional)",
        upload_to=incident_report_attachment_upload_to,
        blank=True,
        validators=[validate_qualification_file],
    )
    original_attachment_filename = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=12, choices=IncidentReportStatus.choices, default=IncidentReportStatus.PENDING)
    resolved_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="resolved_incident_reports"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_note = models.TextField("紀錄備註 / Log note", blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "異常回報 / Incident report"
        verbose_name_plural = "異常回報 / Incident reports"

    def save(self, *args, **kwargs):
        if self.attachment and not self.attachment._committed and not self.original_attachment_filename:
            self.original_attachment_filename = Path(self.attachment.name).name
        super().save(*args, **kwargs)

    @property
    def attachment_filename(self):
        if not self.attachment:
            return ""
        return self.original_attachment_filename or Path(self.attachment.name).name


class IncidentReportReply(models.Model):
    """通報者在自己送出的異常回報下方追加的補充內容(2026-10-01 新增,使用者要求)。

    刻意只給通報者用,不做成管理員也能回覆的雙向對話串(已與使用者確認):管理員仍
    維持用既有的 `IncidentReport.resolution_note`(標記已紀錄時留的單一備註)回應,
    不另外做一套管理員回覆介面。因此這裡不需要 `author` 欄位——回覆者永遠是
    `report.reporter`,不需要另外記錄。
    """

    report = models.ForeignKey(IncidentReport, on_delete=models.CASCADE, related_name="replies")
    content = models.TextField("回覆內容 / Reply content", max_length=1000)
    created_at = models.DateTimeField("送出時間 / Sent at", auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        verbose_name = "異常回報追加回覆 / Incident report reply"
        verbose_name_plural = "異常回報追加回覆 / Incident report replies"

    def __str__(self):
        return self.content[:40]


class HourAdjustment(models.Model):
    """Manual credit for hours not captured by a real ClassSession (e.g. paper records
    predating this system). Additive only, never itemized on the official certificate PDF
    (see CLAUDE.md 4.9) — it only raises the printed total."""

    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name="hour_adjustments")
    semester = models.ForeignKey(Semester, on_delete=models.PROTECT, related_name="hour_adjustments")
    program = models.ForeignKey(PartnerProgram, on_delete=models.PROTECT, related_name="hour_adjustments")
    hours = models.DecimalField("調整時數 / Adjustment hours", max_digits=4, decimal_places=1)
    reason = models.TextField("調整原因 / Reason")
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="created_hour_adjustments")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "時數調整紀錄 / Hour adjustment"
        verbose_name_plural = "時數調整紀錄 / Hour adjustments"

    def clean(self):
        if self.hours is not None and self.hours <= 0:
            raise ValidationError({"hours": "調整時數必須大於 0，只能用來加註歷史時數。 / Adjustment hours must be greater than zero; this can only add hours."})
        if self.user_id and self.user.role not in {Role.TUTOR, Role.TUTEE}:
            raise ValidationError("只能為老師或學生新增時數調整。 / Adjustments can only be made for a Tutor or Tutee account.")

    def __str__(self):
        return f"{self.user.username} +{self.hours} 小時 ({self.semester})"


class ClassDocument(models.Model):
    """Admin-uploaded reference material scoped to a partner program and, optionally, a
    specific semester (e.g. syllabi or session handouts for a language-exchange course).
    See MEETING_CHANGE_REQUIREMENTS_2026-08-04.md item 5. Visibility is driven entirely by
    PartnerProgram.class_documents_enabled plus the same tutor_can_serve_program()/
    user_program() eligibility rules used for candidate browsing and invitations, so a new
    program can opt in without any code change."""

    program = models.ForeignKey(PartnerProgram, on_delete=models.PROTECT, related_name="class_documents")
    semester = models.ForeignKey(
        Semester, on_delete=models.SET_NULL, null=True, blank=True, related_name="class_documents",
        verbose_name="適用學期 / Applicable semester",
        help_text="留空表示適用此計畫所有學期。 / Leave blank to apply to every semester of this program.",
    )
    title_zh = models.CharField("中文標題 / Chinese title", max_length=200)
    title_en = models.CharField("英文標題 / English title", max_length=200)
    file = models.FileField(
        "檔案 / File", upload_to=class_document_upload_to, validators=[validate_class_document_file],
    )
    original_filename = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField("啟用 / Active", default=True)
    uploaded_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    uploaded_at = models.DateTimeField("上傳時間 / Uploaded at", auto_now_add=True)

    class Meta:
        ordering = ["-uploaded_at"]
        verbose_name = "上課文件 / Class document"
        verbose_name_plural = "上課文件 / Class documents"

    def __str__(self):
        return f"{self.program.code} - {self.title_zh}"

    def save(self, *args, **kwargs):
        if self.file and not self.file._committed and not self.original_filename:
            self.original_filename = Path(self.file.name).name
        super().save(*args, **kwargs)

    @property
    def filename(self):
        if not self.file:
            return ""
        return self.original_filename or Path(self.file.name).name
