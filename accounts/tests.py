from datetime import date, datetime, time, timedelta
from decimal import Decimal
import io
import os
from unittest.mock import patch

import openpyxl
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections, transaction
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from tutoring.models import (
    ClassAlert,
    ClassAlertReason,
    ClassAlertStatus,
    ClassReview,
    ClassReviewDecision,
    ClassReviewStatus,
    ClassSession,
    ClassSessionStatus,
    ConfirmationStatus,
    IncidentReport,
    IncidentReportCategory,
    IncidentReportStatus,
    InvitationStatus,
    MatchingInvitation,
    Pairing,
    PairingReleaseReason,
    PairingReleaseRequest,
    PairingReleaseStatus,
    QualificationDocument,
    QualificationStatus,
    Semester,
    TuteeProfile,
    TutorProfile,
)
from tutoring.services import (
    cancel_class,
    check_in,
    confirm_counterpart,
    review_class_session,
    schedule_classes,
    submit_class_record,
)

from .forms import client_ip
from .services import import_department_oral_exam_pass_list, schedule_oral_exam_registrations

from .models import (
    AccountStatus,
    Announcement,
    AnnouncementReadState,
    AuditLog,
    DashboardReadState,
    DepartmentOralExamPass,
    DepartmentOralExamPassListType,
    EducationLevel,
    IdentityCategory,
    NameCorrectionRequest,
    NameCorrectionSetting,
    OralExamAnnouncement,
    OralExamRegistration,
    OralExamRegistrationReviewStatus,
    PartnerProgram,
    RegistrationDraft,
    Role,
    RosterEntry,
    SecurityQuestionAnswer,
    User,
)


def minimal_pdf_bytes():
    """A genuinely parseable single-page PDF (batch 6 item 1 added real content
    validation via pypdf, so a plain b"%PDF-1.4..." byte string with no actual PDF
    structure is no longer accepted as a valid upload in tests)."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


class CsrfFailureViewTests(TestCase):
    def test_invalid_csrf_token_uses_friendly_failure_page(self):
        client = Client(enforce_csrf_checks=True)
        response = client.post(reverse("accounts:login"), {"username": "nobody"})

        self.assertEqual(response.status_code, 403)
        self.assertTemplateUsed(response, "accounts/csrf_failure.html")
        self.assertContains(response, "頁面已過期", status_code=403)
        self.assertContains(response, "您的操作尚未送出", status_code=403)


class RegistrationTests(TestCase):
    def setUp(self):
        self.roster = RosterEntry.objects.create(
            student_id="TEST1001",
            name_zh="測試學生",
            name_en="Test Student",
            role=Role.TUTOR,
            education_level=EducationLevel.MASTER,
            identity_category=IdentityCategory.LOCAL,
        )
        self.registration_data = {
            "name_zh": "測試學生",
            "name_en": "Test Student",
            "identity_category": "LOCAL",
            "education_level": "MASTER",
            "phone": "0912345678",
            "email": "test.student@example.com",
            "gender": "MALE",
            "native_language": "Mandarin Chinese",
            "nationality": "Taiwan",
            "department": "華語文教學系",
            "level_listening": "4",
            "level_speaking": "4",
            "level_reading": "4",
            "level_writing": "4",
            "teaching_notes": "可協助華語會話",
            "available_days": ["MON", "WED"],
            "available_time_slots": ["13:00-15:00"],
            "password1": "A-secure-local-password-2026",
            "password2": "A-secure-local-password-2026",
            "question_1": "Q1",
            "answer_1": "Alpha answer",
            "question_2": "Q2",
            "answer_2": "Beta answer",
            "question_3": "Q3",
            "answer_3": "Gamma answer",
            "agree": "on",
        }

    def register_tutor(self, data=None):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "student_id": "TEST1001",
                "registration_identity": "LOCAL",
                "password1": self.registration_data["password1"],
                "password2": self.registration_data["password2"],
            },
        )
        self.assertRedirects(response, reverse("accounts:register_confirm"))
        response = self.client.post(reverse("accounts:register_confirm"))
        self.assertRedirects(response, reverse("accounts:register_tutor"))
        return self.client.post(reverse("accounts:register_tutor"), data or self.registration_data)

    def test_tutor_registration_page_shows_nationality_label_and_qualification_document_order(self):
        self.client.post(
            reverse("accounts:register"),
            {
                "student_id": "TEST1001", "registration_identity": "LOCAL",
                "password1": self.registration_data["password1"], "password2": self.registration_data["password2"],
            },
        )
        self.client.post(reverse("accounts:register_confirm"))
        response = self.client.get(reverse("accounts:register_tutor"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertContains(response, "國籍 / Nationality")
        self.assertNotContains(response, "國家／地區")
        # 2026-09-10 reorder: MOE certificate first, then the CSL-program transcript, then
        # the department's own oral interview — must match the same order and wording the
        # Admin dashboard's qualification-review tab shows via the same shared partial
        # (templates/accounts/qualification_document_note.html). The fourth item (teacher-
        # training admission interview, current semester only) was removed 2026-09-10.
        first = content.index("教育部對外華語教學能力證書")
        second = content.index("應華組「華語正音與口語表達」修課成績單，成績達B-（含）以上")
        third = content.index("系上線上語音口試通過證明")
        self.assertTrue(first < second < third)
        self.assertNotContains(response, "華語師資養成班招生入學口試通過證明")

    def test_registration_requires_roster_entry(self):
        response = self.client.post(reverse("accounts:register"), {"student_id": "UNKNOWN"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "找不到註冊學號，請聯絡系辦")
        self.assertFalse(User.objects.filter(username="UNKNOWN").exists())

    def test_registration_page_shows_fixed_identity_selector_beside_student_id(self):
        response = self.client.get(reverse("accounts:register"))
        self.assertContains(response, 'class="registration-fields-grid"')
        self.assertContains(response, "身分別 / Identity")
        self.assertContains(response, 'value="LOCAL"')
        self.assertContains(response, 'value="OVERSEAS"')
        self.assertContains(response, 'value="HONG_KONG_MACAO"')
        self.assertContains(response, 'value="MAINLAND"')
        self.assertContains(response, 'value="INTERNATIONAL"')
        self.assertContains(response, 'value="MARYLAND"')

    def test_registration_rejects_identity_that_does_not_match_roster(self):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "student_id": "TEST1001",
                "registration_identity": "MARYLAND",
                "password1": self.registration_data["password1"],
                "password2": self.registration_data["password2"],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "學號與身分別不符")
        self.assertFalse(RegistrationDraft.objects.filter(roster_entry=self.roster).exists())

    def test_registration_claims_roster_and_hashes_answers(self):
        response = self.register_tutor()
        self.assertRedirects(response, reverse("accounts:dashboard"))
        user = User.objects.get(username="TEST1001")
        self.roster.refresh_from_db()
        self.assertEqual(user.role, Role.TUTOR)
        self.assertTrue(user.check_password(self.registration_data["password1"]))
        self.assertEqual(user.email, "test.student@example.com")
        self.assertIsNotNone(self.roster.claimed_at)
        self.assertFalse(RegistrationDraft.objects.filter(roster_entry=self.roster).exists())
        self.assertTrue(TutorProfile.objects.filter(tutor=user).exists())
        self.assertNotIn("Alpha answer", user.security_questions.answer_1_hash)
        self.assertTrue(user.security_questions.check_answers(["alpha ANSWER", "Beta answer", "Gamma answer"]))

    def test_registration_cannot_overwrite_identity_verified_by_roster(self):
        data = self.registration_data | {"identity_category": IdentityCategory.INTERNATIONAL}
        response = self.register_tutor(data)
        self.assertRedirects(response, reverse("accounts:dashboard"))
        self.roster.refresh_from_db()
        self.assertEqual(self.roster.identity_category, IdentityCategory.LOCAL)

    def test_registration_rejects_invalid_email(self):
        data = self.registration_data | {"email": "not-an-email"}
        response = self.register_tutor(data)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username="TEST1001").exists())

    def test_registration_rejects_email_with_control_characters(self):
        """2026-09-08 師大資中弱點掃描報告的 SMTP MX 注入疑似項目
        (docs/VULNERABILITY_SCAN_REPORT_2026-09-08_ACTION_PLAN.md):惡意 email(CRLF
        header injection、NUL byte)必須被表單擋下、回傳 200 + 表單錯誤,不建立帳號,
        也不能是未攔截的 500。"""
        for malicious_email in [
            "test@example.com\r\nRCPT TO:<evil@example.com>",
            "test%0a rcpt to:<evil@example.com>@example.com",
            "test\x00@example.com",
        ]:
            data = self.registration_data | {"email": malicious_email}
            response = self.register_tutor(data)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(User.objects.filter(username="TEST1001").exists())

    def test_tutor_registration_requires_english_name(self):
        data = self.registration_data | {"name_en": ""}
        response = self.register_tutor(data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "此欄位為必填欄位")
        self.assertFalse(User.objects.filter(username="TEST1001").exists())

    def test_registration_rejects_common_password_with_bilingual_message(self):
        """封測老師端回饋 P1-02 (2026-09): Django's stock validator messages are English-
        only and give no actionable rule text; accounts.password_validation wraps each
        built-in validator to raise a bilingual message instead, without touching the
        underlying pass/fail logic itself."""
        response = self.client.post(
            reverse("accounts:register"),
            {"student_id": "TEST1001", "registration_identity": "LOCAL", "password1": "qwertyuiop", "password2": "qwertyuiop"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "這個密碼太常見")
        self.assertContains(response, "This password is too common")
        self.assertFalse(RegistrationDraft.objects.filter(roster_entry=self.roster).exists())

    def test_registration_rejects_numeric_only_password_with_bilingual_message(self):
        response = self.client.post(
            reverse("accounts:register"),
            {"student_id": "TEST1001", "registration_identity": "LOCAL", "password1": "58204716930", "password2": "58204716930"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "密碼不能只有數字")
        self.assertContains(response, "cannot be entirely numeric")

    def test_registration_rejects_too_short_password_with_bilingual_message(self):
        response = self.client.post(
            reverse("accounts:register"),
            {"student_id": "TEST1001", "registration_identity": "LOCAL", "password1": "Ab1", "password2": "Ab1"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "密碼至少需要 10 個字元")
        self.assertContains(response, "at least 10 characters long")

    def test_registration_rejects_password_missing_character_complexity(self):
        """An all-lowercase password used to pass every validator (length, similarity,
        common-password, not-all-numeric) — found while testing the Admin profile edit
        form's own password-change field (2026-09-09). BilingualPasswordComplexityValidator
        now requires uppercase, lowercase, digit, and symbol together."""
        response = self.client.post(
            reverse("accounts:register"),
            {"student_id": "TEST1001", "registration_identity": "LOCAL", "password1": "verylongbutlowercaseonly", "password2": "verylongbutlowercaseonly"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "密碼需混合大寫字母、小寫字母、數字與特殊符號")
        self.assertContains(response, "must mix uppercase letters, lowercase letters, digits, and special symbols")
        self.assertFalse(RegistrationDraft.objects.filter(roster_entry=self.roster).exists())

    def test_registration_rejects_password_too_similar_to_student_id(self):
        response = self.client.post(
            reverse("accounts:register"),
            {"student_id": "TEST1001", "registration_identity": "LOCAL", "password1": "TEST1001test", "password2": "TEST1001test"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "密碼與您的學號")
        self.assertContains(response, "too similar to your student ID")

    def test_retired_security_question_rejected_at_registration(self):
        data = self.registration_data | {"question_1": "Q4"}
        self.client.post(
            reverse("accounts:register"),
            {
                "student_id": "TEST1001",
                "registration_identity": "LOCAL",
                "password1": data["password1"],
                "password2": data["password2"],
            },
        )
        self.client.post(reverse("accounts:register_confirm"))
        response = self.client.post(reverse("accounts:register_tutor"), data)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username="TEST1001").exists())

    def test_security_questions_must_be_distinct(self):
        data = self.registration_data | {"question_3": "Q1"}
        self.client.post(
            reverse("accounts:register"),
            {
                "student_id": "TEST1001",
                "registration_identity": "LOCAL",
                "password1": data["password1"],
                "password2": data["password2"],
            },
        )
        self.client.post(reverse("accounts:register_confirm"))
        response = self.client.post(reverse("accounts:register_tutor"), data)
        self.assertContains(response, "安全問題不可重複")
        self.assertFalse(User.objects.filter(username="TEST1001").exists())

    def test_security_question_model_rejects_duplicate_questions(self):
        user = User.objects.create_user(username="SECURITY-CONSTRAINT", password="Test-password-2026")
        questions = SecurityQuestionAnswer(
            user=user,
            question_1="Q1",
            question_2="Q1",
            question_3="Q2",
            answer_1_hash="a",
            answer_2_hash="b",
            answer_3_hash="c",
        )
        with self.assertRaises(ValidationError):
            questions.full_clean()

    def test_account_does_not_exist_before_profile_setup(self):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "student_id": "TEST1001",
                "registration_identity": "LOCAL",
                "password1": self.registration_data["password1"],
                "password2": self.registration_data["password2"],
            },
        )
        self.assertRedirects(response, reverse("accounts:register_confirm"))
        self.assertFalse(User.objects.filter(username="TEST1001").exists())
        self.assertTrue(RegistrationDraft.objects.filter(roster_entry=self.roster).exists())
        self.roster.refresh_from_db()
        self.assertIsNone(self.roster.claimed_at)

    def start_registration(self):
        return self.client.post(
            reverse("accounts:register"),
            {
                "student_id": "TEST1001",
                "registration_identity": "LOCAL",
                "password1": self.registration_data["password1"],
                "password2": self.registration_data["password2"],
            },
        )

    def test_stage_two_url_cannot_be_opened_directly_without_confirming(self):
        """Item 7 acceptance: visiting the stage-2 URL without having confirmed the
        student ID must not open the profile form."""
        self.start_registration()
        response = self.client.get(reverse("accounts:register_tutor"))
        self.assertRedirects(response, reverse("accounts:register_confirm"))
        self.assertFalse(User.objects.filter(username="TEST1001").exists())

    def test_confirm_page_shows_student_id_and_does_not_create_account(self):
        self.start_registration()
        response = self.client.get(reverse("accounts:register_confirm"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "TEST1001")
        self.assertFalse(User.objects.filter(username="TEST1001").exists())

    def test_refreshing_confirm_page_repeatedly_does_not_create_account(self):
        self.start_registration()
        for _ in range(3):
            response = self.client.get(reverse("accounts:register_confirm"))
            self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username="TEST1001").exists())

    def test_going_back_to_stage_one_discards_the_draft(self):
        """Item 7 acceptance: back/refresh must not accidentally build up an account. Landing
        back on the lookup form clears the in-progress draft and confirmation, so the stage-2
        URL is unreachable until stage 1 is redone."""
        self.start_registration()
        self.client.post(reverse("accounts:register_confirm"))
        self.client.get(reverse("accounts:register"))
        self.assertFalse(RegistrationDraft.objects.filter(roster_entry=self.roster).exists())
        response = self.client.get(reverse("accounts:register_tutor"))
        self.assertRedirects(response, reverse("accounts:register"))

    def test_confirming_does_not_extend_the_draft_expiry(self):
        """Item 7 acceptance: confirming keeps the original draft's time limit — it isn't a
        fresh 30-minute window."""
        self.start_registration()
        draft = RegistrationDraft.objects.get(roster_entry=self.roster)
        original_expiry = draft.expires_at
        self.client.post(reverse("accounts:register_confirm"))
        draft.refresh_from_db()
        self.assertEqual(draft.expires_at, original_expiry)

    def test_register_confirm_without_a_pending_draft_redirects_to_stage_one(self):
        response = self.client.get(reverse("accounts:register_confirm"))
        self.assertRedirects(response, reverse("accounts:register"))

    def test_tutee_is_sent_to_tutee_form_and_profile_is_created(self):
        maryland = PartnerProgram.objects.get(code="MARYLAND")
        RosterEntry.objects.create(
            student_id="TUTEE1001",
            name_zh="受輔導學生",
            name_en="Tutee Student",
            role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE,
            identity_category=IdentityCategory.INTERNATIONAL,
            program=maryland,
        )
        response = self.client.post(
            reverse("accounts:register"),
            {
                "student_id": "TUTEE1001",
                "registration_identity": "MARYLAND",
                "password1": "Another-secure-password-2026",
                "password2": "Another-secure-password-2026",
            },
        )
        self.assertRedirects(response, reverse("accounts:register_confirm"))
        response = self.client.post(reverse("accounts:register_confirm"))
        self.assertRedirects(response, reverse("accounts:register_tutee"))
        data = {
            "name_zh": "",
            "name_en": "Tutee Student",
            "identity_category": "INTERNATIONAL",
            "phone": "0900000000",
            "email": "tutee.student@example.com",
            "gender": "FEMALE",
            "native_language": "English",
            "nationality": "United States",
            "department": "Languages",
            "overall_level": "HSK9",
            "learning_duration": "1_TO_2_YEARS",
            "level_listening": "3",
            "level_speaking": "2",
            "level_reading": "4",
            "level_writing": "3",
            "target_skills": ["LISTENING", "SPEAKING"],
            "skills_to_improve": "Conversation",
            "preferred_days": ["TUE"],
            "preferred_time_slots": ["15:00-17:00"],
            "password1": "Another-secure-password-2026",
            "password2": "Another-secure-password-2026",
            "question_1": "Q1",
            "answer_1": "First answer",
            "question_2": "Q2",
            "answer_2": "Second answer",
            "question_3": "Q3",
            "answer_3": "Third answer",
            "agree": "on",
        }
        form_response = self.client.get(reverse("accounts:register_tutee"))
        self.assertNotContains(form_response, "所屬計畫 / Program")
        self.assertNotContains(form_response, "University of Maryland")

        missing_english_response = self.client.post(
            reverse("accounts:register_tutee"), data | {"name_en": ""}
        )
        self.assertEqual(missing_english_response.status_code, 200)
        self.assertContains(missing_english_response, "此欄位為必填欄位")
        self.assertFalse(User.objects.filter(username="TUTEE1001").exists())

        response = self.client.post(reverse("accounts:register_tutee"), data)
        self.assertRedirects(response, reverse("accounts:dashboard"))
        user = User.objects.get(username="TUTEE1001")
        self.assertEqual(user.role, Role.TUTEE)
        self.assertEqual(user.name_zh, "")
        self.assertEqual(user.name_en, "Tutee Student")
        profile = TuteeProfile.objects.get(tutee=user)
        self.assertEqual(profile.overall_level, "HSK9")
        self.assertEqual(profile.target_skills, ["LISTENING", "SPEAKING"])


class AccountRecoveryTests(TestCase):
    def setUp(self):
        cache.clear()
        RegistrationTests.setUp(self)
        self.client.post(
            reverse("accounts:register"),
            {
                "student_id": "TEST1001",
                "registration_identity": "LOCAL",
                "password1": self.registration_data["password1"],
                "password2": self.registration_data["password2"],
            },
        )
        self.client.post(reverse("accounts:register_confirm"))
        self.client.post(reverse("accounts:register_tutor"), self.registration_data)
        self.client.post(reverse("accounts:logout"))

    def lookup_then_verify(self, verify_data):
        """The recovery flow is two separate POSTs to the same view: a lookup step (just
        student_id) that returns the account's own 3 questions, then a verify step
        (student_id + action=verify + the 3 answers) that actually checks them. The
        question text itself is never submitted by the client — the server already knows
        which questions belong to the user from SecurityQuestionAnswer."""
        lookup_response = self.client.post(reverse("accounts:recover"), {"student_id": "TEST1001"})
        self.assertEqual(lookup_response.status_code, 200)
        return self.client.post(reverse("accounts:recover"), {**verify_data, "action": "verify"})

    def test_valid_answers_allow_password_reset(self):
        lookup_response = self.client.post(
            reverse("accounts:recover"), {"student_id": "TEST1001", "action": "lookup"}
        )
        self.assertEqual(lookup_response.status_code, 200)
        self.assertContains(lookup_response, "我第一所就讀的小學名稱？")
        self.assertContains(lookup_response, "我最喜歡的食物？")
        self.assertContains(lookup_response, "我最喜歡的一本書？")
        self.assertNotContains(lookup_response, 'name="question_1"')
        verify_data = {
            "student_id": "TEST1001",
            "answer_1": "Alpha answer",
            "answer_2": "Beta answer",
            "answer_3": "Gamma answer",
            "action": "verify",
        }
        response = self.lookup_then_verify(verify_data)
        self.assertRedirects(response, reverse("accounts:set_recovered_password"))
        response = self.client.post(
            reverse("accounts:set_recovered_password"),
            {"new_password1": "A-brand-new-password-2026", "new_password2": "A-brand-new-password-2026"},
        )
        self.assertRedirects(response, reverse("accounts:login"))
        user = User.objects.get(username="TEST1001")
        self.assertTrue(user.check_password("A-brand-new-password-2026"))

    def test_recovered_password_reset_rejects_common_password_with_bilingual_message(self):
        """封測老師端回饋 P1-02 (2026-09): BilingualSetPasswordForm inherits Django's
        SetPasswordForm, which calls the same AUTH_PASSWORD_VALIDATORS as registration —
        confirming the bilingual wrapper also covers this second call site."""
        verify_data = {
            "student_id": "TEST1001",
            "answer_1": "Alpha answer",
            "answer_2": "Beta answer",
            "answer_3": "Gamma answer",
            "action": "verify",
        }
        self.lookup_then_verify(verify_data)
        response = self.client.post(
            reverse("accounts:set_recovered_password"),
            {"new_password1": "qwertyuiop", "new_password2": "qwertyuiop"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "這個密碼太常見")
        self.assertContains(response, "This password is too common")
        user = User.objects.get(username="TEST1001")
        self.assertFalse(user.check_password("qwertyuiop"))

    def test_existing_retired_question_still_works_for_recovery(self):
        user = User.objects.get(username="TEST1001")
        questions = user.security_questions
        questions.question_1 = "Q4"
        questions.set_answers(["Homeroom teacher answer", "Beta answer", "Gamma answer"])
        questions.save()
        lookup_response = self.client.post(
            reverse("accounts:recover"), {"student_id": "TEST1001", "action": "lookup"}
        )
        self.assertContains(lookup_response, "我第一位導師的姓氏？")
        verify_data = {
            "student_id": "TEST1001",
            "answer_1": "Homeroom teacher answer",
            "answer_2": "Beta answer",
            "answer_3": "Gamma answer",
            "action": "verify",
        }
        response = self.lookup_then_verify(verify_data)
        self.assertRedirects(response, reverse("accounts:set_recovered_password"))

    def test_wrong_answers_do_not_reveal_account(self):
        verify_data = {
            "student_id": "TEST1001",
            "answer_1": "wrong",
            "answer_2": "wrong",
            "answer_3": "wrong",
        }
        response = self.lookup_then_verify(verify_data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "資料無法驗證")

    def test_invalid_student_id_shows_a_question_form_like_a_real_one(self):
        """Item 4.4: a nonexistent student ID must get the same shape of response
        (status code, an answer form with the usual 3 fields) as a real one, not an
        immediate error that reveals the account doesn't exist."""
        response = self.client.post(reverse("accounts:recover"), {"student_id": "NOSUCHID999"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context["answer_form"])
        for field_name in ("answer_1", "answer_2", "answer_3"):
            self.assertIn(field_name, response.context["answer_form"].fields)

    def test_invalid_student_id_verification_fails_generically_without_creating_a_session(self):
        self.client.post(reverse("accounts:recover"), {"student_id": "NOSUCHID999"})
        response = self.client.post(
            reverse("accounts:recover"),
            {"student_id": "NOSUCHID999", "action": "verify", "answer_1": "a", "answer_2": "b", "answer_3": "c"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "資料無法驗證")
        self.assertNotIn("recovery_user_id", self.client.session)

    def test_invalid_id_and_wrong_answer_responses_are_structurally_identical(self):
        """Both failure paths must look identical to an outside observer — same status
        code and the same generic message — so the response can't distinguish a real
        account with a wrong answer from a nonexistent one."""
        valid_wrong = self.lookup_then_verify(
            {"student_id": "TEST1001", "answer_1": "wrong", "answer_2": "wrong", "answer_3": "wrong"}
        )
        self.client.post(reverse("accounts:recover"), {"student_id": "NOSUCHID999"})
        invalid_response = self.client.post(
            reverse("accounts:recover"),
            {"student_id": "NOSUCHID999", "action": "verify", "answer_1": "wrong", "answer_2": "wrong", "answer_3": "wrong"},
        )
        self.assertEqual(valid_wrong.status_code, invalid_response.status_code)
        self.assertContains(valid_wrong, "資料無法驗證")
        self.assertContains(invalid_response, "資料無法驗證")

    def test_invalid_student_id_shows_stable_decoy_questions_across_lookups(self):
        """Decoy questions must be deterministic per student ID, not re-randomized on
        every request — instability itself would be a distinguishing signal."""
        first = self.client.post(reverse("accounts:recover"), {"student_id": "NOSUCHID999"})
        second = self.client.post(reverse("accounts:recover"), {"student_id": "NOSUCHID999"})
        for field_name in ("answer_1", "answer_2", "answer_3"):
            self.assertEqual(
                first.context["answer_form"].fields[field_name].label,
                second.context["answer_form"].fields[field_name].label,
            )

    def test_student_id_lookup_is_case_insensitive(self):
        lookup_response = self.client.post(reverse("accounts:recover"), {"student_id": "test1001"})
        self.assertEqual(lookup_response.status_code, 200)
        response = self.client.post(
            reverse("accounts:recover"),
            {
                "student_id": "test1001", "action": "verify",
                "answer_1": "Alpha answer", "answer_2": "Beta answer", "answer_3": "Gamma answer",
            },
        )
        self.assertRedirects(response, reverse("accounts:set_recovered_password"))

    def test_recovery_throttles_valid_and_invalid_ids_alike_after_five_attempts(self):
        """Item 4.4/batch 5: both the lookup and verify steps share one throttle, and it
        must apply the same way regardless of whether the student ID is real."""
        for _ in range(5):
            self.client.post(reverse("accounts:recover"), {"student_id": "TEST1001"})
        response = self.client.post(reverse("accounts:recover"), {"student_id": "TEST1001"})
        self.assertContains(response, "嘗試次數過多")

        for _ in range(5):
            self.client.post(reverse("accounts:recover"), {"student_id": "NOSUCHID999"})
        response = self.client.post(reverse("accounts:recover"), {"student_id": "NOSUCHID999"})
        self.assertContains(response, "嘗試次數過多")


class LoginLockoutTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="LOGIN-LOCKOUT-TEST", password="Correct-password-2026", role=Role.TUTOR)

    def test_login_locks_after_five_failed_attempts(self):
        for _ in range(5):
            response = self.client.post(
                reverse("accounts:login"), {"username": "LOGIN-LOCKOUT-TEST", "password": "wrong-password"}
            )
            self.assertEqual(response.status_code, 200)
        response = self.client.post(
            reverse("accounts:login"), {"username": "LOGIN-LOCKOUT-TEST", "password": "Correct-password-2026"}
        )
        self.assertContains(response, "嘗試次數過多")
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_login_student_id_is_case_insensitive(self):
        response = self.client.post(
            reverse("accounts:login"),
            {"username": "login-lockout-test", "password": "Correct-password-2026"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard"))
        self.assertEqual(response.wsgi_request.user, self.user)

    def test_successful_login_clears_failed_attempt_count(self):
        for _ in range(3):
            self.client.post(reverse("accounts:login"), {"username": "LOGIN-LOCKOUT-TEST", "password": "wrong-password"})
        response = self.client.post(
            reverse("accounts:login"), {"username": "LOGIN-LOCKOUT-TEST", "password": "Correct-password-2026"}
        )
        self.assertRedirects(response, reverse("accounts:dashboard"))
        self.client.post(reverse("accounts:logout"))
        for _ in range(3):
            self.client.post(reverse("accounts:login"), {"username": "LOGIN-LOCKOUT-TEST", "password": "wrong-password"})
        response = self.client.post(
            reverse("accounts:login"), {"username": "LOGIN-LOCKOUT-TEST", "password": "Correct-password-2026"}
        )
        self.assertRedirects(response, reverse("accounts:dashboard"))


class AdminLoginThrottleTests(TestCase):
    """Batch 4 item 6 (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md): Django Admin's own login
    view has no rate limiting by default, so /system-admin/ needs the same standard of
    protection as the main site login."""

    def setUp(self):
        cache.clear()
        self.password = "Admin-password-2026"
        self.admin = User.objects.create_superuser(username="ADMIN-THROTTLE-TEST", password=self.password)

    def test_admin_login_locks_after_five_failed_attempts(self):
        for _ in range(5):
            response = self.client.post(
                reverse("admin:login"), {"username": "ADMIN-THROTTLE-TEST", "password": "wrong-password"}
            )
            self.assertEqual(response.status_code, 200)
        response = self.client.post(
            reverse("admin:login"), {"username": "ADMIN-THROTTLE-TEST", "password": self.password}
        )
        self.assertContains(response, "嘗試次數過多")
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_admin_login_throttle_is_independent_of_main_site_login_throttle(self):
        """Failing the main site's login form 5 times must not lock out the admin login
        for the same account, since the two forms use separate cache key prefixes."""
        for _ in range(5):
            self.client.post(
                reverse("accounts:login"), {"username": "ADMIN-THROTTLE-TEST", "password": "wrong-password"}
            )
        response = self.client.post(
            reverse("admin:login"), {"username": "ADMIN-THROTTLE-TEST", "password": self.password}
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.client.session.get("_auth_user_id"))

    def test_successful_admin_login_clears_throttle_counter(self):
        for _ in range(3):
            self.client.post(
                reverse("admin:login"), {"username": "ADMIN-THROTTLE-TEST", "password": "wrong-password"}
            )
        response = self.client.post(
            reverse("admin:login"), {"username": "ADMIN-THROTTLE-TEST", "password": self.password}
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.client.session.get("_auth_user_id"))


class ClientIpTrustedProxyTests(TestCase):
    """Batch 5 (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md): client_ip() must not trust a
    client-supplied X-Forwarded-For unless the deployment explicitly says how many
    reverse-proxy hops are in front of it."""

    def make_request(self, remote_addr="203.0.113.5", forwarded_for=None):
        request = RequestFactory().get("/", REMOTE_ADDR=remote_addr)
        if forwarded_for is not None:
            request.META["HTTP_X_FORWARDED_FOR"] = forwarded_for
        return request

    @override_settings(TRUSTED_PROXY_COUNT=0)
    def test_default_ignores_x_forwarded_for_even_if_present(self):
        request = self.make_request(forwarded_for="198.51.100.1")
        self.assertEqual(client_ip(request), "203.0.113.5")

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_trusts_the_single_hop_when_configured(self):
        request = self.make_request(forwarded_for="198.51.100.1")
        self.assertEqual(client_ip(request), "198.51.100.1")

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_falls_back_to_remote_addr_when_header_missing(self):
        request = self.make_request(forwarded_for=None)
        self.assertEqual(client_ip(request), "203.0.113.5")

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_takes_the_hop_the_trusted_proxy_would_have_set_not_a_spoofed_earlier_one(self):
        # deploy/nginx/proxy_params_mpts.conf overwrites X-Forwarded-For outright, so in
        # the real deployment there's only ever one value here — but if some other value
        # is already present (e.g. Django reachable directly, bypassing nginx), taking
        # the last position is what a single real trusted hop would produce.
        request = self.make_request(forwarded_for="1.2.3.4, 203.0.113.5")
        self.assertEqual(client_ip(request), "203.0.113.5")


class CrossIpThrottleTests(TestCase):
    """Batch 5: alongside the existing IP+identifier throttle, a wider identifier-only
    counter should catch a slow attack spread across many source IPs, without making
    different accounts behind the same shared IP/NAT lock each other out."""

    def setUp(self):
        cache.clear()
        self.password = "Correct-password-2026"
        self.user = User.objects.create_user(username="CROSS-IP-TEST", password=self.password, role=Role.TUTOR)

    def test_login_failures_distributed_across_many_ips_eventually_lock_the_account(self):
        for index in range(20):
            self.client.post(
                reverse("accounts:login"),
                {"username": "CROSS-IP-TEST", "password": "wrong-password"},
                REMOTE_ADDR=f"10.0.0.{index + 1}",
            )
        response = self.client.post(
            reverse("accounts:login"),
            {"username": "CROSS-IP-TEST", "password": self.password},
            REMOTE_ADDR="10.0.0.255",
        )
        self.assertContains(response, "嘗試次數過多")
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_different_accounts_behind_the_same_ip_do_not_lock_each_other(self):
        User.objects.create_user(username="CROSS-IP-OTHER", password=self.password, role=Role.TUTOR)
        for _ in range(5):
            self.client.post(
                reverse("accounts:login"),
                {"username": "CROSS-IP-TEST", "password": "wrong-password"},
                REMOTE_ADDR="10.1.1.1",
            )
        response = self.client.post(
            reverse("accounts:login"),
            {"username": "CROSS-IP-OTHER", "password": self.password},
            REMOTE_ADDR="10.1.1.1",
        )
        self.assertRedirects(response, reverse("accounts:dashboard"))

    def test_recovery_failures_distributed_across_many_ips_eventually_lock_the_account(self):
        # No SecurityQuestionAnswer set up for self.user on purpose: the throttle check
        # happens before the view ever looks at whether the account has real security
        # questions (accounts/views.py::recover_account falls back to
        # _FakeSecurityQuestions either way), so this exercises the throttle in
        # isolation from that lookup.
        for index in range(20):
            self.client.post(
                reverse("accounts:recover"),
                {"student_id": "CROSS-IP-TEST"},
                REMOTE_ADDR=f"10.2.2.{index + 1}",
            )
        response = self.client.post(
            reverse("accounts:recover"),
            {"student_id": "CROSS-IP-TEST"},
            REMOTE_ADDR="10.2.2.255",
        )
        self.assertContains(response, "嘗試次數過多")

    def test_admin_login_failures_distributed_across_many_ips_eventually_lock_the_account(self):
        User.objects.create_superuser(username="CROSS-IP-ADMIN", password=self.password)
        for index in range(20):
            self.client.post(
                reverse("admin:login"),
                {"username": "CROSS-IP-ADMIN", "password": "wrong-password"},
                REMOTE_ADDR=f"10.5.5.{index + 1}",
            )
        response = self.client.post(
            reverse("admin:login"),
            {"username": "CROSS-IP-ADMIN", "password": self.password},
            REMOTE_ADDR="10.5.5.255",
        )
        self.assertContains(response, "嘗試次數過多")
        self.assertFalse(response.wsgi_request.user.is_authenticated)


class SharedCacheBackendTests(TestCase):
    """Batch 5: the throttle cache must be backed by something shared across processes
    (PostgreSQL here) rather than Django's default per-process LocMemCache, or different
    Gunicorn workers would each keep their own attempt counts and effectively multiply the
    real limit by the worker count."""

    def test_default_cache_uses_the_shared_database_backend(self):
        self.assertEqual(
            settings.CACHES["default"]["BACKEND"],
            "django.core.cache.backends.db.DatabaseCache",
        )


class ThrottleConcurrencyTests(TestCase):
    """register_failure() must not lose updates when failed attempts arrive in parallel
    (DatabaseCache has no atomic increment, so a naive get-then-set lets a burst of
    simultaneous guesses stay under the limit). Deliberately a plain TestCase, not a
    TransactionTestCase: the latter flushes every table afterwards, which would wipe the
    data-migration rows (e.g. PartnerProgram) out of a --keepdb test database. The worker
    threads open their own connections and commit cache rows directly (outside this test's
    wrapping transaction), so the key is unique per run instead of being cleared up front:
    a cache.clear() inside the wrapping transaction would hold row locks on leftovers from
    an earlier run and deadlock against the threads. Leftover rows expire on their own."""

    def test_parallel_failures_are_all_counted(self):
        import threading
        import uuid
        from .throttle import register_failure

        workers, key = 12, f"throttle-concurrency-{uuid.uuid4()}"
        barrier = threading.Barrier(workers)
        errors = []

        def hit():
            try:
                barrier.wait()
                register_failure(key)
            except Exception as exc:  # pragma: no cover - surfaced via assertion below
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=hit) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(cache.get(key), workers)


class RosterLookupThrottleTests(TestCase):
    """Batch 5 item "名冊查詢限制": registration's roster lookup must not let one source
    enumerate an unlimited number of student IDs."""

    def setUp(self):
        cache.clear()

    def test_many_lookups_from_one_ip_get_throttled(self):
        for index in range(10):
            self.client.post(
                reverse("accounts:register"),
                {"student_id": f"NOSUCH-{index}", "password1": "irrelevant", "password2": "irrelevant"},
                REMOTE_ADDR="10.3.3.3",
            )
        response = self.client.post(
            reverse("accounts:register"),
            {"student_id": "NOSUCH-999", "password1": "irrelevant", "password2": "irrelevant"},
            REMOTE_ADDR="10.3.3.3",
        )
        self.assertContains(response, "嘗試次數過多")

    def test_lookups_from_different_ips_are_not_throttled_together(self):
        for index in range(10):
            self.client.post(
                reverse("accounts:register"),
                {"student_id": f"NOSUCH-{index}", "password1": "irrelevant", "password2": "irrelevant"},
                REMOTE_ADDR=f"10.4.4.{index + 1}",
            )
        response = self.client.post(
            reverse("accounts:register"),
            {"student_id": "NOSUCH-999", "password1": "irrelevant", "password2": "irrelevant"},
            REMOTE_ADDR="10.4.4.255",
        )
        self.assertNotContains(response, "嘗試次數過多")


class PrivateNoStoreMiddlewareTests(TestCase):
    """Authenticated and public identity flows must never be browser-cacheable."""

    def setUp(self):
        self.tutor = User.objects.create_user(username="NOSTORE-TUTOR", password="Test-password-2026", role=Role.TUTOR)

    def test_authenticated_page_gets_private_no_store(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_admin_page_gets_private_no_store(self):
        admin = User.objects.create_superuser(username="NOSTORE-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_public_identity_pages_get_private_no_store(self):
        view_names = (
            "accounts:login",
            "accounts:register",
            "accounts:register_confirm",
            "accounts:register_tutor",
            "accounts:register_tutee",
            "accounts:recover",
            "accounts:set_recovered_password",
        )
        for view_name in view_names:
            with self.subTest(view_name=view_name):
                response = self.client.get(reverse(view_name))
                self.assertEqual(response["Cache-Control"], "private, no-store")
                self.assertEqual(response["Pragma"], "no-cache")
                self.assertEqual(response["Expires"], "0")

    def test_unrelated_public_page_is_not_forced_no_store(self):
        response = self.client.get("/this-page-does-not-exist/")
        self.assertNotEqual(response.get("Cache-Control"), "private, no-store")


class FriendlyMethodNotAllowedMiddlewareTests(TestCase):
    """2026-10-01(使用者回報「網站打不開」):session 在操作途中逾時,Django 登入頁用
    GET 把使用者導回原本那個只接受 POST 的操作網址,得到一頁沒有任何樣式的純文字
    「Method Not Allowed」。已登入使用者意外 GET 到這類網址時應該友善導回 dashboard,
    而不是顯示這頁。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="METHOD-ADMIN", password="Admin-password-2026")
        self.tutor = User.objects.create_user(username="METHOD-TUTOR", password="Tutor-password-2026", role=Role.TUTOR)

    def test_authenticated_get_to_a_post_only_view_redirects_to_dashboard(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:save_announcement"))
        self.assertRedirects(response, reverse("accounts:dashboard"))

    def test_redirect_carries_a_bilingual_flash_message(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:incident_report"), follow=True)
        self.assertContains(response, "此連結只能透過按鈕送出操作")
        self.assertContains(response, "please go back and try the action again")

    def test_unauthenticated_get_is_not_touched_by_this_middleware(self):
        """`@login_required` catches this first and sends it to the login page —
        this middleware must not interfere with that existing, unrelated redirect."""
        response = self.client.get(reverse("tutoring:incident_report"))
        self.assertRedirects(response, f"{reverse('accounts:login')}?next={reverse('tutoring:incident_report')}")

    def test_unrelated_404_is_not_touched_by_this_middleware(self):
        response = self.client.get("/this-page-does-not-exist/")
        self.assertEqual(response.status_code, 404)


class ContentSecurityPolicyMiddlewareTests(TestCase):
    """The enforcing CSP is present on every response without unsafe fallbacks."""

    def test_login_page_carries_enforcing_csp_header(self):
        response = self.client.get(reverse("accounts:login"))
        header = response["Content-Security-Policy"]
        self.assertIn("default-src 'self'", header)
        self.assertIn("script-src-attr 'none'", header)
        self.assertIn("frame-ancestors 'none'", header)
        self.assertNotIn("unsafe-inline", header)
        self.assertNotIn("Content-Security-Policy-Report-Only", response.headers)
        self.assertIn("camera=()", response["Permissions-Policy"])
        self.assertIn("microphone=()", response["Permissions-Policy"])

    def test_authenticated_dashboard_also_carries_the_policy(self):
        tutor = User.objects.create_user(username="CSP-TUTOR", password="Test-password-2026", role=Role.TUTOR)
        self.client.force_login(tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertIn("default-src 'self'", response["Content-Security-Policy"])

    def test_csp_enforces_trusted_types_for_scripts(self):
        """2026-09-10 弱點掃描 Batch B: only safe to enable once no script in the codebase
        writes through an innerHTML/outerHTML/insertAdjacentHTML/document.write/eval sink
        (static/js/dashboard.js's one occurrence was replaced with cloneNode/replaceChildren
        first — see git history for that change)."""
        response = self.client.get(reverse("accounts:login"))
        header = response["Content-Security-Policy"]
        self.assertIn("require-trusted-types-for 'script'", header)
        self.assertIn("trusted-types default", header)

    def test_cross_origin_embedder_and_resource_policy_are_set(self):
        """COEP/CORP have no built-in Django setting (unlike COOP), so
        ContentSecurityPolicyMiddleware sets them directly. Safe because every resource
        this app serves is same-origin or a data: URI — no external CDN, no iframes."""
        response = self.client.get(reverse("accounts:login"))
        self.assertEqual(response["Cross-Origin-Embedder-Policy"], "require-corp")
        self.assertEqual(response["Cross-Origin-Resource-Policy"], "same-origin")


class MessageStorageTests(TestCase):
    """2026-09-10 弱點掃描 Batch D (P1-2 item 2): MESSAGE_STORAGE was switched from
    Django's default FallbackStorage (a client-side `messages` cookie, falling back to
    the session only when the cookie gets too large) to pure SessionStorage, so flash
    messages no longer create a cookie at all."""

    def test_flash_message_does_not_set_a_messages_cookie(self):
        tutor = User.objects.create_user(username="MSG-TUTOR", password="Tutor-password-2026", role=Role.TUTOR)
        self.client.force_login(tutor)
        response = self.client.post(reverse("accounts:upload_qualification"), {})
        self.assertNotIn("messages", response.cookies)

    def test_flash_message_still_renders_on_the_next_request(self):
        tutor = User.objects.create_user(username="MSG-TUTOR2", password="Tutor-password-2026", role=Role.TUTOR)
        self.client.force_login(tutor)
        response = self.client.post(reverse("accounts:upload_qualification"), {}, follow=True)
        self.assertEqual(response.status_code, 200)
        # 2026-09-11(codex review): this specific message is a raw messages.error() call,
        # not routed through Django form field validation's error_messages["required"]
        # (accounts/forms.py::add_form_classes(), which stays Chinese-only by existing
        # sitewide convention, see CLAUDE.md 第 7 節) — it must be explicitly bilingual on
        # its own, and the deficiency report cites it as evidence of that, so assert the
        # full string, not just a substring that would also match the monolingual version.
        self.assertContains(response, "此欄位為必填欄位。 / This field is required.")


class CookieSameSiteTests(TestCase):
    """2026-09-10 弱點掃描 Batch D (P1-2 item 1,使用者明確決定接受取捨):session 與
    CSRF cookie 都改用 SameSite=Strict。這只影響瀏覽器是否在跨站請求帶上 cookie,
    Django test client 不會模擬這個限制,所以這裡只鎖住 Set-Cookie 標頭本身的屬性值,
    不是端對端的跨站行為測試。"""

    def test_session_cookie_is_samesite_strict(self):
        tutor = User.objects.create_user(username="SAMESITE-TUTOR", password="Tutor-password-2026", role=Role.TUTOR)
        self.client.force_login(tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.cookies["sessionid"]["samesite"], "Strict")

    def test_csrf_cookie_is_samesite_strict(self):
        response = self.client.get(reverse("accounts:login"))
        self.assertEqual(response.cookies["csrftoken"]["samesite"], "Strict")

    def test_session_cookie_expires_when_browser_closes(self):
        """2026-09-10 弱點掃描 Batch D (P1-2 item 3,使用者明確決定採用):
        SESSION_EXPIRE_AT_BROWSER_CLOSE=True means the cookie carries no Max-Age/Expires
        at all, so the browser discards it on close — a session cookie in the literal
        sense, not just in name. Server-side idle timeout (SESSION_COOKIE_AGE, 30
        minutes) is unaffected and tested separately."""
        tutor = User.objects.create_user(username="BROWSERCLOSE-TUTOR", password="Tutor-password-2026", role=Role.TUTOR)
        self.client.force_login(tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        cookie = response.cookies["sessionid"]
        self.assertEqual(cookie["max-age"], "")
        self.assertEqual(cookie["expires"], "")


class QualificationTests(TestCase):
    def setUp(self):
        self.tutor = User.objects.create_user(username="TUTOR1", password="Tutor-password-2026", role=Role.TUTOR)
        self.admin = User.objects.create_superuser(username="ADMIN1", password="Admin-password-2026")

    def test_tutor_can_upload_valid_document(self):
        self.client.force_login(self.tutor)
        upload = SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf")
        response = self.client.post(reverse("accounts:upload_qualification"), {"file": upload})
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualification")
        document = QualificationDocument.objects.get(tutor=self.tutor)
        self.assertEqual(document.original_filename, "proof.pdf")

    def test_oversized_upload_returns_to_qualification_tab_with_error(self):
        """The upload form lives on the dashboard's #qualification tab; a rejected
        upload (e.g. over the 1 MB limit) must redirect back to that same tab rather
        than dropping the user onto #overview, which used to happen because the
        redirect target had no fragment at all."""
        self.client.force_login(self.tutor)
        oversized = SimpleUploadedFile(
            "too_big.pdf", minimal_pdf_bytes() + b"0" * 1_000_001, content_type="application/pdf"
        )
        response = self.client.post(reverse("accounts:upload_qualification"), {"file": oversized})
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualification")
        self.assertFalse(QualificationDocument.objects.filter(tutor=self.tutor).exists())

    def test_oversized_upload_does_not_touch_an_already_approved_document(self):
        """封測老師端回饋 P1-01 (2026-09): a rejected re-upload must never overwrite or
        clear an existing APPROVED document — QualificationUploadForm.is_valid() being
        False means .save() is simply never called, so this should already hold, but it
        was never actually asserted from the "already approved" angle before."""
        document = self.upload_and_get_document()
        document.status = QualificationStatus.APPROVED
        document.save(update_fields=["status"])
        original_name = document.file.name
        oversized = SimpleUploadedFile(
            "too_big.pdf", minimal_pdf_bytes() + b"0" * 1_000_001, content_type="application/pdf"
        )
        response = self.client.post(reverse("accounts:upload_qualification"), {"file": oversized})
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualification")
        document.refresh_from_db()
        self.assertEqual(document.status, QualificationStatus.APPROVED)
        self.assertEqual(document.file.name, original_name)

    def test_missing_file_field_on_first_upload_is_rejected_not_500(self):
        """P1-3 弱點掃描畸形上傳測試:第一次上傳(尚無既有文件)完全沒有 "file" 欄位
        (例如殘缺的 multipart 送出 file[]=... 而非 file=...),表單必為 invalid(file
        為必填),必須回到原頁並顯示錯誤,不能是 500,也不能建立任何紀錄。"""
        self.client.force_login(self.tutor)
        response = self.client.post(
            reverse("accounts:upload_qualification"), {"tutor_note": "no file"}, follow=True
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualification")
        self.assertFalse(QualificationDocument.objects.filter(tutor=self.tutor).exists())
        # 2026-09-11(codex review): confirm the flash message shown for this rejection is
        # actually bilingual, not just the Chinese-only string form validation uses
        # elsewhere by convention — this exact message is cited as evidence in
        # docs/VULNERABILITY_SCAN_DEFICIENCY_REPORT_2026-09-08.md.
        self.assertContains(response, "此欄位為必填欄位。 / This field is required.")

    def test_missing_file_field_on_resubmission_is_rejected_without_crashing(self):
        """真實回歸測試(非假設性):修正前,已有既有文件時重新送出完全沒有 "file" 欄位
        的表單(例如殘缺的 multipart file[]=... 或單純漏帶檔案),Django FileField 會
        依既有慣例回退使用 instance 上的舊檔案,is_valid() 仍為 True,但 view 直接用
        request.FILES["file"] 取檔名會丟出未攔截的 KeyError → 500。
        codex review 進一步指出:光是不 500 還不夠——不能因為缺檔案就靜默接受這次送出,
        那樣等於讓 Tutor 免上傳新檔案就能把文件重置回 PENDING。修正後這種送出必須被
        直接拒絕,原文件的任何欄位(含 tutor_note)都不得被更動。"""
        document = self.upload_and_get_document()
        original_name = document.original_filename
        response = self.client.post(reverse("accounts:upload_qualification"), {"tutor_note": "just a note update"})
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualification")
        document.refresh_from_db()
        self.assertEqual(document.original_filename, original_name)
        self.assertEqual(document.tutor_note, "")
        self.assertEqual(document.status, QualificationStatus.PENDING)

    def test_missing_file_field_on_resubmission_does_not_reset_a_reviewed_document(self):
        """codex review 指出的核心風險:重新送出沒有帶新檔案的表單,不得讓 Tutor 免提供
        任何新證據就把已核准/已拒絕的文件重置回 PENDING、清空 Admin 的審核備註。"""
        document = self.upload_and_get_document()
        self.client.force_login(self.admin)
        self.client.post(
            reverse("accounts:review_qualification", args=[document.pk]),
            {"action": "reject", "review_note": "證明文件模糊不清，請重新掃描上傳。"},
        )
        self.client.force_login(self.tutor)
        response = self.client.post(reverse("accounts:upload_qualification"), {})
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualification")
        document.refresh_from_db()
        self.assertEqual(document.status, QualificationStatus.REJECTED)
        self.assertEqual(document.review_note, "證明文件模糊不清，請重新掃描上傳。")
        self.assertEqual(document.reviewed_by, self.admin)

    def test_empty_file_upload_is_rejected_not_saved(self):
        self.client.force_login(self.tutor)
        empty = SimpleUploadedFile("empty.pdf", b"", content_type="application/pdf")
        response = self.client.post(reverse("accounts:upload_qualification"), {"file": empty})
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualification")
        self.assertFalse(QualificationDocument.objects.filter(tutor=self.tutor).exists())

    def test_duplicate_file_field_submission_does_not_crash(self):
        """兩個檔案共用同一個 "file" 欄位名稱送出(畸形/重複欄位送出),Django 的
        MultiValueDict 只會取最後一個值,不應該造成 500 或存下混亂的資料。"""
        self.client.force_login(self.tutor)
        first = SimpleUploadedFile("first.pdf", minimal_pdf_bytes(), content_type="application/pdf")
        second = SimpleUploadedFile("second.pdf", minimal_pdf_bytes(), content_type="application/pdf")
        response = self.client.post(reverse("accounts:upload_qualification"), {"file": [first, second]})
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualification")
        document = QualificationDocument.objects.get(tutor=self.tutor)
        self.assertEqual(document.original_filename, "second.pdf")

    def test_tutee_cannot_upload_qualification(self):
        tutee = User.objects.create_user(username="TUTEE1", password="Tutee-password-2026", role=Role.TUTEE)
        self.client.force_login(tutee)
        upload = SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf")
        response = self.client.post(reverse("accounts:upload_qualification"), {"file": upload})
        self.assertRedirects(response, reverse("accounts:dashboard"))
        self.assertFalse(QualificationDocument.objects.filter(tutor=tutee).exists())

    def upload_and_get_document(self):
        self.client.force_login(self.tutor)
        upload = SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf")
        self.client.post(reverse("accounts:upload_qualification"), {"file": upload})
        return QualificationDocument.objects.get(tutor=self.tutor)

    def test_admin_can_reject_qualification_with_a_note(self):
        document = self.upload_and_get_document()
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:review_qualification", args=[document.pk]),
            {"action": "reject", "review_note": "證明文件模糊不清，請重新掃描上傳。"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualifications")
        document.refresh_from_db()
        self.assertEqual(document.status, QualificationStatus.REJECTED)
        self.assertEqual(document.review_note, "證明文件模糊不清，請重新掃描上傳。")
        self.assertEqual(document.reviewed_by, self.admin)

    def test_admin_can_approve_qualification(self):
        document = self.upload_and_get_document()
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:review_qualification", args=[document.pk]), {"action": "approve"}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualifications")
        document.refresh_from_db()
        self.assertEqual(document.status, QualificationStatus.APPROVED)

    def test_tutor_can_leave_a_note_when_uploading_and_admin_sees_it_while_pending(self):
        self.client.force_login(self.tutor)
        upload = SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf")
        response = self.client.post(
            reverse("accounts:upload_qualification"),
            {"file": upload, "tutor_note": "這是本學期剛考到的口試通過證明。"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualification")
        document = QualificationDocument.objects.get(tutor=self.tutor)
        self.assertEqual(document.tutor_note, "這是本學期剛考到的口試通過證明。")

        self.client.force_login(self.admin)
        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dashboard, "這是本學期剛考到的口試通過證明。")

    def test_qualification_review_history_shows_outcome_note_and_reviewing_admin(self):
        """2026-09-10 (user-requested): the Admin qualification panel only ever showed the
        PENDING queue — once reviewed, a document vanished with no way to see who reviewed
        it or what was said. A history section below the pending table must show this."""
        document = self.upload_and_get_document()
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:review_qualification", args=[document.pk]),
            {"action": "reject", "review_note": "證明文件模糊不清，請重新掃描上傳。"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualifications")

        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dashboard, "審核紀錄")
        self.assertContains(dashboard, self.tutor.bilingual_name)
        self.assertContains(dashboard, "證明文件模糊不清，請重新掃描上傳。")
        self.assertContains(dashboard, self.admin.bilingual_name)
        self.assertNotContains(dashboard, "目前沒有已審核的文件")
        self.assertContains(dashboard, reverse("accounts:download_qualification", args=[document.pk]))
        self.assertContains(dashboard, document.original_filename)

    def test_admin_can_revert_a_reviewed_qualification_back_to_pending(self):
        """2026-09-10 (user-requested): a mis-clicked approve/reject must be undoable —
        the history section's "撤回 / Revert" button sends the document back to PENDING
        (clearing the old decision) so it can be reviewed again from scratch."""
        document = self.upload_and_get_document()
        self.client.force_login(self.admin)
        self.client.post(
            reverse("accounts:review_qualification", args=[document.pk]),
            {"action": "reject", "review_note": "先前的審核備註"},
        )
        response = self.client.post(
            reverse("accounts:review_qualification", args=[document.pk]), {"action": "revert"}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualifications")
        document.refresh_from_db()
        self.assertEqual(document.status, QualificationStatus.PENDING)
        self.assertEqual(document.review_note, "")
        self.assertIsNone(document.reviewed_by)
        self.assertIsNone(document.reviewed_at)

        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dashboard, self.tutor.bilingual_name)
        self.assertNotContains(dashboard, "先前的審核備註")

    def test_non_admin_cannot_review_qualification(self):
        document = self.upload_and_get_document()
        self.client.force_login(self.tutor)
        response = self.client.post(
            reverse("accounts:review_qualification", args=[document.pk]), {"action": "approve"}
        )
        self.assertRedirects(response, reverse("accounts:dashboard"))
        document.refresh_from_db()
        self.assertEqual(document.status, QualificationStatus.PENDING)

    def test_stored_filename_is_randomized_but_original_name_is_kept_for_display(self):
        """Batch 3 item 5: new uploads use a UUID-based server-side filename so stored
        paths aren't predictable/enumerable; original_filename (already tracked) is what
        gets shown and used for Content-Disposition."""
        document = self.upload_and_get_document()
        self.assertEqual(document.original_filename, "proof.pdf")
        self.assertNotIn("proof", document.file.name)

    def test_owner_can_download_with_private_headers(self):
        document = self.upload_and_get_document()
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:download_qualification", args=[document.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("proof.pdf", response["Content-Disposition"])
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_admin_can_preview_qualification_inline(self):
        """Admin's oral-proficiency review queue needs an in-browser preview, not just a
        forced download — safe here specifically because validate_qualification_file()
        only ever accepts PDF/JPG/PNG, none of which execute as scripts if rendered
        inline (unlike the general download_class_document()/attachment path, which
        stays attachment-only)."""
        document = self.upload_and_get_document()
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("accounts:download_qualification", args=[document.pk]), {"intent": "preview"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("inline", response["Content-Disposition"])
        self.assertNotIn("attachment", response["Content-Disposition"])
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(
            AuditLog.objects.filter(event_type="QUALIFICATION_DOCUMENT_PREVIEWED").count(), 1
        )

    def test_admin_can_download_qualification(self):
        document = self.upload_and_get_document()
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:download_qualification", args=[document.pk]))
        self.assertEqual(response.status_code, 200)

    def test_other_tutor_cannot_download_qualification(self):
        document = self.upload_and_get_document()
        other_tutor = User.objects.create_user(username="TUTOR2", password="Tutor-password-2026", role=Role.TUTOR)
        self.client.force_login(other_tutor)
        response = self.client.get(reverse("accounts:download_qualification", args=[document.pk]))
        self.assertEqual(response.status_code, 404)

    def test_tutee_cannot_download_qualification(self):
        document = self.upload_and_get_document()
        tutee = User.objects.create_user(username="TUTEE2", password="Tutee-password-2026", role=Role.TUTEE)
        self.client.force_login(tutee)
        response = self.client.get(reverse("accounts:download_qualification", args=[document.pk]))
        self.assertEqual(response.status_code, 404)

    def test_unauthenticated_user_cannot_download_qualification(self):
        document = self.upload_and_get_document()
        self.client.logout()
        response = self.client.get(reverse("accounts:download_qualification", args=[document.pk]))
        self.assertNotEqual(response.status_code, 200)


@override_settings(DEBUG=True)
class RegistrationPreviewTests(TestCase):
    def test_tutor_preview_opens_without_registration_draft(self):
        response = self.client.get(reverse("accounts:preview_tutor"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "預覽模式")
        self.assertContains(response, "PREVIEW-TUTOR")

    def test_tutee_preview_opens_without_registration_draft(self):
        response = self.client.get(reverse("accounts:preview_tutee"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "預覽模式")
        self.assertContains(response, "PREVIEW-TUTEE")

    @override_settings(DEBUG=False)
    def test_preview_is_not_available_in_production(self):
        response = self.client.get(reverse("accounts:preview_tutor"))
        self.assertEqual(response.status_code, 404)


class ProfilePageTests(TestCase):
    def setUp(self):
        self.tutor = User.objects.create_user(
            username="PROFILE-TUTOR",
            password="Tutor-password-2026",
            role=Role.TUTOR,
            name_zh="王老師",
            name_en="Alex Wang",
        )
        TutorProfile.objects.create(
            tutor=self.tutor,
            gender="MALE",
            native_language="Mandarin Chinese",
            nationality="Taiwan",
            department="華語文教學系",
            level_listening=4,
            level_speaking=5,
            level_reading=4,
            level_writing=3,
            teaching_notes="重視口語互動",
            available_days=["MON", "WED"],
            available_time_slots=["13:00-15:00"],
        )
        self.tutee = User.objects.create_user(
            username="PROFILE-STUDENT",
            password="Student-password-2026",
            role=Role.TUTEE,
            name_zh="學生甲",
            name_en="Student A",
        )
        TuteeProfile.objects.create(
            tutee=self.tutee,
            gender="FEMALE",
            native_language="English",
            nationality="United States",
            department="Languages",
            overall_level="B1",
            learning_duration="1_TO_2_YEARS",
            target_skills=["LISTENING", "SPEAKING"],
            skills_to_improve="希望練習日常會話",
            preferred_days=["TUE"],
            preferred_time_slots=["15:00-17:00"],
        )

    def test_profile_requires_login(self):
        response = self.client.get(reverse("accounts:profile"))
        self.assertRedirects(response, f"{reverse('accounts:login')}?next={reverse('accounts:profile')}")

    def test_tutor_profile_shows_teaching_information_and_menu(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:profile"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "教學資料")
        self.assertContains(response, "重視口語互動")
        self.assertContains(response, reverse("accounts:handbook"))

    def test_tutee_profile_shows_learning_information(self):
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:profile"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "學習資料")
        self.assertContains(response, "TOCFL B1")
        self.assertContains(response, "1～2 年")
        self.assertContains(response, "希望練習日常會話")

    def test_admin_profile_shows_edit_form_not_the_missing_profile_error(self):
        admin = User.objects.create_superuser(username="PROFILE-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:profile"))
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context["edit_form"])
        self.assertNotContains(response, "找不到完整的個人檔案")
        self.assertContains(response, "編輯個人資料")
        content = response.content.decode()
        basic_info_section = content.split('id="basic-information"')[1].split("</section>")[0]
        self.assertIn("<span>ID</span>", basic_info_section)
        self.assertIn("PROFILE-ADMIN", basic_info_section)
        self.assertNotIn("學號 / Student ID", basic_info_section)
        self.assertNotIn("電話 / Phone", basic_info_section)

    def test_handbook_uses_signed_in_role(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:handbook"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "尋找學生")
        self.assertNotContains(response, "主動尋找老師")

    def test_handbook_hides_maryland_only_sections_for_ntnu_tutee(self):
        """2026-09-10 (user-requested): the student manual shouldn't describe features a
        given student's program doesn't actually have — self.tutee has no roster_entry/
        program at all, matching an ordinary NTNU international student."""
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:handbook"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "5.2 尋找老師")
        self.assertNotContains(response, "十一、合作計畫上課文件")
        self.assertContains(response, "12.1 看不到「尋找老師」")
        self.assertNotContains(response, "12.2 已配對後不能再找老師")

    def test_handbook_shows_maryland_only_sections_for_maryland_tutee(self):
        maryland = PartnerProgram.objects.get(code="MARYLAND")
        roster = RosterEntry.objects.create(
            student_id="HANDBOOK-MD-TUTEE", name_zh="馬里蘭學生", name_en="Maryland Student",
            role=Role.TUTEE, education_level=EducationLevel.NOT_APPLICABLE,
            identity_category=IdentityCategory.INTERNATIONAL, program=maryland,
        )
        maryland_tutee = User.objects.create_user(
            username="HANDBOOK-MD-TUTEE", password="Student-password-2026", role=Role.TUTEE,
            name_zh="馬里蘭學生", name_en="Maryland Student", roster_entry=roster,
        )
        self.client.force_login(maryland_tutee)
        response = self.client.get(reverse("accounts:handbook"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "5.2 尋找老師")
        self.assertContains(response, "十一、合作計畫上課文件")
        self.assertNotContains(response, "12.1 看不到「尋找老師」")
        self.assertContains(response, "12.2 已配對後不能再找老師")


class AdminDashboardNavigationTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="NAV-ADMIN", password="Admin-password-2026", name_zh="導覽管理員"
        )
        User.objects.create_user(username="NAV-TUTOR", password="Tutor-password-2026", role=Role.TUTOR)
        User.objects.create_user(username="NAV-TUTEE", password="Tutee-password-2026", role=Role.TUTEE)
        self.client.force_login(self.admin)

    def test_overview_stat_cards_link_to_the_front_end_roster_tab(self):
        """2026-09-10 (user-requested): non-superuser Admin accounts can't reach
        /system-admin/, so these cards used to be a dead end for them — they now point
        at the front-end "學生名冊" tab (#roster) instead of the Django Admin changelist."""
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, reverse("admin:accounts_rosterentry_changelist"))
        self.assertNotContains(response, reverse("admin:accounts_user_changelist"))
        self.assertContains(response, "?roster_claimed=yes#roster")
        self.assertContains(response, "?roster_role=TUTOR#roster")
        self.assertContains(response, "?roster_role=TUTEE#roster")
        self.assertContains(response, 'data-dashboard-target="matching"', count=3)

    def test_superuser_sees_django_admin_link_in_account_menu(self):
        """2026-09-11 (user-reported "後台入口不見了"): the 2026-09-10 change above
        replaced the *prominent* direct links to Django Admin (stat cards, roster button)
        with front-end equivalents, but never added a general entry point back anywhere
        for superusers — leaving no obvious way in for the one account type that actually
        needs it (PartnerProgram/HourAdjustment/DepartmentOralExamPass corrections etc.
        are Django-Admin-only). Restored as a superuser-only link in the account dropdown
        menu (components/app_header.html). Note this is distinct from a handful of
        pre-existing, narrower Django Admin links elsewhere in the dashboard (e.g. the
        pending-invitations panel's "管理全部" button, the partner-program empty states)
        that are shown to every Admin regardless of staff/superuser status — those aren't
        touched here and are a separate, narrower concern (non-staff Admin accounts would
        hit Django's own admin login wall on those, not something this change addresses).
        Checking for the "Django 後台" label specifically (not just any /system-admin/
        substring) avoids false positives against those other links."""
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, reverse("admin:index"))
        self.assertContains(response, "Django 後台")

    def test_non_superuser_admin_does_not_see_django_admin_link(self):
        non_superuser_admin = User.objects.create_user(
            username="NAV-ADMIN2", password="Admin-password-2026", role=Role.ADMIN, name_zh="一般管理員"
        )
        self.client.force_login(non_superuser_admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "Django 後台")

    def test_tutor_does_not_see_django_admin_link(self):
        self.client.force_login(User.objects.get(username="NAV-TUTOR"))
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "Django 後台")

    def test_registered_user_filter_is_accepted_by_django_admin(self):
        response = self.client.get(
            f"{reverse('admin:accounts_user_changelist')}?role__in=TUTOR%2CTUTEE"
        )
        self.assertEqual(response.status_code, 200)
        usernames = {user.username for user in response.context["cl"].result_list}
        self.assertEqual(usernames, {"NAV-TUTOR", "NAV-TUTEE"})

    def test_roster_admin_shows_visible_filter_bar(self):
        response = self.client.get(reverse("admin:accounts_rosterentry_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "篩選名冊 / Filter roster")
        self.assertContains(response, 'name="role__exact"')
        self.assertContains(response, 'name="identity_category__exact"')
        self.assertContains(response, 'name="program__id__exact"')
        self.assertContains(response, 'name="claimed"')

    def test_roster_admin_combines_role_identity_and_claimed_filters(self):
        matching = RosterEntry.objects.create(
            student_id="FILTER-TUTOR",
            role=Role.TUTOR,
            education_level=EducationLevel.MASTER,
            identity_category=IdentityCategory.LOCAL,
            claimed_at=timezone.now(),
        )
        RosterEntry.objects.create(
            student_id="FILTER-OTHER",
            role=Role.TUTOR,
            education_level=EducationLevel.MASTER,
            identity_category=IdentityCategory.INTERNATIONAL,
        )

        response = self.client.get(
            reverse("admin:accounts_rosterentry_changelist"),
            {
                "role__exact": Role.TUTOR,
                "identity_category__exact": IdentityCategory.LOCAL,
                "claimed": "yes",
            },
        )

        self.assertEqual(response.status_code, 200)
        result_ids = {entry.pk for entry in response.context["cl"].result_list}
        self.assertEqual(result_ids, {matching.pk})

    def test_non_superuser_admin_can_browse_roster_from_the_front_end_tab(self):
        """2026-09-10 (user-requested): non-superuser Admin accounts (e.g. TAs/faculty
        onboarded without Django Admin access) got stuck trying to check the roster from
        "系統總覽", since the old cards/sidebar link went straight to /system-admin/, which
        they can't reach. The front-end "學生名冊" tab must work for them without is_staff,
        and its search/role/claimed filters must actually narrow the result set."""
        non_superuser_admin = User.objects.create_user(
            username="TA-ADMIN", password="Admin-password-2026", role=Role.ADMIN,
            is_staff=False, is_superuser=False,
        )
        RosterEntry.objects.create(
            student_id="ROSTER-BROWSE-TUTOR", name_zh="瀏覽測試老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
            claimed_at=timezone.now(),
        )
        RosterEntry.objects.create(
            student_id="ROSTER-BROWSE-TUTEE", name_zh="瀏覽測試學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=PartnerProgram.objects.get(code="NTNU"),
        )
        self.client.force_login(non_superuser_admin)

        def roster_ids(params=None):
            # 匯出頁籤的名單挑選器也會列出未註冊名冊,所以改檢查名冊頁籤的查詢結果本身。
            response = self.client.get(reverse("accounts:dashboard"), params or {})
            self.assertEqual(response.status_code, 200)
            return {entry.student_id for entry in response.context["roster_page"]}

        ids = roster_ids()
        self.assertIn("ROSTER-BROWSE-TUTOR", ids)
        self.assertIn("ROSTER-BROWSE-TUTEE", ids)

        by_role = roster_ids({"roster_role": "TUTOR"})
        self.assertIn("ROSTER-BROWSE-TUTOR", by_role)
        self.assertNotIn("ROSTER-BROWSE-TUTEE", by_role)

        by_search = roster_ids({"roster_q": "瀏覽測試學生"})
        self.assertIn("ROSTER-BROWSE-TUTEE", by_search)
        self.assertNotIn("ROSTER-BROWSE-TUTOR", by_search)

        by_claimed = roster_ids({"roster_claimed": "no"})
        self.assertIn("ROSTER-BROWSE-TUTEE", by_claimed)
        self.assertNotIn("ROSTER-BROWSE-TUTOR", by_claimed)

    def test_roster_program_filter_ntnu_includes_tutors_with_blank_program(self):
        """一般師大老師的名冊計畫欄留空(隱含 NTNU),但馬里蘭老師有明確計畫。選「師大外籍生」
        時應列出前者、不列出後者。"""
        admin = User.objects.create_user(
            username="TA-ADMIN-PF", password="Admin-password-2026", role=Role.ADMIN,
        )
        ntnu = PartnerProgram.objects.get(code="NTNU")
        maryland = PartnerProgram.objects.get(code="MARYLAND")
        RosterEntry.objects.create(
            student_id="PF-BLANK-TUTOR", name_zh="空白計畫老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        RosterEntry.objects.create(
            student_id="PF-MD-TUTOR", name_zh="馬里蘭老師", role=Role.TUTOR,
            education_level=EducationLevel.BACHELOR, identity_category=IdentityCategory.LOCAL,
            program=maryland,
        )
        RosterEntry.objects.create(
            student_id="PF-MD-TUTEE", name_zh="馬里蘭學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=maryland,
        )
        self.client.force_login(admin)

        def roster_ids(params):
            response = self.client.get(reverse("accounts:dashboard"), params)
            return {entry.student_id for entry in response.context["roster_page"]}

        ntnu_ids = roster_ids({"roster_role": "TUTOR", "roster_program": ntnu.pk})
        self.assertIn("PF-BLANK-TUTOR", ntnu_ids)
        self.assertNotIn("PF-MD-TUTOR", ntnu_ids)

        md_ids = roster_ids({"roster_role": "TUTOR", "roster_program": maryland.pk})
        self.assertIn("PF-MD-TUTOR", md_ids)
        self.assertNotIn("PF-BLANK-TUTOR", md_ids)

        tutee_ids = roster_ids({"roster_role": "TUTEE", "roster_program": ntnu.pk})
        self.assertNotIn("PF-BLANK-TUTOR", tutee_ids)

    def test_admin_matching_panel_search_and_pagination_surface_older_pairings(self):
        """2026-09-16(使用者發現真實案例:「阮瓊桂倪的配對不見了？」):「近期配對」原本
        寫死只取最新 8 筆、無搜尋無分頁,配對數量一多,較早建立但仍在輔導中的配對就會從
        清單消失,讓 Admin 誤以為配對不見了(資料庫裡其實完好)。改成搜尋＋分頁後,舊配對
        仍可透過搜尋或翻頁找到。"""
        ntnu = PartnerProgram.objects.get(code="NTNU")
        semester = Semester.objects.create(
            name_zh="配對搜尋測試學期", name_en="Matching search test semester",
            starts_on=timezone.localdate() - timedelta(days=10),
            ends_on=timezone.localdate() + timedelta(days=90),
            is_active=True, program=ntnu,
        )
        target_tutor = User.objects.create_user(
            username="MATCH-SEARCH-TUTOR", password="Tutor-password-2026", role=Role.TUTOR, name_zh="搜尋測試老師"
        )
        target_tutee = User.objects.create_user(
            username="MATCH-SEARCH-TUTEE", password="Tutee-password-2026", role=Role.TUTEE, name_zh="搜尋測試學生"
        )
        # Created first so its auto_now_add started_at is the oldest — with 20 more
        # pairings created after it, it lands on page 2 under the default -started_at
        # ordering, exactly reproducing "created earlier, pushed off the visible list".
        target_pairing = Pairing.objects.create(semester=semester, tutor=target_tutor, tutee=target_tutee)
        for i in range(20):
            filler_tutor = User.objects.create_user(
                username=f"MATCH-FILLER-TUTOR-{i}", password="Tutor-password-2026", role=Role.TUTOR
            )
            filler_tutee = User.objects.create_user(
                username=f"MATCH-FILLER-TUTEE-{i}", password="Tutee-password-2026", role=Role.TUTEE
            )
            Pairing.objects.create(semester=semester, tutor=filler_tutor, tutee=filler_tutee)

        # Both Tutor/Tutee usernames also populate the unrelated "Admin 手動配對" dropdown
        # on this same page, so membership is checked against pairing_page's queryset
        # (what the matching list itself actually shows), not raw HTML substring matches.
        response = self.client.get(reverse("accounts:dashboard"))
        page_ids = {pairing.pk for pairing in response.context["pairing_page"]}
        self.assertNotIn(target_pairing.pk, page_ids)
        self.assertContains(response, "simple-pagination")

        by_search = self.client.get(reverse("accounts:dashboard"), {"pairing_q": "搜尋測試學生"})
        search_ids = {pairing.pk for pairing in by_search.context["pairing_page"]}
        self.assertEqual(search_ids, {target_pairing.pk})

        by_page = self.client.get(reverse("accounts:dashboard"), {"pairing_page": "2"})
        page2_ids = {pairing.pk for pairing in by_page.context["pairing_page"]}
        self.assertIn(target_pairing.pk, page2_ids)

        by_status = self.client.get(
            reverse("accounts:dashboard"), {"pairing_q": "搜尋測試學生", "pairing_status": "ENDED"}
        )
        status_ids = {pairing.pk for pairing in by_status.context["pairing_page"]}
        self.assertNotIn(target_pairing.pk, status_ids)


class AdminDashboardProfileLinkTests(TestCase):
    """2026-10-02(使用者要求):Admin 介面裡 tutor/tutee 比較常出現的地方(口語能力審核、
    配對管理、解除配對、課程審核)點擊學號或姓名都要能直接查看該 tutor/tutee 的行政檔案
    (`accounts:admin_user_profile`),不需要先繞去 Django Admin 的學生名冊才能找到入口。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="PROFILE-LINK-ADMIN", password="Admin-password-2026")
        self.semester = Semester.objects.create(
            name_zh="PROFILE-LINK 測試學期", name_en="Profile link test semester",
            starts_on=timezone.localdate() - timedelta(days=7), ends_on=timezone.localdate() + timedelta(days=90),
            is_active=True,
        )
        tutor_roster = RosterEntry.objects.create(
            student_id="PROFILE-LINK-TUTOR", name_zh="連結老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        tutee_roster = RosterEntry.objects.create(
            student_id="PROFILE-LINK-TUTEE", name_zh="連結學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=PartnerProgram.objects.get(code="NTNU"),
        )
        self.tutor = User.objects.create_user(
            username="PROFILE-LINK-TUTOR", password="Tutor-password-2026", role=Role.TUTOR, roster_entry=tutor_roster
        )
        self.tutee = User.objects.create_user(
            username="PROFILE-LINK-TUTEE", password="Tutee-password-2026", role=Role.TUTEE, roster_entry=tutee_roster
        )
        self.client.force_login(self.admin)

    def _profile_url(self, user):
        return reverse("accounts:admin_user_profile", args=[user.pk])

    def test_admin_profile_class_overview_lists_all_classes_newest_first_five_per_page(self):
        """行政檔案最下方的「課程總覽」:全部課程(含已取消)依時間排列(新的在前),每頁 5 筆,可點進課程詳情。"""
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        today = timezone.localdate()
        sessions = [
            ClassSession.objects.create(
                pairing=pairing, class_date=today + timedelta(days=offset), start_time=time(10, 0),
                duration=1, created_by=self.tutor,
                status="CANCELLED" if offset == 0 else "SCHEDULED",
            )
            for offset in range(-3, 4)  # 7 堂:過去、今天(已取消)、未來
        ]
        for subject in (self.tutor, self.tutee):
            first = self.client.get(self._profile_url(subject))
            self.assertContains(first, "課程總覽")
            page = first.context["class_overview_page"]
            self.assertEqual(page.paginator.count, 7)
            self.assertEqual(len(page.object_list), 5)
            dates = [row.class_date for row in page.object_list]
            self.assertEqual(dates, sorted(dates, reverse=True))
            self.assertEqual(page.object_list[0].pk, sessions[-1].pk)
            self.assertContains(first, reverse("tutoring:class_detail", args=[sessions[-1].pk]))
            self.assertContains(first, "class_page=2#class-list")

            second = self.client.get(self._profile_url(subject), {"class_page": 2})
            self.assertEqual(len(second.context["class_overview_page"].object_list), 2)
            self.assertContains(first, "已取消 / Cancelled")  # 今天那堂是已取消,排在第一頁
            self.assertNotContains(second, "下一頁 / Next")

    def test_qualification_review_pending_and_history_link_to_tutor_profile(self):
        document = QualificationDocument.objects.create(
            tutor=self.tutor, file="qualifications/profile-link-test.pdf", original_filename="test.pdf",
            status=QualificationStatus.PENDING,
        )
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, self._profile_url(self.tutor))

        document.status = QualificationStatus.APPROVED
        document.reviewed_by = self.admin
        document.reviewed_at = timezone.now()
        document.save(update_fields=["status", "reviewed_by", "reviewed_at"])
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, self._profile_url(self.tutor))

    def test_class_overview_program_filter_separates_tutors_by_tutee_program(self):
        md = PartnerProgram.objects.get(code="MARYLAND")
        md_roster = RosterEntry.objects.create(
            student_id="PROFILE-LINK-MD-TUTEE", name_zh="馬里蘭學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=md,
        )
        md_tutee = User.objects.create_user(
            username="PROFILE-LINK-MD-TUTEE", password="Tutee-password-2026", role=Role.TUTEE, roster_entry=md_roster
        )
        other_roster = RosterEntry.objects.create(
            student_id="PROFILE-LINK-TUTOR2", name_zh="馬里蘭老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        other_tutor = User.objects.create_user(
            username="PROFILE-LINK-TUTOR2", password="Tutor-password-2026", role=Role.TUTOR, roster_entry=other_roster
        )
        Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        Pairing.objects.create(semester=self.semester, tutor=other_tutor, tutee=md_tutee)
        url = reverse("accounts:dashboard")

        response = self.client.get(url, {"class_semester": self.semester.pk, "class_program": md.pk})
        self.assertEqual([row["tutor"] for row in response.context["tutor_class_page"]], [other_tutor])
        self.assertEqual(response.context["class_overview_totals"]["working_tutors"], 1)

        response = self.client.get(url, {"class_semester": self.semester.pk})
        counts = {row["program"].code: row["tutors"] for row in response.context["program_tutor_counts"]}
        self.assertEqual(counts["NTNU"], 1)
        self.assertEqual(counts["MARYLAND"], 1)

        response = self.client.get(url, {"class_semester": self.semester.pk, "class_program": "999999"})
        self.assertIsNone(response.context["class_program"])

    def test_class_overview_merges_same_named_semesters_of_different_programs(self):
        md = PartnerProgram.objects.get(code="MARYLAND")
        md_semester = Semester.objects.create(
            name_zh=self.semester.name_zh, name_en=self.semester.name_en, program=md,
            starts_on=self.semester.starts_on + timedelta(days=7), ends_on=self.semester.ends_on,
        )
        md_roster = RosterEntry.objects.create(
            student_id="PROFILE-LINK-MD-TUTEE", name_zh="馬里蘭學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=md,
        )
        md_tutee = User.objects.create_user(
            username="PROFILE-LINK-MD-TUTEE", password="Tutee-password-2026", role=Role.TUTEE, roster_entry=md_roster
        )
        Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        Pairing.objects.create(semester=md_semester, tutor=self.tutor, tutee=md_tutee)

        response = self.client.get(reverse("accounts:dashboard"), {"class_semester": md_semester.pk})
        options = response.context["overview_semester_options"]
        self.assertEqual(len([row for row in options if row.name_zh == self.semester.name_zh]), 1)
        self.assertEqual(response.context["tutor_class_page"][0]["pairing_count"], 2)
        counts = {row["program"].code: row["tutors"] for row in response.context["program_tutor_counts"]}
        self.assertEqual((counts["NTNU"], counts["MARYLAND"]), (1, 1))

    def test_matching_management_links_pairing_and_invitation_participants(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, self._profile_url(self.tutor))
        self.assertContains(response, self._profile_url(self.tutee))

        pairing.delete()
        MatchingInvitation.objects.create(
            semester=self.semester, tutor=self.tutor, tutee=self.tutee, initiated_by=self.tutor,
            status=InvitationStatus.PENDING, expires_at=timezone.now() + timedelta(days=5),
        )
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, self._profile_url(self.tutor))
        self.assertContains(response, self._profile_url(self.tutee))

    def test_pairing_release_pending_and_history_link_participants(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        release = PairingReleaseRequest.objects.create(
            pairing=pairing, requested_by=self.tutor, reason=PairingReleaseReason.SCHEDULE_CONFLICT,
        )
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, self._profile_url(self.tutor))
        self.assertContains(response, self._profile_url(self.tutee))

        release.status = PairingReleaseStatus.APPROVED
        release.reviewed_by = self.admin
        release.reviewed_at = timezone.now()
        release.save(update_fields=["status", "reviewed_by", "reviewed_at"])
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, self._profile_url(self.tutor))
        self.assertContains(response, self._profile_url(self.tutee))


class TutorDashboardPairingVisibilityTests(TestCase):
    def test_active_pairing_shown_even_before_semester_start_date(self):
        """2026-09-16(使用者實際回報:登入 NTNU-OIA-TUTOR 卻看不到已成立的配對):Admin 把
        學期 starts_on 改成未來日期後,已經成立的 ACTIVE 配對原本會從本人 dashboard 消失
        ——原本的查詢要求 `semester=current_semester`,而 `current_semester`
        (`tutoring.services.active_semester()`)在今天早於 starts_on 時回傳 None,
        `pairings` 因此變成 `Pairing.objects.none()`。使用者確認:已配對的要先顯示,只有
        排課本身要等學期開始(那條規則獨立寫在 schedule_classes() 檢查
        pairing.semester 的起訖日,不受這裡影響,因此這裡不需要、也不應該連帶放寬)。"""
        future_semester = Semester.objects.create(
            name_zh="尚未開始的學期", name_en="Not yet started semester",
            starts_on=timezone.localdate() + timedelta(days=5),
            ends_on=timezone.localdate() + timedelta(days=100),
            is_active=True, program=PartnerProgram.objects.get(code="NTNU"),
        )
        tutor = User.objects.create_user(username="EARLY-MATCH-TUTOR", password="Tutor-password-2026", role=Role.TUTOR)
        tutee = User.objects.create_user(username="EARLY-MATCH-TUTEE", password="Tutee-password-2026", role=Role.TUTEE)
        Pairing.objects.create(semester=future_semester, tutor=tutor, tutee=tutee)

        self.client.force_login(tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "尚未建立配對")
        self.assertContains(response, tutee.bilingual_name)

        self.client.force_login(tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "尚未建立配對")
        self.assertContains(response, tutor.bilingual_name)

    def test_matching_open_within_early_window_before_semester_starts(self):
        """2026-09-16(使用者轉達助教需求):「學期設定前一週可以先瀏覽tutee名單以及配對，
        但還不能安排課程」——配對視窗(matching_open,控制候選人瀏覽與邀請)應在學期正式
        開始前 7 天(`tutoring.services.MATCHING_EARLY_OPEN_DAYS`)內就打開;超過這個
        提前量則仍維持關閉,不是無限期提前。排課本身的規則獨立在 schedule_classes(),
        另有服務層測試(tutoring/tests.py)涵蓋,不在此重複。"""
        semester = Semester.objects.create(
            name_zh="即將開始的學期", name_en="Upcoming semester",
            starts_on=timezone.localdate() + timedelta(days=5),
            ends_on=timezone.localdate() + timedelta(days=100),
            is_active=True, program=PartnerProgram.objects.get(code="NTNU"),
        )
        # user_program() only resolves an "ordinary" tutor to NTNU when they have a
        # RosterEntry at all (see tutoring/services.py::user_program()) — without one it
        # returns bare None, which would look up the unrelated legacy shared period
        # instead of the NTNU-scoped semester created above.
        tutor_roster = RosterEntry.objects.create(
            student_id="EARLY-WINDOW-TUTOR", name_zh="提前配對老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        tutor = User.objects.create_user(
            username="EARLY-WINDOW-TUTOR", password="Tutor-password-2026", role=Role.TUTOR, roster_entry=tutor_roster
        )
        self.client.force_login(tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertTrue(response.context["matching_open"])

        semester.starts_on = timezone.localdate() + timedelta(days=10)
        semester.save()
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertFalse(response.context["matching_open"])


class IdleAccountFilterTests(TestCase):
    """Checklist item 3: idle accounts are flagged for manual review, never auto-disabled."""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="IDLE-ADMIN", password="Admin-password-2026")
        self.client.force_login(self.admin)
        now = timezone.now()
        self.recent = User.objects.create_user(
            username="IDLE-RECENT", password="Password-2026", role=Role.TUTOR,
        )
        self.recent.last_login = now - timedelta(days=10)
        self.recent.save(update_fields=["last_login"])
        self.idle = User.objects.create_user(
            username="IDLE-STALE", password="Password-2026", role=Role.TUTOR,
        )
        self.idle.last_login = now - timedelta(days=200)
        self.idle.save(update_fields=["last_login"])
        self.never_logged_in = User.objects.create_user(
            username="IDLE-NEVER", password="Password-2026", role=Role.TUTEE,
        )

    def test_idle_filter_shows_only_accounts_past_threshold(self):
        response = self.client.get(f"{reverse('admin:accounts_user_changelist')}?idle=idle")
        self.assertEqual(response.status_code, 200)
        usernames = {user.username for user in response.context["cl"].result_list}
        self.assertEqual(usernames, {"IDLE-STALE"})

    def test_never_logged_in_filter_excludes_users_with_a_login(self):
        response = self.client.get(f"{reverse('admin:accounts_user_changelist')}?idle=never")
        self.assertEqual(response.status_code, 200)
        usernames = {user.username for user in response.context["cl"].result_list}
        self.assertEqual(usernames, {"IDLE-NEVER"})

    def test_idle_accounts_are_not_auto_suspended(self):
        self.idle.refresh_from_db()
        self.never_logged_in.refresh_from_db()
        self.assertEqual(self.idle.account_status, AccountStatus.ACTIVE)
        self.assertEqual(self.never_logged_in.account_status, AccountStatus.ACTIVE)


class AdminSidebarStatusTests(TestCase):
    """2026-09-11(使用者要求,同日依使用者回饋調整呈現位置):
    - 「目前學期」重用 Tutor/Tutee 本來就有的 page-heading `.semester-chip` 元件,不是
      獨立新元件——Admin 沒有唯一所屬計畫(`user_program()` 對 Admin 一律回傳 None),
      `dashboard()` 因此在 ADMIN 分支另外覆寫 `current_semester`。
    - 「目前在線」「累計登入次數」移到「系統總覽」面板的統計卡格線裡,不是側邊欄。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="STATUS-ADMIN", password="Admin-password-2026")

    def test_current_semester_chip_shows_the_active_semester_name(self):
        today = timezone.localdate()
        Semester.objects.create(
            name_zh="115學年度第1學期", name_en="115-1 Semester",
            starts_on=today - timedelta(days=10), ends_on=today + timedelta(days=90),
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "115學年度第1學期")
        self.assertNotContains(response, "尚未設定 / Not configured")

    def test_current_semester_chip_falls_back_when_nothing_is_active(self):
        Semester.objects.all().delete()
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "尚未設定 / Not configured")

    def test_online_count_reflects_logged_in_sessions_only(self):
        tutor = User.objects.create_user(username="STATUS-TUTOR", password="Tutor-password-2026", role=Role.TUTOR)
        other_client = Client()
        other_client.force_login(tutor)
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "目前在線 / Online now")
        self.assertEqual(response.context["online_user_count"], 2)

    def test_total_login_count_matches_login_success_audit_log(self):
        self.client.force_login(self.admin)
        # force_login() doesn't fire the LOGIN_SUCCESS log_event() call (that only runs on
        # a real POST through CSLLoginView), so write the audit log rows directly.
        AuditLog.objects.create(actor=self.admin, event_type="LOGIN_SUCCESS", description="test")
        AuditLog.objects.create(actor=self.admin, event_type="LOGIN_SUCCESS", description="test")
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "累計登入次數 / Total logins")
        self.assertEqual(response.context["total_login_count"], 2)


class AdminAuditLogMirrorTests(TestCase):
    """Checklist item 15: Django Admin CRUD should also land in our own AuditLog."""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="MIRROR-ADMIN", password="Admin-password-2026")
        self.client.force_login(self.admin)

    def test_admin_addition_is_mirrored_into_audit_log(self):
        response = self.client.post(
            reverse("admin:accounts_partnerprogram_add"),
            {"code": "MIRROR-TEST", "name_zh": "測試計畫", "name_en": "Test program"},
        )
        self.assertEqual(response.status_code, 302)
        log = AuditLog.objects.get(event_type="ADMIN_ADDED_PARTNERPROGRAM")
        self.assertEqual(log.actor, self.admin)
        self.assertIn("測試計畫", log.description)
        self.assertEqual(log.metadata["model"], "PartnerProgram")

    def test_admin_change_to_user_sets_target_user(self):
        subject = User.objects.create_user(username="MIRROR-SUBJECT", password="Password-2026", role=Role.TUTOR)
        response = self.client.post(
            reverse("admin:accounts_user_change", args=[subject.pk]),
            {
                "username": subject.username, "role": Role.TUTOR, "account_status": AccountStatus.ACTIVE,
                "date_joined_0": "2026-01-01", "date_joined_1": "00:00:00",
            },
        )
        self.assertEqual(response.status_code, 302)
        log = AuditLog.objects.get(event_type="ADMIN_CHANGED_USER")
        self.assertEqual(log.actor, self.admin)
        self.assertEqual(log.target_user, subject)


class RosterImportTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username="IMPORT-ADMIN", password="Admin-password-2026")
        self.tutor = User.objects.create_user(username="IMPORT-TUTOR", password="Tutor-password-2026", role=Role.TUTOR)

    CSV_HEADER = "student_id,name_zh,name_en,role,education_level,identity_category,program_code,is_enabled"

    def _csv_upload(self, filename, body):
        return SimpleUploadedFile(filename, body.encode("utf-8"), content_type="text/csv")

    def test_admin_can_import_valid_csv_roster(self):
        self.client.force_login(self.admin)
        body = (
            f"{self.CSV_HEADER}\n"
            "S10199001,王小明,Wang Xiao-Ming,TUTOR,MASTER,LOCAL,NA,TRUE\n"
            "S20299002,陳小美,Chen Xiao-Mei,TUTEE,NA,INTERNATIONAL,NTNU,TRUE\n"
        )
        response = self.client.post(
            reverse("accounts:roster_import"), {"file": self._csv_upload("roster.csv", body)}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#roster-import")
        self.assertEqual(RosterEntry.objects.filter(student_id__in=["S10199001", "S20299002"]).count(), 2)
        log = AuditLog.objects.get(event_type="ROSTER_IMPORTED")
        self.assertEqual(log.metadata["created_count"], 2)
        self.assertEqual(set(log.metadata["student_ids"]), {"S10199001", "S20299002"})

    def test_duplicate_student_id_within_file_is_deduplicated(self):
        self.client.force_login(self.admin)
        body = (
            f"{self.CSV_HEADER}\n"
            "S10199003,王小明,Wang Xiao-Ming,TUTOR,MASTER,LOCAL,NA,TRUE\n"
            "S10199003,王小明,Wang Xiao-Ming,TUTOR,MASTER,LOCAL,NA,TRUE\n"
        )
        response = self.client.post(
            reverse("accounts:roster_import"), {"file": self._csv_upload("roster.csv", body)}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#roster-import")
        self.assertEqual(RosterEntry.objects.filter(student_id="S10199003").count(), 1)
        self.assertTrue(AuditLog.objects.filter(event_type="ROSTER_IMPORTED").exists())

    def test_existing_student_id_is_skipped_and_new_ones_still_imported(self):
        RosterEntry.objects.create(
            student_id="S10199004",
            name_zh="已存在",
            role=Role.TUTOR,
            education_level=EducationLevel.MASTER,
            identity_category=IdentityCategory.LOCAL,
        )
        self.client.force_login(self.admin)
        body = (
            f"{self.CSV_HEADER}\n"
            "S10199004,已存在,,TUTOR,MASTER,LOCAL,NA,TRUE\n"
            "S10199005,新學生,,TUTEE,NA,LOCAL,NTNU,TRUE\n"
        )
        response = self.client.post(
            reverse("accounts:roster_import"), {"file": self._csv_upload("roster.csv", body)}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#roster-import")
        self.assertTrue(RosterEntry.objects.filter(student_id="S10199005").exists())
        existing = RosterEntry.objects.get(student_id="S10199004")
        self.assertEqual(existing.name_zh, "已存在")

    def test_invalid_role_rejects_entire_batch(self):
        self.client.force_login(self.admin)
        body = f"{self.CSV_HEADER}\nS10199006,錯誤身分,,ADMIN,NA,LOCAL,NA,TRUE\n"
        response = self.client.post(
            reverse("accounts:roster_import"), {"file": self._csv_upload("roster.csv", body)}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#roster-import")
        self.assertFalse(RosterEntry.objects.filter(student_id="S10199006").exists())

    def test_unsupported_file_extension_is_rejected(self):
        self.client.force_login(self.admin)
        upload = SimpleUploadedFile("roster.txt", b"not a real roster", content_type="text/plain")
        response = self.client.post(reverse("accounts:roster_import"), {"file": upload})
        self.assertRedirects(response, reverse("accounts:dashboard") + "#roster-import")
        self.assertEqual(RosterEntry.objects.count(), 0)

    def test_non_admin_cannot_import_roster(self):
        self.client.force_login(self.tutor)
        body = f"{self.CSV_HEADER}\nS10199007,新學生,,TUTEE,NA,LOCAL,NTNU,TRUE\n"
        response = self.client.post(
            reverse("accounts:roster_import"), {"file": self._csv_upload("roster.csv", body)}
        )
        self.assertRedirects(response, reverse("accounts:dashboard"))
        self.assertFalse(RosterEntry.objects.filter(student_id="S10199007").exists())

    def test_admin_can_download_csv_and_xlsx_templates(self):
        self.client.force_login(self.admin)
        csv_response = self.client.get(reverse("accounts:roster_import_template", args=["csv"]))
        self.assertEqual(csv_response.status_code, 200)
        self.assertEqual(csv_response["Content-Type"], "text/csv; charset=utf-8")

        xlsx_response = self.client.get(reverse("accounts:roster_import_template", args=["xlsx"]))
        self.assertEqual(xlsx_response.status_code, 200)
        self.assertIn("spreadsheetml", xlsx_response["Content-Type"])

    def test_invalid_template_format_is_404(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:roster_import_template", args=["pdf"]))
        self.assertEqual(response.status_code, 404)


class QuickRosterImportTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username="QUICK-ADMIN", password="Admin-password-2026")
        self.tutor = User.objects.create_user(username="QUICK-TUTOR", password="Tutor-password-2026", role=Role.TUTOR)
        self.ntnu = PartnerProgram.objects.get(code="NTNU")
        self.maryland = PartnerProgram.objects.get(code="MARYLAND")

    def _csv_upload(self, filename, lines):
        body = "\n".join(lines)
        return SimpleUploadedFile(filename, body.encode("utf-8"), content_type="text/csv")

    def _xlsx_upload(self, filename, rows):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        for row in rows:
            sheet.append(list(row) if isinstance(row, (list, tuple)) else [row])
        buffer = io.BytesIO()
        workbook.save(buffer)
        return SimpleUploadedFile(
            filename,
            buffer.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_quick_import_tutor_category_creates_roster_entries(self):
        self.client.force_login(self.admin)
        upload = self._csv_upload("tutor.csv", ["S30100001", "S30100002"])
        response = self.client.post(
            reverse("accounts:roster_import_quick", args=["TUTOR"]), {"file": upload}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#roster-import")
        entries = RosterEntry.objects.filter(student_id__in=["S30100001", "S30100002"])
        self.assertEqual(entries.count(), 2)
        self.assertTrue(all(entry.role == Role.TUTOR for entry in entries))
        self.assertTrue(all(entry.program_id is None for entry in entries))
        log = AuditLog.objects.get(event_type="ROSTER_IMPORTED")
        self.assertEqual(log.metadata["category"], "TUTOR")
        self.assertEqual(log.metadata["created_count"], 2)

    def test_quick_import_program_category_creates_tutee_entries(self):
        self.client.force_login(self.admin)
        upload = self._csv_upload("ntnu.csv", ["S30200001"])
        response = self.client.post(
            reverse("accounts:roster_import_quick", args=["NTNU"]), {"file": upload}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#roster-import")
        entry = RosterEntry.objects.get(student_id="S30200001")
        self.assertEqual(entry.role, Role.TUTEE)
        self.assertEqual(entry.program_id, self.ntnu.pk)

    def test_quick_import_reads_student_id_and_identity_from_two_column_xlsx(self):
        self.client.force_login(self.admin)
        upload = self._xlsx_upload(
            "ST101.xlsx",
            [
                ("學號", "入學身份"),
                ("S30210001", "僑生"),
                ("S30210002", "港澳生"),
                ("S30210003", "陸生"),
                ("S30210004", "外國學生"),
                ("S30210005", "本地生"),
            ],
        )
        response = self.client.post(
            reverse("accounts:roster_import_quick", args=["NTNU"]), {"file": upload}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#roster-import")
        expected = {
            "S30210001": IdentityCategory.OVERSEAS,
            "S30210002": IdentityCategory.HONG_KONG_MACAO,
            "S30210003": IdentityCategory.MAINLAND,
            "S30210004": IdentityCategory.INTERNATIONAL,
            "S30210005": IdentityCategory.LOCAL,
        }
        actual = dict(
            RosterEntry.objects.filter(student_id__in=expected).values_list(
                "student_id", "identity_category"
            )
        )
        self.assertEqual(actual, expected)

    def test_quick_import_backfills_blank_identity_without_overwriting_existing_value(self):
        blank_entry = RosterEntry.objects.create(
            student_id="S30220001", role=Role.TUTEE, program=self.ntnu
        )
        existing_entry = RosterEntry.objects.create(
            student_id="S30220002",
            role=Role.TUTEE,
            program=self.ntnu,
            identity_category=IdentityCategory.LOCAL,
        )
        self.client.force_login(self.admin)
        upload = self._xlsx_upload(
            "ST101.xlsx",
            [
                ("學號", "入學身份"),
                (blank_entry.student_id, "僑生"),
                (existing_entry.student_id, "外國學生"),
            ],
        )
        response = self.client.post(
            reverse("accounts:roster_import_quick", args=["NTNU"]),
            {"file": upload},
            follow=True,
        )
        blank_entry.refresh_from_db()
        existing_entry.refresh_from_db()
        self.assertEqual(blank_entry.identity_category, IdentityCategory.OVERSEAS)
        self.assertEqual(existing_entry.identity_category, IdentityCategory.LOCAL)
        self.assertContains(response, "已補上 1 筆")
        self.assertContains(response, "保留系統原資料")
        log = AuditLog.objects.get(event_type="ROSTER_IMPORTED")
        self.assertEqual(log.metadata["updated_count"], 1)

    def test_quick_import_skips_unknown_identity_value(self):
        self.client.force_login(self.admin)
        upload = self._xlsx_upload(
            "unknown_identity.xlsx",
            [("學號", "入學身份"), ("S30230001", "未知身分")],
        )
        response = self.client.post(
            reverse("accounts:roster_import_quick", args=["NTNU"]),
            {"file": upload},
            follow=True,
        )
        self.assertFalse(RosterEntry.objects.filter(student_id="S30230001").exists())
        self.assertContains(response, "無法識別身分別")

    def test_quick_import_tutor_program_category_creates_maryland_tutor_roster_entries(self):
        """Item 4: a program-scoped Tutor import card (e.g. Maryland's course roster) creates
        TUTOR roster entries with that program set, distinct from the plain TUTOR category."""
        self.client.force_login(self.admin)
        upload = self._csv_upload("maryland_tutors.csv", ["S30250001"])
        response = self.client.post(
            reverse("accounts:roster_import_quick", args=["TUTOR:MARYLAND"]), {"file": upload}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#roster-import")
        entry = RosterEntry.objects.get(student_id="S30250001")
        self.assertEqual(entry.role, Role.TUTOR)
        self.assertEqual(entry.program_id, self.maryland.pk)
        log = AuditLog.objects.get(event_type="ROSTER_IMPORTED")
        self.assertEqual(log.metadata["category"], "TUTOR:MARYLAND")

    def test_quick_import_handles_messy_xlsx_with_title_and_header_rows(self):
        self.client.force_login(self.admin)
        upload = self._xlsx_upload(
            "tutor學號.xlsx",
            ["華語系碩士班", "學  號", "60984011I", "60984011I", "60984022A"],
        )
        response = self.client.post(
            reverse("accounts:roster_import_quick", args=["TUTOR"]), {"file": upload}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#roster-import")
        self.assertEqual(RosterEntry.objects.filter(student_id="60984011I").count(), 1)
        self.assertTrue(RosterEntry.objects.filter(student_id="60984022A").exists())
        # "華語系碩士班" and "學  號" are not valid student-ID-shaped rows, so
        # they should be silently skipped rather than imported as bogus IDs.
        self.assertFalse(RosterEntry.objects.filter(student_id="華語系碩士班").exists())

    def test_quick_import_normalizes_lowercase_student_id(self):
        self.client.force_login(self.admin)
        upload = self._csv_upload("tutor.csv", ["s30300001"])
        self.client.post(reverse("accounts:roster_import_quick", args=["TUTOR"]), {"file": upload})
        self.assertTrue(RosterEntry.objects.filter(student_id="S30300001").exists())

    def test_quick_import_skips_existing_ids_and_imports_new_ones(self):
        RosterEntry.objects.create(student_id="S30400001", role=Role.TUTOR)
        self.client.force_login(self.admin)
        upload = self._csv_upload("tutor.csv", ["S30400001", "S30400002"])
        self.client.post(reverse("accounts:roster_import_quick", args=["TUTOR"]), {"file": upload})
        self.assertTrue(RosterEntry.objects.filter(student_id="S30400002").exists())
        log = AuditLog.objects.get(event_type="ROSTER_IMPORTED")
        self.assertEqual(log.metadata["created_count"], 1)
        self.assertEqual(log.metadata["skipped_existing_count"], 1)

    def test_quick_import_invalid_format_row_is_skipped_with_warning(self):
        self.client.force_login(self.admin)
        upload = self._csv_upload("tutor.csv", ["S30500001", "!!invalid!!"])
        response = self.client.post(
            reverse("accounts:roster_import_quick", args=["TUTOR"]), {"file": upload}, follow=True
        )
        self.assertTrue(RosterEntry.objects.filter(student_id="S30500001").exists())
        warning_messages = [str(message) for message in response.context["messages"]]
        self.assertTrue(any("!!invalid!!" in message for message in warning_messages))

    def test_quick_import_unknown_program_code_is_404(self):
        self.client.force_login(self.admin)
        upload = self._csv_upload("tutor.csv", ["S30600001"])
        response = self.client.post(
            reverse("accounts:roster_import_quick", args=["NOT-A-PROGRAM"]), {"file": upload}
        )
        self.assertEqual(response.status_code, 404)

    def test_non_admin_cannot_use_quick_import(self):
        self.client.force_login(self.tutor)
        upload = self._csv_upload("tutor.csv", ["S30700001"])
        response = self.client.post(
            reverse("accounts:roster_import_quick", args=["TUTOR"]), {"file": upload}
        )
        self.assertRedirects(response, reverse("accounts:dashboard"))
        self.assertFalse(RosterEntry.objects.filter(student_id="S30700001").exists())


class OralExamPassListImportTests(TestCase):
    """2026-09-11(使用者要求):系辦「碩士生修業概況一覽表」比對,見
    accounts/services.py::import_department_oral_exam_pass_list()。來源檔案本身結構混亂
    (標題列在第一列、「語音」欄位值不一致、可能有多個工作表),這裡的測試資料刻意重現
    這些真實踩過的問題,而不是用一份乾淨的假資料。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="ORALEXAM-ADMIN", password="Admin-password-2026")
        self.tutor = User.objects.create_user(username="ORALEXAMTUTOR", password="Tutor-password-2026", role=Role.TUTOR)

    def _xlsx_upload(self, filename, sheets):
        """`sheets` is a list of (title, rows) pairs; the first sheet reuses the
        workbook's default active sheet, additional ones are created."""
        workbook = openpyxl.Workbook()
        for index, (title, rows) in enumerate(sheets):
            sheet = workbook.active if index == 0 else workbook.create_sheet()
            sheet.title = title
            for row in rows:
                sheet.append(list(row))
        buffer = io.BytesIO()
        workbook.save(buffer)
        return SimpleUploadedFile(
            filename, buffer.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )

    def _realistic_upload(self):
        """Reproduces the real file's shape: a title row, then the header, with the
        "語音" column using inconsistent values (通過/完成/有) across rows, plus a
        second sheet that has no "語音" column at all."""
        return self._xlsx_upload(
            "碩士生修業概況一覽表.xlsx",
            [
                (
                    "工作表1",
                    [
                        ("碩士生修業概況一覽表",),
                        ("學號", "姓名", "修課", "學術倫理", "外語", "發表", "語音", "教學實習"),
                        ("ORALEXAMTUTOR", "測試老師", "完成", "完成", "L6", "不用", "通過", None),
                        ("60484041I", "劉真辰", "完成", "不用", 800, "不用", "完成", None),
                        ("60684012I", "張伃涵", "完成", "完成", 935, "完成", "有", None),
                    ],
                ),
                (
                    "海華碩",
                    [
                        ("學號", "姓名", "修課", "外語", "發表", "開題"),
                        ("60080056I", "常育甄", "完成", "L4", "111/8/17", "111/1"),
                    ],
                ),
            ],
        )

    def test_only_exact_pass_value_is_matched(self):
        result = import_department_oral_exam_pass_list(self._realistic_upload(), admin=self.admin)
        self.assertEqual(result.matched_count, 1)
        self.assertEqual(result.sheets_used, ["工作表1"])
        self.assertTrue(DepartmentOralExamPass.objects.filter(student_id="ORALEXAMTUTOR").exists())
        self.assertFalse(DepartmentOralExamPass.objects.filter(student_id="60484041I").exists())
        self.assertFalse(DepartmentOralExamPass.objects.filter(student_id="60684012I").exists())

    def test_reimport_is_additive_and_does_not_remove_existing_records(self):
        DepartmentOralExamPass.objects.create(student_id="PRE-EXISTING", imported_by=self.admin)
        import_department_oral_exam_pass_list(self._realistic_upload(), admin=self.admin)
        self.assertTrue(DepartmentOralExamPass.objects.filter(student_id="PRE-EXISTING").exists())
        self.assertTrue(DepartmentOralExamPass.objects.filter(student_id="ORALEXAMTUTOR").exists())

    def test_upload_view_creates_records_and_audit_log(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:import_oral_exam_pass_list"),
            {"file": self._realistic_upload(), "list_type": DepartmentOralExamPassListType.ORAL_EXAM_PASS},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualifications")
        record = DepartmentOralExamPass.objects.get(student_id="ORALEXAMTUTOR")
        self.assertEqual(record.list_type, DepartmentOralExamPassListType.ORAL_EXAM_PASS)
        log = AuditLog.objects.get(event_type="ORAL_EXAM_PASS_LIST_IMPORTED")
        self.assertEqual(log.metadata["matched_count"], 1)
        self.assertEqual(log.metadata["list_type"], DepartmentOralExamPassListType.ORAL_EXAM_PASS)

    def test_import_defaults_to_oral_exam_pass_list_type(self):
        """2026-09-24(使用者要求):`list_type` 是新增參數,呼叫端(既有 Admin dashboard 表單
        以外的呼叫者,例如未來的腳本)若沒有明確指定,預設維持既有的語音通過語意,不會意外
        變成馬里蘭修課名單。"""
        result = import_department_oral_exam_pass_list(self._realistic_upload(), admin=self.admin)
        self.assertEqual(result.matched_count, 1)
        record = DepartmentOralExamPass.objects.get(student_id="ORALEXAMTUTOR")
        self.assertEqual(record.list_type, DepartmentOralExamPassListType.ORAL_EXAM_PASS)

    def test_upload_view_maryland_course_roster_shows_correct_hint_text(self):
        """2026-09-24(使用者要求):「馬里蘭是修課名單通過...這些人可以幫我把「系辦名冊：
        語音通過」改成「系辦名冊：修課名單」嗎」——上傳時選擇馬里蘭修課名單類型後,待審核
        列表要顯示「修課名單」而不是「語音通過」。"""
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:import_oral_exam_pass_list"),
            {"file": self._realistic_upload(), "list_type": DepartmentOralExamPassListType.MARYLAND_COURSE_ROSTER},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#qualifications")
        record = DepartmentOralExamPass.objects.get(student_id="ORALEXAMTUTOR")
        self.assertEqual(record.list_type, DepartmentOralExamPassListType.MARYLAND_COURSE_ROSTER)

        upload = SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf")
        self.client.force_login(self.tutor)
        self.client.post(reverse("accounts:upload_qualification"), {"file": upload})

        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "系辦名冊：修課名單")
        self.assertNotContains(response, "系辦名冊：語音通過")

    def test_reimport_can_change_an_existing_records_list_type(self):
        DepartmentOralExamPass.objects.create(
            student_id="ORALEXAMTUTOR", imported_by=self.admin,
            list_type=DepartmentOralExamPassListType.ORAL_EXAM_PASS,
        )
        import_department_oral_exam_pass_list(
            self._realistic_upload(), admin=self.admin,
            list_type=DepartmentOralExamPassListType.MARYLAND_COURSE_ROSTER,
        )
        record = DepartmentOralExamPass.objects.get(student_id="ORALEXAMTUTOR")
        self.assertEqual(record.list_type, DepartmentOralExamPassListType.MARYLAND_COURSE_ROSTER)

    def test_non_admin_cannot_import(self):
        self.client.force_login(self.tutor)
        response = self.client.post(
            reverse("accounts:import_oral_exam_pass_list"), {"file": self._realistic_upload()}
        )
        self.assertRedirects(response, reverse("accounts:dashboard"))
        self.assertFalse(DepartmentOralExamPass.objects.exists())

    def test_dashboard_shows_hint_for_matched_tutor_without_changing_review_status(self):
        upload = SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf")
        self.client.force_login(self.tutor)
        self.client.post(reverse("accounts:upload_qualification"), {"file": upload})
        document = QualificationDocument.objects.get(tutor=self.tutor)
        DepartmentOralExamPass.objects.create(student_id=self.tutor.username, imported_by=self.admin)

        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "系辦名冊：語音通過")
        document.refresh_from_db()
        self.assertEqual(document.status, QualificationStatus.PENDING)

    def test_dashboard_does_not_show_hint_for_unmatched_tutor(self):
        upload = SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf")
        self.client.force_login(self.tutor)
        self.client.post(reverse("accounts:upload_qualification"), {"file": upload})

        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "系辦名冊：語音通過")


class ProfileEditTests(TestCase):
    def setUp(self):
        self.tutor = User.objects.create_user(
            username="EDIT-TUTOR",
            password="Tutor-password-2026",
            role=Role.TUTOR,
            name_zh="王老師",
            name_en="Alex Wang",
            phone="0900000000",
        )
        self.tutor_profile = TutorProfile.objects.create(
            tutor=self.tutor,
            gender="MALE",
            native_language="Mandarin Chinese",
            nationality="Taiwan",
            department="華語文教學系",
            level_listening=4,
            level_speaking=5,
            level_reading=4,
            level_writing=3,
            teaching_notes="重視口語互動",
            available_days=["MON", "WED"],
            available_time_slots=["13:00-15:00"],
        )
        self.tutee = User.objects.create_user(
            username="EDIT-STUDENT",
            password="Student-password-2026",
            role=Role.TUTEE,
            name_zh="學生甲",
            name_en="Student A",
        )
        self.tutee_profile = TuteeProfile.objects.create(
            tutee=self.tutee,
            gender="FEMALE",
            native_language="English",
            nationality="United States",
            department="Languages",
            overall_level="B1",
            learning_duration="1_TO_2_YEARS",
            target_skills=["LISTENING", "SPEAKING"],
            skills_to_improve="希望練習日常會話",
            preferred_days=["TUE"],
            preferred_time_slots=["15:00-17:00"],
        )

    def test_tutor_can_update_profile_fields(self):
        self.client.force_login(self.tutor)
        response = self.client.post(
            reverse("accounts:update_profile"),
            {
                "phone": "0911222333",
                "email": "tutor.edit@example.com",
                "gender": "MALE",
                "native_language": "Mandarin Chinese",
                "nationality": "Taiwan",
                "department": "應用華語文學系",
                "level_listening": 5,
                "level_speaking": 5,
                "level_reading": 5,
                "level_writing": 5,
                "teaching_notes": "更新後的教學簡介",
                "available_days": ["MON", "TUE", "THU"],
                "available_time_slots": ["09:00-11:00"],
            },
        )
        self.assertRedirects(response, reverse("accounts:profile") + "#edit-profile")
        self.tutor.refresh_from_db()
        self.tutor_profile.refresh_from_db()
        self.assertEqual(self.tutor.phone, "0911222333")
        self.assertEqual(self.tutor.email, "tutor.edit@example.com")
        self.assertEqual(self.tutor_profile.department, "應用華語文學系")
        self.assertEqual(self.tutor_profile.level_listening, 5)
        self.assertEqual(self.tutor_profile.teaching_notes, "更新後的教學簡介")
        self.assertEqual(sorted(self.tutor_profile.available_days), ["MON", "THU", "TUE"])
        log = AuditLog.objects.get(event_type="PROFILE_UPDATED")
        self.assertIn("department", log.metadata["fields"])

    def test_teaching_notes_over_500_characters_is_rejected(self):
        self.client.force_login(self.tutor)
        response = self.client.post(
            reverse("accounts:update_profile"),
            {
                "phone": "0911222333",
                "email": "tutor.edit@example.com",
                "gender": "MALE",
                "native_language": "Mandarin Chinese",
                "nationality": "Taiwan",
                "department": "應用華語文學系",
                "level_listening": 5,
                "level_speaking": 5,
                "level_reading": 5,
                "level_writing": 5,
                "teaching_notes": "太長了" * 200,
                "available_days": ["MON"],
                "available_time_slots": ["09:00-11:00"],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.tutor_profile.refresh_from_db()
        self.assertEqual(self.tutor_profile.teaching_notes, "重視口語互動")
        self.assertFalse(AuditLog.objects.filter(event_type="PROFILE_UPDATED").exists())

    def test_teaching_notes_counts_newlines_the_same_as_the_browser_displays(self):
        """2026-10-12(Tutor 回報「本日教學範圍與完整流程」字數不一致的同一個 bug
        類別,`teaching_notes` 用的是同一種 `<textarea>`+伺服器端 `max_length`
        組合,受影響的邏輯一致):瀏覽器送出表單時會把換行正規化成 `\\r\\n`,這裡故意
        送出 `\\r\\n`(模擬真實瀏覽器行為)確認畫面上看起來剛好 500 字的內容
        (11 個換行+489 個字)能正常送出,不會被誤判成 511 字而擋下。"""
        self.client.force_login(self.tutor)
        # 11 個換行穿插在文字中間(不放在最前/最後,避免被 Django CharField 預設的
        # strip=True 去掉首尾空白,誤蓋掉真正要測的換行正規化行為)。
        displayed_notes = "重" * 10 + "點\n" * 11 + "重" * 468
        self.assertEqual(len(displayed_notes), 500)
        browser_submitted_notes = displayed_notes.replace("\n", "\r\n")
        response = self.client.post(
            reverse("accounts:update_profile"),
            {
                "phone": "0911222333",
                "email": "tutor.edit@example.com",
                "gender": "MALE",
                "native_language": "Mandarin Chinese",
                "nationality": "Taiwan",
                "department": "應用華語文學系",
                "level_listening": 5,
                "level_speaking": 5,
                "level_reading": 5,
                "level_writing": 5,
                "teaching_notes": browser_submitted_notes,
                "available_days": ["MON"],
                "available_time_slots": ["09:00-11:00"],
            },
        )
        self.assertRedirects(response, reverse("accounts:profile") + "#edit-profile")
        self.tutor_profile.refresh_from_db()
        self.assertEqual(self.tutor_profile.teaching_notes, displayed_notes)

    def test_tutee_can_update_profile_fields(self):
        self.client.force_login(self.tutee)
        response = self.client.post(
            reverse("accounts:update_profile"),
            {
                "phone": "",
                "email": "tutee.edit@example.com",
                "gender": "FEMALE",
                "native_language": "English",
                "nationality": "United States",
                "department": "Languages",
                "overall_level": "B2",
                "learning_duration": "GT_2_YEARS",
                "level_listening": 4,
                "level_speaking": 4,
                "level_reading": 4,
                "level_writing": 4,
                "target_skills": ["READING"],
                "skills_to_improve": "希望加強寫作",
                "preferred_days": ["WED"],
                "preferred_time_slots": ["11:00-13:00"],
            },
        )
        self.assertRedirects(response, reverse("accounts:profile") + "#edit-profile")
        self.tutee_profile.refresh_from_db()
        self.assertEqual(self.tutee_profile.overall_level, "B2")
        self.assertEqual(self.tutee_profile.skills_to_improve, "希望加強寫作")
        self.assertEqual(self.tutee_profile.preferred_days, ["WED"])

    def test_profile_update_rejects_email_with_control_characters(self):
        """Same P0-2 fix as test_registration_rejects_email_with_control_characters,
        applied to the profile-edit path (TutorProfileEditForm/TuteeProfileEditForm)."""
        original_email = self.tutee.email
        self.client.force_login(self.tutee)
        response = self.client.post(
            reverse("accounts:update_profile"),
            {
                "phone": "",
                "email": "tutee@example.com\r\nBcc:evil@example.com",
                "gender": "FEMALE",
                "native_language": "English",
                "nationality": "United States",
                "department": "Languages",
                "overall_level": "B2",
                "learning_duration": "GT_2_YEARS",
                "level_listening": 4,
                "level_speaking": 4,
                "level_reading": 4,
                "level_writing": 4,
                "target_skills": ["READING"],
                "skills_to_improve": "希望加強寫作",
                "preferred_days": ["WED"],
                "preferred_time_slots": ["11:00-13:00"],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.tutee.refresh_from_db()
        self.assertEqual(self.tutee.email, original_email)

    def test_name_and_student_id_cannot_be_changed_via_profile_form(self):
        self.client.force_login(self.tutor)
        self.client.post(
            reverse("accounts:update_profile"),
            {
                "name_zh": "偽造姓名",
                "username": "FAKE-ID",
                "phone": "0900000000",
                "email": "forged.name@example.com",
                "gender": "MALE",
                "native_language": "Mandarin Chinese",
                "nationality": "Taiwan",
                "department": "華語文教學系",
                "level_listening": 4,
                "level_speaking": 5,
                "level_reading": 4,
                "level_writing": 3,
                "teaching_notes": "重視口語互動",
                "available_days": ["MON", "WED"],
                "available_time_slots": ["13:00-15:00"],
            },
        )
        self.tutor.refresh_from_db()
        self.assertEqual(self.tutor.name_zh, "王老師")
        self.assertEqual(self.tutor.username, "EDIT-TUTOR")

    def test_missing_required_field_rejects_update(self):
        self.client.force_login(self.tutor)
        response = self.client.post(
            reverse("accounts:update_profile"),
            {
                "phone": "0900000000",
                "email": "missing.field@example.com",
                "native_language": "Mandarin Chinese",
                "nationality": "Taiwan",
                "department": "華語文教學系",
                "level_listening": 4,
                "level_speaking": 5,
                "level_reading": 4,
                "level_writing": 3,
                "teaching_notes": "重視口語互動",
                "available_days": ["MON", "WED"],
                "available_time_slots": ["13:00-15:00"],
            },
        )
        # Invalid submissions render the profile page directly with the bound, invalid
        # form (200) rather than redirecting, so components/form_field.html can show
        # each field's own error right below it — found 2026-09-10 after real admins hit
        # the equivalent gap in production and reported "can't edit my profile" (the
        # earlier redirect-then-flash-message approach was easy to miss, see below).
        self.assertEqual(response.status_code, 200)
        self.tutor_profile.refresh_from_db()
        self.assertEqual(self.tutor_profile.department, "華語文教學系")
        self.assertContains(response, "此欄位為必填欄位")
        self.assertFalse(AuditLog.objects.filter(event_type="PROFILE_UPDATED").exists())

    def test_admin_can_update_name_and_email_without_touching_password(self):
        admin = User.objects.create_superuser(username="EDIT-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(
            reverse("accounts:update_profile"),
            {"name_zh": "審核老師", "name_en": "Reviewer Chen", "email": "reviewer@example.com"},
        )
        self.assertRedirects(response, reverse("accounts:profile") + "#edit-profile")
        admin.refresh_from_db()
        self.assertEqual(admin.name_zh, "審核老師")
        self.assertEqual(admin.name_en, "Reviewer Chen")
        self.assertEqual(admin.email, "reviewer@example.com")
        self.assertTrue(admin.check_password("Admin-password-2026"), "password must be unchanged")
        log = AuditLog.objects.get(event_type="PROFILE_UPDATED")
        self.assertIn("name_zh", log.metadata["fields"])
        self.assertFalse(log.metadata["password_changed"])
        # bilingual_name() drives every "reviewed by"/"resolved by" display (qualification
        # review, pairing release, class alert, incident report, makeup review, hour
        # adjustment) — this is the entire point of letting admins set their own name.
        self.assertEqual(admin.bilingual_name, "審核老師 / Reviewer Chen")

    def test_admin_profile_update_rejects_email_with_control_characters(self):
        admin = User.objects.create_superuser(username="EDIT-ADMIN3", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(
            reverse("accounts:update_profile"),
            {"name_zh": "審核老師", "email": "admin\x00@example.com"},
        )
        self.assertEqual(response.status_code, 200)
        admin.refresh_from_db()
        self.assertEqual(admin.email, "")

    def test_admin_name_zh_is_required(self):
        admin = User.objects.create_superuser(username="EDIT-ADMIN2", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(reverse("accounts:update_profile"), {"name_zh": "", "email": "x@example.com"})
        # Invalid submissions render the profile page directly with the bound, invalid
        # form (200) rather than redirecting, so components/form_field.html can show
        # each field's own error right below it (found 2026-09-10 after real admins hit
        # this gap in production and reported "can't edit my profile").
        self.assertEqual(response.status_code, 200)
        admin.refresh_from_db()
        self.assertEqual(admin.email, "")
        self.assertFalse(AuditLog.objects.filter(event_type="PROFILE_UPDATED").exists())
        self.assertContains(response, "此欄位為必填欄位")

    def test_admin_password_mismatch_error_shows_under_the_password_field(self):
        admin = User.objects.create_superuser(username="EDIT-ADMIN6", password="Old-password-2026")
        self.client.force_login(admin)
        response = self.client.post(
            reverse("accounts:update_profile"),
            {"name_zh": "管理員", "new_password1": "Brand-New-Password-2026!", "new_password2": "Different-Password-2026!"},
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        # The error must land inside the new_password2 field's own <div class="form-group">,
        # not just somewhere on the page — a generic top-of-page message was the exact
        # complaint that prompted this (使用者:「密碼錯誤提醒可以放在密碼欄位下方嗎？」).
        field_block = content.split('id="id_new_password2"')[1].split("</div>")[0]
        self.assertIn("兩次密碼不一致", field_block)

    def test_admin_can_change_password_and_stays_logged_in(self):
        admin = User.objects.create_superuser(username="EDIT-ADMIN3", password="Old-password-2026")
        self.client.force_login(admin)
        response = self.client.post(
            reverse("accounts:update_profile"),
            {
                "name_zh": "管理員",
                "new_password1": "Brand-New-Password-2026!",
                "new_password2": "Brand-New-Password-2026!",
            },
        )
        self.assertRedirects(response, reverse("accounts:profile") + "#edit-profile")
        admin.refresh_from_db()
        self.assertTrue(admin.check_password("Brand-New-Password-2026!"))
        # update_session_auth_hash() must have been called, or changing your own password
        # would immediately invalidate the session that just changed it.
        dashboard_response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(dashboard_response.status_code, 200)
        log = AuditLog.objects.get(event_type="PROFILE_UPDATED")
        self.assertTrue(log.metadata["password_changed"])
        self.client.logout()
        self.assertTrue(self.client.login(username="EDIT-ADMIN3", password="Brand-New-Password-2026!"))

    def test_admin_mismatched_password_confirmation_is_rejected(self):
        admin = User.objects.create_superuser(username="EDIT-ADMIN4", password="Old-password-2026")
        self.client.force_login(admin)
        self.client.post(
            reverse("accounts:update_profile"),
            {"name_zh": "管理員", "new_password1": "Brand-New-Password-2026!", "new_password2": "Different-Password-2026!"},
        )
        self.assertTrue(admin.check_password("Old-password-2026"), "password must be unchanged on mismatch")
        self.assertFalse(AuditLog.objects.filter(event_type="PROFILE_UPDATED").exists())

    def test_admin_username_cannot_be_changed_via_profile_form(self):
        admin = User.objects.create_superuser(username="EDIT-ADMIN5", password="Admin-password-2026")
        self.client.force_login(admin)
        self.client.post(
            reverse("accounts:update_profile"),
            {"name_zh": "管理員", "username": "FAKE-ADMIN-ID"},
        )
        admin.refresh_from_db()
        self.assertEqual(admin.username, "EDIT-ADMIN5")


class AuditLogResilienceTests(TestCase):
    def test_record_returns_saved_entry_on_success(self):
        log = AuditLog.record(event_type="TEST_EVENT", description="test")
        self.assertIsNotNone(log)
        self.assertTrue(AuditLog.objects.filter(pk=log.pk).exists())

    def test_record_swallows_failure_without_poisoning_outer_transaction(self):
        with transaction.atomic():
            with patch.object(AuditLog.objects, "create", side_effect=Exception("boom")):
                result = AuditLog.record(event_type="TEST_EVENT", description="boom test")
            self.assertIsNone(result)
            # A failed AuditLog.record() call must not break the caller's own
            # @transaction.atomic block; further ORM operations here must still work.
            User.objects.create_user(username="AUDIT-RESILIENCE-TEST", password="Password-2026")
        self.assertTrue(User.objects.filter(username="AUDIT-RESILIENCE-TEST").exists())


class ProductionErrorPageTests(TestCase):
    """Checklist item 45: error pages must not leak stack traces/paths when DEBUG=False."""

    @override_settings(DEBUG=False, ALLOWED_HOSTS=["testserver"])
    def test_unhandled_exception_shows_generic_page_not_debug_traceback(self):
        roster = RosterEntry.objects.create(
            student_id="ERRPAGE-TUTOR", name_zh="錯誤頁測試", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        user = User.objects.create_user(username="ERRPAGE-TUTOR", password="Password-2026", roster_entry=roster)
        client = Client(raise_request_exception=False)
        client.force_login(user)
        with patch("accounts.views.render", side_effect=Exception("Simulated failure for error-page test")):
            response = client.get(reverse("accounts:handbook"))
        self.assertEqual(response.status_code, 500)
        body = response.content.decode(errors="ignore")
        self.assertNotIn("Traceback", body)
        self.assertNotIn(str(settings.BASE_DIR), body)
        self.assertNotIn("Simulated failure", body)


class DemoSeedGuardTests(TestCase):
    """Vulnerability scan prep (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md batch 1): every
    seed/demo command must require DEBUG=True AND an explicit ALLOW_DEMO_SEED=1, not just
    DEBUG, so a production host misconfigured with DJANGO_DEBUG=1 can't still be used to
    create a persistent DEMO-ADMIN superuser or self-registerable TEST roster entries."""

    # seed_matching_demo/seed_admin_demo/seed_demo require --password; seed_test_roster,
    # seed_v2_demo, and seed_v2_time_demo take no arguments at all.
    SEED_COMMAND_KWARGS = {
        "seed_demo": {"password": "Password-2026"},
        "seed_test_roster": {},
        "seed_matching_demo": {"password": "Password-2026"},
        "seed_admin_demo": {"password": "Password-2026"},
        "seed_v2_demo": {},
        "seed_v2_time_demo": {},
    }

    def assert_blocked(self, command_name):
        with self.assertRaises(CommandError):
            call_command(command_name, **self.SEED_COMMAND_KWARGS[command_name])

    @override_settings(DEBUG=True)
    def test_blocked_when_debug_true_but_allow_flag_missing(self):
        os.environ.pop("ALLOW_DEMO_SEED", None)
        for command_name in self.SEED_COMMAND_KWARGS:
            with self.subTest(command=command_name):
                self.assert_blocked(command_name)

    @override_settings(DEBUG=False)
    def test_blocked_when_allow_flag_set_but_debug_false(self):
        with patch.dict(os.environ, {"ALLOW_DEMO_SEED": "1"}):
            for command_name in self.SEED_COMMAND_KWARGS:
                with self.subTest(command=command_name):
                    self.assert_blocked(command_name)

    @override_settings(DEBUG=False)
    def test_blocked_when_both_conditions_missing(self):
        os.environ.pop("ALLOW_DEMO_SEED", None)
        for command_name in self.SEED_COMMAND_KWARGS:
            with self.subTest(command=command_name):
                self.assert_blocked(command_name)

    def test_seed_demo_runs_when_both_conditions_met(self):
        with override_settings(DEBUG=True), patch.dict(os.environ, {"ALLOW_DEMO_SEED": "1"}):
            call_command("seed_demo", password="Password-2026")
        self.assertTrue(User.objects.filter(username="DEMO-ADMIN").exists())


class AnnouncementTests(TestCase):
    """2026-09-24(使用者要求):Tutor/Tutee 首頁上方新增「公告欄」,內容由 Admin 自行編輯
    (見 CLAUDE.md，比照 4.10 節 ClassDocument 的既有慣例)。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="ANNOUNCE-ADMIN", password="Admin-password-2026")
        self.tutor = User.objects.create_user(username="ANNOUNCETUTOR", password="Tutor-password-2026", role=Role.TUTOR)
        self.tutee = User.objects.create_user(username="ANNOUNCETUTEE", password="Tutee-password-2026", role=Role.TUTEE)

    def test_admin_can_create_an_announcement(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:save_announcement"),
            {"content": "測試公告內容", "content_en": "Test announcement content", "display_order": 1, "is_active": "on"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#announcements")
        announcement = Announcement.objects.get(content="測試公告內容")
        self.assertEqual(announcement.content_en, "Test announcement content")
        self.assertEqual(announcement.created_by, self.admin)
        self.assertTrue(announcement.is_active)
        log = AuditLog.objects.get(event_type="ANNOUNCEMENT_CREATED")
        self.assertEqual(log.actor, self.admin)

    def test_admin_can_edit_an_announcement_without_changing_created_by(self):
        announcement = Announcement.objects.create(content="原始內容", display_order=1, created_by=self.admin)
        other_admin = User.objects.create_superuser(username="ANNOUNCE-ADMIN2", password="Admin-password-2026")
        self.client.force_login(other_admin)
        response = self.client.post(
            reverse("accounts:update_announcement", args=[announcement.pk]),
            {
                f"announcement-{announcement.pk}-content": "更新後內容",
                f"announcement-{announcement.pk}-content_en": "Updated content",
                f"announcement-{announcement.pk}-display_order": 2,
                f"announcement-{announcement.pk}-is_active": "on",
            },
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#announcements")
        announcement.refresh_from_db()
        self.assertEqual(announcement.content, "更新後內容")
        self.assertEqual(announcement.created_by, self.admin)
        self.assertTrue(AuditLog.objects.filter(event_type="ANNOUNCEMENT_UPDATED").exists())

    def test_admin_can_delete_an_announcement(self):
        announcement = Announcement.objects.create(content="待刪除", display_order=1, created_by=self.admin)
        self.client.force_login(self.admin)
        response = self.client.post(reverse("accounts:delete_announcement", args=[announcement.pk]))
        self.assertRedirects(response, reverse("accounts:dashboard") + "#announcements")
        self.assertFalse(Announcement.objects.filter(pk=announcement.pk).exists())
        self.assertTrue(AuditLog.objects.filter(event_type="ANNOUNCEMENT_DELETED").exists())

    def test_non_admin_cannot_manage_announcements(self):
        self.client.force_login(self.tutor)
        response = self.client.post(
            reverse("accounts:save_announcement"),
            {"content": "不該成功", "display_order": 1, "is_active": "on"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard"))
        self.assertFalse(Announcement.objects.filter(content="不該成功").exists())

    def test_tutor_dashboard_shows_only_active_announcements_in_order(self):
        Announcement.objects.create(content="第二則", display_order=2, is_active=True, created_by=self.admin)
        Announcement.objects.create(content="已隱藏", display_order=0, is_active=False, created_by=self.admin)
        Announcement.objects.create(content="第一則", display_order=1, is_active=True, created_by=self.admin)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        announcements = list(response.context["active_announcements"])
        self.assertEqual([item.content for item in announcements], ["第一則", "第二則"])

    def test_tutee_dashboard_also_shows_active_announcements(self):
        Announcement.objects.create(content="給學生看的公告", display_order=1, is_active=True, created_by=self.admin)
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        announcements = list(response.context["active_announcements"])
        self.assertEqual([item.content for item in announcements], ["給學生看的公告"])

    def test_default_dashboard_landing_panel_is_still_overview(self):
        """公告欄側邊欄連結放在「我的首頁」上方,但預設進入的分頁不應因此改變
        (見 static/js/dashboard.js 的 hash-based activate() 邏輯,兩者互相獨立)。"""
        Announcement.objects.create(content="任何公告", display_order=1, is_active=True, created_by=self.admin)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn('class="dashboard-view is-active" data-dashboard-panel="overview"', content)

    def test_never_viewed_user_sees_all_active_announcements_as_new(self):
        """2026-09-25(使用者要求):第一次點開公告欄前,現有公告一律視為新的。"""
        Announcement.objects.create(content="第一則", display_order=1, is_active=True, created_by=self.admin)
        Announcement.objects.create(content="第二則", display_order=2, is_active=True, created_by=self.admin)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        announcements = list(response.context["active_announcements"])
        self.assertTrue(all(item.is_new for item in announcements))
        self.assertEqual(response.context["unread_announcement_count"], 2)

    def test_announcement_created_before_last_viewed_at_is_not_new(self):
        older = Announcement.objects.create(content="舊公告", display_order=1, is_active=True, created_by=self.admin)
        AnnouncementReadState.objects.create(user=self.tutor, last_viewed_at=timezone.now())
        newer = Announcement.objects.create(content="新公告", display_order=2, is_active=True, created_by=self.admin)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        by_content = {item.content: item.is_new for item in response.context["active_announcements"]}
        self.assertFalse(by_content[older.content])
        self.assertTrue(by_content[newer.content])
        self.assertEqual(response.context["unread_announcement_count"], 1)

    def test_sidebar_shows_unread_badge_only_when_there_is_something_new(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        marker = content.index('data-dashboard-target="announcements" data-mark-read-url')
        self.assertNotIn("<em>", content[marker:marker + 400])

        Announcement.objects.create(content="公告", display_order=1, is_active=True, created_by=self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        marker = content.index('data-dashboard-target="announcements" data-mark-read-url')
        self.assertIn("<em>1</em>", content[marker:marker + 400])

    def test_mark_announcements_read_updates_state_and_clears_unread_count(self):
        Announcement.objects.create(content="公告", display_order=1, is_active=True, created_by=self.admin)
        self.client.force_login(self.tutor)
        response = self.client.post(reverse("accounts:mark_announcements_read"))
        self.assertEqual(response.status_code, 200)
        read_state = AnnouncementReadState.objects.get(user=self.tutor)
        self.assertIsNotNone(read_state.last_viewed_at)
        dashboard_response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(dashboard_response.context["unread_announcement_count"], 0)

    def test_mark_announcements_read_requires_login(self):
        response = self.client.post(reverse("accounts:mark_announcements_read"))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(AnnouncementReadState.objects.exists())

    def test_mark_announcements_read_rejects_get(self):
        """2026-10-01 起,已登入使用者 GET 到一個只接受 POST 的網址會被
        `FriendlyMethodNotAllowedMiddleware` 友善導回 dashboard,不再是原始的 405。"""
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:mark_announcements_read"))
        self.assertRedirects(response, reverse("accounts:dashboard"))

    def test_announcement_card_shows_date_and_new_badge(self):
        Announcement.objects.create(content="卡片內容測試", display_order=1, is_active=True, created_by=self.admin)
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn('class="announcement-card is-new"', content)
        self.assertIn("announcement-new-badge", content)
        self.assertIn(timezone.localdate().strftime("%Y-%m-%d"), content)

    def test_announcement_form_requires_english_content(self):
        """2026-09-25(使用者要求「內容加上英文」):公告是給全體 Tutor/Tutee 看的正式
        系辦公告,比照全站雙語 UI 慣例,英文內容為必填。"""
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:save_announcement"),
            {"content": "只有中文", "display_order": 1, "is_active": "on"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#announcements")
        self.assertFalse(Announcement.objects.filter(content="只有中文").exists())

    def test_announcement_card_shows_both_languages(self):
        Announcement.objects.create(
            content="中文內容", content_en="English content", display_order=1, is_active=True, created_by=self.admin,
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("中文內容", content)
        self.assertIn("English content", content)


class OralExamAnnouncementTests(TestCase):
    """2026-10-06(使用者要求):師大外籍生(NTNU)計畫 Tutor 左側欄位新增「線上口語考試」,
    開放報名時間由 Admin 手動設定並發佈。只保留「目前這一次」設定(改了就覆蓋,不像公告欄
    那樣保留歷史清單),Tutor 端只在 Admin 按下「發佈」後才看得到完整內容,過了報名截止
    時間只是改標示「已截止」,公告本身不會整個隱藏。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="ORALEXAM-ADMIN", password="Admin-password-2026")
        ntnu_roster = RosterEntry.objects.create(
            student_id="ORALEXAM-NTNU-TUTOR", name_zh="師大老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        self.ntnu_tutor = User.objects.create_user(
            username="ORALEXAM-NTNU-TUTOR", password="Tutor-password-2026", role=Role.TUTOR, roster_entry=ntnu_roster,
        )
        maryland_roster = RosterEntry.objects.create(
            student_id="ORALEXAM-MD-TUTOR", name_zh="馬里蘭老師", role=Role.TUTOR,
            education_level=EducationLevel.BACHELOR, identity_category=IdentityCategory.LOCAL,
            program=PartnerProgram.objects.get(code="MARYLAND"),
        )
        self.maryland_tutor = User.objects.create_user(
            username="ORALEXAM-MD-TUTOR", password="Tutor-password-2026", role=Role.TUTOR, roster_entry=maryland_roster,
        )
        self.tutee = User.objects.create_user(
            username="ORALEXAM-TUTEE", password="Tutee-password-2026", role=Role.TUTEE,
        )

    def test_full_text_matches_expected_format(self):
        """2026-10-09(使用者提供排版後的新版文案,開頭三行合併成一句、日期標紅字粗體、
        google meet 標粗體,報名方式改成系統實際的三步驟流程,`full_text` 回傳值從此是
        `format_html()`/`mark_safe()` 產生的安全 HTML,不是純文字,斷言要連同標籤一起
        比對,不能只比對裸文字)。"""
        announcement = OralExamAnnouncement(
            exam_date=date(2026, 10, 27),
            registration_deadline=timezone.make_aware(datetime(2026, 10, 7, 17, 0)),
        )
        self.assertEqual(announcement.exam_date_full, "2026/10/27（二）")
        self.assertEqual(announcement.exam_date_plain, "2026/10/27")
        self.assertEqual(announcement.exam_date_short, "10/27週二")
        self.assertEqual(announcement.registration_deadline_full, "2026/10/7(三)17：00")
        full_text = announcement.full_text
        self.assertIn(
            '<span class="oral-exam-highlight">2026/10/27（二）</span>將舉行線上語音口試，'
            "測驗軟體：<strong>google meet</strong>，每位同學10分鐘",
            full_text,
        )
        self.assertIn(
            '即日起開始報名，<span class="oral-exam-highlight">報名截止：2026/10/7(三)17：00</span>，'
            "本次僅受理2026/10/27語音口試報名，口試時間安排在8-17時之間。",
            full_text,
        )
        self.assertIn('<span class="oral-exam-highlight">報名方式：</span>', full_text)
        self.assertIn("1. 點擊下方報名", full_text)
        self.assertIn("2. 選擇三個時段考試", full_text)
        self.assertIn("3. 上傳轉帳帳號後4碼口試費截圖", full_text)
        self.assertNotIn("以電郵回覆姓名學號", full_text)
        self.assertNotIn("請至少告知3個30分鐘時段", full_text)

    def test_full_text_omits_the_two_lines_the_user_asked_to_delete(self):
        """2026-10-06(使用者要求「這兩行刪掉」):教育部華語教師能力認證考試/華語正音與
        口語表達這兩行要整段移除,不是隱藏。"""
        announcement = OralExamAnnouncement(
            exam_date=date(2026, 10, 27),
            registration_deadline=timezone.make_aware(datetime(2026, 10, 7, 17, 0)),
        )
        self.assertNotIn("教育部華語教師能力認證考試", announcement.full_text)
        self.assertNotIn("華語正音與口語表達", announcement.full_text)

    def test_full_text_omits_attachment_paragraph_when_no_years_set(self):
        announcement = OralExamAnnouncement(
            exam_date=date(2026, 10, 27),
            registration_deadline=timezone.make_aware(datetime(2026, 10, 7, 17, 0)),
        )
        self.assertEqual(announcement.attachment_years, [])
        self.assertNotIn("附件是", announcement.full_text)
        self.assertNotIn("考試時將抽一份題目測驗", announcement.full_text)

    def test_full_text_includes_dynamic_attachment_years(self):
        """2026-10-09(使用者要求把原本三行合併成一句,年份那一段改成粗體)。"""
        announcement = OralExamAnnouncement(
            exam_date=date(2026, 10, 27),
            registration_deadline=timezone.make_aware(datetime(2026, 10, 7, 17, 0)),
            attachment_year_1=2024, attachment_year_2=2025, attachment_year_3=2026,
        )
        self.assertIn(
            "附件是<strong>2024﹑2025﹑2026的試題</strong>，考試時將抽一份題目測驗。"
            "請抽空認字﹑練習發音，以便通過考試。",
            announcement.full_text,
        )

    def test_full_text_includes_only_the_years_that_are_filled_in(self):
        announcement = OralExamAnnouncement(
            exam_date=date(2026, 10, 27),
            registration_deadline=timezone.make_aware(datetime(2026, 10, 7, 17, 0)),
            attachment_year_1=2024,
        )
        self.assertIn("附件是<strong>2024的試題</strong>，", announcement.full_text)

    def test_sidebar_link_and_panel_shown_for_ntnu_tutor(self):
        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, 'data-dashboard-target="oral-exam"')
        self.assertContains(response, '線上口語考試')

    def test_sidebar_link_hidden_for_non_ntnu_tutor(self):
        self.client.force_login(self.maryland_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotIn('data-dashboard-panel="oral-exam"', response.content.decode())

    def test_sidebar_link_hidden_for_tutee(self):
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotIn('data-dashboard-panel="oral-exam"', response.content.decode())

    def test_admin_dashboard_shows_setup_form_and_sidebar_link(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "設定線上口試時間")
        self.assertContains(response, 'data-dashboard-target="oral-exam"')

    def test_admin_can_publish_oral_exam_announcement(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:save_oral_exam_announcement"),
            {"exam_date": "2026-10-27", "registration_deadline": "2026-10-07T17:00", "action": "publish"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        announcement = OralExamAnnouncement.objects.get()
        self.assertEqual(announcement.exam_date, date(2026, 10, 27))
        self.assertTrue(announcement.is_published)
        self.assertEqual(announcement.updated_by, self.admin)
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_ANNOUNCEMENT_PUBLISHED").exists())

    def test_admin_can_unpublish_oral_exam_announcement(self):
        OralExamAnnouncement.objects.create(
            exam_date=date(2026, 10, 27),
            registration_deadline=timezone.make_aware(datetime(2026, 10, 7, 17, 0)),
            is_published=True,
        )
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:save_oral_exam_announcement"),
            {"exam_date": "2026-10-27", "registration_deadline": "2026-10-07T17:00", "action": "unpublish"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        announcement = OralExamAnnouncement.objects.get()
        self.assertFalse(announcement.is_published)
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_ANNOUNCEMENT_UNPUBLISHED").exists())

    def test_saving_again_overwrites_the_single_existing_row(self):
        self.client.force_login(self.admin)
        self.client.post(
            reverse("accounts:save_oral_exam_announcement"),
            {"exam_date": "2026-10-27", "registration_deadline": "2026-10-07T17:00", "action": "publish"},
        )
        self.client.post(
            reverse("accounts:save_oral_exam_announcement"),
            {"exam_date": "2026-11-10", "registration_deadline": "2026-10-20T17:00", "action": "publish"},
        )
        self.assertEqual(OralExamAnnouncement.objects.count(), 1)
        announcement = OralExamAnnouncement.objects.get()
        self.assertEqual(announcement.exam_date, date(2026, 11, 10))

    def test_non_admin_cannot_save_oral_exam_announcement(self):
        self.client.force_login(self.ntnu_tutor)
        response = self.client.post(
            reverse("accounts:save_oral_exam_announcement"),
            {"exam_date": "2026-10-27", "registration_deadline": "2026-10-07T17:00", "action": "publish"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard"))
        self.assertFalse(OralExamAnnouncement.objects.exists())

    def test_tutor_sees_full_text_only_once_published(self):
        OralExamAnnouncement.objects.create(
            exam_date=date(2026, 10, 27),
            registration_deadline=timezone.now() + timedelta(days=30),
            is_published=False,
        )
        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "目前沒有線上口語考試公告")
        self.assertNotIn("將舉行線上語音口試", response.content.decode())

        OralExamAnnouncement.objects.update(is_published=True)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn('<span class="oral-exam-highlight">2026/10/27（二）</span>將舉行線上語音口試', content)
        self.assertIn("戶名：王雪妮", content)

    def test_tutor_does_not_see_the_announcement_after_the_deadline(self):
        """2026-12-14(使用者要求「已截止的公告就不用在呈現了」)。"""
        OralExamAnnouncement.objects.create(
            exam_date=timezone.localdate() - timedelta(days=1),
            registration_deadline=timezone.now() - timedelta(hours=1),
            is_published=True,
        )
        self.client.force_login(self.ntnu_tutor)
        content = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertNotIn("將舉行線上語音口試", content)
        self.assertNotIn("報名開放中", content)
        self.assertIn("目前沒有線上口語考試公告", content)

    def _post_setup(self, **extra):
        data = {"exam_date": "2026-10-27", "registration_deadline": "2026-10-07T17:00", "action": "publish"}
        data.update(extra)
        return self.client.post(reverse("accounts:save_oral_exam_announcement"), data)

    def test_admin_can_upload_a_combined_attachment_and_tutor_can_download_it(self):
        """2026-10-06(使用者澄清「那三個年份只是顯示用，而不是一年一個檔案，附件都是
        三年合併成一個檔案，所以只是為了顯示在公布而已」):三個年份欄位只影響公告文字,
        檔案只有一份、跟年份彼此獨立。"""
        self.client.force_login(self.admin)
        response = self._post_setup(
            attachment_year_1="2024", attachment_year_2="2025", attachment_year_3="2026",
            attachment_file=SimpleUploadedFile("combined.pdf", minimal_pdf_bytes(), content_type="application/pdf"),
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        announcement = OralExamAnnouncement.objects.get()
        self.assertEqual(announcement.attachment_filename, "combined.pdf")
        self.assertEqual(announcement.attachment_years, [2024, 2025, 2026])

        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:download_oral_exam_attachment"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_ATTACHMENT_DOWNLOADED").exists())

    def test_resaving_without_a_new_file_keeps_the_existing_attachment(self):
        self.client.force_login(self.admin)
        self._post_setup(
            attachment_year_1="2024",
            attachment_file=SimpleUploadedFile("combined.pdf", minimal_pdf_bytes(), content_type="application/pdf"),
        )
        self._post_setup(exam_date="2026-11-10", attachment_year_1="2024")
        announcement = OralExamAnnouncement.objects.get()
        self.assertEqual(announcement.exam_date, date(2026, 11, 10))
        self.assertEqual(announcement.attachment_filename, "combined.pdf")
        self.assertTrue(announcement.attachment_file)

    def test_resaving_with_a_new_file_replaces_the_old_one(self):
        self.client.force_login(self.admin)
        self._post_setup(
            attachment_year_1="2024",
            attachment_file=SimpleUploadedFile("old.pdf", minimal_pdf_bytes(), content_type="application/pdf"),
        )
        self._post_setup(
            attachment_year_1="2024",
            attachment_file=SimpleUploadedFile("new.pdf", minimal_pdf_bytes(), content_type="application/pdf"),
        )
        announcement = OralExamAnnouncement.objects.get()
        self.assertEqual(announcement.attachment_filename, "new.pdf")

    def test_attachment_years_and_file_are_independent(self):
        """年份可以先填、檔案晚點補;或者檔案存在但年份還沒填——兩者互不要求對方存在。"""
        self.client.force_login(self.admin)
        self._post_setup(attachment_year_1="2024", attachment_year_2="2025")
        announcement = OralExamAnnouncement.objects.get()
        self.assertEqual(announcement.attachment_years, [2024, 2025])
        self.assertFalse(announcement.attachment_file)
        self.assertIn("附件是<strong>2024﹑2025的試題</strong>，", announcement.full_text)

    def test_invalid_attachment_file_type_is_rejected(self):
        self.client.force_login(self.admin)
        bad_file = SimpleUploadedFile("not-allowed.exe", b"not a real exe", content_type="application/octet-stream")
        response = self._post_setup(attachment_year_1="2024", attachment_file=bad_file)
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        self.assertFalse(OralExamAnnouncement.objects.exists())

    def test_non_ntnu_tutor_and_tutee_cannot_download_attachment(self):
        self.client.force_login(self.admin)
        self._post_setup(
            attachment_year_1="2024",
            attachment_file=SimpleUploadedFile("combined.pdf", minimal_pdf_bytes(), content_type="application/pdf"),
        )
        self.client.force_login(self.maryland_tutor)
        response = self.client.get(reverse("accounts:download_oral_exam_attachment"))
        self.assertEqual(response.status_code, 404)

        # A Tutee never reaches the view body at all — @role_required(Role.TUTOR,
        # Role.ADMIN) redirects away before the NTNU/published checks even run.
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:download_oral_exam_attachment"))
        self.assertEqual(response.status_code, 302)

    def test_download_unpublished_attachment_is_blocked_for_tutor(self):
        self.client.force_login(self.admin)
        self._post_setup(
            attachment_year_1="2024",
            attachment_file=SimpleUploadedFile("combined.pdf", minimal_pdf_bytes(), content_type="application/pdf"),
            action="unpublish",
        )
        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:download_oral_exam_attachment"))
        self.assertEqual(response.status_code, 404)


class OralExamRegistrationTests(TestCase):
    """2026-10-06(使用者要求「如果開放報名，tutor就可以點擊報名，完成兩個欄位 1. 選3個
    時間段 2. 上傳檔案(繳費紀錄) 就可以送出」)。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="ORALREG-ADMIN", password="Admin-password-2026")
        ntnu_roster = RosterEntry.objects.create(
            student_id="ORALREG-NTNU-TUTOR", name_zh="師大老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        self.ntnu_tutor = User.objects.create_user(
            username="ORALREG-NTNU-TUTOR", password="Tutor-password-2026", role=Role.TUTOR, roster_entry=ntnu_roster,
        )
        other_roster = RosterEntry.objects.create(
            student_id="ORALREG-NTNU-TUTOR2", name_zh="師大老師2", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        self.other_ntnu_tutor = User.objects.create_user(
            username="ORALREG-NTNU-TUTOR2", password="Tutor-password-2026", role=Role.TUTOR, roster_entry=other_roster,
        )
        maryland_roster = RosterEntry.objects.create(
            student_id="ORALREG-MD-TUTOR", name_zh="馬里蘭老師", role=Role.TUTOR,
            education_level=EducationLevel.BACHELOR, identity_category=IdentityCategory.LOCAL,
            program=PartnerProgram.objects.get(code="MARYLAND"),
        )
        self.maryland_tutor = User.objects.create_user(
            username="ORALREG-MD-TUTOR", password="Tutor-password-2026", role=Role.TUTOR, roster_entry=maryland_roster,
        )
        self.announcement = OralExamAnnouncement.objects.create(
            exam_date=date(2026, 10, 27),
            # 2026-10-09 修正:原本寫死 2026-10-07 17:00,隨著真實時間推進(現在已經是
            # 2026-10-09)這個截止時間會自然過去,讓整個測試類別的「報名開放中」假設
            # 失效、大量測試改以「報名已截止」分支失敗——改用相對 `timezone.now()` 的
            # 日期,不會隨著測試執行的真實日期而腐化。`test_cannot_register_once_
            # registration_has_closed()` 自己會另外覆寫成過去時間,不受影響。
            registration_deadline=timezone.now() + timedelta(days=60),
            is_published=True,
        )

    def _submit(self, user, **extra):
        """時段改用小時+分鐘兩個 <select>(見 `accounts/forms.py::OralExamTimeSlotField`)
        之後,表單欄位名稱變成 `time_slot_1_0`/`time_slot_1_1` 這種拆開的子欄位——這裡
        仍然讓呼叫端用好讀的 "HH:MM" 字串覆寫(例如 `time_slot_1="09:05"`),由這個
        helper 自己拆成兩個子欄位 POST 上去,不用每個測試都手動拆。"""
        defaults = {"time_slot_1": "09:00", "time_slot_2": "09:30", "time_slot_3": "16:30"}
        payment_proof = extra.pop(
            "payment_proof", SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf")
        )
        data = {}
        for key, default_value in defaults.items():
            hour, minute = extra.pop(key, default_value).split(":")
            data[f"{key}_0"] = hour
            data[f"{key}_1"] = minute
        data["payment_proof"] = payment_proof
        self.client.force_login(user)
        return self.client.post(reverse("accounts:submit_oral_exam_registration"), data)

    def test_finished_oral_exam_resets_settings_after_1730_on_exam_day(self):
        from accounts.services import reset_finished_oral_exam

        self._submit(self.ntnu_tutor)
        tz = timezone.get_current_timezone()
        before = timezone.make_aware(datetime(2026, 10, 27, 17, 29), tz)
        after = timezone.make_aware(datetime(2026, 10, 27, 17, 30), tz)
        self.assertFalse(reset_finished_oral_exam(now=before))
        self.assertTrue(OralExamAnnouncement.objects.exists())
        self.assertTrue(reset_finished_oral_exam(now=after))
        self.assertFalse(OralExamAnnouncement.objects.exists())
        # 報名紀錄保留(以 exam_date 快照),可重複執行不出錯
        self.assertEqual(OralExamRegistration.objects.filter(exam_date=date(2026, 10, 27)).count(), 1)
        self.assertFalse(reset_finished_oral_exam(now=after))
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_AUTO_RESET").exists())

    def test_past_exam_card_lists_registrations_and_exam_list_after_reset(self):
        from accounts.services import reset_finished_oral_exam

        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        registration.review_status = OralExamRegistrationReviewStatus.CONFIRMED
        registration.exam_time = time(9, 0)
        registration.save()
        reset_finished_oral_exam(now=timezone.make_aware(datetime(2026, 10, 27, 18, 0)))
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "2026-10-27口試")
        self.assertContains(response, "過去考試")
        self.assertContains(response, "師大老師")
        self.assertContains(response, "考試時間 / Exam time")

    def test_oral_review_buttons_mark_current_result(self):
        from tutoring.models import QualificationDocument, QualificationStatus

        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        registration.review_status = OralExamRegistrationReviewStatus.CONFIRMED
        registration.exam_time = time(9, 0)
        registration.save()
        QualificationDocument.objects.create(
            tutor=self.ntnu_tutor, file=SimpleUploadedFile("q.pdf", minimal_pdf_bytes()),
            original_filename="q.pdf", status=QualificationStatus.APPROVED,
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "button-success is-active")
        self.assertContains(response, "button-danger is-dimmed")

    def _record_exam_result(self, status, reviewed_on=date(2026, 10, 28)):
        from tutoring.models import QualificationDocument

        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        registration.review_status = OralExamRegistrationReviewStatus.CONFIRMED
        registration.save()
        document = QualificationDocument.objects.create(
            tutor=self.ntnu_tutor, original_filename="線上口試", status=status,
        )
        QualificationDocument.objects.filter(pk=document.pk).update(
            reviewed_at=timezone.make_aware(datetime.combine(reviewed_on, time(10, 0)))
        )

    def test_passed_tutor_sees_result_notice_and_no_next_announcement(self):
        """2026-12-14(使用者要求):通過者看到結果公告,且不再看到下一次公告/報名。"""
        from tutoring.models import QualificationStatus

        User.objects.filter(pk=self.ntnu_tutor.pk).update(name_zh="師大老師")
        self._record_exam_result(QualificationStatus.APPROVED)
        self.client.force_login(self.ntnu_tutor)
        content = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertIn("本系碩士班學生師大老師，學號ORALREG-NTNU-TUTOR，通過本系於2026年10月27日舉行之「華語口語與表達」考試。", content)
        self.assertNotIn("將舉行線上語音口試", content)
        self.assertNotIn("立即報名", content)
        self.assertNotIn("我的報名", content)

    def test_failed_tutor_sees_result_notice_and_still_sees_open_announcement(self):
        from tutoring.models import QualificationStatus

        self._record_exam_result(QualificationStatus.REJECTED)
        OralExamAnnouncement.objects.update(exam_date=date(2027, 3, 1))
        self.client.force_login(self.ntnu_tutor)
        content = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertIn("未通過本系於2026年10月27日舉行之「華語口語與表達」考試。", content)
        self.assertIn("將舉行線上語音口試", content)
        self.assertIn("立即報名", content)

    def test_no_result_notice_without_a_confirmed_registration_or_before_the_exam_date(self):
        from tutoring.models import QualificationDocument, QualificationStatus

        QualificationDocument.objects.create(
            tutor=self.ntnu_tutor, original_filename="q.pdf", status=QualificationStatus.APPROVED,
        )
        QualificationDocument.objects.update(reviewed_at=timezone.now())
        self.client.force_login(self.ntnu_tutor)
        self.assertNotIn("舉行之「華語口語與表達」考試", self.client.get(reverse("accounts:dashboard")).content.decode())
        # 審核日早於考試日:不是這場考試的結果
        QualificationDocument.objects.all().delete()
        self._record_exam_result(QualificationStatus.APPROVED, reviewed_on=date(2026, 10, 20))
        self.assertNotIn("舉行之「華語口語與表達」考試", self.client.get(reverse("accounts:dashboard")).content.decode())

    def test_passed_tutor_cannot_register_again(self):
        from tutoring.models import QualificationStatus

        self._record_exam_result(QualificationStatus.APPROVED)
        OralExamAnnouncement.objects.update(exam_date=date(2027, 3, 1))
        self._submit(self.ntnu_tutor)
        self.assertEqual(OralExamRegistration.objects.count(), 1)

    def test_oral_exam_badge_for_result_review_and_schedule_publication(self):
        """2026-12-14:線上口語考試側邊欄未讀數,點進分頁後清掉。"""
        from tutoring.models import QualificationStatus

        self.client.force_login(self.ntnu_tutor)
        # 新開放的報名公告 → 1
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).context["oral_exam_unread_count"], 1)
        self.client.post(reverse("accounts:mark_dashboard_section_read", args=["ORAL_EXAM"]))
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).context["oral_exam_unread_count"], 0)
        # 管理員登記並公布考試時間、之後給出結果 → 有新變動
        self._record_exam_result(QualificationStatus.REJECTED, reviewed_on=timezone.localdate())
        OralExamRegistration.objects.update(
            reviewed_at=timezone.now(), schedule_published_at=timezone.now(), exam_time=time(9, 0)
        )
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertGreaterEqual(response.context["oral_exam_unread_count"], 2)
        self.assertContains(response, 'data-dashboard-target="oral-exam" data-mark-read-url')

    def test_admin_sidebar_counts_pending_oral_exam_registrations(self):
        self._submit(self.ntnu_tutor)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).context["oral_exam_pending_count"], 1)

    def test_ntnu_tutor_can_submit_a_registration(self):
        response = self._submit(self.ntnu_tutor)
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        registration = OralExamRegistration.objects.get()
        self.assertEqual(registration.tutor, self.ntnu_tutor)
        self.assertEqual(registration.exam_date, date(2026, 10, 27))
        self.assertEqual(registration.time_slot_1, time(9, 0))
        self.assertEqual(registration.payment_proof_filename, "proof.pdf")
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_REGISTRATION_SUBMITTED").exists())

    def test_resubmitting_updates_the_same_registration_not_a_new_one(self):
        self._submit(self.ntnu_tutor)
        self._submit(self.ntnu_tutor, time_slot_1="10:00")
        self.assertEqual(OralExamRegistration.objects.count(), 1)
        registration = OralExamRegistration.objects.get()
        self.assertEqual(registration.time_slot_1, time(10, 0))

    def test_resubmitting_without_a_new_file_keeps_the_existing_payment_proof(self):
        self._submit(self.ntnu_tutor)
        self.client.force_login(self.ntnu_tutor)
        response = self.client.post(
            reverse("accounts:submit_oral_exam_registration"),
            {
                "time_slot_1_0": "10", "time_slot_1_1": "00",
                "time_slot_2_0": "09", "time_slot_2_1": "30",
                "time_slot_3_0": "16", "time_slot_3_1": "30",
            },
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        registration = OralExamRegistration.objects.get()
        self.assertEqual(registration.payment_proof_filename, "proof.pdf")
        self.assertTrue(registration.payment_proof)

    def test_allows_five_minute_increments_not_just_thirty(self):
        """2026-10-06(使用者要求「選時段的分鐘，能不能只列0、5、10、15、20...55」):原本
        限制分鐘只能是 0 或 30,放寬成 5 分鐘為單位後,09:05 這種值應該要能通過。"""
        response = self._submit(self.ntnu_tutor, time_slot_1="09:05")
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        registration = OralExamRegistration.objects.get()
        self.assertEqual(registration.time_slot_1, time(9, 5))

    def test_rejects_slot_not_on_a_five_minute_boundary(self):
        self._submit(self.ntnu_tutor, time_slot_1="09:03")
        self.assertFalse(OralExamRegistration.objects.exists())

    def test_rejects_slot_outside_eight_to_seventeen_range(self):
        self._submit(self.ntnu_tutor, time_slot_1="07:30")
        self.assertFalse(OralExamRegistration.objects.exists())
        self._submit(self.ntnu_tutor, time_slot_3="17:00")
        self.assertFalse(OralExamRegistration.objects.exists())
        # 16:35 isn't rejected by the hour <select> (16 is a valid hour choice) — the
        # overflow-past-17:00 check has to happen in clean() instead.
        self._submit(self.ntnu_tutor, time_slot_3="16:35")
        self.assertFalse(OralExamRegistration.objects.exists())

    def test_rejects_duplicate_slots(self):
        self._submit(self.ntnu_tutor, time_slot_2="09:00")
        self.assertFalse(OralExamRegistration.objects.exists())

    def test_rejects_invalid_attachment_file_type(self):
        bad_file = SimpleUploadedFile("not-allowed.exe", b"not a real exe", content_type="application/octet-stream")
        self._submit(self.ntnu_tutor, payment_proof=bad_file)
        self.assertFalse(OralExamRegistration.objects.exists())

    def test_non_ntnu_tutor_cannot_register(self):
        response = self._submit(self.maryland_tutor)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(OralExamRegistration.objects.exists())

    def test_cannot_register_once_registration_has_closed(self):
        self.announcement.registration_deadline = timezone.now() - timedelta(hours=1)
        self.announcement.save(update_fields=["registration_deadline"])
        response = self._submit(self.ntnu_tutor)
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        self.assertFalse(OralExamRegistration.objects.exists())

    def test_cannot_register_when_announcement_is_not_published(self):
        self.announcement.is_published = False
        self.announcement.save(update_fields=["is_published"])
        response = self._submit(self.ntnu_tutor)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(OralExamRegistration.objects.exists())

    def test_dashboard_shows_registration_form_when_open_and_status_once_submitted(self):
        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "送出報名 / Submit registration")

        self._submit(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "更新報名 / Update registration")
        self.assertContains(response, "已於")

    def test_time_slot_inputs_are_constrained_to_eight_to_sixteen_thirty_in_the_ui(self):
        """2026-10-06(使用者要求「還有時段選擇限制在8-17點」「選時段的分鐘,能不能只列
        0、5、10、15、20...55」):改用 `OralExamTimeSlotField`(見
        `accounts/forms.py`,比照 `tutoring/forms.py::FiveMinuteTimeField` 既有的
        小時+分鐘兩個 `<select>` 寫法)取代原本的 `<input type="time">`,小時只列
        08-16、分鐘只列 00/05/.../55,讓使用者操作上就選不到超出範圍或非 5 分鐘倍數
        的時間(伺服器端的範圍檢查本來就有,這裡測的是前端 widget 的 `<select>` 選項
        有沒有正確設定)。"""
        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        for i in (1, 2, 3):
            self.assertIn(f'name="time_slot_{i}_0"', content)
            self.assertIn(f'name="time_slot_{i}_1"', content)
        # 小時下拉選單只到 08-16(預設值 08 會多帶 selected 屬性,改用 09/16 這種非
        # 預設選項驗證範圍,避免被 `selected` 屬性插在中間打斷字串比對)。
        self.assertIn('<option value="09">09</option>', content)
        self.assertIn('<option value="16">16</option>', content)
        self.assertNotIn('<option value="07">07</option>', content)
        self.assertNotIn('<option value="17">17</option>', content)
        # 分鐘下拉選單只列 5 分鐘的倍數(同理用非預設的 05/55 驗證)。
        self.assertIn('<option value="05">05</option>', content)
        self.assertIn('<option value="55">55</option>', content)
        self.assertNotIn('<option value="01">01</option>', content)
        self.assertNotIn('<option value="03">03</option>', content)

    def test_dashboard_shows_read_only_submission_after_deadline(self):
        self._submit(self.ntnu_tutor)
        self.announcement.registration_deadline = timezone.now() - timedelta(hours=1)
        self.announcement.save(update_fields=["registration_deadline"])
        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("報名已截止，以下是您送出的報名內容。", content)
        self.assertNotIn("送出報名 / Submit registration", content)
        self.assertNotIn("更新報名 / Update registration", content)

    def test_admin_sees_registration_list_with_payment_proof_download(self):
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, self.ntnu_tutor.bilingual_name)
        response = self.client.get(reverse("accounts:download_oral_exam_payment_proof", args=[registration.pk]))
        self.assertEqual(response.status_code, 200)

    def test_time_slot_ranges_show_the_thirty_minute_window_not_just_the_start_time(self):
        """2026-10-06(使用者問「tutor選三個口試時段，在admin介面會出現＋30分嗎？」):
        Admin 的報名清單原本只顯示起始時間,容易誤會成單一時間點。"""
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        self.assertEqual(registration.time_slot_ranges, ["09:00–09:30", "09:30–10:00", "16:30–17:00"])
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("09:00–09:30", content)
        self.assertIn("16:30–17:00", content)

    def test_other_tutor_cannot_download_someone_elses_payment_proof(self):
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        self.client.force_login(self.other_ntnu_tutor)
        response = self.client.get(reverse("accounts:download_oral_exam_payment_proof", args=[registration.pk]))
        self.assertEqual(response.status_code, 404)

    def test_tutor_can_download_their_own_payment_proof(self):
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        response = self.client.get(reverse("accounts:download_oral_exam_payment_proof", args=[registration.pk]))
        self.assertEqual(response.status_code, 200)

    def test_admin_can_confirm_a_registration_with_a_note(self):
        """2026-10-07(使用者要求「報名清單最右側多一個欄位「登記」...如果admin檢查可以，
        狀態就顯示已登記」,當天再要求「可以紀錄留言」)。"""
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:review_oral_exam_registration", args=[registration.pk]),
            {"action": "confirm", "note": "已核對繳費紀錄"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        registration.refresh_from_db()
        self.assertTrue(registration.is_confirmed)
        self.assertEqual(registration.reviewed_by, self.admin)
        self.assertIsNotNone(registration.reviewed_at)
        self.assertEqual(registration.review_note, "已核對繳費紀錄")
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_REGISTRATION_CONFIRMED").exists())

    def test_admin_can_request_additional_documents(self):
        """2026-10-07(使用者要求「補件」按鈕)。"""
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:review_oral_exam_registration", args=[registration.pk]),
            {"action": "revise", "note": "繳費紀錄看不清楚，請重新上傳"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        registration.refresh_from_db()
        self.assertTrue(registration.needs_revision)
        self.assertFalse(registration.is_confirmed)
        self.assertEqual(registration.review_note, "繳費紀錄看不清楚，請重新上傳")
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_REGISTRATION_NEEDS_REVISION").exists())

    def test_non_admin_cannot_confirm_a_registration(self):
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        self.client.force_login(self.ntnu_tutor)
        response = self.client.post(
            reverse("accounts:review_oral_exam_registration", args=[registration.pk]), {"action": "confirm"},
        )
        self.assertNotEqual(response.status_code, 200)
        registration.refresh_from_db()
        self.assertFalse(registration.is_confirmed)

    def test_tutor_cannot_update_a_confirmed_registration_even_while_registration_is_open(self):
        """使用者原話:「如果admin檢查可以，狀態就顯示已登記，然後tutor介面就不能再更改
        時間端了」——鎖定跟「報名是否還在開放期間內」無關,只跟「有沒有被登記」有關。"""
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        registration.review_status = OralExamRegistrationReviewStatus.CONFIRMED
        registration.reviewed_by = self.admin
        registration.reviewed_at = timezone.now()
        registration.save(update_fields=["review_status", "reviewed_by", "reviewed_at"])
        self._submit(self.ntnu_tutor, time_slot_1="10:00")
        registration.refresh_from_db()
        self.assertEqual(registration.time_slot_1, time(9, 0))

    def test_tutor_can_still_update_a_registration_after_being_asked_for_revision(self):
        """「補件」跟「登記」不同,刻意不鎖定——老師要能依管理員的留言補件重新送出。"""
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        registration.review_status = OralExamRegistrationReviewStatus.NEEDS_REVISION
        registration.review_note = "請重新上傳繳費紀錄"
        registration.reviewed_by = self.admin
        registration.reviewed_at = timezone.now()
        registration.save(update_fields=["review_status", "review_note", "reviewed_by", "reviewed_at"])
        self._submit(self.ntnu_tutor, time_slot_1="10:00")
        registration.refresh_from_db()
        self.assertEqual(registration.time_slot_1, time(10, 0))

    def test_dashboard_shows_confirmed_registration_as_read_only_even_when_registration_is_open(self):
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        registration.review_status = OralExamRegistrationReviewStatus.CONFIRMED
        registration.reviewed_by = self.admin
        registration.reviewed_at = timezone.now()
        registration.save(update_fields=["review_status", "reviewed_by", "reviewed_at"])
        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("管理員已完成登記核對，時段與繳費紀錄無法再修改。", content)
        self.assertNotIn('name="time_slot_1_0"', content)

    def test_dashboard_shows_revision_note_and_still_shows_editable_form(self):
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        registration.review_status = OralExamRegistrationReviewStatus.NEEDS_REVISION
        registration.review_note = "請重新上傳繳費紀錄"
        registration.reviewed_by = self.admin
        registration.reviewed_at = timezone.now()
        registration.save(update_fields=["review_status", "review_note", "reviewed_by", "reviewed_at"])
        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("管理員要求補件", content)
        self.assertIn("請重新上傳繳費紀錄", content)
        self.assertIn('name="time_slot_1_0"', content)

    def test_admin_dashboard_shows_review_buttons_until_decided_then_shows_status_and_revert(self):
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        self.client.force_login(self.admin)
        review_url = reverse("accounts:review_oral_exam_registration", args=[registration.pk])
        revert_url = reverse("accounts:revert_oral_exam_registration", args=[registration.pk])
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn(review_url, content)
        self.assertNotIn(revert_url, content)
        self.client.post(review_url, {"action": "confirm", "note": "沒問題"})
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("已登記 / Confirmed", content)
        self.assertIn("沒問題", content)
        self.assertIn(revert_url, content)
        self.assertNotIn(review_url, content)

    def test_admin_can_revert_a_confirmed_registration(self):
        """2026-10-07(使用者要求「登記狀態也加個撤回功能好了」)。"""
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        registration.review_status = OralExamRegistrationReviewStatus.CONFIRMED
        registration.review_note = "沒問題"
        registration.reviewed_by = self.admin
        registration.reviewed_at = timezone.now()
        registration.exam_time, registration.exam_order = time(9, 0), 1
        registration.save(
            update_fields=["review_status", "review_note", "reviewed_by", "reviewed_at", "exam_time", "exam_order"],
        )
        self.client.force_login(self.admin)
        response = self.client.post(reverse("accounts:revert_oral_exam_registration", args=[registration.pk]))
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        registration.refresh_from_db()
        self.assertEqual(registration.review_status, OralExamRegistrationReviewStatus.PENDING)
        self.assertEqual(registration.review_note, "")
        self.assertIsNone(registration.reviewed_by)
        self.assertIsNone(registration.reviewed_at)
        self.assertIsNone(registration.exam_time)
        self.assertIsNone(registration.exam_order)
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_REGISTRATION_REVERTED").exists())

    def test_non_admin_cannot_revert_a_registration(self):
        self._submit(self.ntnu_tutor)
        registration = OralExamRegistration.objects.get()
        self.client.force_login(self.ntnu_tutor)
        response = self.client.post(reverse("accounts:revert_oral_exam_registration", args=[registration.pk]))
        self.assertNotEqual(response.status_code, 200)

    def _create_confirmed_registration(self, tutor, slot1, slot2, slot3):
        """2026-10-07(使用者要求新增「考試名單」):直接用 ORM 建立已登記的報名,
        不經過 `_submit()`/表單驗證,方便建構表單原本不允許的邊界情境(例如三個
        時段重複)來測試排程演算法本身在真的排不進去時的行為。"""
        registration = OralExamRegistration.objects.create(
            tutor=tutor, exam_date=self.announcement.exam_date,
            time_slot_1=slot1, time_slot_2=slot2, time_slot_3=slot3,
            payment_proof=SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf"),
            payment_proof_filename="proof.pdf",
            review_status=OralExamRegistrationReviewStatus.CONFIRMED,
            reviewed_by=self.admin, reviewed_at=timezone.now(),
        )
        return registration

    def test_schedule_oral_exam_arranges_confirmed_registrations_without_conflicts(self):
        """三位老師都在 11:00 有重複的可口試時段(比照本機 demo 帳號實測用的資料),
        排程演算法應該要能各自排到不衝突的考試時間,不是只有先搶先贏撞上就放棄。"""
        self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(11, 0), time(12, 0))
        self._create_confirmed_registration(self.other_ntnu_tutor, time(9, 0), time(11, 0), time(13, 30))
        third_roster = RosterEntry.objects.create(
            student_id="ORALREG-NTNU-TUTOR3", name_zh="師大老師3", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        third_tutor = User.objects.create_user(
            username="ORALREG-NTNU-TUTOR3", password="Tutor-password-2026", role=Role.TUTOR, roster_entry=third_roster,
        )
        self._create_confirmed_registration(third_tutor, time(10, 0), time(11, 0), time(14, 0))

        scheduled, unscheduled = schedule_oral_exam_registrations(self.announcement.exam_date)
        self.assertEqual(unscheduled, [])
        self.assertEqual(len(scheduled), 3)
        times = [registration.exam_time for registration in scheduled]
        self.assertEqual(len(set(times)), 3)
        self.assertEqual(times, sorted(times))
        self.assertEqual([registration.exam_order for registration in scheduled], [1, 2, 3])
        for registration in scheduled:
            registration.refresh_from_db()
            self.assertIsNotNone(registration.exam_time)
            self.assertIsNotNone(registration.exam_order)

    def test_schedule_oral_exam_only_includes_confirmed_registrations(self):
        self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(9, 0), time(10, 0))
        OralExamRegistration.objects.create(
            tutor=self.other_ntnu_tutor, exam_date=self.announcement.exam_date,
            time_slot_1=time(8, 0), time_slot_2=time(9, 0), time_slot_3=time(10, 0),
            payment_proof=SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf"),
            payment_proof_filename="proof.pdf",
        )
        scheduled, unscheduled = schedule_oral_exam_registrations(self.announcement.exam_date)
        self.assertEqual(unscheduled, [])
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0].tutor, self.ntnu_tutor)

    def test_schedule_oral_exam_leaves_unresolvable_conflicts_unscheduled(self):
        """三位老師的三個時段都填一樣的時間,總共只生得出 2 個不同的候選考試起始時間
        (時段開始/時段開始+15分),第三位理當排不進去。"""
        for index in range(3):
            roster = RosterEntry.objects.create(
                student_id=f"ORALREG-CONFLICT-{index}", name_zh=f"衝突老師{index}", role=Role.TUTOR,
                education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
            )
            tutor = User.objects.create_user(
                username=f"ORALREG-CONFLICT-{index}", password="Tutor-password-2026", role=Role.TUTOR,
                roster_entry=roster,
            )
            self._create_confirmed_registration(tutor, time(8, 0), time(8, 0), time(8, 0))

        scheduled, unscheduled = schedule_oral_exam_registrations(self.announcement.exam_date)
        self.assertEqual(len(scheduled), 2)
        self.assertEqual(len(unscheduled), 1)
        self.assertIsNone(unscheduled[0].exam_time)
        self.assertIsNone(unscheduled[0].exam_order)

    def test_admin_can_trigger_scheduling_from_the_dashboard(self):
        self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(11, 0), time(12, 0))
        self.client.force_login(self.admin)
        response = self.client.post(reverse("accounts:schedule_oral_exam"))
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        registration = OralExamRegistration.objects.get(tutor=self.ntnu_tutor)
        self.assertEqual(registration.exam_time, time(8, 0))
        self.assertEqual(registration.exam_order, 1)
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_SCHEDULED").exists())

    def _pending_registration(self, tutor, slot1=time(8, 0), slot2=time(9, 0), slot3=time(10, 0)):
        registration = self._create_confirmed_registration(tutor, slot1, slot2, slot3)
        registration.review_status = OralExamRegistrationReviewStatus.PENDING
        registration.reviewed_by = None
        registration.reviewed_at = None
        registration.save(update_fields=["review_status", "reviewed_by", "reviewed_at"])
        return registration

    def test_arrange_confirms_registration_sets_time_and_link_and_orders_by_time(self):
        """報名清單按「安排」(2026-11-12):同時登記、設定考試時間與視訊連結並列入考試名單;順序依時間排。"""
        late = self._pending_registration(self.ntnu_tutor)
        other_user = User.objects.create_user(
            username="MANUAL-EXAM-TUTOR2", password="Tutor-password-2026", role=Role.TUTOR, name_zh="手動排考老師二",
        )
        early = self._pending_registration(other_user)
        self.client.force_login(self.admin)
        url = lambda reg: reverse("accounts:arrange_oral_exam_registration", args=[reg.pk])

        self.client.post(url(late), {"exam_time": "14:30", "meet_link": "https://meet.google.com/aaa-bbbb-ccc", "note": "請準時"})
        response = self.client.post(url(early), {"exam_time": "09:05"})
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        late.refresh_from_db()
        early.refresh_from_db()
        self.assertTrue(late.is_confirmed and early.is_confirmed)
        self.assertEqual(late.meet_link, "https://meet.google.com/aaa-bbbb-ccc")
        self.assertEqual(late.review_note, "請準時")
        self.assertEqual(late.reviewed_by, self.admin)
        self.assertEqual((early.exam_order, late.exam_order), (1, 2))
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_TIME_SET").exists())
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_REGISTRATION_CONFIRMED").exists())

        # 已登記者可再編輯時間與連結,不動審核資訊;順序跟著時間重排
        self.client.post(url(late), {"exam_time": "08:00", "meet_link": ""})
        late.refresh_from_db()
        early.refresh_from_db()
        self.assertEqual((late.exam_order, early.exam_order), (1, 2))
        self.assertEqual(late.meet_link, "")
        self.assertEqual(late.review_note, "請準時")

    def test_arrange_rejects_missing_time_bad_link_and_non_admin(self):
        registration = self._pending_registration(self.ntnu_tutor)
        url = reverse("accounts:arrange_oral_exam_registration", args=[registration.pk])
        self.client.force_login(self.admin)
        self.client.post(url, {"exam_time": ""})
        self.client.post(url, {"exam_time": "25:99"})
        self.client.post(url, {"exam_time": "09:00", "meet_link": "not-a-url"})
        registration.refresh_from_db()
        self.assertFalse(registration.is_confirmed)
        self.assertIsNone(registration.exam_time)

        self.client.force_login(self.ntnu_tutor)
        response = self.client.post(url, {"exam_time": "09:00"})
        self.assertNotEqual(response.status_code, 200)
        registration.refresh_from_db()
        self.assertFalse(registration.is_confirmed)

    def test_other_requires_a_note_and_does_not_lock_the_registration(self):
        registration = self._pending_registration(self.ntnu_tutor)
        url = reverse("accounts:review_oral_exam_registration", args=[registration.pk])
        self.client.force_login(self.admin)
        self.client.post(url, {"action": "other", "note": "  "})
        registration.refresh_from_db()
        self.assertEqual(registration.review_status, OralExamRegistrationReviewStatus.PENDING)

        self.client.post(url, {"action": "other", "note": "已電話聯絡，稍後再安排"})
        registration.refresh_from_db()
        self.assertEqual(registration.review_status, OralExamRegistrationReviewStatus.OTHER)
        self.assertEqual(registration.review_note, "已電話聯絡，稍後再安排")
        self.assertFalse(registration.is_confirmed)

        self.client.force_login(self.ntnu_tutor)
        dashboard = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertIn("已電話聯絡，稍後再安排", dashboard)

    def test_registration_list_shows_arrange_revise_other_buttons_and_dialog(self):
        registration = self._pending_registration(self.ntnu_tutor)
        self.client.force_login(self.admin)
        content = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertIn("安排 / Arrange", content)
        self.assertIn("補件 / Needs revision", content)
        self.assertIn("其他 / Other", content)
        self.assertIn(f'id="arrange-dialog-{registration.pk}"', content)
        self.assertIn(reverse("accounts:arrange_oral_exam_registration", args=[registration.pk]), content)
        self.assertNotIn("登記 / Confirm</button>", content)
        self.assertNotIn(reverse("accounts:schedule_oral_exam"), content)

    def test_exam_schedule_card_lists_only_confirmed_and_is_editable(self):
        confirmed = self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(11, 0), time(12, 0))
        pending_user = User.objects.create_user(
            username="MANUAL-EXAM-TUTOR3", password="Tutor-password-2026", role=Role.TUTOR, name_zh="尚未安排老師",
        )
        self._pending_registration(pending_user)
        self.client.force_login(self.admin)
        card = self.client.get(reverse("accounts:dashboard")).context["oral_exam_scheduled_registrations"]
        self.assertEqual([row.pk for row in card], [confirmed.pk])

    def test_bulk_edit_saves_all_times_and_links_at_once_or_nothing(self):
        first = self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(9, 0), time(10, 0))
        other_user = User.objects.create_user(
            username="BULK-EXAM-TUTOR2", password="Tutor-password-2026", role=Role.TUTOR, name_zh="批次編輯老師二",
        )
        second = self._create_confirmed_registration(other_user, time(8, 0), time(9, 0), time(10, 0))
        self.client.force_login(self.admin)
        url = reverse("accounts:save_oral_exam_schedule")
        content = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertIn(f'name="exam_time_{first.pk}"', content)
        self.assertIn("編輯 / Edit", content)

        response = self.client.post(url, {
            f"exam_time_{first.pk}": "10:00", f"meet_link_{first.pk}": "https://meet.google.com/aaa",
            f"exam_time_{second.pk}": "09:00", f"meet_link_{second.pk}": "",
        })
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.exam_time, second.exam_time), (time(10, 0), time(9, 0)))
        self.assertEqual((second.exam_order, first.exam_order), (1, 2))
        self.assertEqual(first.meet_link, "https://meet.google.com/aaa")
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_SCHEDULE_EDITED").exists())

        # 任何一列無效 → 整批不儲存
        self.client.post(url, {
            f"exam_time_{first.pk}": "11:00", f"meet_link_{first.pk}": "",
            f"exam_time_{second.pk}": "bad", f"meet_link_{second.pk}": "",
        })
        first.refresh_from_db()
        self.assertEqual(first.exam_time, time(10, 0))

    def test_publish_makes_exam_time_and_link_visible_to_the_tutor_only_afterwards(self):
        registration = self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(9, 0), time(10, 0))
        registration.exam_time = time(9, 30)
        registration.meet_link = "https://meet.google.com/zzz-yyyy-xxx"
        registration.save(update_fields=["exam_time", "meet_link"])
        unscheduled_user = User.objects.create_user(
            username="PUBLISH-EXAM-TUTOR2", password="Tutor-password-2026", role=Role.TUTOR, name_zh="未設時間老師",
        )
        no_time = self._create_confirmed_registration(unscheduled_user, time(8, 0), time(9, 0), time(10, 0))

        self.client.force_login(self.ntnu_tutor)
        before = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertNotIn("meet.google.com/zzz-yyyy-xxx", before)
        self.assertNotIn("09:30", before)

        self.client.force_login(self.admin)
        self.client.post(reverse("accounts:publish_oral_exam_schedule"))
        registration.refresh_from_db()
        no_time.refresh_from_db()
        self.assertTrue(registration.is_schedule_published)
        self.assertIsNone(no_time.schedule_published_at)
        self.assertTrue(AuditLog.objects.filter(event_type="ORAL_EXAM_SCHEDULE_PUBLISHED").exists())

        self.client.force_login(self.ntnu_tutor)
        after = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertIn("meet.google.com/zzz-yyyy-xxx", after)
        self.assertIn("09:30", after)

        self.client.force_login(self.admin)
        self.client.post(reverse("accounts:unpublish_oral_exam_schedule"))
        self.client.force_login(self.ntnu_tutor)
        self.assertNotIn("meet.google.com/zzz-yyyy-xxx", self.client.get(reverse("accounts:dashboard")).content.decode())

    def test_revert_clears_publication_and_non_admin_cannot_publish_or_edit(self):
        registration = self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(9, 0), time(10, 0))
        registration.exam_time = time(9, 0)
        registration.schedule_published_at = timezone.now()
        registration.save(update_fields=["exam_time", "schedule_published_at"])
        self.client.force_login(self.ntnu_tutor)
        for name in ("publish_oral_exam_schedule", "unpublish_oral_exam_schedule", "save_oral_exam_schedule"):
            self.assertNotEqual(self.client.post(reverse(f"accounts:{name}")).status_code, 200)
        registration.refresh_from_db()
        self.assertTrue(registration.is_schedule_published)

        self.client.force_login(self.admin)
        self.client.post(reverse("accounts:revert_oral_exam_registration", args=[registration.pk]))
        registration.refresh_from_db()
        self.assertIsNone(registration.schedule_published_at)
        self.assertIsNone(registration.exam_time)

    def test_payment_proof_filename_wraps_instead_of_overflowing(self):
        self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(11, 0), time(12, 0))
        self.client.force_login(self.admin)
        content = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertIn('class="payment-proof-filename"', content)

    def test_non_admin_cannot_trigger_scheduling(self):
        self.client.force_login(self.ntnu_tutor)
        response = self.client.post(reverse("accounts:schedule_oral_exam"))
        self.assertNotEqual(response.status_code, 200)

    def test_admin_dashboard_shows_exam_schedule_card_with_required_columns(self):
        self.ntnu_tutor.email = "oralreg-tutor@example.com"
        self.ntnu_tutor.save(update_fields=["email"])
        self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(11, 0), time(12, 0))
        self.client.force_login(self.admin)
        self.client.post(reverse("accounts:schedule_oral_exam"))
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("考試名單", content)
        self.assertIn(self.ntnu_tutor.username, content)
        self.assertIn(self.ntnu_tutor.bilingual_name, content)
        self.assertIn(self.ntnu_tutor.email, content)
        self.assertIn("08:00", content)

    def test_admin_can_save_a_meeting_link_for_a_scheduled_registration(self):
        """2026-10-09(使用者要求「考試名單右側多加兩個欄位：1. 可以讓助教放上google
        meet連結」)。"""
        self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(11, 0), time(12, 0))
        registration = OralExamRegistration.objects.get()
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:save_oral_exam_meet_link", args=[registration.pk]),
            {"meet_link": "https://meet.google.com/abc-defg-hij"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        registration.refresh_from_db()
        self.assertEqual(registration.meet_link, "https://meet.google.com/abc-defg-hij")

    def test_invalid_meeting_link_is_rejected(self):
        self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(11, 0), time(12, 0))
        registration = OralExamRegistration.objects.get()
        self.client.force_login(self.admin)
        self.client.post(
            reverse("accounts:save_oral_exam_meet_link", args=[registration.pk]), {"meet_link": "not a url"},
        )
        registration.refresh_from_db()
        self.assertEqual(registration.meet_link, "")

    def test_non_admin_cannot_save_a_meeting_link(self):
        self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(11, 0), time(12, 0))
        registration = OralExamRegistration.objects.get()
        self.client.force_login(self.ntnu_tutor)
        response = self.client.post(
            reverse("accounts:save_oral_exam_meet_link", args=[registration.pk]),
            {"meet_link": "https://meet.google.com/abc-defg-hij"},
        )
        self.assertNotEqual(response.status_code, 200)

    def test_marking_oral_exam_as_passed_approves_the_qualification_document(self):
        """2026-10-09(使用者要求「口語是否通過（手動作業，如果按通過就代表口語能力證明
        直接通過...)」):重用既有的 `accounts:review_qualification`,不是另外做一套。"""
        self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(11, 0), time(12, 0))
        document = QualificationDocument.objects.create(
            tutor=self.ntnu_tutor,
            file=SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf"),
            original_filename="proof.pdf",
        )
        self.client.force_login(self.admin)
        self.client.post(reverse("accounts:schedule_oral_exam"))
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertIn(reverse("accounts:review_qualification", args=[document.pk]), response.content.decode())
        response = self.client.post(
            reverse("accounts:review_qualification", args=[document.pk]),
            {"action": "approve", "next": "oral-exam"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        document.refresh_from_db()
        self.assertEqual(document.status, QualificationStatus.APPROVED)
        self.assertEqual(document.reviewed_by, self.admin)

    def test_marking_oral_exam_as_failed_rejects_the_qualification_document(self):
        self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(11, 0), time(12, 0))
        document = QualificationDocument.objects.create(
            tutor=self.ntnu_tutor,
            file=SimpleUploadedFile("proof.pdf", minimal_pdf_bytes(), content_type="application/pdf"),
            original_filename="proof.pdf",
        )
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("accounts:review_qualification", args=[document.pk]),
            {"action": "reject", "next": "oral-exam"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        document.refresh_from_db()
        self.assertEqual(document.status, QualificationStatus.REJECTED)

    def test_exam_schedule_shows_pass_fail_buttons_even_without_an_uploaded_document(self):
        """2026-12-01:線上口試取得資格的老師常沒上傳過證明檔,欄位仍要有通過/未通過按鈕。"""
        self._create_confirmed_registration(self.ntnu_tutor, time(8, 0), time(11, 0), time(12, 0))
        self.client.force_login(self.admin)
        self.client.post(reverse("accounts:schedule_oral_exam"))
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "尚未上傳口語能力證明")
        self.assertContains(response, reverse("accounts:review_oral_exam_tutor", args=[self.ntnu_tutor.pk]))

    def test_pass_or_fail_without_a_document_creates_a_fileless_record_and_reviews_it(self):
        from tutoring.models import QualificationDocument, QualificationStatus

        self.client.force_login(self.admin)
        url = reverse("accounts:review_oral_exam_tutor", args=[self.ntnu_tutor.pk])
        response = self.client.post(url, {"action": "approve", "next": "oral-exam"})
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        document = QualificationDocument.objects.get(tutor=self.ntnu_tutor)
        self.assertEqual(document.status, QualificationStatus.APPROVED)
        self.assertFalse(document.file)
        self.assertEqual(document.reviewed_by, self.admin)
        self.assertTrue(AuditLog.objects.filter(event_type="QUALIFICATION_REVIEWED").exists())
        # 之後仍可改判為未通過,不會重複建立紀錄
        self.client.post(url, {"action": "reject", "next": "oral-exam"})
        self.assertEqual(QualificationDocument.objects.filter(tutor=self.ntnu_tutor).count(), 1)
        document.refresh_from_db()
        self.assertEqual(document.status, QualificationStatus.REJECTED)
        # 沒有檔案就不提供下載
        self.assertEqual(self.client.get(reverse("accounts:download_qualification", args=[document.pk])).status_code, 404)
        # 管理員行政檔案與審核清單不會因為沒有檔案而出錯
        self.assertEqual(self.client.get(reverse("accounts:admin_user_profile", args=[self.ntnu_tutor.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).status_code, 200)

    def test_non_admin_cannot_review_oral_exam_tutor(self):
        self.client.force_login(self.ntnu_tutor)
        response = self.client.post(
            reverse("accounts:review_oral_exam_tutor", args=[self.ntnu_tutor.pk]), {"action": "approve"}
        )
        self.assertNotEqual(response.status_code, 200)
        from tutoring.models import QualificationDocument
        self.assertFalse(QualificationDocument.objects.filter(tutor=self.ntnu_tutor).exists())

    def _create_n_submitted_registrations(self, n):
        """2026-10-09(使用者要求「每次安排考試最多20人...已經滿了先停止報名」,接著
        澄清「如果讓他們報名...他們都已經繳費了，所以我才說要從報名人數開始擋」):
        製造 n 位**單純送出、完全沒被 Admin 登記(CONFIRMED)**的報名——上限要算的是
        「已送出報名」的總數,不是已登記人數,這裡故意全部維持 `PENDING`,確保測試能
        真正驗證「連還沒登記的報名也算進上限」這個修正重點,而不是意外測成舊版「只看
        已登記人數」的邏輯。"""
        for index in range(n):
            roster = RosterEntry.objects.create(
                student_id=f"ORALREG-CAP-{index}", name_zh=f"滿額老師{index}", role=Role.TUTOR,
                education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
            )
            tutor = User.objects.create_user(
                username=f"ORALREG-CAP-{index}", password="Tutor-password-2026", role=Role.TUTOR,
                roster_entry=roster,
            )
            self._submit(tutor)

    def test_dashboard_shows_registered_count_label(self):
        self._submit(self.ntnu_tutor)
        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "目前報名人數（1/20）")

    def test_new_registration_is_rejected_once_submission_cap_is_reached_even_without_any_confirmation(self):
        self._create_n_submitted_registrations(20)
        self.assertEqual(
            OralExamRegistration.objects.filter(review_status=OralExamRegistrationReviewStatus.CONFIRMED).count(), 0,
        )
        response = self._submit(self.ntnu_tutor)
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        self.assertFalse(OralExamRegistration.objects.filter(tutor=self.ntnu_tutor).exists())

    def test_existing_registrant_can_still_update_when_submission_cap_is_reached(self):
        self._submit(self.ntnu_tutor)
        self._create_n_submitted_registrations(20)
        response = self._submit(self.ntnu_tutor, time_slot_1="10:00")
        self.assertRedirects(response, reverse("accounts:dashboard") + "#oral-exam")
        registration = OralExamRegistration.objects.get(tutor=self.ntnu_tutor)
        self.assertEqual(registration.time_slot_1, time(10, 0))

    def test_dashboard_hides_registration_form_when_full_for_a_brand_new_registrant(self):
        self._create_n_submitted_registrations(20)
        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("報名已額滿", content)
        self.assertNotIn('name="time_slot_1_0"', content)

    def test_dashboard_still_shows_editable_form_when_full_but_tutor_already_registered(self):
        self._submit(self.ntnu_tutor)
        self._create_n_submitted_registrations(20)
        self.client.force_login(self.ntnu_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertNotIn("報名已額滿", content)
        self.assertIn('name="time_slot_1_0"', content)


class DashboardSectionNotificationTests(TestCase):
    """2026-10-03(使用者要求「admin審核/紀錄的資料，tutor/tutee左側欄位對應的功能會有
    提示嗎？」):口語能力證明審核、課程審核、課堂通報/異常回報被標記已紀錄之後,
    Tutor/Tutee 的側邊欄原本完全不會冒出任何提示。比照公告欄既有的「記錄上次查看時間、
    比對這段期間有沒有新變動」做法,新增 `DashboardReadState`(用 `section` 區分口語能力
    證明/輔導時數/異常回報三個分類,而不是像公告欄那樣每人只有一筆)。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="DASHNOTIFY-ADMIN", password="Admin-password-2026")
        self.tutor = User.objects.create_user(
            username="DASHNOTIFY-TUTOR", password="Tutor-password-2026", role=Role.TUTOR
        )
        self.tutee = User.objects.create_user(
            username="DASHNOTIFY-TUTEE", password="Tutee-password-2026", role=Role.TUTEE
        )
        self.semester = Semester.objects.create(
            name_zh="DASHNOTIFY 測試學期", name_en="dashnotify test semester",
            starts_on=timezone.localdate() - timedelta(days=7), ends_on=timezone.localdate() + timedelta(days=90),
            is_active=False,
        )
        self.pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)

    def test_release_results_badge_for_counterpart_request_and_decision(self):
        """2026-12-14:對方提出申請、或處理結果出爐,都要在「解除配對結果」冒出提示。"""
        request_row = PairingReleaseRequest.objects.create(
            pairing=self.pairing, requested_by=self.tutor, reason=PairingReleaseReason.NO_SHOW,
        )
        self.client.force_login(self.tutee)
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).context["release_results_unread_count"], 1)
        self.client.force_login(self.tutor)  # 申請人自己:尚未有結果,不提示
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).context["release_results_unread_count"], 0)
        PairingReleaseRequest.objects.filter(pk=request_row.pk).update(
            status=PairingReleaseStatus.REJECTED, reviewed_at=timezone.now()
        )
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).context["release_results_unread_count"], 1)
        self.client.post(reverse("accounts:mark_dashboard_section_read", args=["RELEASE_RESULTS"]))
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).context["release_results_unread_count"], 0)

    def test_schedule_badge_for_classes_created_or_cancelled_by_the_other_party(self):
        session = ClassSession.objects.create(
            pairing=self.pairing, class_date=timezone.localdate() + timedelta(days=3), start_time=time(10),
            duration=Decimal("1.0"), created_by=self.tutor,
        )
        self.client.force_login(self.tutor)  # 自己排的課不提示
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).context["schedule_unread_count"], 0)
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.context["schedule_unread_count"], 1)
        self.assertContains(response, 'data-dashboard-target="schedule" data-mark-read-url')
        self.client.post(reverse("accounts:mark_dashboard_section_read", args=["SCHEDULE"]))
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).context["schedule_unread_count"], 0)
        ClassSession.objects.filter(pk=session.pk).update(
            status=ClassSessionStatus.CANCELLED, cancelled_by=self.tutor, cancelled_at=timezone.now()
        )
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).context["schedule_unread_count"], 1)

    def test_qualification_badge_appears_after_decision_and_clears_after_viewing(self):
        QualificationDocument.objects.create(
            tutor=self.tutor, file="q.pdf", original_filename="q.pdf",
            status=QualificationStatus.APPROVED, reviewed_by=self.admin, reviewed_at=timezone.now(),
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.context["qualification_unread_count"], 1)
        self.assertContains(response, 'data-dashboard-target="qualification" data-mark-read-url')

        self.client.post(reverse("accounts:mark_dashboard_section_read", args=["QUALIFICATION"]))
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.context["qualification_unread_count"], 0)

    def test_qualification_badge_absent_when_never_reviewed(self):
        QualificationDocument.objects.create(
            tutor=self.tutor, file="q.pdf", original_filename="q.pdf", status=QualificationStatus.PENDING,
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.context["qualification_unread_count"], 0)

    def test_hours_badge_counts_new_class_review_decisions_for_both_roles(self):
        session = ClassSession.objects.create(
            pairing=self.pairing, class_date=timezone.localdate(), start_time=time(10), duration=Decimal("1.0"),
            created_by=self.tutor,
        )
        review = ClassReview.objects.create(session=session, status=ClassReviewStatus.APPROVED)
        ClassReviewDecision.objects.create(
            review=review, status=ClassReviewStatus.APPROVED, note="", reviewed_by=self.admin
        )
        for user in (self.tutor, self.tutee):
            self.client.force_login(user)
            response = self.client.get(reverse("accounts:dashboard"))
            self.assertEqual(response.context["hours_unread_count"], 1)
            self.client.post(reverse("accounts:mark_dashboard_section_read", args=["HOURS"]))
            response = self.client.get(reverse("accounts:dashboard"))
            self.assertEqual(response.context["hours_unread_count"], 0)

    def test_hours_badge_counts_resolved_class_alerts(self):
        session = ClassSession.objects.create(
            pairing=self.pairing, class_date=timezone.localdate(), start_time=time(10), duration=Decimal("1.0"),
            created_by=self.tutor,
        )
        ClassAlert.objects.create(
            session=session, reporter=self.tutor, subject=self.tutee, reason=ClassAlertReason.ABSENT,
            status=ClassAlertStatus.RESOLVED, resolved_by=self.admin, resolved_at=timezone.now(),
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.context["hours_unread_count"], 1)

    def test_hours_badge_ignores_decisions_already_seen(self):
        session = ClassSession.objects.create(
            pairing=self.pairing, class_date=timezone.localdate(), start_time=time(10), duration=Decimal("1.0"),
            created_by=self.tutor,
        )
        review = ClassReview.objects.create(session=session, status=ClassReviewStatus.APPROVED)
        ClassReviewDecision.objects.create(
            review=review, status=ClassReviewStatus.APPROVED, note="", reviewed_by=self.admin
        )
        # 已讀時間設在未來,代表「剛剛才看過」,這筆決定不該被算成新的。
        self.client.force_login(self.tutor)
        self.client.post(reverse("accounts:mark_dashboard_section_read", args=["HOURS"]))
        DashboardReadState.objects.filter(user=self.tutor, section="HOURS").update(
            last_viewed_at=timezone.now() + timedelta(minutes=5)
        )
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.context["hours_unread_count"], 0)

    def test_incident_reports_badge_counts_resolved_reports_and_clears_after_viewing(self):
        IncidentReport.objects.create(
            reporter=self.tutee, category=IncidentReportCategory.OTHER, content="測試異常回報",
            status=IncidentReportStatus.RESOLVED, resolved_by=self.admin, resolved_at=timezone.now(),
        )
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.context["incident_reports_unread_count"], 1)

        self.client.post(reverse("accounts:mark_dashboard_section_read", args=["INCIDENT_REPORTS"]))
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.context["incident_reports_unread_count"], 0)

    def test_pending_incident_report_does_not_count_as_unread(self):
        IncidentReport.objects.create(
            reporter=self.tutee, category=IncidentReportCategory.OTHER, content="尚未處理",
            status=IncidentReportStatus.PENDING,
        )
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.context["incident_reports_unread_count"], 0)

    def test_mark_dashboard_section_read_rejects_unknown_section(self):
        self.client.force_login(self.tutor)
        response = self.client.post(reverse("accounts:mark_dashboard_section_read", args=["NOT-A-SECTION"]))
        self.assertEqual(response.status_code, 404)

    def test_sidebar_badges_render_with_correct_numbers(self):
        QualificationDocument.objects.create(
            tutor=self.tutor, file="q.pdf", original_filename="q.pdf",
            status=QualificationStatus.APPROVED, reviewed_by=self.admin, reviewed_at=timezone.now(),
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "口語能力證明<small>Oral proficiency</small></b><em>1</em>")


class ProgressOverviewPanelTests(TestCase):
    """2026-10-03(使用者要求「我的首頁，目前配對和配對概況下方，我想放一個欄位呈現進度」):
    只顯示「還在進行中、尚未完成」的項目——口語能力證明一旦通過就整行隱藏;課程審核計入
    已結束但還不是有效成立的課程(含「課堂結束但還沒簽到＋填寫課程資料」這種最早期的
    卡住狀態),尚未結束的課堂不列入;課堂通報/異常回報只算還沒被標記已紀錄的筆數。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="PROGRESS-ADMIN", password="Admin-password-2026")
        self.tutor = User.objects.create_user(
            username="PROGRESS-TUTOR", password="Tutor-password-2026", role=Role.TUTOR
        )
        self.tutee = User.objects.create_user(
            username="PROGRESS-TUTEE", password="Tutee-password-2026", role=Role.TUTEE
        )
        self.semester = Semester.objects.create(
            name_zh="PROGRESS 測試學期", name_en="progress test semester",
            starts_on=timezone.localdate() - timedelta(days=60), ends_on=timezone.localdate() + timedelta(days=90),
            is_active=False,
        )
        self.pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)

    def _record_data(self):
        return {
            "location": "教室", "topic": "測試", "content": "測試內容", "materials_used": "教材",
            "individual_progress": "情況良好", "remarks": "", "evidence_links": ["https://example.com/photo.jpg"],
        }

    def _schedule(self, class_date, now=None):
        return schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date, start_time=time(10), duration=Decimal("1.0"),
            now=now or timezone.make_aware(datetime.combine(class_date - timedelta(days=1), time(9))),
        )[0]

    def _fully_approve(self, session, at):
        check_in(session_id=session.pk, participant=self.tutor, now=at)
        check_in(session_id=session.pk, participant=self.tutee, now=at)
        submit_class_record(session_id=session.pk, author=self.tutor, data=self._record_data(), now=at)
        submit_class_record(session_id=session.pk, author=self.tutee, data=self._record_data(), now=at)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)
        review_class_session(session_id=session.pk, admin=self.admin, decision=ClassReviewStatus.APPROVED, note="")

    def test_pending_class_review_count_counts_ended_session_with_nothing_submitted_yet(self):
        past_date = timezone.localdate() - timedelta(days=1)
        self._schedule(past_date)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "課程審核<small>Class review</small></span><strong>1")

    def test_pending_class_review_count_excludes_sessions_that_have_not_ended_yet(self):
        future_date = timezone.localdate() + timedelta(days=10)
        self._schedule(future_date, now=timezone.now())
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotIn("課程審核<small>Class review</small>", response.content.decode())

    def test_pending_class_review_count_excludes_fully_approved_sessions(self):
        past_date = timezone.localdate() - timedelta(days=1)
        session = self._schedule(past_date)
        self._fully_approve(session, at=timezone.make_aware(datetime.combine(past_date, time(11, 5))))
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotIn("課程審核<small>Class review</small>", response.content.decode())

    def test_pending_class_review_count_excludes_cancelled_sessions(self):
        past_date = timezone.localdate() - timedelta(days=1)
        session = self._schedule(past_date)
        cancel_class(session_id=session.pk, actor=self.tutor, reason="測試取消")
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotIn("課程審核<small>Class review</small>", response.content.decode())

    def test_qualification_progress_hidden_once_approved(self):
        QualificationDocument.objects.create(
            tutor=self.tutor, file="q.pdf", original_filename="q.pdf", status=QualificationStatus.APPROVED,
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotIn("口語能力證明<small>Qualification</small>", response.content.decode())

    def test_qualification_progress_shown_when_missing_pending_or_rejected(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "尚未上傳<small>Not yet uploaded</small>")

        doc = QualificationDocument.objects.create(
            tutor=self.tutor, file="q.pdf", original_filename="q.pdf", status=QualificationStatus.PENDING,
        )
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "審核中<small>Under review</small>")

        doc.status = QualificationStatus.REJECTED
        doc.save(update_fields=["status"])
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "未通過<small>Not approved</small>")

    def test_unresolved_report_count_combines_active_alerts_and_pending_incident_reports(self):
        past_date = timezone.localdate() - timedelta(days=1)
        session = self._schedule(past_date)
        self._fully_approve(session, at=timezone.make_aware(datetime.combine(past_date, time(11, 5))))
        ClassAlert.objects.create(
            session=session, reporter=self.tutor, subject=self.tutee, reason=ClassAlertReason.ABSENT,
            status=ClassAlertStatus.ACTIVE,
        )
        IncidentReport.objects.create(
            reporter=self.tutor, category=IncidentReportCategory.OTHER, content="測試",
            status=IncidentReportStatus.PENDING,
        )
        # 已紀錄/已取消的不該被算進來。
        ClassAlert.objects.create(
            session=session, reporter=self.tutee, subject=self.tutor, reason=ClassAlertReason.OTHER,
            status=ClassAlertStatus.RESOLVED, resolved_by=self.admin, resolved_at=timezone.now(),
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "課堂通報／異常回報<small>Alerts &amp; reports</small></span><strong>2")

    def test_pending_class_review_row_expands_to_list_date_counterpart_and_status(self):
        """2026-10-03(使用者要求「可以點擊卡片然後顯示細節嗎」):課程審核那一行改成
        <details> 就地展開,列出每一筆待處理課程的日期、對方姓名與目前卡在哪個狀態,
        並連到該堂課的詳情頁。"""
        past_date = timezone.localdate() - timedelta(days=1)
        session = self._schedule(past_date)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn('<details class="progress-overview-row progress-overview-expandable">', content)
        detail_url = reverse("tutoring:class_detail", args=[session.pk])
        self.assertIn(f'<a href="{detail_url}">', content)
        self.assertIn(f"<time>{past_date.strftime('%m/%d')}</time>", content)
        self.assertIn(f"與 {self.tutee.bilingual_name}", content)
        self.assertIn("待簽到 / Check-in due", content)

    def test_pending_class_review_detail_shows_review_status_once_both_sides_submitted(self):
        past_date = timezone.localdate() - timedelta(days=1)
        session = self._schedule(past_date)
        at = timezone.make_aware(datetime.combine(past_date, time(11, 5)))
        check_in(session_id=session.pk, participant=self.tutor, now=at)
        check_in(session_id=session.pk, participant=self.tutee, now=at)
        submit_class_record(session_id=session.pk, author=self.tutor, data=self._record_data(), now=at)
        submit_class_record(session_id=session.pk, author=self.tutee, data=self._record_data(), now=at)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)
        review_class_session(session_id=session.pk, admin=self.admin, decision=ClassReviewStatus.REVISE, note="請補正")
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertIn("待補正", response.content.decode())

    def test_unresolved_report_row_expands_to_list_class_alert_and_incident_report_items(self):
        """課堂通報連去該堂課的詳情頁(純 <a href>);異常回報連去既有的「異常回報」分頁
        (`data-dashboard-target`,跟側邊欄連結共用同一套 SPA 切換 JS,不另外寫新的)。"""
        past_date = timezone.localdate() - timedelta(days=1)
        session = self._schedule(past_date)
        self._fully_approve(session, at=timezone.make_aware(datetime.combine(past_date, time(11, 5))))
        ClassAlert.objects.create(
            session=session, reporter=self.tutor, subject=self.tutee, reason=ClassAlertReason.ABSENT,
            status=ClassAlertStatus.ACTIVE,
        )
        IncidentReport.objects.create(
            reporter=self.tutor, category=IncidentReportCategory.OTHER, content="測試",
            status=IncidentReportStatus.PENDING,
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        detail_url = reverse("tutoring:class_detail", args=[session.pk])
        self.assertIn(f'<a href="{detail_url}"><time>', content)
        self.assertIn("課堂通報 · 對方未出席", content)
        self.assertIn('<a href="#incident-reports" data-dashboard-target="incident-reports">', content)
        self.assertIn("異常回報 · 其他", content)

    def test_progress_overview_panel_shows_empty_state_when_nothing_pending(self):
        QualificationDocument.objects.create(
            tutor=self.tutor, file="q.pdf", original_filename="q.pdf", status=QualificationStatus.APPROVED,
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "目前沒有進行中的審核項目。 / Nothing pending right now.")

    def test_progress_overview_panel_renders_for_tutee_without_qualification_row(self):
        past_date = timezone.localdate() - timedelta(days=1)
        self._schedule(past_date)
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("課程審核<small>Class review</small></span><strong>1", content)
        self.assertNotIn("口語能力證明<small>Qualification</small>", content)


class PairingReleaseHistoryPageTests(TestCase):
    """2026-10-03(使用者要求「解除審核如果是人工審核，有留言也要顯示給tutor/tutee看，左側
    欄位多一個解除配對結果，顯示所有紀錄，不管人工或自動，以及管理員給的留言」):
    `release_notices` 只是「未讀通知」,看過一次就消失,不是完整歷史;這裡新增一個不會
    消失的完整清單頁面,涵蓋這個人涉及的每一筆解除配對申請,不分目前狀態(PENDING/
    APPROVED/AUTO_APPROVED/REJECTED),並顯示管理員的審核備註。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="RELHIST-ADMIN", password="Admin-password-2026")
        self.tutor = User.objects.create_user(
            username="RELHIST-TUTOR", password="Tutor-password-2026", role=Role.TUTOR
        )
        self.tutee = User.objects.create_user(
            username="RELHIST-TUTEE", password="Tutee-password-2026", role=Role.TUTEE
        )
        self.semester = Semester.objects.create(
            name_zh="RELHIST 測試學期", name_en="relhist test semester",
            starts_on=timezone.localdate() - timedelta(days=60), ends_on=timezone.localdate() + timedelta(days=90),
            is_active=False,
        )
        self.pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)

    def test_sidebar_link_shown_for_tutor_and_tutee(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, 'data-dashboard-target="pairing-release-history"')
        self.assertContains(response, "解除配對結果<small>Release results</small>")

        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, 'data-dashboard-target="pairing-release-history"')

    def test_history_lists_every_status_regardless_of_manual_or_automatic(self):
        PairingReleaseRequest.objects.create(
            pairing=self.pairing, requested_by=self.tutor, reason=PairingReleaseReason.SCHEDULE_CONFLICT,
            status=PairingReleaseStatus.PENDING,
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "等待管理員處理 / Pending admin review")

    def test_manual_review_note_is_shown_to_both_requester_and_counterpart(self):
        """人工審核(APPROVED/REJECTED)留下的 review_note,不論申請人還是對方都看得到——
        跟 reason_note 不同,review_note 是管理員自己的審核說明,不適用敏感原因遮蔽規則。"""
        PairingReleaseRequest.objects.create(
            pairing=self.pairing, requested_by=self.tutor, reason=PairingReleaseReason.CONDUCT,
            reason_note="學生態度很差", status=PairingReleaseStatus.REJECTED,
            reviewed_by=self.admin, reviewed_at=timezone.now(),
            review_note="同學好：請用中文書寫，謝謝。",
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "同學好：請用中文書寫，謝謝。")
        self.assertContains(response, "學生態度很差")

        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("同學好：請用中文書寫，謝謝。", content)
        # Counterpart still gets the sensitive-reason masking on the requester's own note.
        self.assertNotIn("學生態度很差", content)

    def test_counterpart_sees_non_sensitive_reason_note_but_not_reviewer_identity(self):
        release = PairingReleaseRequest.objects.create(
            pairing=self.pairing, requested_by=self.tutor, reason=PairingReleaseReason.SCHEDULE_CONFLICT,
            reason_note="雙方時間真的對不上", status=PairingReleaseStatus.APPROVED,
            reviewed_by=self.admin, reviewed_at=timezone.now(), review_note="已核准解除。",
        )
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("雙方時間真的對不上", content)
        self.assertIn("已核准解除。", content)
        self.assertNotIn(self.admin.bilingual_name, content)
        self.assertIn(release.reviewed_at.strftime("%Y-%m-%d"), content)

    def test_auto_approved_entry_has_no_review_note_but_still_listed(self):
        PairingReleaseRequest.objects.create(
            pairing=self.pairing, requested_by=self.tutee, reason=PairingReleaseReason.NO_SHOW,
            status=PairingReleaseStatus.AUTO_APPROVED, reviewed_at=timezone.now(),
        )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "系統自動解除 / Automatically released")
        self.assertNotContains(response, "incident-report-admin-note-label")

    def test_empty_state_when_no_release_requests_exist(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "目前沒有解除配對申請紀錄。 / No pairing release requests yet.")

    def test_release_notice_banner_shows_admin_review_note_to_counterpart(self):
        """2026-09-10 就有的「配對異動通知」橫幅(只給對方看、按過一次就消失),原本完全不
        顯示管理員的審核備註——這次一併補上,讓對方第一時間收到通知時就能看到管理員留的話,
        不用再多點一次「解除配對結果」頁面。"""
        PairingReleaseRequest.objects.create(
            pairing=self.pairing, requested_by=self.tutor, reason=PairingReleaseReason.OTHER,
            reason_note="其他敏感細節", status=PairingReleaseStatus.REJECTED,
            reviewed_by=self.admin, reviewed_at=timezone.now(), review_note="請補充更多細節再提出申請。",
        )
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertIn("請補充更多細節再提出申請。", content)
        self.assertNotIn("其他敏感細節", content)


class PublicFooterContactTests(TestCase):
    def test_login_and_register_pages_show_contact_email_between_copyright_and_english_name(self):
        for name in ("accounts:login", "accounts:register"):
            html = self.client.get(reverse(name)).content.decode()
            copyright_at = html.index("© 2026 國立臺灣師範大學華語文教學系")
            email_at = html.index("聯繫信箱：mpts.tcsl2026@gmail.com")
            english_at = html.rindex("NTNU Department of Chinese as a Second Language")
            self.assertLess(copyright_at, email_at)
            self.assertLess(email_at, english_at)


class NameCorrectionTests(TestCase):
    """2026-12-26(使用者要求):老師端「姓名更正」申請卡片、管理員設定開放時間與列出申請。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="NC-ADMIN", password="Admin-password-2026")
        roster = RosterEntry.objects.create(
            student_id="NC-TUTOR", name_zh="舊中文名", name_en="Old Name", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        self.tutor = User.objects.create_user(
            username="NC-TUTOR", password="Tutor-password-2026", role=Role.TUTOR, roster_entry=roster,
            name_zh="舊中文名", name_en="Old Name",
        )
        tutee_roster = RosterEntry.objects.create(
            student_id="NC-TUTEE", name_zh="學生", role=Role.TUTEE, education_level=EducationLevel.NOT_APPLICABLE,
            identity_category=IdentityCategory.INTERNATIONAL, program=PartnerProgram.objects.get(code="NTNU"),
        )
        self.tutee = User.objects.create_user(
            username="NC-TUTEE", password="Tutee-password-2026", role=Role.TUTEE, roster_entry=tutee_roster,
        )
        self.url = reverse("accounts:name_correction_submit")

    def open_window(self):
        now = timezone.now()
        NameCorrectionSetting.objects.all().delete()
        return NameCorrectionSetting.objects.create(opens_at=now - timedelta(hours=1), closes_at=now + timedelta(days=3))

    def payload(self, **overrides):
        data = {
            "correct_zh": "on", "corrected_name_zh": "新中文名", "doc_passport": "on", "contact_email": "a@example.com",
        }
        data.update(overrides)
        return data

    def test_submit_rejected_when_window_closed_or_missing(self):
        self.client.force_login(self.tutor)
        self.client.post(self.url, self.payload())
        self.assertEqual(NameCorrectionRequest.objects.count(), 0)
        now = timezone.now()
        NameCorrectionSetting.objects.create(opens_at=now + timedelta(days=1), closes_at=now + timedelta(days=2))
        self.client.post(self.url, self.payload())
        self.assertEqual(NameCorrectionRequest.objects.count(), 0)

    def test_submit_records_server_side_name_snapshot_and_audit_log(self):
        self.open_window()
        self.client.force_login(self.tutor)
        response = self.client.post(
            self.url, self.payload(correct_en="on", corrected_name_en="New Name", original_name_zh="偽造"),
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#name-correction")
        item = NameCorrectionRequest.objects.get()
        self.assertEqual((item.student_id, item.original_name_zh, item.original_name_en), ("NC-TUTOR", "舊中文名", "Old Name"))
        self.assertEqual((item.corrected_name_zh, item.corrected_name_en), ("新中文名", "New Name"))
        self.assertTrue(item.doc_passport and not item.doc_health_card)
        self.assertTrue(AuditLog.objects.filter(event_type="NAME_CORRECTION_SUBMITTED", actor=self.tutor).exists())

    def test_submit_validation(self):
        self.open_window()
        self.client.force_login(self.tutor)
        cases = (
            {"correct_zh": "", "corrected_name_zh": ""},          # 沒選更正項目
            {"corrected_name_zh": ""},                            # 缺更正後姓名
            {"corrected_name_zh": "舊中文名"},                    # 與目前相同
            {"doc_passport": ""},                                 # 沒勾證件
        )
        for overrides in cases:
            data = self.payload(**overrides)
            data = {key: value for key, value in data.items() if value != ""}
            self.client.post(self.url, data)
        self.assertEqual(NameCorrectionRequest.objects.count(), 0)

    def test_tutee_cannot_submit(self):
        self.open_window()
        self.client.force_login(self.tutee)
        self.client.post(self.url, self.payload())
        self.assertEqual(NameCorrectionRequest.objects.count(), 0)

    def test_admin_saves_window_and_non_admin_cannot(self):
        url = reverse("accounts:name_correction_save_setting")
        self.client.force_login(self.tutor)
        self.client.post(url, {"opens_at": "2026-12-28T09:00", "closes_at": "2027-01-07T17:00"})
        self.assertFalse(NameCorrectionSetting.objects.exists())
        self.client.force_login(self.admin)
        self.client.post(url, {"opens_at": "2027-01-07T17:00", "closes_at": "2026-12-28T09:00"})
        self.assertFalse(NameCorrectionSetting.objects.exists())
        self.client.post(url, {"opens_at": "2026-12-28T09:00", "closes_at": "2027-01-07T17:00"})
        setting = NameCorrectionSetting.objects.get()
        self.assertEqual(timezone.localtime(setting.closes_at).strftime("%Y-%m-%d %H:%M"), "2027-01-07 17:00")
        self.assertEqual(setting.updated_by, self.admin)
        self.assertTrue(AuditLog.objects.filter(event_type="NAME_CORRECTION_WINDOW_SET").exists())

    def test_dashboard_panels_and_sidebar_order(self):
        self.open_window()
        self.client.force_login(self.tutor)
        html = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertIn('data-dashboard-panel="name-correction"', html)
        self.assertIn("確認提交", html)
        self.assertIn("清空", html)
        self.assertLess(html.index('data-dashboard-target="name-correction"'), html.index('data-dashboard-target="incident-reports"'))
        self.client.force_login(self.tutee)
        self.assertNotIn('data-dashboard-panel="name-correction"', self.client.get(reverse("accounts:dashboard")).content.decode())
        NameCorrectionRequest.objects.create(
            user=self.tutor, student_id="NC-TUTOR", correct_zh=True, original_name_zh="舊中文名",
            corrected_name_zh="新中文名", doc_passport=True,
        )
        self.client.force_login(self.admin)
        admin_html = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertIn('data-dashboard-panel="name-correction"', admin_html)
        self.assertIn("新中文名", admin_html)
        self.assertLess(admin_html.index('data-dashboard-target="roster-import"'), admin_html.index('data-dashboard-target="name-correction"'))

    def test_closed_window_shows_not_open_message_to_tutor(self):
        self.client.force_login(self.tutor)
        html = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertIn("姓名更正目前未開放申請", html)
        self.assertNotIn("確認提交", html)


class NameCorrectionPdfTests(TestCase):
    def setUp(self):
        from datetime import timedelta
        roster = RosterEntry.objects.create(
            student_id="NCP-TUTOR", name_zh="印表老師", name_en="Print Tutor", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        self.tutor = User.objects.create_user(
            username="NCP-TUTOR", password="Password-2026", role=Role.TUTOR, roster_entry=roster,
            name_zh="印表老師", name_en="Print Tutor",
        )
        other_roster = RosterEntry.objects.create(
            student_id="NCP-OTHER", name_zh="他人", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        self.other = User.objects.create_user(
            username="NCP-OTHER", password="Password-2026", role=Role.TUTOR, roster_entry=other_roster,
            name_zh="他人", name_en="Other",
        )
        now = timezone.now()
        NameCorrectionSetting.objects.create(opens_at=now - timedelta(days=1), closes_at=now + timedelta(days=5))
        self.correction = NameCorrectionRequest.objects.create(
            user=self.tutor, student_id="NCP-TUTOR", contact_email="a@example.com",
            correct_zh=True, original_name_zh="印表老師", corrected_name_zh="印表新師",
            doc_passport=True,
        )

    def _text(self, response):
        from io import BytesIO
        from pypdf import PdfReader
        return "".join("".join(page.extract_text().split()) for page in PdfReader(BytesIO(response.content)).pages)

    def test_filled_pdf_contains_submission_and_blank_signature(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:name_correction_pdf", args=[self.correction.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        text = self._text(response)
        for expected in ("MPTS姓名更正申請表", "NCP-TUTOR", "a@example.com", "印表新師", "不更正", "申請人親筆簽名", "繳件期限"):
            self.assertIn(expected, text)
        self.assertTrue(AuditLog.objects.filter(event_type="NAME_CORRECTION_PDF_DOWNLOADED", actor=self.tutor).exists())

    def test_id_card_is_selectable_and_printed_on_form(self):
        self.client.force_login(self.other)
        self.client.post(reverse("accounts:name_correction_submit"), {
            "correct_en": "on", "corrected_name_en": "Another", "doc_id_card": "on",
        })
        item = NameCorrectionRequest.objects.get(user=self.other)
        self.assertTrue(item.doc_id_card)
        self.assertEqual(item.document_labels, ["身分證"])
        text = self._text(self.client.get(reverse("accounts:name_correction_pdf", args=[item.pk])))
        self.assertIn("身分證", text)

    def test_resubmission_marks_only_latest_as_current(self):
        newer = NameCorrectionRequest.objects.create(
            user=self.tutor, student_id="NCP-TUTOR", correct_en=True, original_name_en="Print Tutor",
            corrected_name_en="Print Tutorial", doc_id_card=True,
        )
        rows = NameCorrectionRequest.mark_latest(NameCorrectionRequest.objects.filter(user=self.tutor))
        flags = {row.pk: row.is_latest for row in rows}
        self.assertEqual(flags, {self.correction.pk: False, newer.pk: True})
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "還可以再送")
        self.assertContains(response, "已被新申請取代")

    def test_superseded_request_cannot_be_downloaded_again(self):
        newer = NameCorrectionRequest.objects.create(
            user=self.tutor, student_id="NCP-TUTOR", correct_en=True, original_name_en="Print Tutor",
            corrected_name_en="Print Tutorial", doc_passport=True,
        )
        self.client.force_login(self.tutor)
        old_url = reverse("accounts:name_correction_pdf", args=[self.correction.pk])
        response = self.client.get(old_url)
        self.assertRedirects(response, f"{reverse('accounts:dashboard')}#name-correction", fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("accounts:name_correction_pdf", args=[newer.pk])).status_code, 200)
        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(dashboard, old_url)
        self.assertContains(dashboard, "不可下載")

    def test_submissions_are_limited_to_three(self):
        self.client.force_login(self.other)
        url = reverse("accounts:name_correction_submit")
        payload = {"correct_en": "on", "corrected_name_en": "Limit Test", "doc_passport": "on"}
        for number in range(3):
            self.client.post(url, {**payload, "corrected_name_en": f"Limit Test {number}"})
        self.assertEqual(NameCorrectionRequest.objects.filter(user=self.other).count(), 3)
        response = self.client.post(url, {**payload, "corrected_name_en": "Limit Test 4"}, follow=True)
        self.assertEqual(NameCorrectionRequest.objects.filter(user=self.other).count(), 3)
        self.assertContains(response, "已用完次數")
        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(dashboard, 'data-name-correction-form')

    def test_reminder_text_appears_above_submit_button(self):
        self.client.force_login(self.other)
        html = self.client.get(reverse("accounts:dashboard")).content.decode()
        reminder = html.index("【姓名更正提醒】")
        self.assertIn("姓名更正以三次為限", html[reminder:reminder + 200])
        self.assertLess(reminder, html.index("確認提交", reminder))

    def test_blank_form_is_no_longer_offered(self):
        from django.urls import NoReverseMatch
        with self.assertRaises(NoReverseMatch):
            reverse("accounts:name_correction_blank_pdf")

    def test_other_tutor_and_non_tutor_cannot_download(self):
        url = reverse("accounts:name_correction_pdf", args=[self.correction.pk])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_submit_flags_download_button_on_next_dashboard_load(self):
        self.client.force_login(self.other)
        response = self.client.post(reverse("accounts:name_correction_submit"), {
            "contact_email": "", "correct_en": "on", "corrected_name_en": "Another",
            "doc_health_card": "on",
        }, follow=True)
        self.assertContains(response, "下載申請表 PDF")
        again = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(again, "已送出申請，請接著印出申請表")
