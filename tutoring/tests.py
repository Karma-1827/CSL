from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

import openpyxl

from django.contrib import admin as django_admin
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import AuditLog, EducationLevel, TuteeTag, IdentityCategory, PartnerProgram, Role, RosterEntry, User
from .forms import ClassDocumentUploadForm, ClassRecordForm, HoursDownloadForm, ScheduleClassForm, SemesterCreateForm
from .reporting import build_excel_xlsx, build_export_csv, build_hours_pdf, tutor_available_programs, user_has_hour_records

from .models import (
    InvitationStatus,
    MatchingInvitation,
    ClassReview,
    ClassReviewDecision,
    Pairing,
    PairingReleaseReason,
    PairingReleaseRequest,
    PairingReleaseStatus,
    PairingStatus,
    PairingMessage,
    QualificationDocument,
    QualificationStatus,
    Semester,
    TuteeProfile,
    TutorProfile,
    Attendance,
    ClassDocument,
    ClassRecord,
    ClassConfirmation,
    ClassAlert,
    ClassAlertReason,
    ClassAlertStatus,
    ClassSession,
    ConfirmationStatus,
    HourAdjustment,
    IncidentReport,
    IncidentReportCategory,
    IncidentReportReply,
    IncidentReportStatus,
    ClassReviewStatus,
    validate_class_document_file,
    validate_class_record_attachment,
    validate_qualification_file,
)
from .admin import (
    AttendanceAdmin,
    ClassConfirmationAdmin,
    ClassRecordAdmin,
    ClassSessionAdmin,
    ClassReviewAdmin,
    MatchingInvitationAdmin,
    PairingAdmin,
    PairingReleaseRequestAdmin,
)
from .services import (
    active_semester,
    add_incident_report_reply,
    anonymous_tutee_candidates,
    anonymous_tutor_candidates,
    tutee_attendance_summary,
    archive_expired_semesters,
    cancel_check_in,
    check_in,
    cancel_class_alert,
    cancel_invitation,
    class_is_valid,
    class_record_revision_diffs,
    confirm_counterpart,
    create_admin_pairing,
    create_matching_exclusion,
    delete_class_review_decision,
    respond_to_invitation,
    revoke_matching_exclusion,
    resolve_class_alert,
    revert_class_alert_resolution,
    resolve_incident_report,
    review_class_session,
    set_class_review_discussion_flag,
    report_class_alert,
    process_pending_pairing_releases,
    review_pairing_release_request,
    revert_pairing_release_decision,
    reschedule_class,
    schedule_classes,
    send_invitation,
    submit_incident_report,
    submit_pairing_release_request,
    submit_class_record,
    synchronize_matching_state,
    user_program,
    visible_class_document_programs,
    visible_class_documents,
)


def minimal_pdf_bytes():
    """A genuinely parseable single-page PDF (batch 6 item 1 added real content
    validation via pypdf, so a plain b"%PDF-1.4..." byte string with no actual PDF
    structure is no longer accepted wherever a validator actually runs, e.g. through a
    ModelForm's is_valid())."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


class SemesterTests(TestCase):
    def test_end_date_must_follow_start_date(self):
        semester = Semester(
            name_zh="測試學期",
            name_en="Test semester",
            starts_on=date(2026, 9, 1),
            ends_on=date(2026, 8, 31),
        )
        with self.assertRaises(ValidationError):
            semester.full_clean()

    def test_create_form_asks_for_dates_and_program(self):
        self.assertEqual(
            list(SemesterCreateForm().fields),
            ["name_zh", "name_en", "starts_on", "ends_on", "program"],
        )
        self.assertTrue(SemesterCreateForm().fields["program"].required)

    def test_semester_is_automatically_archived_after_six_months(self):
        today = date(2026, 7, 19)
        old = Semester.objects.create(
            name_zh="舊學期", name_en="Old semester",
            starts_on=date(2025, 9, 1), ends_on=date(2026, 1, 18), is_active=True,
        )
        recent = Semester.objects.create(
            name_zh="半年內", name_en="Within six months",
            starts_on=date(2025, 7, 1), ends_on=date(2026, 1, 19), is_active=True,
        )
        self.assertEqual(archive_expired_semesters(today=today), 1)
        old.refresh_from_db()
        recent.refresh_from_db()
        self.assertFalse(old.is_active)
        self.assertTrue(recent.is_active)

    def test_admin_can_archive_an_ended_semester(self):
        today = timezone.localdate()
        semester = Semester.objects.create(
            name_zh="已結束學期", name_en="Ended semester",
            starts_on=today - timedelta(days=90), ends_on=today - timedelta(days=1),
            is_active=True,
        )
        admin = User.objects.create_superuser(username="SEMESTER-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(reverse("tutoring:archive_semester", args=[semester.pk]))
        self.assertRedirects(response, f"{reverse('accounts:dashboard')}#semesters")
        semester.refresh_from_db()
        self.assertFalse(semester.is_active)

    def test_admin_can_delete_semester_without_pairings(self):
        today = timezone.localdate()
        semester = Semester.objects.create(
            name_zh="打錯的學期", name_en="Mistaken semester",
            starts_on=today, ends_on=today + timedelta(days=60), is_active=True,
        )
        admin = User.objects.create_superuser(username="DELETE-SEM-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(reverse("tutoring:delete_semester", args=[semester.pk]))
        self.assertRedirects(response, f"{reverse('accounts:dashboard')}#semesters")
        self.assertFalse(Semester.objects.filter(pk=semester.pk).exists())
        self.assertTrue(AuditLog.objects.filter(event_type="SEMESTER_DELETED").exists())

    def test_admin_cannot_delete_semester_with_pairings(self):
        today = timezone.localdate()
        semester = Semester.objects.create(
            name_zh="已有配對的學期", name_en="Semester with pairings",
            starts_on=today, ends_on=today + timedelta(days=60), is_active=True,
        )
        ntnu = PartnerProgram.objects.get(code="NTNU")
        tutor_roster = RosterEntry.objects.create(
            student_id="DEL-SEM-TUTOR", name_zh="老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        tutee_roster = RosterEntry.objects.create(
            student_id="DEL-SEM-TUTEE", name_zh="學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=ntnu,
        )
        tutor = User.objects.create_user(username="DEL-SEM-TUTOR", password="Password-2026", role=Role.TUTOR, roster_entry=tutor_roster)
        tutee = User.objects.create_user(username="DEL-SEM-TUTEE", password="Password-2026", role=Role.TUTEE, roster_entry=tutee_roster)
        Pairing.objects.create(semester=semester, tutor=tutor, tutee=tutee)

        admin = User.objects.create_superuser(username="DELETE-SEM-ADMIN2", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(reverse("tutoring:delete_semester", args=[semester.pk]))
        self.assertRedirects(response, f"{reverse('accounts:dashboard')}#semesters")
        self.assertTrue(Semester.objects.filter(pk=semester.pk).exists())

    def test_admin_can_edit_semester_dates(self):
        today = timezone.localdate()
        semester = Semester.objects.create(
            name_zh="待修正學期", name_en="Semester to fix",
            starts_on=today, ends_on=today + timedelta(days=60), is_active=True,
        )
        admin = User.objects.create_superuser(username="EDIT-SEM-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(
            reverse("tutoring:update_semester", args=[semester.pk]),
            {
                f"semester-{semester.pk}-name_zh": "修正後學期",
                f"semester-{semester.pk}-name_en": "Fixed semester",
                f"semester-{semester.pk}-starts_on": (today + timedelta(days=5)).isoformat(),
                f"semester-{semester.pk}-ends_on": (today + timedelta(days=70)).isoformat(),
                f"semester-{semester.pk}-is_active": "on",
            },
        )
        self.assertRedirects(response, f"{reverse('accounts:dashboard')}#semesters")
        semester.refresh_from_db()
        self.assertEqual(semester.name_zh, "修正後學期")
        self.assertEqual(semester.starts_on, today + timedelta(days=5))
        log = AuditLog.objects.get(event_type="SEMESTER_UPDATED")
        self.assertEqual(log.metadata["semester_id"], semester.pk)

    def test_dashboard_shows_edit_toggle_for_each_semester(self):
        today = timezone.localdate()
        semester = Semester.objects.create(
            name_zh="顯示編輯用學期", name_en="Semester for edit UI",
            starts_on=today, ends_on=today + timedelta(days=60), is_active=True,
        )
        admin = User.objects.create_superuser(username="EDIT-UI-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, reverse("tutoring:update_semester", args=[semester.pk]))
        self.assertContains(response, reverse("tutoring:delete_semester", args=[semester.pk]))


class ProgramScopedSemesterTests(TestCase):
    """MEETING_CHANGE_REQUIREMENTS_2026-08-04.md item 15: program-scoped, overlapping periods."""

    def setUp(self):
        self.ntnu = PartnerProgram.objects.get(code="NTNU")
        self.maryland = PartnerProgram.objects.get(code="MARYLAND")
        self.today = timezone.localdate()

    def test_more_than_three_active_future_semesters_can_be_created(self):
        for index in range(5):
            Semester.objects.create(
                name_zh=f"期間 {index}", name_en=f"Period {index}",
                starts_on=self.today + timedelta(days=400 * index),
                ends_on=self.today + timedelta(days=400 * index + 60),
                is_active=True, program=self.ntnu,
            ).full_clean()
        self.assertEqual(Semester.objects.filter(is_active=True).count(), 5)

    def test_same_program_overlap_is_rejected(self):
        Semester.objects.create(
            name_zh="NTNU 一", name_en="NTNU one", program=self.ntnu, is_active=True,
            starts_on=self.today, ends_on=self.today + timedelta(days=90),
        )
        overlapping = Semester(
            name_zh="NTNU 二", name_en="NTNU two", program=self.ntnu, is_active=True,
            starts_on=self.today + timedelta(days=30), ends_on=self.today + timedelta(days=120),
        )
        with self.assertRaises(ValidationError):
            overlapping.full_clean()

    def test_different_program_overlap_is_allowed(self):
        Semester.objects.create(
            name_zh="NTNU 學期", name_en="NTNU semester", program=self.ntnu, is_active=True,
            starts_on=self.today, ends_on=self.today + timedelta(days=90),
        )
        maryland_period = Semester(
            name_zh="馬里蘭計畫", name_en="Maryland program", program=self.maryland, is_active=True,
            starts_on=self.today, ends_on=self.today + timedelta(days=90),
        )
        maryland_period.full_clean()
        maryland_period.save()
        self.assertEqual(Semester.objects.filter(is_active=True, starts_on=self.today).count(), 2)

    def test_legacy_none_program_periods_still_reject_overlap_with_each_other(self):
        Semester.objects.create(
            name_zh="舊版一", name_en="Legacy one", is_active=True,
            starts_on=self.today, ends_on=self.today + timedelta(days=90),
        )
        overlapping = Semester(
            name_zh="舊版二", name_en="Legacy two", is_active=True,
            starts_on=self.today + timedelta(days=10), ends_on=self.today + timedelta(days=100),
        )
        with self.assertRaises(ValidationError):
            overlapping.full_clean()

    def test_active_semester_prefers_program_specific_then_falls_back_to_legacy(self):
        legacy = Semester.objects.create(
            name_zh="共用期間", name_en="Shared period", is_active=True,
            starts_on=self.today, ends_on=self.today + timedelta(days=90),
        )
        self.assertEqual(active_semester(program=self.maryland), legacy)
        ntnu_specific = Semester.objects.create(
            name_zh="NTNU 專屬", name_en="NTNU specific", program=self.ntnu, is_active=True,
            starts_on=self.today, ends_on=self.today + timedelta(days=90),
        )
        self.assertEqual(active_semester(program=self.ntnu), ntnu_specific)
        self.assertEqual(active_semester(program=self.maryland), legacy)
        self.assertEqual(active_semester(), legacy)

    def test_user_program_resolves_ordinary_tutor_to_ntnu_not_none(self):
        """An ordinary tutor (no explicit roster program) implicitly serves NTNU
        (tutor_can_serve_program()) — user_program() must resolve that to the real NTNU
        PartnerProgram, not bare None, or active_semester(program=user_program(tutor))
        silently falls back to looking up the legacy shared period instead of an
        NTNU-scoped one an Admin actually created (the bug this test guards against)."""
        tutee_roster = RosterEntry.objects.create(
            student_id="MULTI-TUTEE", name_zh="多計畫學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.ntnu,
        )
        tutee = User.objects.create_user(username="MULTI-TUTEE", password="Password-2026", role=Role.TUTEE, roster_entry=tutee_roster)
        tutor_roster = RosterEntry.objects.create(
            student_id="MULTI-TUTOR", name_zh="多計畫老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        tutor = User.objects.create_user(username="MULTI-TUTOR", password="Password-2026", role=Role.TUTOR, roster_entry=tutor_roster)
        self.assertEqual(user_program(tutee), self.ntnu)
        self.assertEqual(user_program(tutor), self.ntnu)

    def test_ordinary_ntnu_tutor_sees_the_same_ntnu_specific_semester_as_ntnu_tutees(self):
        """Reproduces the real bug: creating an NTNU-scoped semester used to apply to NTNU
        tutees (whose roster program is explicitly NTNU) but not to ordinary NTNU tutors
        (whose roster program is None), because active_semester(program=None) only ever
        looks up the legacy shared period, never a program-specific one."""
        tutee_roster = RosterEntry.objects.create(
            student_id="SEM-BUG-TUTEE", name_zh="學期學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.ntnu,
        )
        tutee = User.objects.create_user(username="SEM-BUG-TUTEE", password="Password-2026", role=Role.TUTEE, roster_entry=tutee_roster)
        tutor_roster = RosterEntry.objects.create(
            student_id="SEM-BUG-TUTOR", name_zh="學期老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        tutor = User.objects.create_user(username="SEM-BUG-TUTOR", password="Password-2026", role=Role.TUTOR, roster_entry=tutor_roster)

        ntnu_specific = Semester.objects.create(
            name_zh="NTNU 專屬學期", name_en="NTNU-specific semester", program=self.ntnu, is_active=True,
            starts_on=self.today, ends_on=self.today + timedelta(days=90),
        )
        self.assertEqual(active_semester(program=user_program(tutee)), ntnu_specific)
        self.assertEqual(active_semester(program=user_program(tutor)), ntnu_specific)

    def test_send_invitation_uses_tutee_program_period_over_unrelated_legacy_period(self):
        Semester.objects.filter(is_active=True).delete()
        legacy = Semester.objects.create(
            name_zh="共用期間", name_en="Shared period", is_active=True,
            starts_on=self.today - timedelta(days=400), ends_on=self.today - timedelta(days=300),
        )
        ntnu_period = Semester.objects.create(
            name_zh="NTNU 專屬", name_en="NTNU specific", program=self.ntnu, is_active=True,
            starts_on=self.today, ends_on=self.today + timedelta(days=90),
        )
        tutor_roster = RosterEntry.objects.create(
            student_id="INV-TUTOR", name_zh="老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        tutor = User.objects.create_user(username="INV-TUTOR", password="Password-2026", role=Role.TUTOR, roster_entry=tutor_roster)
        TutorProfile.objects.create(tutor=tutor)
        QualificationDocument.objects.create(tutor=tutor, file="x.pdf", original_filename="x.pdf", status=QualificationStatus.APPROVED)
        tutee_roster = RosterEntry.objects.create(
            student_id="INV-TUTEE", name_zh="學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.ntnu,
        )
        tutee = User.objects.create_user(username="INV-TUTEE", password="Password-2026", role=Role.TUTEE, roster_entry=tutee_roster)
        invitation = send_invitation(initiator=tutor, tutor_id=tutor.pk, tutee_id=tutee.pk)
        self.assertEqual(invitation.semester_id, ntnu_period.pk)
        self.assertNotEqual(invitation.semester_id, legacy.pk)

    def test_send_invitation_succeeds_within_early_matching_window_before_semester_starts(self):
        """2026-09-16(使用者轉達助教需求):「學期設定前一週可以先瀏覽tutee名單以及配對，
        但還不能安排課程」。配對(送出邀請、接受邀請成立配對)提前 7 天開放,但排課本身
        仍須等到學期真正開始(schedule_classes() 獨立檢查 pairing.semester 的起訖日,
        不受這裡的提前開窗影響)。"""
        future_period = Semester.objects.create(
            name_zh="即將開始的學期", name_en="Upcoming semester", program=self.ntnu, is_active=True,
            starts_on=self.today + timedelta(days=5), ends_on=self.today + timedelta(days=120),
        )
        tutor_roster = RosterEntry.objects.create(
            student_id="EARLY-INV-TUTOR", name_zh="老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        tutor = User.objects.create_user(
            username="EARLY-INV-TUTOR", password="Password-2026", role=Role.TUTOR, roster_entry=tutor_roster
        )
        TutorProfile.objects.create(tutor=tutor)
        QualificationDocument.objects.create(
            tutor=tutor, file="x.pdf", original_filename="x.pdf", status=QualificationStatus.APPROVED
        )
        tutee_roster = RosterEntry.objects.create(
            student_id="EARLY-INV-TUTEE", name_zh="學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.ntnu,
        )
        tutee = User.objects.create_user(
            username="EARLY-INV-TUTEE", password="Password-2026", role=Role.TUTEE, roster_entry=tutee_roster
        )

        invitation = send_invitation(initiator=tutor, tutor_id=tutor.pk, tutee_id=tutee.pk)
        self.assertEqual(invitation.semester_id, future_period.pk)

        pairing = respond_to_invitation(invitation_id=invitation.pk, responder=tutee, accept=True)
        self.assertEqual(pairing.status, PairingStatus.ACTIVE)

        with self.assertRaises(ValidationError):
            schedule_classes(
                tutor=tutor, pairing=pairing, class_date=self.today, start_time=time(10), duration="1.0"
            )

    def test_send_invitation_still_rejected_more_than_a_week_before_semester_starts(self):
        Semester.objects.create(
            name_zh="太早的學期", name_en="Too-early semester", program=self.ntnu, is_active=True,
            starts_on=self.today + timedelta(days=10), ends_on=self.today + timedelta(days=120),
        )
        tutor_roster = RosterEntry.objects.create(
            student_id="TOOEARLY-TUTOR", name_zh="老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        tutor = User.objects.create_user(
            username="TOOEARLY-TUTOR", password="Password-2026", role=Role.TUTOR, roster_entry=tutor_roster
        )
        TutorProfile.objects.create(tutor=tutor)
        QualificationDocument.objects.create(
            tutor=tutor, file="x.pdf", original_filename="x.pdf", status=QualificationStatus.APPROVED
        )
        tutee_roster = RosterEntry.objects.create(
            student_id="TOOEARLY-TUTEE", name_zh="學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.ntnu,
        )
        tutee = User.objects.create_user(
            username="TOOEARLY-TUTEE", password="Password-2026", role=Role.TUTEE, roster_entry=tutee_roster
        )
        with self.assertRaises(ValidationError):
            send_invitation(initiator=tutor, tutor_id=tutor.pk, tutee_id=tutee.pk)


class MatchingFixtureTestCase(TestCase):
    """Shared tutor/tutee fixtures and factory helpers. No test_ methods of its own — it exists
    so MatchingTests and MarylandTutorRosterTests can both use the same setUp() without either
    inheriting (and re-running) the other's tests."""

    def setUp(self):
        today = timezone.localdate()
        self.semester = Semester.objects.create(
            name_zh="115 學年度第 1 學期",
            name_en="Fall 2026",
            starts_on=today - timedelta(days=7),
            ends_on=today + timedelta(days=90),
            is_active=True,
        )
        self.ntnu_program = PartnerProgram.objects.get(code="NTNU")
        self.maryland_program = PartnerProgram.objects.get(code="MARYLAND")
        self.tutor = self.make_tutor("TUTOR100", "知名小老師", "Known Tutor")
        self.tutee = self.make_tutee("TUTEE100", "知名外籍生", "Known Tutee", self.ntnu_program)
        self.maryland = self.make_tutee("MARY100", "馬里蘭學生", "Maryland Student", self.maryland_program)
        self.maryland_tutor = self.make_maryland_tutor("MARYTUTOR100", "馬里蘭老師", "Maryland Tutor")

    def make_tutor(self, student_id, name_zh, name_en, program=None, education_level=EducationLevel.MASTER):
        roster = RosterEntry.objects.create(
            student_id=student_id,
            name_zh=name_zh,
            name_en=name_en,
            role=Role.TUTOR,
            education_level=education_level,
            identity_category=IdentityCategory.LOCAL,
            program=program,
        )
        user = User.objects.create_user(
            username=student_id, password="Matching-password-2026", role=Role.TUTOR,
            roster_entry=roster, name_zh=name_zh, name_en=name_en,
        )
        TutorProfile.objects.create(
            tutor=user, gender="MALE", native_language="Mandarin Chinese", nationality="Taiwan",
            level_listening=4, level_speaking=5, level_reading=4, level_writing=4,
            available_days=["MON"], available_time_slots=["13:00-15:00"],
        )
        QualificationDocument.objects.create(
            tutor=user,
            file=SimpleUploadedFile(f"{student_id}.pdf", b"%PDF-1.4 test"),
            original_filename=f"{student_id}.pdf",
            status=QualificationStatus.APPROVED,
        )
        return user

    def make_maryland_tutor(self, student_id, name_zh, name_en):
        """A tutor on the Maryland course roster (item 4): bachelor's level, program=MARYLAND."""
        return self.make_tutor(
            student_id, name_zh, name_en, program=self.maryland_program, education_level=EducationLevel.BACHELOR,
        )

    def make_tutee(self, student_id, name_zh, name_en, program):
        roster = RosterEntry.objects.create(
            student_id=student_id,
            name_zh=name_zh,
            name_en=name_en,
            role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE,
            identity_category=IdentityCategory.INTERNATIONAL,
            program=program,
        )
        user = User.objects.create_user(
            username=student_id, password="Matching-password-2026", role=Role.TUTEE,
            roster_entry=roster, name_zh=name_zh, name_en=name_en,
        )
        TuteeProfile.objects.create(
            tutee=user, gender="FEMALE", native_language="English", nationality="United States",
            department="Languages", overall_level="B1", learning_duration="1_TO_2_YEARS",
            target_skills=["SPEAKING"], skills_to_improve="希望加強日常會話",
            preferred_days=["TUE"], preferred_time_slots=["15:00-17:00"],
        )
        return user


class MatchingTests(MatchingFixtureTestCase):
    def test_find_students_uses_backend_program_name(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, self.ntnu_program.name_zh)
        self.assertContains(response, self.ntnu_program.name_en)

        self.client.force_login(self.maryland_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, self.maryland_program.name_zh)
        self.assertContains(response, self.maryland_program.name_en)

    def test_schedule_panel_shows_maryland_time_split_reminder_only_for_maryland_tutors(self):
        """2026-09-22(使用者要求):馬里蘭計畫的建議課程安排(每週 30 分鐘中文，雙方可自由
        額外加碼 30 分鐘英文)只做提醒，不寫死成排課規則——所以只確認提醒文字在「安排課程」
        面板正確顯示，且只給馬里蘭 Tutor 看到，NTNU Tutor 不受影響。使用者接著要求拿掉
        「馬里蘭計畫建議：每位學生」這段前綴文字,且馬里蘭不應再顯示 NTNU 那句通用的
        「每組每週最多 2 小時」提示(改成兩者互斥,各自只顯示適用的那一句)。"""
        Pairing.objects.create(semester=self.semester, tutor=self.maryland_tutor, tutee=self.maryland)
        self.client.force_login(self.maryland_tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "30 分鐘中文輔導")
        self.assertNotContains(response, "馬里蘭計畫建議")
        self.assertNotContains(response, "每組每週最多 2 小時")

        Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "30 分鐘中文輔導")
        self.assertContains(response, "每組每週最多 2 小時")

    def test_tutor_qualification_panel_is_full_width_and_reuses_upload_guidance(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, 'class="panel status-panel"', html=False)
        self.assertNotContains(response, 'class="panel status-panel focused-panel"', html=False)
        self.assertContains(response, "請擇一上傳以下文件")
        self.assertContains(response, "Please upload one of the following documents")

    def test_invite_tutee_returns_to_find_tutee_tab(self):
        """The invite button lives on the dashboard's #find-tutee tab; redirecting back
        to a bare #overview after sending an invite (the old behaviour) dropped the
        tutor off the candidate list they were just browsing."""
        self.client.force_login(self.tutor)
        response = self.client.post(reverse("tutoring:invite_tutee", args=[self.tutee.pk]))
        self.assertRedirects(response, reverse("accounts:dashboard") + "#find-tutee")

    def test_invite_tutor_returns_to_find_tutor_tab(self):
        self.client.force_login(self.maryland)
        response = self.client.post(reverse("tutoring:invite_tutor", args=[self.maryland_tutor.pk]))
        self.assertRedirects(response, reverse("accounts:dashboard") + "#find-tutor")

    def test_respond_invitation_returns_to_invitations_tab(self):
        invitation = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        self.client.force_login(self.tutee)
        response = self.client.post(
            reverse("tutoring:respond_invitation", args=[invitation.pk]), {"action": "reject"}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#invitations")

    def test_cancel_pending_invitation_returns_to_invitations_tab(self):
        invitation = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        self.client.force_login(self.tutor)
        response = self.client.post(reverse("tutoring:cancel_invitation", args=[invitation.pk]))
        self.assertRedirects(response, reverse("accounts:dashboard") + "#invitations")

    def test_send_invitation_writes_audit_log(self):
        invitation = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        log = AuditLog.objects.get(event_type="INVITATION_SENT")
        self.assertEqual(log.actor, self.tutor)
        self.assertEqual(log.target_user, self.tutee)
        self.assertEqual(log.metadata["invitation_id"], invitation.pk)

    def test_respond_invitation_accept_writes_audit_log(self):
        invitation = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        pairing = respond_to_invitation(invitation_id=invitation.pk, responder=self.tutee, accept=True)
        log = AuditLog.objects.get(event_type="INVITATION_ACCEPTED")
        self.assertEqual(log.actor, self.tutee)
        self.assertEqual(log.target_user, self.tutee)
        self.assertEqual(log.metadata["pairing_id"], pairing.pk)

    def test_respond_invitation_reject_writes_audit_log(self):
        invitation = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        respond_to_invitation(invitation_id=invitation.pk, responder=self.tutee, accept=False)
        log = AuditLog.objects.get(event_type="INVITATION_REJECTED")
        self.assertEqual(log.actor, self.tutee)
        self.assertEqual(log.metadata["invitation_id"], invitation.pk)

    def test_cancel_invitation_writes_audit_log(self):
        invitation = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        cancel_invitation(invitation_id=invitation.pk, actor=self.tutor)
        log = AuditLog.objects.get(event_type="INVITATION_CANCELLED")
        self.assertEqual(log.actor, self.tutor)
        self.assertEqual(log.metadata["invitation_id"], invitation.pk)

    def test_expired_invitation_writes_audit_log_with_no_actor(self):
        invitation = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        invitation.expires_at = timezone.now() - timedelta(minutes=1)
        invitation.save(update_fields=["expires_at"])
        synchronize_matching_state()
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, "EXPIRED")
        log = AuditLog.objects.get(event_type="INVITATION_EXPIRED")
        self.assertIsNone(log.actor)
        self.assertEqual(log.target_user, self.tutee)
        self.assertEqual(log.metadata["invitation_id"], invitation.pk)

    def test_second_tutor_cannot_invite_a_tutee_with_a_pending_invitation(self):
        """2026-09-10 (user-requested): a tutee can only ever end up with one active tutor,
        so the first pending invitation now locks them — a different tutor can no longer
        send a competing invitation while it's unresolved. (Previously any tutor could
        invite an as-yet-unmatched tutee regardless of other pending invitations.)"""
        other_tutor = self.make_tutor("MULTI-INV-TUTOR", "另一位老師", "Other Tutor")
        send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        with self.assertRaises(ValidationError):
            send_invitation(initiator=other_tutor, tutor_id=other_tutor.pk, tutee_id=self.tutee.pk)

    def test_tutee_becomes_invitable_again_once_pending_invitation_is_resolved(self):
        other_tutor = self.make_tutor("MULTI-INV-TUTOR2", "另一位老師二", "Other Tutor 2")
        invitation = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        cancel_invitation(invitation_id=invitation.pk, actor=self.tutor)
        second_invitation = send_invitation(initiator=other_tutor, tutor_id=other_tutor.pk, tutee_id=self.tutee.pk)
        self.assertEqual(second_invitation.status, InvitationStatus.PENDING)

    def test_locked_tutee_is_hidden_from_other_tutors_but_still_shown_to_the_inviter(self):
        other_tutor = self.make_tutor("MULTI-INV-TUTOR3", "另一位老師三", "Other Tutor 3")
        send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        other_candidates = {c["user_id"] for c in anonymous_tutee_candidates(semester=self.semester, tutor=other_tutor)}
        self.assertNotIn(self.tutee.pk, other_candidates)
        own_candidates = {c["user_id"] for c in anonymous_tutee_candidates(semester=self.semester, tutor=self.tutor)}
        self.assertIn(self.tutee.pk, own_candidates)

    def test_dashboard_shows_resolved_invitations_in_history_not_pending_lists(self):
        invitation = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        cancel_invitation(invitation_id=invitation.pk, actor=self.tutor)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.context["sent_invitations"], [])
        history_statuses = [row["status"] for row in response.context["invitation_history"]]
        self.assertIn("CANCELLED", history_statuses)
        self.assertContains(response, "已取消 / Cancelled")

    def test_ntnu_tutee_dashboard_hides_permanently_empty_sent_invitation_card(self):
        """NTNU tutees can never initiate invitations (allow_tutee_initiate_invitation=False),
        so their "已發送的邀請 / Sent" card is permanently empty dead UI and should be hidden
        entirely, unlike Maryland tutees who can send invitations."""
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertFalse(response.context["is_maryland"])
        self.assertNotContains(response, "已發送的邀請")

    def test_maryland_tutee_dashboard_shows_sent_invitation_card(self):
        self.client.force_login(self.maryland)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertTrue(response.context["is_maryland"])
        self.assertContains(response, "已發送的邀請")

    def test_candidate_cards_carry_admin_tags_for_tutors(self):
        """2026-11-19:Admin 標籤只出現在老師搜尋學生的候選卡片資料裡。"""
        TuteeTag.objects.create(tutee=self.tutee, text="需要多提醒")
        candidate = next(
            c for c in anonymous_tutee_candidates(semester=self.semester, tutor=self.tutor)
            if c["user_id"] == self.tutee.pk
        )
        self.assertEqual(candidate["tags"], ["需要多提醒"])
        self.assertNotIn("username", candidate)
        self.client.force_login(self.tutor)
        self.assertContains(self.client.get(reverse("accounts:dashboard")), "#需要多提醒")

    def test_candidate_list_excludes_test_prefixed_accounts(self):
        """2026-10-03(使用者回報真實學生誤邀到弱點掃描專用帳號「掃描老師乙」,要求
        「把這些測試tutor/tutee帳號都隱藏掉」):TEST- 開頭的學號(本專案既有的測試帳號
        慣例,見 docs/VULNERABILITY_SCAN_ACCOUNT_SETUP.md/docs/SECURITY_CHECKLIST.md)
        原本只在候選卡片加一個 is_test 提示標籤,沒有真的排除——真實使用者仍然看得到、
        邀得到這些帳號。改為直接從候選名單排除,真實使用者的候選清單裡完全不會出現。"""
        test_tutee = self.make_tutee("TEST-CANDIDATE1", "測試學生", "Test Tutee", self.ntnu_program)
        candidates = anonymous_tutee_candidates(semester=self.semester, tutor=self.tutor)
        by_id = {c["user_id"]: c for c in candidates}
        self.assertNotIn(test_tutee.pk, by_id)
        self.assertIn(self.tutee.pk, by_id)
        self.assertFalse(by_id[self.tutee.pk]["is_test"])

    def test_candidate_list_excludes_test_prefixed_tutors(self):
        """同上一項測試,但換成 Tutee 瀏覽 Tutor 候選清單的方向。"""
        test_tutor = self.make_tutor("TEST-CANDIDATE-TUTOR", "測試老師", "Test Tutor")
        candidates = anonymous_tutor_candidates(semester=self.semester, tutee=self.tutee)
        by_id = {c["user_id"]: c for c in candidates}
        self.assertNotIn(test_tutor.pk, by_id)

    def test_send_invitation_rejects_test_prefixed_tutor(self):
        """2026-10-03(使用者回報真實學生「譚清玥」誤邀弱點掃描帳號「掃描老師乙」):候選
        名單排除只擋得住瀏覽畫面,`send_invitation()` 本身也要重複檢查一次,避免繞過畫面
        直接呼叫這個函式建立邀請——跟 `tutor_can_serve_program()` 等既有檢查的慣例一致。"""
        test_tutor = self.make_tutor("TEST-CANDIDATE-TUTOR2", "測試老師", "Test Tutor")
        with self.assertRaises(ValidationError):
            send_invitation(initiator=test_tutor, tutor_id=test_tutor.pk, tutee_id=self.tutee.pk)

    def test_send_invitation_rejects_test_prefixed_tutee(self):
        test_tutee = self.make_tutee("TEST-CANDIDATE2", "測試學生", "Test Tutee", self.ntnu_program)
        with self.assertRaises(ValidationError):
            send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=test_tutee.pk)

    def test_tutee_find_teacher_heading_stays_csl_teacher(self):
        self.client.force_login(self.maryland)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "華語老師")
        self.assertContains(response, "Chinese teachers")

    def test_anonymous_candidate_data_excludes_identity(self):
        candidate = anonymous_tutee_candidates(semester=self.semester, tutor=self.tutor)[0]
        self.assertNotIn("name_zh", candidate)
        self.assertNotIn("name_en", candidate)
        self.assertNotIn("student_id", candidate)
        self.assertNotIn("phone", candidate)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "知名外籍生")
        self.assertNotContains(response, "Known Tutee")
        self.assertNotContains(response, "TUTEE100")
        self.assertContains(response, "United States")
        self.assertContains(response, "TOCFL B1")

    def test_tutee_candidates_can_be_filtered_by_compound_criteria(self):
        TuteeProfile.objects.filter(tutee=self.maryland).delete()
        other = self.make_tutee("TUTEE200", "另一位外籍生", "Other Tutee", self.ntnu_program)
        other.tutee_profile.gender = "MALE"
        other.tutee_profile.native_language = "Korean"
        other.tutee_profile.overall_level = "A1"
        other.tutee_profile.target_skills = ["LISTENING", "READING"]
        other.tutee_profile.preferred_days = ["WED"]
        other.tutee_profile.preferred_time_slots = ["09:00-11:00"]
        other.tutee_profile.save()

        all_ids = {c["user_id"] for c in anonymous_tutee_candidates(semester=self.semester, tutor=self.tutor)}
        self.assertEqual(all_ids, {self.tutee.pk, other.pk})

        gender_filtered = anonymous_tutee_candidates(
            semester=self.semester, tutor=self.tutor, filters={"gender": "MALE"}
        )
        self.assertEqual({c["user_id"] for c in gender_filtered}, {other.pk})

        level_filtered = anonymous_tutee_candidates(
            semester=self.semester, tutor=self.tutor, filters={"overall_level": "B1"}
        )
        self.assertEqual({c["user_id"] for c in level_filtered}, {self.tutee.pk})

        language_filtered = anonymous_tutee_candidates(
            semester=self.semester, tutor=self.tutor, filters={"native_language": "Korean"}
        )
        self.assertEqual({c["user_id"] for c in language_filtered}, {other.pk})

        skills_filtered = anonymous_tutee_candidates(
            semester=self.semester, tutor=self.tutor, filters={"target_skills": ["LISTENING", "READING"]}
        )
        self.assertEqual({c["user_id"] for c in skills_filtered}, {other.pk})

        days_filtered = anonymous_tutee_candidates(
            semester=self.semester, tutor=self.tutor, filters={"days": ["TUE"]}
        )
        self.assertEqual({c["user_id"] for c in days_filtered}, {self.tutee.pk})

        slots_filtered = anonymous_tutee_candidates(
            semester=self.semester, tutor=self.tutor, filters={"time_slots": ["09:00-11:00"]}
        )
        self.assertEqual({c["user_id"] for c in slots_filtered}, {other.pk})

        combined_filtered = anonymous_tutee_candidates(
            semester=self.semester,
            tutor=self.tutor,
            filters={"gender": "MALE", "native_language": "korean", "days": ["MON"]},
        )
        self.assertEqual(combined_filtered, [])

        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"), {"tutee_gender": "MALE"})
        self.assertContains(response, "1 位符合")
        self.assertContains(response, reverse("tutoring:invite_tutee", args=[other.pk]))
        self.assertNotContains(response, reverse("tutoring:invite_tutee", args=[self.tutee.pk]))

    def test_dashboard_survives_nul_byte_and_unknown_values_in_candidate_filters(self):
        """2026-09-08 師大資中弱點掃描發現的真實 500:GET /dashboard/?tutee_level=%00
        未經清理直接進 ORM .filter(overall_level=...),NUL byte 觸發 psycopg 例外變成
        未攔截的 500。修正後,不在白名單內的值(NUL byte、任意亂打的字串)一律當成
        「沒有篩選」處理,回傳 200 且候選清單不受影響,不是擋下請求或顯示錯誤。"""
        self.client.force_login(self.tutor)
        response = self.client.get(
            reverse("accounts:dashboard"),
            {"tutee_gender": "", "tutee_level": "\x00", "tutee_language": "not-a-real-language"},
        )
        self.assertEqual(response.status_code, 200)
        response = self.client.get(
            reverse("accounts:dashboard"),
            {"tutee_skill": ["\x00", "NOT_A_SKILL"], "tutee_day": ["\x00"], "tutee_slot": ["\x00"]},
        )
        self.assertEqual(response.status_code, 200)

    def test_dashboard_survives_nul_byte_in_tutor_candidate_filters(self):
        self.client.force_login(self.maryland)
        response = self.client.get(
            reverse("accounts:dashboard"),
            {"tutor_gender": "\x00", "tutor_language": "\x00", "tutor_day": ["\x00"], "tutor_slot": ["\x00"]},
        )
        self.assertEqual(response.status_code, 200)

    def test_dashboard_greeting_falls_back_to_english_name_not_student_id(self):
        """International students often have no Chinese name (RosterEntry.name_zh /
        User.name_zh can be blank). The greeting and sidebar identity used to fall back
        straight to request.user.username (the student ID) whenever name_zh was blank,
        skipping name_en entirely — User.bilingual_name already has the right fallback
        chain (name_zh, else name_en, else username) and should be used instead."""
        no_chinese_name_tutee = self.make_tutee("NO-ZH-NAME", "", "English Only Name", self.ntnu_program)
        self.client.force_login(no_chinese_name_tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "你好，English Only Name！")
        self.assertNotContains(response, "你好，NO-ZH-NAME！")

    def test_maryland_dashboard_hides_tutor_identity(self):
        self.client.force_login(self.maryland)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "知名小老師")
        self.assertNotContains(response, "Known Tutor")
        self.assertNotContains(response, "TUTOR100")
        self.assertContains(response, "Mandarin Chinese")

    def test_tutor_candidates_can_be_filtered_by_compound_criteria(self):
        other_tutor = self.make_maryland_tutor("TUTOR200", "另一位老師", "Other Tutor")
        other_tutor.tutor_profile.gender = "FEMALE"
        other_tutor.tutor_profile.native_language = "Spanish"
        other_tutor.tutor_profile.available_days = ["WED"]
        other_tutor.tutor_profile.available_time_slots = ["09:00-11:00"]
        other_tutor.tutor_profile.save()

        all_ids = {c["user_id"] for c in anonymous_tutor_candidates(semester=self.semester, tutee=self.maryland)}
        self.assertEqual(all_ids, {self.maryland_tutor.pk, other_tutor.pk})

        gender_filtered = anonymous_tutor_candidates(
            semester=self.semester, tutee=self.maryland, filters={"gender": "FEMALE"}
        )
        self.assertEqual({c["user_id"] for c in gender_filtered}, {other_tutor.pk})

        language_filtered = anonymous_tutor_candidates(
            semester=self.semester, tutee=self.maryland, filters={"native_language": "Spanish"}
        )
        self.assertEqual({c["user_id"] for c in language_filtered}, {other_tutor.pk})

        days_filtered = anonymous_tutor_candidates(
            semester=self.semester, tutee=self.maryland, filters={"days": ["MON"]}
        )
        self.assertEqual({c["user_id"] for c in days_filtered}, {self.maryland_tutor.pk})

        slots_filtered = anonymous_tutor_candidates(
            semester=self.semester, tutee=self.maryland, filters={"time_slots": ["09:00-11:00"]}
        )
        self.assertEqual({c["user_id"] for c in slots_filtered}, {other_tutor.pk})

        combined_filtered = anonymous_tutor_candidates(
            semester=self.semester,
            tutee=self.maryland,
            filters={"gender": "FEMALE", "days": ["MON"]},
        )
        self.assertEqual(combined_filtered, [])

        self.client.force_login(self.maryland)
        response = self.client.get(reverse("accounts:dashboard"), {"tutor_gender": "FEMALE"})
        self.assertContains(response, "1 位符合")
        self.assertContains(response, reverse("tutoring:invite_tutor", args=[other_tutor.pk]))
        self.assertNotContains(response, reverse("tutoring:invite_tutor", args=[self.maryland_tutor.pk]))

    def test_pending_candidate_uses_short_status_label(self):
        send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "待回覆")
        self.assertNotContains(response, "已有待回覆邀請 / Pending")

    def test_tutee_can_expand_anonymous_teacher_information_from_received_invitation(self):
        self.tutor.tutor_profile.teaching_notes = "重視生活會話與發音練習"
        self.tutor.tutor_profile.save(update_fields=["teaching_notes", "updated_at"])
        self.tutor.email = "known.tutor@example.com"
        self.tutor.save(update_fields=["email"])
        send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "查看老師資料")
        self.assertContains(response, "聽力教學")
        self.assertContains(response, "13:00-15:00")
        self.assertContains(response, "重視生活會話與發音練習")
        self.assertNotContains(response, "知名小老師")
        self.assertNotContains(response, "Known Tutor")
        self.assertNotContains(response, "TUTOR100")
        # Email is only disclosed after pairing, not in the anonymous invitation view.
        self.assertNotContains(response, "known.tutor@example.com")

    def test_active_pair_can_open_each_others_full_profile(self):
        Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        self.tutee.email = "known.tutee@example.com"
        self.tutee.save(update_fields=["email"])
        self.tutor.email = "known.tutor@example.com"
        self.tutor.save(update_fields=["email"])

        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:matched_profile", args=[self.tutee.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "知名外籍生")
        self.assertContains(response, "學習資料")
        self.assertContains(response, "希望加強日常會話")
        # Email is shown once a pairing is active.
        self.assertContains(response, "known.tutee@example.com")
        # 2026-09-10: matched pairs no longer see each other's student ID/username.
        self.assertNotContains(response, "學號 / Student ID")
        self.assertNotContains(response, self.tutee.username)

        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:matched_profile", args=[self.tutor.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "知名小老師")
        self.assertContains(response, "教學資料")
        self.assertContains(response, "known.tutor@example.com")
        self.assertNotContains(response, "學號 / Student ID")
        self.assertNotContains(response, self.tutor.username)

    def test_unmatched_user_cannot_open_matched_profile(self):
        Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        self.client.force_login(self.maryland)
        response = self.client.get(reverse("accounts:matched_profile", args=[self.tutor.pk]))
        self.assertEqual(response.status_code, 404)

    def test_current_match_card_links_to_profile_and_message_thread(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, reverse("accounts:matched_profile", args=[self.tutor.pk]))
        self.assertContains(response, "私訊 / Message")
        self.assertContains(response, reverse("tutoring:pairing_messages", args=[pairing.pk]))
        self.assertNotContains(response, "電話 / Phone")
        # 2026-09-10: the dashboard's own matched-pairing card no longer shows the
        # counterpart's student ID/username either.
        self.assertNotContains(response, self.tutor.username)

    def test_ntnu_tutee_hides_hours_but_maryland_keeps_them(self):
        Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "已排時數 / Reserved")
        self.assertNotContains(response, "有效時數 / Verified")

        self.client.force_login(self.maryland)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "已排時數 / Reserved")
        self.assertContains(response, "有效時數 / Verified")

    def test_admin_matching_summary_renders(self):
        admin = User.objects.create_superuser(username="MATCH-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Active matches")

    def test_ntnu_tutee_cannot_initiate_but_maryland_can(self):
        with self.assertRaises(ValidationError):
            send_invitation(initiator=self.tutee, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        invitation = send_invitation(
            initiator=self.maryland, tutor_id=self.maryland_tutor.pk, tutee_id=self.maryland.pk
        )
        self.assertEqual(invitation.status, InvitationStatus.PENDING)
        self.assertEqual(invitation.initiated_by, self.maryland)

    def test_acceptance_creates_pairing_and_tutee_cannot_have_two_tutors(self):
        invitation = send_invitation(
            initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk
        )
        pairing = respond_to_invitation(invitation_id=invitation.pk, responder=self.tutee, accept=True)
        self.assertEqual(pairing.status, PairingStatus.ACTIVE)
        other_tutor = self.make_tutor("TUTOR200", "第二位老師", "Second Tutor")
        with self.assertRaises(ValidationError):
            send_invitation(initiator=other_tutor, tutor_id=other_tutor.pk, tutee_id=self.tutee.pk)

    def test_tutor_capacity_is_two_active_tutees(self):
        second = self.make_tutee("TUTEE200", "第二位學生", "Second Tutee", self.ntnu_program)
        third = self.make_tutee("TUTEE300", "第三位學生", "Third Tutee", self.ntnu_program)
        Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=second)
        with self.assertRaises(ValidationError):
            send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=third.pk)

    def test_invitation_expires_in_five_days(self):
        invitation = send_invitation(
            initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk
        )
        remaining = invitation.expires_at - timezone.now()
        self.assertGreater(remaining, timedelta(days=4, hours=23))
        self.assertLessEqual(remaining, timedelta(days=5))

    def test_auto_eligible_release_ends_pairing_after_48_hours_and_cancels_future_class(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        class_session = ClassSession.objects.create(
            pairing=pairing,
            class_date=timezone.localdate() + timedelta(days=7),
            start_time=time(15, 0),
            duration=1,
            created_by=self.tutor,
        )
        requested_at = timezone.now()
        release_request = submit_pairing_release_request(
            pairing_id=pairing.pk,
            requester=self.tutee,
            reason=PairingReleaseReason.SCHEDULE_CONFLICT,
            now=requested_at,
        )
        self.assertAlmostEqual(
            release_request.auto_resolve_at,
            requested_at + timedelta(hours=48),
            delta=timedelta(seconds=1),
        )
        self.assertEqual(
            process_pending_pairing_releases(now=requested_at + timedelta(hours=47, minutes=59)), 0
        )
        release_request.refresh_from_db()
        self.assertEqual(release_request.status, PairingReleaseStatus.PENDING)
        self.assertEqual(process_pending_pairing_releases(now=requested_at + timedelta(hours=48, seconds=1)), 1)
        pairing.refresh_from_db()
        release_request.refresh_from_db()
        class_session.refresh_from_db()
        self.assertEqual(pairing.status, PairingStatus.ENDED)
        self.assertEqual(release_request.status, PairingReleaseStatus.AUTO_APPROVED)
        self.assertEqual(class_session.status, "CANCELLED")
        replacement_tutor = self.make_tutor("TUTOR-REPLACEMENT", "新老師", "Replacement Tutor")
        replacement_invitation = send_invitation(
            initiator=replacement_tutor,
            tutor_id=replacement_tutor.pk,
            tutee_id=self.tutee.pk,
        )
        self.assertEqual(replacement_invitation.status, InvitationStatus.PENDING)
        with self.assertRaises(ValidationError):
            send_invitation(
                initiator=self.tutor,
                tutor_id=self.tutor.pk,
                tutee_id=self.tutee.pk,
            )

    def test_conduct_release_never_auto_approves_and_admin_can_approve(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        requested_at = timezone.now()
        with self.assertRaises(ValidationError):
            submit_pairing_release_request(
                pairing_id=pairing.pk,
                requester=self.tutor,
                reason=PairingReleaseReason.CONDUCT,
                note="",
                now=requested_at,
            )
        release_request = submit_pairing_release_request(
            pairing_id=pairing.pk,
            requester=self.tutor,
            reason=PairingReleaseReason.CONDUCT,
            note="課堂互動有不適當行為",
            now=requested_at,
        )
        self.assertIsNone(release_request.auto_resolve_at)
        self.assertEqual(process_pending_pairing_releases(now=requested_at + timedelta(days=10)), 0)
        pairing.refresh_from_db()
        self.assertEqual(pairing.status, PairingStatus.ACTIVE)
        admin = User.objects.create_superuser(username="RELEASE-ADMIN", password="Admin-password-2026")
        review_pairing_release_request(
            request_id=release_request.pk,
            admin=admin,
            approve=True,
            note="已確認雙方狀況",
        )
        pairing.refresh_from_db()
        release_request.refresh_from_db()
        self.assertEqual(pairing.status, PairingStatus.ENDED)
        self.assertEqual(release_request.status, PairingReleaseStatus.APPROVED)

    def test_rejected_release_keeps_pairing_active(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        release_request = submit_pairing_release_request(
            pairing_id=pairing.pk,
            requester=self.tutee,
            reason=PairingReleaseReason.UNREACHABLE,
        )
        admin = User.objects.create_superuser(username="REJECT-ADMIN", password="Admin-password-2026")
        review_pairing_release_request(
            request_id=release_request.pk,
            admin=admin,
            approve=False,
            note="已恢復聯繫",
        )
        pairing.refresh_from_db()
        release_request.refresh_from_db()
        self.assertEqual(pairing.status, PairingStatus.ACTIVE)
        self.assertEqual(release_request.status, PairingReleaseStatus.REJECTED)

    def test_revert_approved_release_restores_pairing_and_cancelled_classes(self):
        """2026-10-03(使用者誤按核准、其實要拒絕,要求補上跟口語能力審核/課程審核一致的
        撤回功能):核准解除配對除了把 PairingReleaseRequest 標記為 APPROVED,還會連動把
        Pairing 結束並取消尚未發生的課程——撤回必須把這兩個連動效果一併還原,不是只把
        審核狀態退回 PENDING。"""
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        future_session = ClassSession.objects.create(
            pairing=pairing, class_date=timezone.localdate() + timedelta(days=7),
            start_time=time(15, 0), duration=1, created_by=self.tutor,
        )
        release_request = submit_pairing_release_request(
            pairing_id=pairing.pk, requester=self.tutee, reason=PairingReleaseReason.UNREACHABLE,
        )
        admin = User.objects.create_superuser(username="REVERT-RELEASE-ADMIN", password="Admin-password-2026")
        review_pairing_release_request(
            request_id=release_request.pk, admin=admin, approve=True, note="誤按核准，其實要拒絕",
        )
        pairing.refresh_from_db()
        future_session.refresh_from_db()
        self.assertEqual(pairing.status, PairingStatus.ENDED)
        self.assertEqual(future_session.status, "CANCELLED")

        reverted = revert_pairing_release_decision(request_id=release_request.pk, admin=admin)
        self.assertEqual(reverted.status, PairingReleaseStatus.PENDING)
        self.assertIsNone(reverted.reviewed_by)
        self.assertIsNone(reverted.reviewed_at)
        self.assertEqual(reverted.review_note, "")
        pairing.refresh_from_db()
        future_session.refresh_from_db()
        self.assertEqual(pairing.status, PairingStatus.ACTIVE)
        self.assertIsNone(pairing.ended_at)
        self.assertEqual(pairing.end_reason, "")
        self.assertEqual(future_session.status, "SCHEDULED")
        self.assertEqual(future_session.cancellation_reason, "")
        log = AuditLog.objects.get(event_type="PAIRING_RELEASE_REVERTED")
        self.assertEqual(log.actor, admin)
        self.assertEqual(log.metadata["previous_status"], PairingReleaseStatus.APPROVED)

        # 撤回之後應該能重新審核一次,這次正確選「拒絕」。
        review_pairing_release_request(request_id=release_request.pk, admin=admin, approve=False, note="請用中文書寫")
        release_request.refresh_from_db()
        pairing.refresh_from_db()
        self.assertEqual(release_request.status, PairingReleaseStatus.REJECTED)
        self.assertEqual(pairing.status, PairingStatus.ACTIVE)

    def test_revert_rejected_release_does_not_touch_pairing(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        release_request = submit_pairing_release_request(
            pairing_id=pairing.pk, requester=self.tutee, reason=PairingReleaseReason.UNREACHABLE,
        )
        admin = User.objects.create_superuser(username="REVERT-REJECT-ADMIN", password="Admin-password-2026")
        review_pairing_release_request(request_id=release_request.pk, admin=admin, approve=False)
        reverted = revert_pairing_release_decision(request_id=release_request.pk, admin=admin)
        self.assertEqual(reverted.status, PairingReleaseStatus.PENDING)
        pairing.refresh_from_db()
        self.assertEqual(pairing.status, PairingStatus.ACTIVE)

    def test_revert_pairing_release_rejects_pending_request(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        release_request = submit_pairing_release_request(
            pairing_id=pairing.pk, requester=self.tutee, reason=PairingReleaseReason.UNREACHABLE,
        )
        admin = User.objects.create_superuser(username="REVERT-PENDING-ADMIN", password="Admin-password-2026")
        with self.assertRaises(ValidationError):
            revert_pairing_release_decision(request_id=release_request.pk, admin=admin)

    def test_non_admin_cannot_revert_pairing_release(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        release_request = submit_pairing_release_request(
            pairing_id=pairing.pk, requester=self.tutee, reason=PairingReleaseReason.UNREACHABLE,
        )
        admin = User.objects.create_superuser(username="REVERT-OWNER-ADMIN", password="Admin-password-2026")
        review_pairing_release_request(request_id=release_request.pk, admin=admin, approve=False)
        with self.assertRaises(ValidationError):
            revert_pairing_release_decision(request_id=release_request.pk, admin=self.tutor)

    def test_admin_can_revert_pairing_release_from_dashboard(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        release_request = submit_pairing_release_request(
            pairing_id=pairing.pk, requester=self.tutee, reason=PairingReleaseReason.UNREACHABLE,
        )
        admin = User.objects.create_superuser(username="REVERT-VIEW-ADMIN", password="Admin-password-2026")
        review_pairing_release_request(request_id=release_request.pk, admin=admin, approve=True)
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, reverse("tutoring:revert_pairing_release", args=[release_request.pk]))

        response = self.client.post(reverse("tutoring:revert_pairing_release", args=[release_request.pk]))
        self.assertRedirects(response, reverse("accounts:dashboard") + "#pairing-releases")
        release_request.refresh_from_db()
        pairing.refresh_from_db()
        self.assertEqual(release_request.status, PairingReleaseStatus.PENDING)
        self.assertEqual(pairing.status, PairingStatus.ACTIVE)

    def test_revert_button_hidden_for_auto_approved_release(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        requested_at = timezone.now()
        release_request = submit_pairing_release_request(
            pairing_id=pairing.pk, requester=self.tutee, reason=PairingReleaseReason.SCHEDULE_CONFLICT,
            now=requested_at,
        )
        self.assertEqual(process_pending_pairing_releases(now=requested_at + timedelta(hours=48, seconds=1)), 1)
        admin = User.objects.create_superuser(username="AUTO-APPROVED-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, reverse("tutoring:revert_pairing_release", args=[release_request.pk]))
        with self.assertRaises(ValidationError):
            revert_pairing_release_decision(request_id=release_request.pk, admin=admin)

    def test_release_request_appears_for_participant_and_admin(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "申請解除配對")
        self.assertNotContains(response, "管理員 48 小時內未處理，系統將自動解除")
        response = self.client.post(
            reverse("tutoring:request_pairing_release", args=[pairing.pk]),
            {"reason": PairingReleaseReason.NO_SHOW, "note": "已多次未到"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#overview")
        self.assertTrue(PairingReleaseRequest.objects.filter(pairing=pairing).exists())
        admin = User.objects.create_superuser(username="DASHBOARD-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "解除配對審核")
        self.assertContains(response, "已多次未到")

        release_request = PairingReleaseRequest.objects.get(pairing=pairing)
        review_pairing_release_request(request_id=release_request.pk, admin=admin, approve=True)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "提出申請者 / Requester")
        self.assertContains(response, 'class="release-requester"')
        self.assertContains(response, self.tutor.bilingual_name)

    def test_counterpart_sees_pending_release_notice_but_requester_does_not(self):
        """2026-09-10 (user-requested, after discussion with the department office): the
        counterpart (not the requester, who already knows) must see a notice on their own
        dashboard while a release request against their pairing is still pending."""
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        submit_pairing_release_request(
            pairing_id=pairing.pk, requester=self.tutor,
            reason=PairingReleaseReason.NO_SHOW, note="多次缺席",
        )
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "解除配對申請審核中")
        self.assertContains(response, "多次缺席")

        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "解除配對申請審核中")

    def test_sensitive_release_reason_is_masked_and_note_hidden_from_counterpart(self):
        """CONDUCT (and OTHER) must not reveal the accusatory reason or the free-text note
        to the counterpart — both are shown as a generic "其他原因 / Other" instead."""
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        submit_pairing_release_request(
            pairing_id=pairing.pk, requester=self.tutor,
            reason=PairingReleaseReason.CONDUCT, note="對方態度惡劣，多次口出惡言",
        )
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "其他原因")
        self.assertNotContains(response, "態度或行為問題")
        self.assertNotContains(response, "對方態度惡劣，多次口出惡言")

    def test_counterpart_sees_and_can_acknowledge_resolved_release_outcome(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        release_request = submit_pairing_release_request(
            pairing_id=pairing.pk, requester=self.tutor, reason=PairingReleaseReason.NO_SHOW, note="多次缺席",
        )
        admin = User.objects.create_superuser(username="NOTICE-ADMIN", password="Admin-password-2026")
        review_pairing_release_request(request_id=release_request.pk, admin=admin, approve=True)

        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "配對已解除")
        self.assertContains(response, "多次缺席")

        ack_response = self.client.post(
            reverse("tutoring:acknowledge_pairing_release", args=[release_request.pk])
        )
        self.assertRedirects(ack_response, reverse("accounts:dashboard") + "#overview")
        release_request.refresh_from_db()
        self.assertIsNotNone(release_request.counterpart_acknowledged_at)

        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "配對已解除")

    def test_requester_cannot_acknowledge_their_own_release_request(self):
        pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        release_request = submit_pairing_release_request(
            pairing_id=pairing.pk, requester=self.tutor, reason=PairingReleaseReason.NO_SHOW,
        )
        admin = User.objects.create_superuser(username="NOTICE-ADMIN2", password="Admin-password-2026")
        review_pairing_release_request(request_id=release_request.pk, admin=admin, approve=False)
        self.client.force_login(self.tutor)
        self.client.post(reverse("tutoring:acknowledge_pairing_release", args=[release_request.pk]))
        release_request.refresh_from_db()
        self.assertIsNone(release_request.counterpart_acknowledged_at)

    def test_pending_invitation_cap_blocks_new_invitations_for_tutor(self):
        second = self.make_tutee("TUTEE210", "第二位學生", "Second Tutee", self.ntnu_program)
        third = self.make_tutee("TUTEE220", "第三位學生", "Third Tutee", self.ntnu_program)
        fourth = self.make_tutee("TUTEE230", "第四位學生", "Fourth Tutee", self.ntnu_program)
        send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=second.pk)
        send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=third.pk)
        with self.assertRaises(ValidationError):
            send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=fourth.pk)

    def test_tutee_lock_applies_regardless_of_who_initiated_the_pending_invitation(self):
        """2026-09-10: superseded the old "3-pending cap counts both directions" rule for
        tutees specifically — a tutee can now only ever end up with one active tutor, so a
        single pending invitation (whichever side sent it) locks them well before the
        general 3-pending cap (MAX_PENDING_INVITATIONS_PER_USER, still relevant for tutors)
        would matter. Kept the "both directions" framing from the old test since that part
        of the intent — the lock isn't one-directional — still applies to the new rule."""
        tutor_b = self.make_maryland_tutor("TUTOR210", "第二位老師", "Second Tutor")
        tutor_c = self.make_maryland_tutor("TUTOR220", "第三位老師", "Third Tutor")
        send_invitation(initiator=self.maryland, tutor_id=self.maryland_tutor.pk, tutee_id=self.maryland.pk)
        with self.assertRaises(ValidationError):
            send_invitation(initiator=tutor_b, tutor_id=tutor_b.pk, tutee_id=self.maryland.pk)
        with self.assertRaises(ValidationError):
            send_invitation(initiator=self.maryland, tutor_id=tutor_c.pk, tutee_id=self.maryland.pk)

    def test_tutor_reaching_capacity_cancels_other_pending_invitations(self):
        tutee_b = self.make_tutee("TUTEE240", "乙學生", "Tutee B", self.ntnu_program)
        tutee_c = self.make_tutee("TUTEE250", "丙學生", "Tutee C", self.ntnu_program)
        invitation_a = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        invitation_b = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=tutee_b.pk)
        invitation_c = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=tutee_c.pk)

        respond_to_invitation(invitation_id=invitation_a.pk, responder=self.tutee, accept=True)
        invitation_c.refresh_from_db()
        self.assertEqual(invitation_c.status, InvitationStatus.PENDING)

        respond_to_invitation(invitation_id=invitation_b.pk, responder=tutee_b, accept=True)
        invitation_c.refresh_from_db()
        self.assertEqual(invitation_c.status, InvitationStatus.CANCELLED)

    def test_maryland_tutee_cannot_invite_a_second_tutor_while_one_invitation_is_pending(self):
        """2026-09-10: the tutee lock applies the same way regardless of who initiated the
        pending invitation — a Maryland tutee that already sent (or received) one pending
        invitation can't also send a second, competing one to a different tutor."""
        tutor_b = self.make_maryland_tutor("TUTOR240", "乙老師", "Tutor B")
        send_invitation(initiator=self.maryland, tutor_id=self.maryland_tutor.pk, tutee_id=self.maryland.pk)
        with self.assertRaises(ValidationError):
            send_invitation(initiator=self.maryland, tutor_id=tutor_b.pk, tutee_id=self.maryland.pk)


class MarylandTutorRosterTests(MatchingFixtureTestCase):
    """MEETING_CHANGE_REQUIREMENTS_2026-08-04.md item 4: Maryland tutees only match tutors on
    the Maryland course roster, and only bachelor's-level ones at that; ordinary tutors keep
    serving NTNU tutees as before."""

    def test_ordinary_tutor_does_not_see_maryland_tutee_as_candidate(self):
        candidates = anonymous_tutee_candidates(semester=self.semester, tutor=self.tutor)
        self.assertNotIn(self.maryland.pk, {c["user_id"] for c in candidates})
        self.assertIn(self.tutee.pk, {c["user_id"] for c in candidates})

    def test_maryland_tutor_only_sees_maryland_tutee_not_ntnu(self):
        candidates = anonymous_tutee_candidates(semester=self.semester, tutor=self.maryland_tutor)
        ids = {c["user_id"] for c in candidates}
        self.assertIn(self.maryland.pk, ids)
        self.assertNotIn(self.tutee.pk, ids)

    def test_maryland_roster_tutor_at_wrong_education_level_is_excluded(self):
        masters_tutor = self.make_tutor(
            "MARY-MASTERS", "碩士老師", "Masters Tutor",
            program=self.maryland_program, education_level=EducationLevel.MASTER,
        )
        tutee_candidates = anonymous_tutor_candidates(semester=self.semester, tutee=self.maryland)
        self.assertNotIn(masters_tutor.pk, {c["user_id"] for c in tutee_candidates})
        with self.assertRaises(ValidationError):
            send_invitation(initiator=self.maryland, tutor_id=masters_tutor.pk, tutee_id=self.maryland.pk)

    def test_send_invitation_rejects_ordinary_tutor_for_maryland_tutee_even_off_screen(self):
        with self.assertRaises(ValidationError):
            send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.maryland.pk)

    def test_send_invitation_rejects_maryland_tutor_for_ntnu_tutee_even_off_screen(self):
        with self.assertRaises(ValidationError):
            send_invitation(initiator=self.maryland_tutor, tutor_id=self.maryland_tutor.pk, tutee_id=self.tutee.pk)

    def test_ordinary_tutor_can_still_pair_with_ntnu_tutee(self):
        invitation = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        self.assertEqual(invitation.status, InvitationStatus.PENDING)


class AdminPairingTests(MatchingFixtureTestCase):
    """MEETING_CHANGE_REQUIREMENTS_2026-08-04.md item 12: Admin can build a pairing directly,
    including one extra active tutee for non-NTNU programs — but never for NTNU."""

    def test_non_admin_cannot_create_admin_pairing(self):
        with self.assertRaises(ValidationError):
            create_admin_pairing(
                admin=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk, semester_id=self.semester.pk,
            )

    def test_admin_can_create_pairing_without_invitation(self):
        admin = User.objects.create_superuser(username="PAIR-ADMIN1", password="Admin-password-2026")
        pairing = create_admin_pairing(
            admin=admin, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk, semester_id=self.semester.pk,
        )
        self.assertEqual(pairing.status, PairingStatus.ACTIVE)
        self.assertEqual(pairing.created_by, admin)
        self.assertIsNone(pairing.invitation)
        log = AuditLog.objects.get(event_type="ADMIN_PAIRING_CREATED")
        self.assertEqual(log.metadata["tutor"], self.tutor.username)
        self.assertEqual(log.metadata["tutee"], self.tutee.username)

    def test_admin_can_grant_third_tutee_for_non_ntnu_program(self):
        admin = User.objects.create_superuser(username="PAIR-ADMIN2", password="Admin-password-2026")
        second_maryland_tutee = self.make_tutee("MARY200", "馬里蘭學生二", "Maryland Student 2", self.maryland_program)
        third_maryland_tutee = self.make_tutee("MARY300", "馬里蘭學生三", "Maryland Student 3", self.maryland_program)
        invitation_a = send_invitation(
            initiator=self.maryland_tutor, tutor_id=self.maryland_tutor.pk, tutee_id=self.maryland.pk,
        )
        invitation_b = send_invitation(
            initiator=self.maryland_tutor, tutor_id=self.maryland_tutor.pk, tutee_id=second_maryland_tutee.pk,
        )
        respond_to_invitation(invitation_id=invitation_a.pk, responder=self.maryland, accept=True)
        respond_to_invitation(invitation_id=invitation_b.pk, responder=second_maryland_tutee, accept=True)
        with self.assertRaises(ValidationError):
            send_invitation(
                initiator=self.maryland_tutor, tutor_id=self.maryland_tutor.pk, tutee_id=third_maryland_tutee.pk,
            )
        pairing = create_admin_pairing(
            admin=admin, tutor_id=self.maryland_tutor.pk, tutee_id=third_maryland_tutee.pk,
            semester_id=self.semester.pk,
        )
        self.assertEqual(pairing.status, PairingStatus.ACTIVE)
        self.assertEqual(
            Pairing.objects.filter(tutor=self.maryland_tutor, status=PairingStatus.ACTIVE).count(), 3
        )

    def test_admin_cannot_grant_third_tutee_for_ntnu(self):
        admin = User.objects.create_superuser(username="PAIR-ADMIN3", password="Admin-password-2026")
        tutee_b = self.make_tutee("TUTEE300", "乙學生", "Tutee B", self.ntnu_program)
        tutee_c = self.make_tutee("TUTEE310", "丙學生", "Tutee C", self.ntnu_program)
        invitation_a = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        invitation_b = send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=tutee_b.pk)
        respond_to_invitation(invitation_id=invitation_a.pk, responder=self.tutee, accept=True)
        respond_to_invitation(invitation_id=invitation_b.pk, responder=tutee_b, accept=True)
        with self.assertRaises(ValidationError):
            create_admin_pairing(
                admin=admin, tutor_id=self.tutor.pk, tutee_id=tutee_c.pk, semester_id=self.semester.pk,
            )
        self.assertEqual(Pairing.objects.filter(tutor=self.tutor, status=PairingStatus.ACTIVE).count(), 2)

    def test_admin_pairing_rejects_semester_of_a_different_program(self):
        admin = User.objects.create_superuser(username="PAIR-ADMIN5", password="Admin-password-2026")
        kwargs = dict(
            name_zh="115學年度第1學期", name_en="115 Term 1", is_active=True,
            starts_on=self.semester.starts_on, ends_on=self.semester.ends_on,
        )
        ntnu_term = Semester.objects.create(program=self.ntnu_program, **kwargs)
        maryland_term = Semester.objects.create(program=self.maryland_program, **kwargs)
        with self.assertRaises(ValidationError):
            create_admin_pairing(
                admin=admin, tutor_id=self.maryland_tutor.pk, tutee_id=self.maryland.pk, semester_id=ntnu_term.pk,
            )
        self.assertFalse(Pairing.objects.exists())
        pairing = create_admin_pairing(
            admin=admin, tutor_id=self.maryland_tutor.pk, tutee_id=self.maryland.pk, semester_id=maryland_term.pk,
        )
        self.assertEqual(pairing.semester, maryland_term)

    def test_admin_pairing_still_enforces_program_roster_and_existing_tutor_checks(self):
        admin = User.objects.create_superuser(username="PAIR-ADMIN4", password="Admin-password-2026")
        with self.assertRaises(ValidationError):
            create_admin_pairing(
                admin=admin, tutor_id=self.tutor.pk, tutee_id=self.maryland.pk, semester_id=self.semester.pk,
            )
        create_admin_pairing(
            admin=admin, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk, semester_id=self.semester.pk,
        )
        other_tutor = self.make_tutor("TUTOR320", "另一位老師", "Other Tutor")
        with self.assertRaises(ValidationError):
            create_admin_pairing(
                admin=admin, tutor_id=other_tutor.pk, tutee_id=self.tutee.pk, semester_id=self.semester.pk,
            )

    def test_non_admin_cannot_reach_create_pairing_view(self):
        self.client.force_login(self.tutor)
        response = self.client.post(reverse("tutoring:create_pairing"), {
            "tutor": self.tutor.pk, "tutee": self.tutee.pk, "semester": self.semester.pk,
        })
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Pairing.objects.filter(tutor=self.tutor, tutee=self.tutee).exists())


class MatchingExclusionTests(MatchingFixtureTestCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser(
            username="EXCLUSION-ADMIN", password="Admin-password-2026"
        )

    def create_exclusion(self):
        return create_matching_exclusion(
            admin=self.admin,
            tutor_id=self.tutor.pk,
            tutee_id=self.tutee.pk,
            semester_id=self.semester.pk,
            reason="內部測試原因",
        )

    def test_exclusion_hides_both_participants_but_not_from_other_tutor(self):
        other_tutor = self.make_tutor("TUTOR-OTHER", "其他老師", "Other Tutor")
        self.create_exclusion()
        tutor_candidate_ids = {
            row["user_id"] for row in anonymous_tutee_candidates(semester=self.semester, tutor=self.tutor)
        }
        tutee_candidate_ids = {
            row["user_id"] for row in anonymous_tutor_candidates(semester=self.semester, tutee=self.tutee)
        }
        other_candidate_ids = {
            row["user_id"] for row in anonymous_tutee_candidates(semester=self.semester, tutor=other_tutor)
        }
        self.assertNotIn(self.tutee.pk, tutor_candidate_ids)
        self.assertNotIn(self.tutor.pk, tutee_candidate_ids)
        self.assertIn(self.tutee.pk, other_candidate_ids)

    def test_exclusion_blocks_direct_invitation_and_admin_pairing(self):
        self.create_exclusion()
        with self.assertRaises(ValidationError):
            send_invitation(initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk)
        with self.assertRaises(ValidationError):
            create_admin_pairing(
                admin=self.admin,
                tutor_id=self.tutor.pk,
                tutee_id=self.tutee.pk,
                semester_id=self.semester.pk,
            )

    def test_creating_exclusion_cancels_pending_invitation_without_exposing_reason(self):
        invitation = send_invitation(
            initiator=self.tutor, tutor_id=self.tutor.pk, tutee_id=self.tutee.pk
        )
        self.create_exclusion()
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, InvitationStatus.CANCELLED)
        self.assertNotIn(
            "內部測試原因",
            AuditLog.objects.get(event_type="INVITATION_CANCELLED_BY_MATCHING_EXCLUSION").description,
        )

    def test_revocation_restores_visibility_and_keeps_history(self):
        exclusion = self.create_exclusion()
        revoke_matching_exclusion(admin=self.admin, exclusion_id=exclusion.pk)
        exclusion.refresh_from_db()
        self.assertFalse(exclusion.is_active)
        self.assertEqual(exclusion.revoked_by, self.admin)
        candidate_ids = {
            row["user_id"] for row in anonymous_tutee_candidates(semester=self.semester, tutor=self.tutor)
        }
        self.assertIn(self.tutee.pk, candidate_ids)

    def test_internal_reason_is_not_rendered_to_tutor_or_tutee(self):
        self.create_exclusion()
        for user in (self.tutor, self.tutee):
            self.client.force_login(user)
            response = self.client.get(reverse("accounts:dashboard"))
            self.assertNotContains(response, "內部測試原因")

    def test_admin_navigation_places_exclusions_after_matching_and_releases(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        matching_index = content.index('data-dashboard-target="matching"')
        exclusion_index = content.index('data-dashboard-target="matching-exclusions"')
        release_index = content.index('data-dashboard-target="pairing-releases"')
        # 2026-11-19 側邊欄順序:配對管理 → 解除配對 → 配對排除
        self.assertLess(matching_index, release_index)
        self.assertLess(release_index, exclusion_index)
        self.assertContains(response, "內部原因不會顯示給使用者")

    def test_admin_exclusion_user_fields_support_name_or_student_id_search(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, 'data-searchable-user-select=""', count=2)
        self.assertContains(response, "輸入老師姓名或學號")
        self.assertContains(response, "輸入學生姓名或學號")
        self.assertContains(response, self.tutor.bilingual_name)
        self.assertContains(response, self.tutor.username)
        self.assertContains(response, self.tutee.bilingual_name)
        self.assertContains(response, self.tutee.username)

    def test_non_admin_cannot_create_or_revoke_exclusion(self):
        with self.assertRaises(ValidationError):
            create_matching_exclusion(
                admin=self.tutor,
                tutor_id=self.tutor.pk,
                tutee_id=self.tutee.pk,
                semester_id=self.semester.pk,
                reason="should fail",
            )
        exclusion = self.create_exclusion()
        with self.assertRaises(ValidationError):
            revoke_matching_exclusion(admin=self.tutor, exclusion_id=exclusion.pk)


class ClassWorkflowTests(TestCase):
    def setUp(self):
        today = timezone.localdate()
        self.semester = Semester.objects.create(
            name_zh="V2 測試學期", name_en="V2 test semester",
            starts_on=today - timedelta(days=7), ends_on=today + timedelta(days=90),
            is_active=True,
        )
        self.ntnu_program = PartnerProgram.objects.get(code="NTNU")
        tutor_roster = RosterEntry.objects.create(
            student_id="CLASS-TUTOR", name_zh="課程老師", name_en="Class Tutor", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        tutee_roster = RosterEntry.objects.create(
            student_id="CLASS-TUTEE", name_zh="課程學生", name_en="Class Student", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.ntnu_program,
        )
        self.tutor = User.objects.create_user(
            username="CLASS-TUTOR", password="Test-password-2026", role=Role.TUTOR,
            roster_entry=tutor_roster, name_zh="課程老師", name_en="Class Tutor",
        )
        self.tutee = User.objects.create_user(
            username="CLASS-TUTEE", password="Test-password-2026", role=Role.TUTEE,
            roster_entry=tutee_roster, name_zh="課程學生", name_en="Class Student",
        )
        self.pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)

    def aware(self, day, clock):
        return timezone.make_aware(datetime.combine(day, clock), timezone.get_current_timezone())

    def record_data(self, topic):
        return {
            "location": "綜合大樓 / General Building",
            "topic": topic,
            "content": "會話與發音練習",
            "reflection": "完成本次練習並互相回饋",
            "materials_used": "教科書第三課、口說練習卡",
            "individual_progress": "發音有進步，句子長度可再增加",
            "remarks": "",
        }

    def test_makeup_extension_allows_late_completion_but_no_new_classes(self):
        today = timezone.localdate()
        session = ClassSession.objects.create(
            pairing=self.pairing, class_date=today - timedelta(days=5), start_time=time(10),
            duration=Decimal("1.0"), created_by=self.tutor,
        )
        self.semester.ends_on = today - timedelta(days=3)
        self.semester.save()
        synchronize_matching_state()
        with self.assertRaises(ValidationError):
            check_in(session_id=session.pk, participant=self.tutee, reason="忘記")

        self.semester.makeup_extended_until = today + timedelta(days=9)
        self.semester.full_clean()
        self.semester.save()
        for user in (self.tutor, self.tutee):
            check_in(session_id=session.pk, participant=user, reason="忘記")
            submit_class_record(session_id=session.pk, author=user, data=self.record_data("補登"), reason="忘記")
        for user in (self.tutor, self.tutee):
            confirm_counterpart(session_id=session.pk, reviewer=user, status=ConfirmationStatus.CONFIRMED)
        self.assertEqual(ClassReview.objects.get(session=session).status, ClassReviewStatus.PENDING)
        self.pairing.refresh_from_db()
        with self.assertRaises(ValidationError):
            schedule_classes(
                tutor=self.tutor, pairing=self.pairing, class_date=today + timedelta(days=1),
                start_time=time(10), duration="1.0",
            )

    def test_makeup_extension_lifts_the_tutor_makeup_limit(self):
        today = timezone.localdate()
        sessions = [
            ClassSession.objects.create(
                pairing=self.pairing, class_date=today - timedelta(days=12 - index), start_time=time(10),
                duration=Decimal("1.0"), created_by=self.tutor,
            )
            for index in range(6)
        ]
        self.semester.ends_on = today - timedelta(days=3)
        self.semester.makeup_extended_until = today + timedelta(days=9)
        self.semester.save()
        for session in sessions:
            check_in(session_id=session.pk, participant=self.tutor, reason="忘記")
            submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("補登"), reason="忘記")
        self.assertEqual(Attendance.objects.filter(participant=self.tutor, is_makeup=True).count(), 6)
        self.assertEqual(ClassRecord.objects.filter(author=self.tutor, is_makeup=True).count(), 6)

    def test_makeup_extension_must_be_after_the_end_date(self):
        self.semester.makeup_extended_until = self.semester.ends_on
        with self.assertRaises(ValidationError):
            self.semester.full_clean()

    def test_schedule_class_outside_semester_error_names_the_exact_semester_dates(self):
        """2026-09-16(使用者要求):錯誤訊息附上確切的學期起訖日,不要只說「須在本學期
        內」卻不講範圍是什麼。"""
        with self.assertRaises(ValidationError) as ctx:
            schedule_classes(
                tutor=self.tutor, pairing=self.pairing,
                class_date=self.semester.ends_on + timedelta(days=1),
                start_time=time(10), duration="1.0",
            )
        message = str(ctx.exception)
        self.assertIn(self.semester.starts_on.isoformat(), message)
        self.assertIn(self.semester.ends_on.isoformat(), message)

    def test_schedule_panel_shows_semester_date_range_next_to_schedule_heading(self):
        """2026-09-17(使用者要求):在「安排課程 / Schedule a class」旁邊加上標籤,顯示
        「上課日期須在本學期內 YYYY-MM-DD～YYYY-MM-DD」,日期直接抓 Admin 學期設定的值,
        不是寫死或另外算的日期。"""
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "上課日期須在本學期內")
        self.assertContains(response, self.semester.starts_on.strftime("%Y-%m-%d"))
        self.assertContains(response, self.semester.ends_on.strftime("%Y-%m-%d"))

    def test_schedule_class_view_returns_to_schedule_tab_on_success_and_error(self):
        """schedule_class's form lives on the dashboard's #schedule tab; both the success
        and validation-error redirects used to drop the tutor back on #overview instead."""
        self.client.force_login(self.tutor)
        class_date = timezone.localdate() + timedelta(days=1)
        response = self.client.post(
            reverse("tutoring:schedule_class"),
            {
                "pairing": self.pairing.pk,
                "class_date": class_date.isoformat(),
                "start_time": "10:00",
                "duration": "1.0",
            },
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#schedule")

        invalid_response = self.client.post(reverse("tutoring:schedule_class"), {})
        self.assertRedirects(invalid_response, reverse("accounts:dashboard") + "#schedule")

    def test_class_cancel_returns_to_schedule_tab(self):
        class_date = timezone.localdate() + timedelta(days=1)
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date, start_time=time(10), duration="1.0"
        )[0]
        self.client.force_login(self.tutor)
        response = self.client.post(reverse("tutoring:class_cancel", args=[session.pk]))
        self.assertRedirects(response, reverse("accounts:dashboard") + "#schedule")

    def test_class_review_without_next_param_returns_to_class_review_tab(self):
        class_date = timezone.localdate() + timedelta(days=1)
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date, start_time=time(10), duration="1.0"
        )[0]
        ClassReview.objects.create(session=session, status=ClassReviewStatus.PENDING)
        admin = User.objects.create_superuser(username="CLASS-REVIEW-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(
            reverse("tutoring:review_class", args=[session.pk]), {"action": "approve"}
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#class-review")

    def test_tutor_side_only_session_needs_only_tutor_side_and_counts_for_tutor_only(self):
        """2026-12-23(系主任指示):旗標為真的課程,老師簽到+紀錄齊全即進待審核,核准後只計入老師時數。"""
        from tutoring.reporting import valid_sessions_for_user
        class_date = timezone.localdate() - timedelta(days=2)
        session = ClassSession.objects.create(
            pairing=self.pairing, class_date=class_date, start_time=time(10),
            duration=Decimal("1.0"), created_by=self.tutor,
        )
        ClassReview.objects.update_or_create(session=session, defaults={"tutor_side_only": True})
        now = self.aware(class_date + timedelta(days=1), time(9))
        check_in(session_id=session.pk, participant=self.tutor, reason="補簽", now=now)
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("補登"), reason="補登", now=now)
        session.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)
        admin = User.objects.create_superuser(username="TSO-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="系主任同意")
        session = ClassSession.objects.get(pk=session.pk)
        self.assertTrue(class_is_valid(session))
        self.assertTrue(class_is_valid(session, viewer=self.tutor))
        self.assertFalse(class_is_valid(session, viewer=self.tutee))
        rng = (class_date - timedelta(days=1), class_date + timedelta(days=1))
        self.assertEqual(len(valid_sessions_for_user(self.tutor, *rng)), 1)
        self.assertEqual(len(valid_sessions_for_user(self.tutee, *rng)), 0)

    def test_delete_class_review_decision_resets_approved_result_to_pending(self):
        """2026-09-16(使用者要求):比照口語能力審核既有的撤回機制,課程審核也要能撤回
        已核准/未核准的結果,回到 PENDING 讓管理員重新審核。2026-10-02(使用者更正「撤回
        這一筆，就不要留紀錄」)起,撤回=把該筆 ClassReviewDecision 整筆刪除,不是只把
        ClassReview 本身的狀態退回 PENDING 然後把決定留在歷史裡——撤回的是「目前最新」
        那一筆時,歷史表裡這筆紀錄會完全消失,不會留下任何痕跡。"""
        class_date = timezone.localdate() + timedelta(days=1)
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date, start_time=time(10), duration="1.0"
        )[0]
        ClassReview.objects.create(session=session, status=ClassReviewStatus.PENDING)
        admin = User.objects.create_superuser(username="REVERT-REVIEW-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已確認")
        decision = session.class_review.decisions.get()
        reverted = delete_class_review_decision(decision_id=decision.pk, admin=admin)
        self.assertEqual(reverted.status, ClassReviewStatus.PENDING)
        self.assertIsNone(reverted.reviewed_by)
        self.assertEqual(reverted.review_note, "")
        self.assertIsNone(reverted.reviewed_at)
        self.assertEqual(reverted.decisions.count(), 0)
        self.assertFalse(ClassReviewDecision.objects.filter(pk=decision.pk).exists())

    def test_delete_class_review_decision_on_superseded_entry_keeps_current_status(self):
        """撤回的若不是「目前這一筆」(例如先被要求補正、後來又通過了,這時撤回那筆較舊的
        「補正」紀錄),純粹只是從歷史清單移除這筆舊紀錄,不應該動到目前已經是通過的
        ClassReview 狀態。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REVERT-SUPERSEDED-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補正")
        older_decision = session.class_review.decisions.get()
        now = self.aware(timezone.localdate(), time(11, 5))
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("補正"), now=now)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已補齊")

        reverted = delete_class_review_decision(decision_id=older_decision.pk, admin=admin)
        self.assertEqual(reverted.status, ClassReviewStatus.APPROVED)
        self.assertEqual(reverted.review_note, "已補齊")
        self.assertEqual(reverted.decisions.count(), 1)
        self.assertEqual(reverted.decisions.get().note, "已補齊")

    def test_delete_class_review_decision_raises_for_unknown_decision_id(self):
        admin = User.objects.create_superuser(username="REVERT-UNKNOWN-ADMIN", password="Admin-password-2026")
        with self.assertRaises(ObjectDoesNotExist):
            delete_class_review_decision(decision_id=999999, admin=admin)

    def test_non_admin_cannot_delete_class_review_decision(self):
        class_date = timezone.localdate() + timedelta(days=1)
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date, start_time=time(10), duration="1.0"
        )[0]
        ClassReview.objects.create(session=session, status=ClassReviewStatus.PENDING)
        admin = User.objects.create_superuser(username="REVERT-ADMIN-OWNER", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REJECTED, note="不通過")
        decision = session.class_review.decisions.get()
        with self.assertRaises(ValidationError):
            delete_class_review_decision(decision_id=decision.pk, admin=self.tutor)

    def test_admin_can_delete_class_review_decision_from_class_detail(self):
        class_date = timezone.localdate() + timedelta(days=1)
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date, start_time=time(10), duration="1.0"
        )[0]
        ClassReview.objects.create(session=session, status=ClassReviewStatus.PENDING)
        admin = User.objects.create_superuser(username="REVERT-VIEW-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已確認")
        decision = session.class_review.decisions.get()
        self.client.force_login(admin)

        # 2026-10-02(使用者最終確認「每個紀錄都要放撤回按鈕」「撤回這一筆，就不要留紀錄」):
        # 撤回改成對單一 ClassReviewDecision 操作,固定導回該堂課的 admin_class_detail.html
        # (與使用者實際點擊歷史卡片裡的撤回按鈕送出的請求相同)。
        response = self.client.post(
            reverse("tutoring:delete_class_review_decision", args=[decision.pk])
        )
        self.assertRedirects(response, reverse("tutoring:class_detail", args=[session.pk]))
        session.class_review.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)
        self.assertFalse(ClassReviewDecision.objects.filter(pk=decision.pk).exists())

    def test_schedule_reserves_weekly_quota_and_dashboard_shows_class(self):
        # Anchor to the Tuesday/Wednesday of a future week instead of "today + 1/+2 days":
        # the old relative offsets silently crossed two different Mon-Sun weeks whenever
        # the test happened to run on a Saturday (today+1 = Sunday, today+2 = Monday), so
        # the weekly quota check below never actually triggered on that one day of the week.
        today = timezone.localdate()
        next_monday = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
        class_date = next_monday + timedelta(days=1)
        sessions = schedule_classes(
            tutor=self.tutor,
            pairing=self.pairing,
            class_date=class_date,
            start_time=time(22, 30),
            duration="1.5",
        )
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].ends_at.date(), class_date + timedelta(days=1))
        with self.assertRaises(ValidationError):
            schedule_classes(
                tutor=self.tutor,
                pairing=self.pairing,
                class_date=class_date + timedelta(days=1),
                start_time=time(10),
                duration="1.0",
            )
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "我的課表")
        self.assertContains(response, reverse("tutoring:class_detail", args=[sessions[0].pk]))

    def test_start_time_accepts_five_minute_increments(self):
        class_date = timezone.localdate() + timedelta(days=1)
        session = schedule_classes(
            tutor=self.tutor,
            pairing=self.pairing,
            class_date=class_date,
            start_time=time(17, 20),
            duration="1.0",
        )[0]
        self.assertEqual(session.start_time, time(17, 20))
        with self.assertRaises(ValidationError):
            schedule_classes(
                tutor=self.tutor,
                pairing=self.pairing,
                class_date=class_date + timedelta(days=7),
                start_time=time(17, 22),
                duration="1.0",
            )

    def test_schedule_form_pairing_dropdown_does_not_show_tutee_username(self):
        form = ScheduleClassForm(tutor=self.tutor)
        rendered_option = str(form["pairing"])
        self.assertIn(self.tutee.name_zh, rendered_option)
        self.assertNotIn(self.tutee.username, rendered_option)

    def test_schedule_form_lists_only_five_minute_values(self):
        class_date = timezone.localdate() + timedelta(days=1)
        form = ScheduleClassForm(
            {
                "pairing": self.pairing.pk,
                "class_date": class_date.isoformat(),
                "start_time_0": "17",
                "start_time_1": "20",
                "duration": "1",
                "repeat_weekly": "",
                "repeat_until": "",
            },
            tutor=self.tutor,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["start_time"], time(17, 20))
        minute_choices = [value for value, _label in form.fields["start_time"].widget.widgets[1].choices]
        self.assertEqual(minute_choices, [f"{minute:02d}" for minute in range(0, 60, 5)])

    def test_tutor_can_cancel_own_and_tutee_check_in_but_not_after_record(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutor, now=now)
        check_in(session_id=session.pk, participant=self.tutee, now=now)
        with self.assertRaises(ValidationError):
            cancel_check_in(session_id=session.pk, actor=self.tutee, target=self.tutee)
        cancel_check_in(session_id=session.pk, actor=self.tutor, target=self.tutee)
        self.assertFalse(session.attendances.filter(participant=self.tutee).exists())
        with self.assertRaises(ValidationError):
            cancel_check_in(session_id=session.pk, actor=self.tutor, target=self.tutee)
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("老師紀錄"), now=now)
        with self.assertRaises(ValidationError):
            cancel_check_in(session_id=session.pk, actor=self.tutor, target=self.tutor)
        self.assertTrue(AuditLog.objects.filter(event_type="CLASS_CHECK_IN_CANCELLED").exists())

    def test_mutual_confirmation_alone_no_longer_creates_valid_hours_without_admin_review(self):
        """2026-09-10 (user-requested): every class now needs admin approval on top of
        mutual confirmation to count as valid hours, not just late/makeup ones as before.
        An on-time class that both parties confirm is PENDING admin review, not valid,
        until an admin explicitly approves it."""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutor, now=normal_now)
        check_in(session_id=session.pk, participant=self.tutee, now=normal_now)
        submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("老師紀錄"), now=normal_now
        )
        submit_class_record(
            session_id=session.pk, author=self.tutee, data=self.record_data("學生紀錄"), now=normal_now
        )
        confirm_counterpart(
            session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED
        )
        confirm_counterpart(
            session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED
        )
        session.refresh_from_db()
        self.assertFalse(class_is_valid(session))
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)
        admin = User.objects.create_superuser(username="ONTIME-REVIEW-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED)
        session.refresh_from_db()
        self.assertTrue(class_is_valid(session))

    def test_editing_own_record_after_both_confirmed_keeps_pending_review_without_reconfirmation(self):
        """2026-10-19(使用者要求「第一次填寫課堂紀錄需要雙方確認，過後的每一次更新就
        不用等待雙方確認」,取代 2026-10-01 的舊規則——舊版在這個情境下會把狀態打回
        WAITING、刪除對方的確認,要求重新走一次互相確認):雙方第一次互相確認完成後
        ClassReview 進入 PENDING;老師之後再編輯自己的紀錄,不應該再影響對方既有的
        確認,也不應該退回 WAITING——應該維持 PENDING,讓管理員直接審核最新內容。"""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutor, now=normal_now)
        check_in(session_id=session.pk, participant=self.tutee, now=normal_now)
        submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("老師紀錄"), now=normal_now
        )
        submit_class_record(
            session_id=session.pk, author=self.tutee, data=self.record_data("學生紀錄"), now=normal_now
        )
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)
        session.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)

        # Tutor edits their own record again — this is the first *update* after the
        # first-time submission, so mutual confirmation should no longer be required:
        # the tutee's existing confirmation of the tutor must survive, and the review
        # must stay PENDING (ready for admin review), not drop back to WAITING.
        submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("老師更新後的紀錄"), now=normal_now
        )
        session.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)
        self.assertEqual(
            ClassConfirmation.objects.filter(
                session=session, status=ConfirmationStatus.CONFIRMED, attendance_confirmed=True, record_confirmed=True
            ).count(),
            2,
        )
        tutor_record = session.class_records.get(author=self.tutor)
        self.assertEqual(tutor_record.topic, "老師更新後的紀錄")

    def test_submit_class_record_creates_revision_snapshot_on_first_save(self):
        """2026-10-05(使用者要求「重新送審時列出 tutor/tutee 所有編輯/更新內容,前後都要,
        這樣比較好對比」):每次成功儲存課堂紀錄,連第一次建立也要留一筆快照,否則第一筆
        沒有「前一版」可比對時,畫面上反而完全看不到最初版本是什麼。"""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        record = submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("第一版紀錄"), now=normal_now
        )
        self.assertEqual(record.revisions.count(), 1)
        self.assertEqual(record.revisions.first().topic, "第一版紀錄")

    def test_submit_class_record_appends_revision_on_edit_without_deleting_old_one(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("第一版紀錄"), now=normal_now
        )
        record = submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("第二版紀錄"), now=normal_now
        )
        self.assertEqual(record.revisions.count(), 2)
        topics = [rev.topic for rev in record.revisions.all()]
        self.assertEqual(topics, ["第二版紀錄", "第一版紀錄"])  # ordered newest first

    def test_class_record_revision_diffs_excludes_the_initial_submission(self):
        """2026-10-05(使用者要求「只要顯示更新的個欄位，第一次填寫就不用顯示，這樣看起來
        才不會亂亂的」):初次填寫沒有更早的版本可以比較,不算「更新」,不應該出現在
        diff 清單裡。"""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        record = submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("第一版紀錄"), now=normal_now
        )
        self.assertEqual(class_record_revision_diffs(record), [])

    def test_class_record_revision_diffs_only_lists_the_fields_that_actually_changed(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        data = self.record_data("原始教學目標")
        submit_class_record(session_id=session.pk, author=self.tutor, data=data, now=normal_now)
        edited = dict(data)
        edited["topic"] = "修改後教學目標"
        record = submit_class_record(session_id=session.pk, author=self.tutor, data=edited, now=normal_now)
        diffs = class_record_revision_diffs(record)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(
            diffs[0]["changes"],
            [{"label": "本次教學目標 / Teaching goal", "old": "原始教學目標", "new": "修改後教學目標"}],
        )

    def test_class_record_revision_diffs_skips_a_resave_with_no_actual_change(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        data = self.record_data("不變的教學目標")
        submit_class_record(session_id=session.pk, author=self.tutor, data=data, now=normal_now)
        record = submit_class_record(session_id=session.pk, author=self.tutor, data=dict(data), now=normal_now)
        self.assertEqual(class_record_revision_diffs(record), [])

    def test_admin_class_detail_edit_history_card_shows_only_the_changed_field(self):
        """核心場景(使用者實際回報):助教審了兩次通過,學生每次通過後又偷偷改了課堂紀錄,
        助教完全看不出改了什麼。編輯歷程卡片要同時列出改之前跟改之後的值,但只限真的
        變動過的欄位——這個案例裡只有「本次教學目標」不同,其餘欄位不應該重複列出。"""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        submit_class_record(
            session_id=session.pk, author=self.tutee, data=self.record_data("學生初次送出的教學目標"), now=normal_now
        )
        submit_class_record(
            session_id=session.pk, author=self.tutee, data=self.record_data("學生偷偷改過的教學目標"), now=normal_now
        )
        admin = User.objects.create_superuser(username="REVISION-CARD-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        content = response.content.decode()
        self.assertIn("老師/學生編輯紀錄 <small>Teacher/student edit history</small>", content)
        self.assertIn("學生初次送出的教學目標", content)
        self.assertIn("學生偷偷改過的教學目標", content)
        self.assertIn("學生 <small>Student</small>", content)
        # Only the tutee submitted a record — the teacher's column has nothing to show.
        self.assertNotIn("老師 <small>Teacher</small>", content)
        edit_history_section = content[content.index("老師/學生編輯紀錄 <small>Teacher/student edit history</small>"):]
        self.assertIn("本次教學目標 / Teaching goal", edit_history_section)
        # location/content/etc. weren't touched between the two saves, so they must not
        # show up as a changed field inside the edit history card specifically (the raw
        # "老師/學生提交資料" cards above it still show every field, unrelated to this).
        self.assertNotIn("上課地點 / Location", edit_history_section)

    def test_admin_class_detail_omits_edit_history_card_when_record_was_only_submitted_once(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("唯一一版"), now=normal_now
        )
        admin = User.objects.create_superuser(username="FIRST-SUBMIT-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertNotContains(response, "老師/學生編輯紀錄 <small>Teacher/student edit history</small>")

    def test_admin_class_detail_omits_edit_history_card_when_nobody_has_submitted_a_record(self):
        class_date = timezone.localdate() + timedelta(days=1)
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(timezone.localdate(), time(9)),
        )[0]
        admin = User.objects.create_superuser(username="NO-RECORD-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertNotContains(response, "老師/學生編輯紀錄 <small>Teacher/student edit history</small>")

    def test_admin_class_detail_shows_confirmation_result_with_status_color_class(self):
        """2026-09-15(使用者要求):Admin 的課堂審核介面(admin_record_card.html)原本的
        「確認結果」不論狀態一律套用同一個中性樣式,使用者要求跟 Tutor/Tutee 端(2026-09-15
        已改成綠/紅兩色)同步——這裡補上跟 class_detail.html 相同的
        `review-result-{{ status|lower }}` class,共用同一組 CSS 規則。"""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutor, now=normal_now)
        submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("老師紀錄"), now=normal_now
        )
        confirm_counterpart(
            session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.REVISION, note="請補充內容"
        )
        admin = User.objects.create_superuser(username="CONFIRM-COLOR-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, "review-result-revision")

    def test_admin_class_detail_confirmation_shows_under_the_confirmed_persons_own_card(self):
        """2026-10-01(使用者回報):「晏祥徵 x 譚小珍，為什麼tutee沒有填寫課堂紀錄，tutor
        還可以確認無誤」。實際原因:`class_detail()` 的 Admin 分支原本用 `reviewer_id` 篩選
        `tutor_confirmation`/`tutee_confirmation`,等於把「這個人審核對方的那筆確認」秀在
        「這個人自己提交資料」的卡片上,跟 `admin_record_card.html` 的 heading(老師/學生
        提交資料)語意顛倒——必須改用 `subject_id`(被確認的對象)篩選,才會跟卡片上顯示的
        那份紀錄對得起來。這裡重現:Tutor 簽到並送出紀錄,Tutee 只簽到、沒有送出課堂紀錄,
        Tutee 確認 Tutor 的紀錄無誤。「確認無誤」必須出現在老師的卡片而非學生的卡片下方,
        學生卡片應顯示「尚未確認」。"""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutor, now=normal_now)
        check_in(session_id=session.pk, participant=self.tutee, now=normal_now)
        submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("老師紀錄"), now=normal_now
        )
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)

        admin = User.objects.create_superuser(username="CARD-SWAP-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        content = response.content.decode()

        teacher_index = content.index("老師提交資料")
        student_index = content.index("學生提交資料")
        teacher_section = content[teacher_index:student_index]
        student_section = content[student_index:]

        self.assertIn("review-result-confirmed", teacher_section)
        self.assertIn("確認無誤", teacher_section)
        self.assertNotIn("review-result-confirmed", student_section)
        self.assertIn("尚未確認", student_section)

    def _confirmed_pending_session(self, *, class_date=None, now=None):
        class_date = class_date or timezone.localdate()
        now = now or self.aware(class_date, time(11, 5))
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        check_in(session_id=session.pk, participant=self.tutor, now=now)
        check_in(session_id=session.pk, participant=self.tutee, now=now)
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("老師紀錄"), now=now)
        submit_class_record(session_id=session.pk, author=self.tutee, data=self.record_data("學生紀錄"), now=now)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)
        session.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)
        return session

    def test_review_class_session_accepts_revise_decision(self):
        """2026-10-01(使用者要求):新增「待補正 / Revise」,跟「未通過」區分開來——這個
        狀態代表課堂紀錄還有地方需要補正,不是終局的未通過。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REVISE-DECISION-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="教材照片請補上")
        session.class_review.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.REVISE)
        self.assertEqual(session.class_review.review_note, "教材照片請補上")
        self.assertEqual(session.class_review.reviewed_by, admin)
        self.assertFalse(class_is_valid(session))

    def test_submit_class_record_rejects_edit_once_review_is_approved(self):
        """2026-10-05(使用者要求「如果審核通過的課堂時數，就不能再更新，不然會有人一直
        送」):一旦管理員審核通過,課堂紀錄不應該再能編輯——舊規則允許無限次編輯,每次都
        會把 ClassReview 打回 WAITING 要求重新走一次互相確認+審核,等於沒有上限地重送。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="LOCK-AFTER-APPROVE-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="通過")
        now = self.aware(timezone.localdate(), time(11, 5))
        with self.assertRaises(ValidationError):
            submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("想偷改"), now=now)
        # The rejected edit must not have taken effect.
        session.class_review.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.APPROVED)
        tutor_record = session.class_records.get(author=self.tutor)
        self.assertEqual(tutor_record.topic, "老師紀錄")

    def test_submit_class_record_still_allows_edit_after_revise_or_reject(self):
        """只鎖 APPROVED——REJECTED/REVISE 本來就需要(或至少允許)重新編輯補正,範圍不該
        跟著一起被鎖住。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="STILL-EDITABLE-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補照片")
        now = self.aware(timezone.localdate(), time(11, 5))
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("補正後"), now=now)
        session.class_review.refresh_from_db()
        # 2026-10-19(使用者要求「過後的每一次更新就不用等待雙方確認」):補正後直接退回
        # PENDING,不需要再呼叫 confirm_counterpart() 走一次重新確認。
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)

        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REJECTED, note="未通過")
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("未通過後仍可編輯"), now=now)

    def _revise_n_times(self, session, admin, times):
        now = self.aware(timezone.localdate(), time(11, 5))
        for index in range(times):
            review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note=f"補正{index}")
            submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data(f"補正後{index}"), now=now)

    def test_contact_office_option_only_after_five_revise_decisions(self):
        """2026-11-01:累計 5 次待補正後,下次送審的審核表單才出現「請聯繫系辦」。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="CONTACT-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        url = reverse("tutoring:class_detail", args=[session.pk])
        self._revise_n_times(session, admin, 4)
        self.assertNotContains(self.client.get(url), "請聯繫系辦 / Contact office")
        with self.assertRaises(ValidationError):
            review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.CONTACT_OFFICE)
        self._revise_n_times(session, admin, 1)
        self.assertContains(self.client.get(url), "請聯繫系辦 / Contact office")

    def test_contact_office_locks_tutor_only_and_unlock_allows_one_more_submission(self):
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="CONTACT-LOCK-ADMIN", password="Admin-password-2026")
        self._revise_n_times(session, admin, 5)
        self.client.force_login(admin)
        self.client.post(reverse("tutoring:review_class", args=[session.pk]), {"action": "contact", "note": "自行輸入的不採用"})
        review = ClassReview.objects.get(session=session)
        self.assertEqual(review.status, ClassReviewStatus.CONTACT_OFFICE)
        self.assertIn("mpts.tcsl2026@gmail.com", review.review_note)
        self.assertNotIn("自行輸入", review.review_note)

        now = self.aware(timezone.localdate(), time(11, 5))
        with self.assertRaises(ValidationError):
            submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("鎖定中"), now=now)
        # 學生仍可編輯,且不會把課程拉出「聯繫管理員」。
        submit_class_record(session_id=session.pk, author=self.tutee, data=self.record_data("學生編輯"), now=now)
        review.refresh_from_db()
        self.assertEqual(review.status, ClassReviewStatus.CONTACT_OFFICE)

        self.client.force_login(self.tutor)
        tutor_page = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(tutor_page, "此課堂紀錄已鎖定")
        self.assertNotContains(tutor_page, "更新紀錄 / Update record")

        sections = {}
        self.client.force_login(admin)
        sections = {r["status"]: r for r in self.client.get(reverse("accounts:dashboard")).context["class_review_groups"][0]["sections"]}
        self.assertEqual(sections["CONTACT"]["page"].paginator.count, 1)

        self.client.post(reverse("tutoring:unlock_class_review", args=[session.pk]))
        review.refresh_from_db()
        self.assertEqual(review.status, ClassReviewStatus.REVISE)
        self.assertTrue(AuditLog.objects.filter(event_type="CLASS_REVIEW_UNLOCKED").exists())
        self.assertEqual(review.review_note, "已完成諮詢，請依諮詢結果補正課堂紀錄後再次送審。")
        self.assertEqual(review.decisions.first().note, review.review_note)
        sections = {r["status"]: r for r in self.client.get(reverse("accounts:dashboard")).context["class_review_groups"][0]["sections"]}
        self.assertEqual(sections["CONTACT"]["page"].paginator.count, 1)
        self.assertFalse(sections["CONTACT"]["has_updates"])
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("解鎖後補交"), now=now)
        review.refresh_from_db()
        self.assertEqual(review.status, ClassReviewStatus.PENDING)
        # 送審後仍留在「聯繫管理員」區塊並顯示紅點,不回到「等待管理員核准」。
        sections = {r["status"]: r for r in self.client.get(reverse("accounts:dashboard")).context["class_review_groups"][0]["sections"]}
        self.assertEqual(sections["CONTACT"]["page"].paginator.count, 1)
        self.assertTrue(sections["CONTACT"]["has_updates"])
        self.assertEqual(sections["PENDING"]["page"].paginator.count, 0)
        # 管理員做出下一次決定後離開該區塊。
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REJECTED, note="未通過")
        sections = {r["status"]: r for r in self.client.get(reverse("accounts:dashboard")).context["class_review_groups"][0]["sections"]}
        self.assertEqual(sections["CONTACT"]["page"].paginator.count, 0)
        review.refresh_from_db()
        self.assertEqual(review.status, ClassReviewStatus.REJECTED)
        review.status = ClassReviewStatus.PENDING
        review.save()
        # 最後一次送審:不再提供「請聯繫系辦」,只能通過/待補正/未通過。
        self.assertNotContains(self.client.get(reverse("tutoring:class_detail", args=[session.pk])), "請聯繫系辦 / Contact office")

    def test_non_admin_cannot_unlock_class_review(self):
        session = self._confirmed_pending_session()
        self.client.force_login(self.tutor)
        self.assertEqual(self.client.post(reverse("tutoring:unlock_class_review", args=[session.pk])).status_code, 404)

    def test_submit_class_record_allows_edit_again_after_approval_is_reverted(self):
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REVERT-UNLOCKS-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="通過")
        decision = session.class_review.decisions.first()
        delete_class_review_decision(decision_id=decision.pk, admin=admin)
        session.class_review.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)
        now = self.aware(timezone.localdate(), time(11, 5))
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("撤回後可以再改"), now=now)
        tutor_record = session.class_records.get(author=self.tutor)
        self.assertEqual(tutor_record.topic, "撤回後可以再改")

    def test_class_detail_hides_record_form_once_approved(self):
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="LOCK-UI-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="通過")
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, "課堂時數已審核通過，紀錄無法再修改")
        self.assertNotContains(response, "更新紀錄 / Update record")

    def test_confirm_counterpart_rejects_after_approval(self):
        """2026-10-05(使用者要求「確認對方的簽到與課堂紀錄的三個按鈕也可以隱藏，只要留
        確認紀錄結果就好，以防有人手癢去點」):審核通過後,連「確認」動作本身也要被伺服器端
        擋下,不只是前端不顯示按鈕。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="LOCK-CONFIRM-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="通過")
        with self.assertRaises(ValidationError):
            confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)

    def test_confirm_counterpart_allowed_again_after_approval_is_reverted(self):
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REVERT-CONFIRM-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="通過")
        decision = session.class_review.decisions.first()
        delete_class_review_decision(decision_id=decision.pk, admin=admin)
        session.class_review.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)

    def test_class_detail_hides_confirm_buttons_but_keeps_result_once_approved(self):
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="LOCK-CONFIRM-UI-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="通過")
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        content = response.content.decode()
        # "確認無誤 / Confirm" is a prefix of own_confirmation's own display text
        # ("確認無誤 / Confirmed"), so assert on the button markup itself rather than
        # that label text to avoid a false positive against the kept result line below.
        self.assertNotIn('name="status" value="CONFIRMED"', content)
        self.assertNotIn('name="status" value="REVISION"', content)
        self.assertNotIn('name="status" value="ISSUE"', content)
        self.assertIn("目前確認結果", content)

    def test_delete_class_review_decision_from_revise_back_to_pending(self):
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REVISE-REVERT-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補正")
        decision = session.class_review.decisions.get()
        reverted = delete_class_review_decision(decision_id=decision.pk, admin=admin)
        self.assertEqual(reverted.status, ClassReviewStatus.PENDING)
        self.assertIsNone(reverted.reviewed_by)
        self.assertEqual(reverted.review_note, "")
        self.assertIsNone(reverted.reviewed_at)
        self.assertEqual(reverted.decisions.count(), 0)

    def test_editing_own_record_after_revise_returns_directly_to_pending(self):
        """2026-10-19(使用者要求「第一次填寫課堂紀錄需要雙方確認，過後的每一次更新就
        不用等待雙方確認」,取代舊規則「REVISE 跟 APPROVED/REJECTED 一樣要重置回
        WAITING 讓雙方重新互相確認」):老師補正(這是對這筆紀錄的更新,不是第一次送出)
        後應該直接退回 PENDING 讓管理員重新審核,不需要再等雙方重新確認——對方既有的
        確認也應該維持不變。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REVISE-EDIT-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補正教材")
        submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("老師補正後的紀錄"),
            now=self.aware(timezone.localdate(), time(11, 5)),
        )
        session.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)
        self.assertIsNone(session.class_review.reviewed_by)
        self.assertEqual(session.class_review.review_note, "")
        self.assertIsNone(session.class_review.reviewed_at)
        self.assertEqual(
            ClassConfirmation.objects.filter(
                session=session, status=ConfirmationStatus.CONFIRMED, attendance_confirmed=True, record_confirmed=True
            ).count(),
            2,
        )

    def test_review_note_carries_over_as_previous_comment_until_next_decision(self):
        """2026-10-01(使用者要求「admin的審核意見上方也列出上一則留言，這樣比較好追蹤」):
        REVISE 後學生補正、雙方重新確認、審核回到 PENDING 的這段期間,管理員要能在下一次
        做決定前看到自己上一次寫了什麼。**2026-10-01 當天使用者再要求「如果是通過/待補正
        也要接列出所有審核紀錄」後改用 ClassReviewDecision 歷史表實作**:ClassReview.
        review_note 這個即時欄位在 WAITING/PENDING 時正確清空(代表「目前沒有決定中的
        意見」),「上一則留言」改從歷史表的最新一筆讀取,過去的意見不會因此遺失。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="PREV-NOTE-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補充授課照片")
        now = self.aware(timezone.localdate(), time(11, 5))
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("老師補正後的紀錄"), now=now)
        session.refresh_from_db()
        # 2026-10-19(使用者要求「過後的每一次更新就不用等待雙方確認」):補正後直接退回
        # PENDING,不需要再呼叫 confirm_counterpart()。
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)
        self.assertEqual(session.class_review.review_note, "")
        self.assertEqual(session.class_review.review_note, "")
        self.assertEqual(session.class_review.decisions.count(), 1)
        self.assertEqual(session.class_review.decisions.first().note, "請補充授課照片")

        self.client.force_login(admin)
        detail = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(detail, "上一則留言 / Previous comment")
        self.assertContains(detail, "請補充授課照片")

        # 2026-10-02(使用者要求「審核意見拿掉，因為都要點進課堂紀錄查看才會審核」):
        # dashboard 課程審核清單不再預覽審核意見/上一則留言,只確認課程本身仍正確列在
        # PENDING 區塊裡(真正的留言內容只在點進去的詳情頁才看得到,已由上面的 detail 斷言
        # 涵蓋)。
        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dashboard, session.class_date.strftime("%Y-%m-%d"))
        self.assertNotContains(dashboard, "請補充授課照片")

        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已補齊")
        session.class_review.refresh_from_db()
        self.assertEqual(session.class_review.review_note, "已補齊")
        self.assertEqual(session.class_review.decisions.count(), 2)

    def test_review_note_still_visible_while_waiting_for_mutual_reconfirmation(self):
        """2026-10-01(使用者要求「只要admin有給建議，都要顯示出來」):驗證即使審核狀態
        停留在 WAITING,過去的審核意見(ClassReviewDecision 歷史)仍要顯示,不能因為不是
        PENDING/已決定狀態就被藏起來。**2026-10-19 起,更新課堂紀錄不再會把審核打回
        WAITING(只有第一次送出、雙方還沒確認完畢時才會是 WAITING,那個情境下不可能已經
        有審核歷史),這個「WAITING 又有歷史」的組合在正常流程裡已經不會再自然發生——
        改用直接操作 ClassReview 狀態模擬這個邊界情況,確保畫面的防禦性顯示邏輯沒有被
        移除或弄壞。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="WAITING-NOTE-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補充授課照片")
        session.class_review.status = ClassReviewStatus.WAITING
        session.class_review.save(update_fields=["status", "updated_at"])
        session.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.WAITING)

        self.client.force_login(admin)
        # 2026-10-01(使用者要求「把兩個合併」):Admin 課程詳情頁不再用單獨的「上一則留言」
        # 文字,改由合併後的「審核紀錄 / Review history」區塊直接列出(每筆紀錄本身已經
        # 附帶時間/決定人,不需要再額外標一次「上一則留言」);「上一則留言」這個標籤只保留
        # 給 PENDING 決定表單(見下方新測試)與 dashboard 清單/Tutor-Tutee 面板使用。
        detail = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(detail, "審核紀錄")
        self.assertContains(detail, "請補充授課照片")

        # 2026-10-02(使用者要求「審核意見拿掉」):dashboard 清單不再預覽留言內容,
        # 只確認這堂課仍正確列在 WAITING 區塊(狀態徽章/分類標籤還在,見專屬的
        # test_admin_dashboard_class_review_cards_* 系列測試)。
        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dashboard, session.class_date.strftime("%Y-%m-%d"))
        self.assertNotContains(dashboard, "請補充授課照片")

        self.client.force_login(self.tutor)
        own_detail = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(own_detail, "管理員審核結果")
        self.assertContains(own_detail, "上一則留言 / Previous comment")
        self.assertContains(own_detail, "請補充授課照片")

    def test_review_note_is_sanitized_and_rendered_as_rich_text(self):
        """2026-10-21:審核意見支援粗體/顏色,但儲存前一律經白名單清理,顯示端才輸出 HTML。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="RICH-ADMIN", password="Admin-password-2026")
        review_class_session(
            session_id=session.pk,
            admin=admin,
            decision=ClassReviewStatus.REVISE,
            note='<b>請補照片</b><span style="color: rgb(192, 57, 43)">紅字</span><script>alert(1)</script>',
        )
        session.class_review.refresh_from_db()
        self.assertEqual(
            session.class_review.review_note,
            '<b>請補照片</b><span style="color:#c0392b">紅字</span>',
        )
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, '<b>請補照片</b><span class="rn-color-c0392b">紅字</span>', html=False)
        self.assertNotContains(response, 'style="color:#c0392b"')
        # 審核意見可能含 <div>,不能放在 <p> 裡(瀏覽器會提前關閉 <p>,導致後面行的字級/顏色跑掉)。
        self.assertNotContains(response, '<p><b>請補照片</b>', html=False)
        self.assertContains(response, '<div class="rich-note-text">', html=False)
        self.assertNotContains(response, "<script>alert(1)")

    def test_review_class_session_accumulates_full_decision_history(self):
        """2026-10-01(使用者要求「如果是通過/待補正也要接列出所有審核紀錄」):同一堂課
        若被要求補正多次,每一次 review_class_session() 都要在 ClassReviewDecision 另外
        留一筆快照,不能因為後面的決定覆蓋 ClassReview 本身的欄位就遺失較早的那幾筆。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="HISTORY-ADMIN", password="Admin-password-2026")
        now = self.aware(timezone.localdate(), time(11, 5))

        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="第一次：請補照片")
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("補正一"), now=now)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)

        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="第二次：教材還是不夠詳細")
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("補正二"), now=now)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)

        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已補齊，通過")

        session.class_review.refresh_from_db()
        history = list(session.class_review.decisions.all())
        self.assertEqual(len(history), 3)
        # Meta ordering is "-created_at": newest first.
        self.assertEqual([entry.status for entry in history], [
            ClassReviewStatus.APPROVED, ClassReviewStatus.REVISE, ClassReviewStatus.REVISE,
        ])
        self.assertEqual(history[0].note, "已補齊，通過")
        self.assertEqual(history[1].note, "第二次：教材還是不夠詳細")
        self.assertEqual(history[2].note, "第一次：請補照片")
        self.assertTrue(all(entry.reviewed_by == admin for entry in history))

    def test_admin_class_detail_lists_full_review_history_regardless_of_current_status(self):
        """2026-10-01(使用者要求):即使課程最後通過了,之前被要求補正的紀錄也要能在
        Admin 課程詳情頁完整看到,不是只有「目前狀態」那一筆。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="HISTORY-VIEW-ADMIN", password="Admin-password-2026")
        now = self.aware(timezone.localdate(), time(11, 5))

        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補照片")
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("補正"), now=now)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已補齊")

        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, "審核紀錄")
        self.assertContains(response, "請補照片")
        self.assertContains(response, "已補齊")
        self.assertContains(response, "待補正 / Revise")
        self.assertContains(response, "通過 / Approved")

    def test_admin_class_detail_moves_decision_form_below_review_history(self):
        """2026-10-01(使用者要求):「有了審核紀錄，目前單一審核結果有點多餘…能不能把
        這兩個合併，需要管理員審核的時候，才把課程審核 Class review decision卡片放在
        最下方」。待補正過一次、重新確認回到 PENDING 之後,「審核紀錄」區塊要出現在
        「課程審核 Class review decision」決定表單之前(卡片順序上更早)。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REORDER-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補照片")
        now = self.aware(timezone.localdate(), time(11, 5))
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("補正"), now=now)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)
        session.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)

        self.client.force_login(admin)
        content = self.client.get(reverse("tutoring:class_detail", args=[session.pk])).content.decode()
        self.assertIn("審核紀錄", content)
        self.assertIn("Class review decision", content)
        self.assertLess(content.index("審核紀錄"), content.index("Class review decision"))

    def test_admin_class_detail_approved_review_has_no_duplicate_single_result_summary(self):
        """合併後,已通過/未通過/待補正的課程不應該再額外有一個獨立的「目前狀態」完成框
        重複顯示跟審核紀錄清單同樣的結果——撤回按鈕改附加在審核紀錄清單最新一筆卡片裡。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="NO-DUPLICATE-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已確認")

        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        content = response.content.decode()
        self.assertEqual(content.count("completion-box"), 0)
        self.assertContains(response, "撤回 / Revert")
        self.assertNotContains(response, "課程審核 <small>Class review decision")

    def test_admin_class_detail_every_history_card_has_its_own_revert_button(self):
        """2026-10-02(使用者最終確認「不是，每個紀錄都要放撤回按鈕」,推翻先前「撤回放在
        區塊標題旁」的版本):每一筆歷史紀錄卡片都要各自有一顆撤回按鈕,不是只有最新一筆、
        也不是放在區塊標題旁共用一顆。同一堂課被要求補正一次、後來才通過時,應該要有
        2 顆「撤回」按鈕,各自出現在對應的 `<li>` 卡片裡,且各自指向那一筆
        ClassReviewDecision 自己的刪除網址。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REVERT-HEADING-ADMIN", password="Admin-password-2026")
        now = self.aware(timezone.localdate(), time(11, 5))
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="第一次意見")
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("補正"), now=now)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已補齊")
        decisions = list(session.class_review.decisions.order_by("-created_at"))
        self.assertEqual(len(decisions), 2)

        self.client.force_login(admin)
        content = self.client.get(reverse("tutoring:class_detail", args=[session.pk])).content.decode()
        self.assertEqual(content.count("撤回 / Revert"), 2)
        for decision in decisions:
            self.assertIn(
                reverse("tutoring:delete_class_review_decision", args=[decision.pk]), content
            )
        first_card_start = content.index('<li class="incident-report-reply-item')
        revert_index = content.index("撤回 / Revert")
        self.assertGreater(revert_index, first_card_start)
        self.assertIn("已補齊", content[first_card_start:])

    def test_admin_class_detail_pending_with_no_history_shows_no_stray_completion_box(self):
        """2026-10-01(回歸測試,部署後用正式站真實的 PENDING 課程發現的真實 bug):合併
        版面時新增的「grandfathered 無歷史紀錄」fallback 區塊原本只檢查 `class_review`
        是否存在,沒有限定在已決定狀態(APPROVED/REJECTED/REVISE)——導致一般「剛進入
        PENDING、還沒有任何歷史紀錄」這個最常見的情況也誤判成立,多顯示一個不該出現的
        完成框跟「撤回」按鈕(PENDING 根本沒有任何決定可以撤回)。"""
        session = self._confirmed_pending_session()
        self.assertEqual(session.class_review.decisions.count(), 0)
        admin = User.objects.create_superuser(username="PENDING-NO-STRAY-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        content = response.content.decode()
        self.assertEqual(content.count("completion-box"), 0)
        self.assertNotContains(response, "撤回 / Revert")
        self.assertNotIn("審核紀錄", content)
        self.assertContains(response, "Class review decision")
        self.assertContains(response, 'class="panel class-review-block admin-review-decision"')

    def test_admin_class_detail_shows_resubmitted_badge_after_revise_record_edited_and_reconfirmed(self):
        """2026-10-02(使用者要求):待補正(REVISE)後,課堂紀錄被改過並重新送審(雙方
        重新確認完畢、回到 PENDING)時,頁首「審核中」狀態旁要多一個「已補正」標籤,
        附上補正當下(課堂紀錄 updated_at)的日期時間,方便管理員一眼看出這堂課已經
        處理過、不是第一次被卡在待補正原地不動。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="RESUBMIT-BADGE-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補正教材")
        resubmit_time = self.aware(timezone.localdate(), time(11, 5))
        submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("老師補正後的紀錄"), now=resubmit_time,
        )
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)
        session.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)

        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, "已補正 / Resubmitted")
        self.assertContains(response, resubmit_time.strftime("%Y-%m-%d %H:%M"))

    def test_admin_class_detail_no_resubmitted_badge_without_a_revise_cycle(self):
        """「已補正」標籤只在歷史上真的出現過「待補正」決定、且目前已經不再是待補正
        狀態時才顯示——一般從未被要求補正過的 PENDING 課程,或是目前仍卡在「待補正」
        還沒被改過的課程,都不應該出現這個標籤。"""
        pending_session = self._confirmed_pending_session()
        revise_session = self._confirmed_pending_session(
            class_date=pending_session.class_date + timedelta(days=1)
        )
        admin = User.objects.create_superuser(username="NO-RESUBMIT-BADGE-ADMIN", password="Admin-password-2026")
        review_class_session(
            session_id=revise_session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補正教材"
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("tutoring:class_detail", args=[pending_session.pk]))
        self.assertNotContains(response, "已補正 / Resubmitted")

        response = self.client.get(reverse("tutoring:class_detail", args=[revise_session.pk]))
        self.assertNotContains(response, "已補正 / Resubmitted")

    def test_admin_class_detail_review_sections_have_spacing_class_regardless_of_status(self):
        """2026-10-02(使用者回報「審核紀錄整個卡片都貼到老師提交資料的卡片了」):`.panel`
        本身沒有 margin,`.admin-record-grid` 也沒有 margin-bottom——WAITING 與已決定(含
        歷史清單)這兩種狀態的審核區塊原本沒有套用任何提供間距的 class,會緊貼在上方的
        提交資料卡片上;只有 PENDING 決定表單(靠 `.admin-review-decision`)原本就有間距。
        三種狀態現在都要套用共用的 `.class-review-block`。"""
        # WAITING: brand-new session, nobody has confirmed yet.
        waiting_session = self._confirmed_pending_session()
        waiting_session.class_review.status = ClassReviewStatus.WAITING
        waiting_session.class_review.save(update_fields=["status", "updated_at"])
        admin = User.objects.create_superuser(username="SPACING-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        waiting_response = self.client.get(reverse("tutoring:class_detail", args=[waiting_session.pk]))
        self.assertContains(waiting_response, 'class="panel class-review-block"')

        # Decided with history: the normal post-2026-10-01 path.
        decided_session = self._confirmed_pending_session(class_date=timezone.localdate() + timedelta(days=5))
        review_class_session(session_id=decided_session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已確認")
        decided_response = self.client.get(reverse("tutoring:class_detail", args=[decided_session.pk]))
        self.assertContains(decided_response, 'class="panel class-review-block">')

    def test_backfill_classreviewdecision_history_migration(self):
        """2026-10-01(使用者回報「所以通過不會列出所有審核紀錄嗎？」):`ClassReviewDecision`
        是跟著 0042 新增的,在那之前就已經通過/未通過/待補正的課程完全沒有對應的歷史紀錄,
        導致「審核紀錄」區塊對這些舊資料整個不顯示。0043 這個一次性資料遷移要能補上一筆
        對應快照;沒有審核人員的 grandfathered 紀錄(0031,系統自動核准、非真人審核)則
        刻意跳過,且重複執行不可產生重複紀錄(冪等)。"""
        import importlib

        migration_module = importlib.import_module(
            "tutoring.migrations.0043_backfill_classreviewdecision_history"
        )
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="BACKFILL-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已確認")
        # Simulate "this decision pre-dates the history feature": the live call above
        # already created a ClassReviewDecision, so delete it to reproduce the state of a
        # pre-0042 ClassReview that only has its single status/review_note/reviewed_by.
        session.class_review.decisions.all().delete()

        grandfathered_session = self._confirmed_pending_session(class_date=timezone.localdate() + timedelta(days=10))
        grandfathered_review = grandfathered_session.class_review
        grandfathered_review.status = ClassReviewStatus.APPROVED
        grandfathered_review.reviewed_by = None
        grandfathered_review.review_note = "系統自動核准 / Auto approved"
        grandfathered_review.save(update_fields=["status", "reviewed_by", "review_note", "updated_at"])

        from django.apps import apps as real_apps
        migration_module.backfill_existing_decisions(real_apps, None)

        session.class_review.refresh_from_db()
        history = list(session.class_review.decisions.all())
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].status, ClassReviewStatus.APPROVED)
        self.assertEqual(history[0].note, "已確認")
        self.assertEqual(history[0].reviewed_by, admin)

        grandfathered_review.refresh_from_db()
        self.assertEqual(grandfathered_review.decisions.count(), 0)

        # Idempotent: running it again must not create a duplicate entry.
        migration_module.backfill_existing_decisions(real_apps, None)
        self.assertEqual(session.class_review.decisions.count(), 1)

    def test_admin_class_detail_shows_three_decision_buttons(self):
        """決定課程審核結果的 3 顆按鈕(通過/待補正/未通過)只存在 Admin 課程詳情頁
        (`admin_class_detail.html`)——2026-10-02(使用者要求「都說審核欄位和三個按鈕可以
        拿掉了，不會在卡片外做審核」)起,dashboard 課程審核清單已不再提供這組按鈕,
        見 `test_admin_dashboard_class_review_list_has_no_inline_actions`。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="THREE-BUTTON-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)

        detail = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(detail, '<button class="button button-success" name="action" value="approve">通過 / Approve</button>', html=True)
        self.assertContains(detail, '<button class="button button-secondary" name="action" value="revise">待補正 / Revise</button>', html=True)
        self.assertContains(detail, '<button class="button button-danger" name="action" value="reject">未通過 / Reject</button>', html=True)

    def test_admin_class_detail_decision_form_has_preset_comment_buttons(self):
        """2026-11-20:審核意見框下方有常用意見按鈕,點一下由 JS 放進輸入框。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="PRESET-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        detail = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(detail, "data-note-presets")
        self.assertContains(detail, 'data-preset-text="請繼續加油！⋆✦٩（｡•̀ᴗ•́｡）و✦⋆"')

    def test_admin_class_detail_decision_form_shows_the_tutees_program_tag(self):
        """2026-10-13(使用者要求「課程審核 Class review decision，由上面加上師大外籍生/
        馬里蘭大學的標籤，這樣審課的人比較清楚是哪個計畫」):標籤看 Tutee 的
        `roster_entry.program`,不是 Tutor 的(Tutor 可能同時帶不同計畫的學生)。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="PROGRAM-TAG-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        detail = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(detail, '<span class="privacy-chip">師大外籍生 <small>NTNU</small></span>', html=True)

        maryland_roster = RosterEntry.objects.create(
            student_id="PROGRAM-TAG-TUTEE-MD", name_zh="馬里蘭學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=PartnerProgram.objects.get(code="MARYLAND"),
        )
        maryland_tutee = User.objects.create_user(
            username="PROGRAM-TAG-TUTEE-MD", password="Test-password-2026", role=Role.TUTEE,
            roster_entry=maryland_roster,
        )
        maryland_pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=maryland_tutee)
        maryland_session = schedule_classes(
            tutor=self.tutor, pairing=maryland_pairing, class_date=timezone.localdate() + timedelta(days=1),
            start_time=time(10), duration="1.0",
        )[0]
        ClassReview.objects.create(session=maryland_session, status=ClassReviewStatus.PENDING)
        maryland_detail = self.client.get(reverse("tutoring:class_detail", args=[maryland_session.pk]))
        self.assertContains(maryland_detail, '<span class="privacy-chip">馬里蘭大學 <small>MARYLAND</small></span>', html=True)

    def test_admin_attendance_tab_lists_checkins_and_records_with_on_time_or_late_status(self):
        """出缺席頁籤:老師/學生各一張卡片,各有簽到與課堂紀錄兩份清單,狀態為準時/遲交。"""
        session = self._confirmed_pending_session()
        late = session.attendances.filter(participant__role="TUTEE").get()
        late.is_makeup = True
        late.save(update_fields=["is_makeup"])
        admin = User.objects.create_superuser(username="ATTENDANCE-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, 'data-dashboard-panel="attendance"')
        cards = {card["role"]: card for card in response.context["attendance_cards"]}
        self.assertEqual(set(cards), {"tutor", "tutee"})
        tutee_checkin = cards["tutee"]["lists"][0]
        self.assertEqual((tutee_checkin["total"], tutee_checkin["late"]), (1, 1))
        self.assertEqual(cards["tutor"]["lists"][0]["late"], 0)
        self.assertEqual(cards["tutor"]["lists"][1]["total"], 1)
        self.assertContains(response, "遲交 / Late")
        self.assertContains(response, "準時 / On time")
        self.client.force_login(session.pairing.tutor)
        self.assertNotContains(self.client.get(reverse("accounts:dashboard")), 'data-dashboard-panel="attendance"')

    def test_student_overview_counts_on_time_late_and_absent(self):
        """學生總覽(2026-11-19):累計準時/遲交/缺席;已結束但沒簽到、沒紀錄算缺席。"""
        past = timezone.localdate() - timedelta(days=7)
        session = self._confirmed_pending_session(class_date=past)
        session.attendances.filter(participant=self.tutee).update(is_makeup=True)
        # 另一堂已結束的課:學生完全沒簽到、沒填紀錄。
        schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=past,
            start_time=time(14), duration="1.0", now=self.aware(past, time(9)),
        )
        stats = tutee_attendance_summary()[self.tutee.pk]
        self.assertEqual(
            stats,
            {
                "checkin_on_time": 0, "checkin_late": 1, "checkin_absent": 1,
                "record_on_time": 1, "record_late": 0, "record_absent": 1,
            },
        )

    def test_student_overview_defaults_to_late_count_descending(self):
        admin = User.objects.create_superuser(username="DEFAULT-SORT-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        overview = self.client.get(reverse("accounts:dashboard")).context["student_overview"]
        self.assertEqual((overview["sort"], overview["direction"]), ("late", "desc"))
        overview = self.client.get(reverse("accounts:dashboard") + "?stu_sort=person").context["student_overview"]
        self.assertEqual((overview["sort"], overview["direction"]), ("person", "asc"))

    def test_admin_tags_students_and_tutor_sees_tags_only_on_candidate_cards(self):
        admin = User.objects.create_superuser(username="TAG-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        unpaired = User.objects.create_user(username="UNPAIRED-TUTEE", password="x", role=Role.TUTEE)
        listed = {t.pk for t in self.client.get(reverse("accounts:dashboard")).context["student_overview"]["page"]}
        self.assertIn(self.tutee.pk, listed)
        self.assertNotIn(unpaired.pk, listed)
        add = reverse("accounts:add_tutee_tag", args=[self.tutee.pk])
        self.client.post(add, {"text": "  #常遲交 "})
        self.client.post(add, {"text": "常遲交"})  # 重複
        self.client.post(add, {"text": "x" * 21})  # 太長
        self.assertEqual(list(self.tutee.admin_tags.values_list("text", flat=True)), ["常遲交"])
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "#常遲交")
        self.assertTrue(AuditLog.objects.filter(event_type="TUTEE_TAG_ADDED", target_user=self.tutee).exists())
        for number in range(8):
            self.client.post(add, {"text": f"t{number}"})
        self.assertEqual(self.tutee.admin_tags.count(), 8)  # 上限 8
        # 學生自己的頁面完全不出現標籤。
        self.client.force_login(self.tutee)
        for name in ("accounts:dashboard", "accounts:profile"):
            self.assertNotContains(self.client.get(reverse(name)), "常遲交")
        # 非 Admin 不能新增或刪除。
        tag = self.tutee.admin_tags.first()
        self.client.force_login(self.tutor)
        self.client.post(add, {"text": "偷加"})
        self.client.post(reverse("accounts:delete_tutee_tag", args=[tag.pk]))
        self.assertFalse(self.tutee.admin_tags.filter(text="偷加").exists())
        self.assertTrue(self.tutee.admin_tags.filter(pk=tag.pk).exists())
        # Admin 可移除。
        self.client.force_login(admin)
        self.client.post(reverse("accounts:delete_tutee_tag", args=[tag.pk]))
        self.assertFalse(self.tutee.admin_tags.filter(pk=tag.pk).exists())

    def test_admin_attendance_tab_paginates_by_five_and_supports_search_and_sort(self):
        session = self._confirmed_pending_session()
        tutee = session.pairing.tutee
        for offset in range(1, 7):
            extra = self._confirmed_pending_session(class_date=timezone.localdate() + timedelta(days=offset * 7))
            extra.attendances.filter(participant=extra.pairing.tutee).update(is_makeup=True)
        admin = User.objects.create_superuser(username="ATTENDANCE-ADMIN2", password="Admin-password-2026")
        self.client.force_login(admin)
        url = reverse("accounts:dashboard")

        def tutor_checkin(params=""):
            response = self.client.get(url + params)
            card = {c["role"]: c for c in response.context["attendance_cards"]}["tutee"]
            return card["lists"][0]

        item = tutor_checkin()
        self.assertEqual(len(item["page"].object_list), 5)
        self.assertGreater(item["page"].paginator.num_pages, 1)
        dates = [row.session.class_date for row in item["page"]]
        self.assertEqual(dates, sorted(dates, reverse=True))
        asc = tutor_checkin("?att_tutee_checkin_dir=asc")
        asc_dates = [row.session.class_date for row in asc["page"]]
        self.assertEqual(asc_dates, sorted(asc_dates))
        found = tutor_checkin(f"?att_tutee_checkin_q={tutee.username}")
        self.assertTrue(found["page"].object_list)
        self.assertTrue(all(r.person.username == tutee.username for r in found["page"]))
        self.assertEqual(tutor_checkin("?att_tutee_checkin_q=NO-SUCH-PERSON")["page"].paginator.count, 0)
        by_status = tutor_checkin("?att_tutee_checkin_sort=status&att_tutee_checkin_dir=asc")
        self.assertFalse(list(by_status["page"])[0].is_makeup)
        self.assertEqual(tutor_checkin("?att_tutee_checkin_sort=bogus")["sort"], "date")
        response = self.client.get(url + "?att_tutee_checkin_q=" + tutee.username)
        self.assertContains(response, 'name="att_tutee_checkin_page" min="1"')
        self.assertContains(response, 'name="att_tutee_checkin_q" value="' + tutee.username + '"')
        self.assertEqual(tutor_checkin("?att_tutee_checkin_page=2")["page"].number, 2)
        self.assertEqual(tutor_checkin("?att_tutee_checkin_page=999")["page"].number, item["page"].paginator.num_pages)

    def test_admin_dashboard_class_review_list_has_no_inline_actions(self):
        """2026-10-02(使用者要求「都說審核欄位和三個按鈕可以拿掉了，不會在卡片外做
        審核」):dashboard 課程審核清單的每一列不應該再有任何審核意見輸入框、通過/待補正/
        未通過按鈕或撤回按鈕——所有決定一律要點進詳情頁才能做。涵蓋 PENDING(原本有 3 顆
        決定按鈕)、WAITING(原本有多餘的「目前狀態」方塊)、已決定(原本有撤回按鈕)三種
        情境,確認三者都只剩下純瀏覽用的卡片。"""
        pending_session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="NO-INLINE-ACTIONS-ADMIN", password="Admin-password-2026")

        waiting_session = self._confirmed_pending_session(class_date=timezone.localdate() + timedelta(days=10))
        waiting_session.class_review.status = ClassReviewStatus.WAITING
        waiting_session.class_review.save(update_fields=["status", "updated_at"])

        decided_session = self._confirmed_pending_session(class_date=timezone.localdate() + timedelta(days=20))
        review_class_session(session_id=decided_session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已確認")

        self.client.force_login(admin)
        content = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertNotIn('name="note" placeholder="審核意見', content)
        self.assertNotIn('value="approve">通過 / Approve', content)
        self.assertNotIn('value="revise">待補正 / Revise', content)
        self.assertNotIn('value="reject">未通過 / Reject', content)
        self.assertNotIn("撤回 / Revert", content)
        self.assertNotIn("目前狀態 / Current status", content)
        # 確認這三堂課依然正確列在清單裡(只是不再帶動作元件),不是整個被漏掉。
        for session in (pending_session, waiting_session, decided_session):
            self.assertIn(session.class_date.strftime("%Y-%m-%d"), content)

    def test_admin_dashboard_class_review_card_omits_note_preview_and_orders_badges_status_first(self):
        """2026-10-02(使用者要求):①「審核意見拿掉，因為都要點進課堂紀錄查看才會審核」——
        dashboard 課程審核清單不再預覽審核意見;②「標籤都可以移到右邊，第一行是…四大類
        標籤，第二行才是…標籤」——狀態徽章(等待管理員核准/通過/未通過/待補正/等待雙方
        確認)在卡片的 `.review-row-badges` 容器裡要排在課程分類標籤(一般課程等)之前。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="CARD-LAYOUT-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REJECTED, note="資料不完整，請重新確認")

        self.client.force_login(admin)
        content = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertNotIn("資料不完整，請重新確認", content)

        badges_start = content.index('class="review-row-badges"')
        status_index = content.index("未通過 / Rejected", badges_start)
        category_index = content.index("一般課程", badges_start)
        self.assertLess(status_index, category_index)

    def test_admin_dashboard_class_review_cards_have_no_leaked_template_comments(self):
        """2026-10-02(使用者截圖回報真實 bug,是同一個坑踩了第二次):Django 的 `{# #}`
        單行註解語法不支援跨多行,之前已經在 admin_class_detail.html 犯過一次這個錯誤
        (見 CLAUDE.md 4.6 節),這次在 dashboard/index.html 改用跨行 `{# ... #}` 寫法時
        又重犯一次,導致整段中文註解文字原封不動輸出到畫面上。這裡直接鎖住正確的
        `{% comment %}` 寫法,確保這兩段說明文字不會再次洩漏到渲染出的 HTML 裡。"""
        self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="NO-LEAK-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        content = self.client.get(reverse("accounts:dashboard")).content.decode()
        self.assertNotIn("{#", content)
        self.assertNotIn("使用者要求", content)
        self.assertNotIn("審核意見拿掉，因為都要點進課堂紀錄查看才會審核", content)

    def test_admin_class_review_splits_into_ntnu_and_maryland_groups(self):
        """課程審核依「學生」的合作計畫分成師大外籍生/馬里蘭兩組,各自有完整七個狀態區塊。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="GROUP-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)

        def counts():
            groups = {g["key"]: g for g in self.client.get(reverse("accounts:dashboard")).context["class_review_groups"]}
            return {
                key: {s["status"]: s["page"].paginator.count for s in group["sections"]} for key, group in groups.items()
            }, groups

        before, groups = counts()
        self.assertEqual(list(groups), ["ntnu", "maryland"])
        self.assertEqual(len(groups["maryland"]["sections"]), 7)
        self.assertEqual(before["ntnu"][ClassReviewStatus.PENDING], 1)
        self.assertEqual(before["maryland"][ClassReviewStatus.PENDING], 0)

        entry = session.pairing.tutee.roster_entry
        entry.program = PartnerProgram.objects.get(code="MARYLAND")
        entry.save(update_fields=["program"])
        after, _ = counts()
        self.assertEqual(after["ntnu"][ClassReviewStatus.PENDING], 0)
        self.assertEqual(after["maryland"][ClassReviewStatus.PENDING], 1)

    def test_discussion_flag_moves_pending_class_to_admin_only_section(self):
        """2026-10-21:移到待討論只是 Admin 內部整理,審核狀態仍是 PENDING,老師/學生端不變。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="DISCUSS-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)

        response = self.client.post(
            reverse("tutoring:flag_class_review_discussion", args=[session.pk]), {"action": "flag"}
        )
        self.assertRedirects(response, reverse("tutoring:class_detail", args=[session.pk]))
        review = session.class_review
        review.refresh_from_db()
        self.assertEqual(review.status, ClassReviewStatus.PENDING)
        self.assertTrue(review.is_on_discussion)
        self.assertTrue(AuditLog.objects.filter(event_type="CLASS_REVIEW_DISCUSSION_FLAGGED").exists())

        sections = {
            row["status"]: row for row in self.client.get(reverse("accounts:dashboard")).context["class_review_groups"][0]["sections"]
        }
        self.assertEqual(sections["DISCUSSION"]["page"].paginator.count, 1)
        self.assertEqual(sections[ClassReviewStatus.PENDING]["page"].paginator.count, 0)
        order = [row["status"] for row in self.client.get(reverse("accounts:dashboard")).context["class_review_groups"][0]["sections"]]
        self.assertEqual(order[-3:], [ClassReviewStatus.REVISE, "DISCUSSION", ClassReviewStatus.CONTACT_OFFICE])

        # 老師看到的仍是「等待管理員核准」,頁面上完全沒有待討論字樣。
        self.client.force_login(session.pairing.tutor)
        tutor_page = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(tutor_page, "等待管理員核准")
        self.assertNotContains(tutor_page, "待討論")
        self.assertNotContains(tutor_page, "review/discussion/")

        # 可以移回。
        self.client.force_login(admin)
        self.client.post(reverse("tutoring:flag_class_review_discussion", args=[session.pk]), {"action": "unflag"})
        review.refresh_from_db()
        self.assertFalse(review.is_on_discussion)

    def test_discussion_card_shows_red_dot_only_when_record_updated_after_flag(self):
        """2026-10-30:待討論中的課程,移入後老師/學生又更新紀錄,仍留在待討論但卡片多一個紅點。"""
        from datetime import timedelta

        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="DISCUSS-DOT-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        self.client.post(reverse("tutoring:flag_class_review_discussion", args=[session.pk]), {"action": "flag"})

        dashboard = reverse("accounts:dashboard")
        self.assertNotContains(self.client.get(dashboard), 'class="discussion-updated-dot"')
        self.assertNotContains(self.client.get(dashboard), "is-header")

        record = session.class_records.first()
        ClassRecord.objects.filter(pk=record.pk).update(
            updated_at=ClassReview.objects.get(session=session).discussion_flagged_at + timedelta(minutes=5)
        )
        response = self.client.get(dashboard)
        self.assertContains(response, 'class="discussion-updated-dot"')
        self.assertContains(response, 'class="discussion-updated-dot is-header"')
        self.assertTrue(
            {row["status"]: row for row in response.context["class_review_groups"][0]["sections"]}["DISCUSSION"]["has_updates"]
        )
        sections = {row["status"]: row for row in response.context["class_review_groups"][0]["sections"]}
        self.assertEqual(sections["DISCUSSION"]["page"].paginator.count, 1)
        self.assertEqual(sections[ClassReviewStatus.PENDING]["page"].paginator.count, 0)

    def test_dashboard_card_turns_gray_after_five_revise_decisions(self):
        """2026-10-31:單一堂課累計 5 次待補正,Admin 課程審核卡片底色變淡灰。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REVISE5-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        review = ClassReview.objects.get(session=session)
        dashboard = reverse("accounts:dashboard")
        for _ in range(4):
            ClassReviewDecision.objects.create(review=review, status=ClassReviewStatus.REVISE, note="x", reviewed_by=admin)
        self.assertNotContains(self.client.get(dashboard), "is-revise-heavy")
        ClassReviewDecision.objects.create(review=review, status=ClassReviewStatus.REVISE, note="x", reviewed_by=admin)
        self.assertContains(self.client.get(dashboard), "review-history-row is-revise-heavy")

    def test_discussion_flag_is_cleared_when_a_decision_is_made_and_rejects_non_pending(self):
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="DISCUSS-ADMIN2", password="Admin-password-2026")
        set_class_review_discussion_flag(session_id=session.pk, admin=admin, flagged=True)
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補正")
        review = session.class_review
        review.refresh_from_db()
        self.assertIsNone(review.discussion_flagged_at)
        with self.assertRaises(ValidationError):
            set_class_review_discussion_flag(session_id=session.pk, admin=admin, flagged=True)

    def test_non_admin_cannot_flag_class_for_discussion(self):
        session = self._confirmed_pending_session()
        self.client.force_login(session.pairing.tutor)
        response = self.client.post(
            reverse("tutoring:flag_class_review_discussion", args=[session.pk]), {"action": "flag"}
        )
        self.assertEqual(response.status_code, 404)
        session.class_review.refresh_from_db()
        self.assertFalse(session.class_review.is_on_discussion)

    def test_admin_dashboard_class_review_section_paginates_at_seven_per_page(self):
        """2026-10-02(使用者要求「比數會越來越多，每個區塊只7筆就換第二頁」):單一狀態
        區塊超過 7 筆時要分頁,且每個區塊各自獨立分頁(用各自的查詢參數,不是共用一個)。"""
        base_date = timezone.localdate() + timedelta(days=7)
        for i in range(9):
            self._confirmed_pending_session(class_date=base_date + timedelta(weeks=i))
        admin = User.objects.create_superuser(username="PAGINATE-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)

        page1 = self.client.get(reverse("accounts:dashboard"))
        page1_content = page1.content.decode()
        self.assertIn('aria-label="等待管理員核准分頁', page1_content)
        self.assertEqual(page1_content.count("review-detail-link"), 7)
        review1 = self._class_review_panel(page1_content)
        self.assertIn("下一頁 / Next", review1)
        self.assertNotIn("上一頁 / Previous", review1)

        page2 = self.client.get(reverse("accounts:dashboard"), {"ntnu_pending_page": 2})
        page2_content = page2.content.decode()
        self.assertEqual(page2_content.count("review-detail-link"), 2)
        review2 = self._class_review_panel(page2_content)
        self.assertIn("上一頁 / Previous", review2)
        self.assertNotIn("下一頁 / Next", review2)

    @staticmethod
    def _class_review_panel(content):
        start = content.index('data-dashboard-panel="class-review"')
        end = content.find('<section class="dashboard-view"', start)
        return content[start:end if end != -1 else None]

    def test_admin_dashboard_class_review_names_link_to_participant_profiles(self):
        """2026-10-02(使用者要求):Admin dashboard「課程審核」清單的老師/學生姓名要能各自
        點擊查看該人的行政檔案(`accounts:admin_user_profile`)——這一列原本整列包在
        `.review-detail-link` 這顆連到課程詳情頁的大錨點裡,姓名已經移出該錨點、獨立成
        `.review-row-participants` 底下的兩個連結,這裡驗證兩者(連到課程詳情的大錨點、
        連到雙方檔案的姓名連結)同時存在、互不衝突,且課程詳情的連結沒有被姓名連結誤蓋掉。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="CLASS-REVIEW-PROFILE-LINK-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, reverse("accounts:admin_user_profile", args=[self.tutor.pk]))
        self.assertContains(response, reverse("accounts:admin_user_profile", args=[self.tutee.pk]))
        self.assertContains(response, reverse("tutoring:class_detail", args=[session.pk]))

    def test_admin_class_detail_participant_summary_links_to_profiles(self):
        """2026-10-03(使用者要求「課堂紀錄/view details裡面那一頁也要」):從課程審核清單
        點「查看簽到與課堂紀錄 / View details」進去的 admin_class_detail.html,頁首的
        「老師 / Teacher」「學生 / Student」卡片姓名也要能點擊查看行政檔案,跟清單頁一致。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="CLASS-DETAIL-PROFILE-LINK-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, reverse("accounts:admin_user_profile", args=[self.tutor.pk]))
        self.assertContains(response, reverse("accounts:admin_user_profile", args=[self.tutee.pk]))

    def test_tutor_and_tutee_class_detail_shows_admin_review_result_and_note(self):
        """2026-10-01(使用者要求):Admin 的課堂審核意見原本只有 Admin 自己的
        `admin_class_detail.html` 看得到,Tutor/Tutee 自己的 `class_detail.html`
        完全沒有顯示審核結果或審核意見——這次新增一個「管理員審核結果」區塊。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REVIEW-VISIBLE-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補上教材照片")

        for user in (self.tutor, self.tutee):
            self.client.force_login(user)
            response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
            self.assertContains(response, "管理員審核結果")
            self.assertContains(response, "待補正 / Revise")
            self.assertContains(response, "請補上教材照片")
            self.assertContains(response, 'status-badge status-revise')

    def test_tutor_and_tutee_class_detail_hides_reviewer_name_but_shows_time(self):
        """2026-10-02(使用者要求「tutor/tutee介面都不能顯示是哪個admin審核的，可以放
        時間」):Tutor/Tutee 的「管理員審核結果」區塊不可以洩漏是哪位管理員審核的,但審核
        時間仍要顯示。Admin 自己的 `admin_class_detail.html`(審核紀錄清單)不受影響,
        仍需要知道是哪位同事審核過。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REVIEWER-NAME-HIDDEN-ADMIN", password="Admin-password-2026")
        admin.name_zh = "測試管理員"
        admin.save(update_fields=["name_zh"])
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已確認")
        session.class_review.refresh_from_db()
        reviewed_at = session.class_review.reviewed_at

        for user in (self.tutor, self.tutee):
            self.client.force_login(user)
            response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
            self.assertNotContains(response, "測試管理員")
            self.assertNotContains(response, "REVIEWER-NAME-HIDDEN-ADMIN")
            self.assertContains(response, reviewed_at.astimezone(timezone.get_current_timezone()).strftime("%Y-%m-%d %H:%M"))

        self.client.force_login(admin)
        admin_response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(admin_response, "測試管理員")

    def test_tutor_and_tutee_class_detail_hides_admin_review_panel_while_waiting(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutor, now=now)
        submit_class_record(session_id=session.pk, author=self.tutor, data=self.record_data("老師紀錄"), now=now)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertNotContains(response, "管理員審核結果")

    def test_schedule_badge_shows_revise_status_with_gray_class(self):
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="REVISE-BADGE-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REVISE, note="請補正")
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "待補正 / Revise")
        self.assertContains(response, 'class-status revise')

    def test_class_record_materials_used_and_individual_progress_saved_and_shown_to_counterpart_and_admin(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutor, now=normal_now)
        submit_class_record(
            session_id=session.pk,
            author=self.tutor,
            data={
                **self.record_data("聽說練習"),
                "materials_used": "課本第五課、圖卡教具",
                "individual_progress": "口說流暢度明顯提升，仍需加強聲調準確度",
            },
            now=normal_now,
        )
        record = ClassRecord.objects.get(session=session, author=self.tutor)
        self.assertEqual(record.materials_used, "課本第五課、圖卡教具")
        self.assertEqual(record.individual_progress, "口說流暢度明顯提升，仍需加強聲調準確度")

        self.client.force_login(self.tutee)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, "課本第五課、圖卡教具")
        self.assertContains(response, "口說流暢度明顯提升，仍需加強聲調準確度")

        admin = User.objects.create_superuser(username="RECORD-MATERIALS-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, "課本第五課、圖卡教具")
        self.assertContains(response, "口說流暢度明顯提升，仍需加強聲調準確度")

    def test_class_record_shows_predates_field_placeholder_when_legacy_row_left_blank(self):
        """0028 clears the legacy backfill placeholder that 0027 wrote into old rows'
        materials_used/individual_progress back to "" — the friendly message must come
        from the template for empty values, not from data baked into the database."""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutor, now=normal_now)
        submit_class_record(
            session_id=session.pk, author=self.tutor,
            data={**self.record_data("舊資料測試"), "materials_used": "", "individual_progress": ""},
            now=normal_now,
        )
        record = ClassRecord.objects.get(session=session, author=self.tutor)
        self.assertEqual(record.materials_used, "")
        self.assertEqual(record.individual_progress, "")

        self.client.force_login(self.tutee)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, "未提供（此紀錄建立於欄位新增前）/ Not provided (this record predates this field)", count=2)

    def test_class_record_requires_materials_used_and_individual_progress(self):
        data = {**self.record_data("必填欄位測試")}
        del data["materials_used"]
        del data["individual_progress"]
        form = ClassRecordForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertIn("materials_used", form.errors)
        self.assertIn("individual_progress", form.errors)

    def test_class_record_materials_used_enforces_200_char_limit(self):
        data = {
            **self.record_data("使用之教材上限測試"), "materials_used": "材" * 200,
            "evidence_links": ["https://example.com/evidence"],
        }
        form = ClassRecordForm(data=data)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.fields["materials_used"].widget.attrs["maxlength"], "200")

        over_limit_data = {
            **self.record_data("使用之教材超過上限測試"), "materials_used": "材" * 201,
            "evidence_links": ["https://example.com/evidence"],
        }
        over_limit_form = ClassRecordForm(data=over_limit_data)
        self.assertFalse(over_limit_form.is_valid())
        self.assertIn("materials_used", over_limit_form.errors)

    def test_class_record_individual_progress_enforces_500_char_limit(self):
        data = {
            **self.record_data("個別學習情形上限測試"), "individual_progress": "況" * 500,
            "evidence_links": ["https://example.com/evidence"],
        }
        form = ClassRecordForm(data=data)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.fields["individual_progress"].widget.attrs["maxlength"], "500")

        over_limit_data = {
            **self.record_data("個別學習情形超過上限測試"), "individual_progress": "況" * 501,
            "evidence_links": ["https://example.com/evidence"],
        }
        over_limit_form = ClassRecordForm(data=over_limit_data)
        self.assertFalse(over_limit_form.is_valid())
        self.assertIn("individual_progress", over_limit_form.errors)

    def test_class_record_content_and_remarks_enforce_500_char_limit(self):
        base = {
            "location": "綜合大樓 / General Building", "topic": "課堂主題",
            "materials_used": "課本、教具", "individual_progress": "進度正常",
            "evidence_links": ["https://example.com/evidence"],
        }
        at_limit_data = {**base, "content": "內" * 500, "remarks": "備" * 500}
        at_limit_form = ClassRecordForm(data=at_limit_data)
        self.assertTrue(at_limit_form.is_valid(), at_limit_form.errors)
        self.assertEqual(at_limit_form.fields["content"].widget.attrs["maxlength"], "500")
        self.assertEqual(at_limit_form.fields["content"].widget.attrs["data-character-count"], "500")

        over_limit_data = {**base, "content": "內" * 501, "remarks": ""}
        over_limit_form = ClassRecordForm(data=over_limit_data)
        self.assertFalse(over_limit_form.is_valid())
        self.assertIn("content", over_limit_form.errors)

        over_limit_remarks_data = {**base, "content": "課堂內容", "remarks": "備" * 501}
        over_limit_remarks_form = ClassRecordForm(data=over_limit_remarks_data)
        self.assertFalse(over_limit_remarks_form.is_valid())
        self.assertIn("remarks", over_limit_remarks_form.errors)

    def test_class_record_content_counts_newlines_the_same_as_the_browser_displays(self):
        """2026-10-12(Tutor 回報):畫面上的即時字數(`character-count.js` 看
        `<textarea>.value.length`,換行只算 1 個字元)跟送出後伺服器端驗證算出的
        字數不一致,顯示 500 字以內卻被擋下「至多包含 500 個字(目前為 511 個字)」。
        查明是瀏覽器送出表單時,依 HTML 規格會把 `<textarea>` 內容裡的換行正規化成
        `\\r\\n`(每個換行多一個 `\\r`)——這裡故意用 `\\r\\n` 模擬瀏覽器實際送出的
        資料(不是直接送 `\\n`,那樣測不到這個 bug),確認含 11 個換行、瀏覽器端看
        起來剛好 500 字的內容,送出後依然通過驗證,不會被誤判成 511 字。"""
        base = {
            "location": "綜合大樓 / General Building", "topic": "課堂主題",
            "materials_used": "課本、教具", "individual_progress": "進度正常",
            "evidence_links": ["https://example.com/evidence"],
        }
        # 畫面上(.value.length)剛好 500 字:11 個換行穿插在文字中間(不放在最前/最後,
        # 避免被 Django CharField 預設的 strip=True 去掉首尾空白,誤蓋掉真正要測的
        # 換行正規化行為)。
        displayed_content = "內" * 10 + "段\n" * 11 + "內" * 468
        self.assertEqual(len(displayed_content), 500)
        self.assertEqual(displayed_content.count("\n"), 11)
        browser_submitted_content = displayed_content.replace("\n", "\r\n")
        form = ClassRecordForm(data={**base, "content": browser_submitted_content, "remarks": ""})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["content"], displayed_content)

        # 畫面上(.value.length)501 字時(換行正規化前就已經超過),仍然要擋下。
        over_limit_content = browser_submitted_content + "多"
        over_limit_form = ClassRecordForm(data={**base, "content": over_limit_content, "remarks": ""})
        self.assertFalse(over_limit_form.is_valid())
        self.assertIn("content", over_limit_form.errors)

    def test_class_record_attachment_saved_and_downloadable_by_counterpart_and_admin(self):
        """This exercises a Tutor record with an attachment via the service layer directly
        (bypassing ClassRecordForm, which no longer offers Tutors an attachment field after
        item 14) — representing pre-item-14 legacy data. class_detail/admin_record_card
        fall back to showing the attachment whenever evidence_links is empty, so this old
        shape must stay visible."""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        normal_now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutor, now=normal_now)
        submit_class_record(
            session_id=session.pk,
            author=self.tutor,
            data={
                **self.record_data("附件測試"),
                "attachment": SimpleUploadedFile("proof.pdf", b"%PDF-1.4 test", content_type="application/pdf"),
            },
            now=normal_now,
        )
        record = ClassRecord.objects.get(session=session, author=self.tutor)
        self.assertTrue(record.attachment.name)
        # Item 3 (batch 3): the stored path is now a randomized UUID name, not the
        # original filename, so attachment_filename must come from the separately
        # tracked original_attachment_filename instead of the storage path.
        self.assertEqual(record.attachment_filename, "proof.pdf")
        self.assertNotEqual(Path(record.attachment.name).name, "proof.pdf")

        download_url = reverse("tutoring:download_class_record_attachment", args=[record.pk])

        self.client.force_login(self.tutee)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, download_url)
        self.assertNotContains(response, record.attachment.url)

        admin = User.objects.create_superuser(username="RECORD-ATTACHMENT-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, download_url)
        self.assertNotContains(response, record.attachment.url)

    def make_record_with_attachment(self):
        """Shared setup for download_class_record_attachment authorization tests below."""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutee, now=now)
        submit_class_record(
            session_id=session.pk,
            author=self.tutee,
            data={
                **self.record_data("附件下載測試"),
                "attachment": SimpleUploadedFile("evidence.pdf", b"%PDF-1.4 test", content_type="application/pdf"),
            },
            now=now,
        )
        record = ClassRecord.objects.get(session=session, author=self.tutee)
        return session, record

    def test_participant_can_download_attachment_with_private_headers(self):
        _, record = self.make_record_with_attachment()
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:download_class_record_attachment", args=[record.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("evidence.pdf", response["Content-Disposition"])
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_admin_can_download_attachment(self):
        _, record = self.make_record_with_attachment()
        admin = User.objects.create_superuser(username="DOWNLOAD-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:download_class_record_attachment", args=[record.pk]))
        self.assertEqual(response.status_code, 200)

    def test_unrelated_user_cannot_download_attachment(self):
        _, record = self.make_record_with_attachment()
        outsider = User.objects.create_user(
            username="OUTSIDER-TUTOR", password="Test-password-2026", role=Role.TUTOR,
        )
        self.client.force_login(outsider)
        response = self.client.get(reverse("tutoring:download_class_record_attachment", args=[record.pk]))
        self.assertEqual(response.status_code, 404)

    def test_unauthenticated_user_cannot_download_attachment(self):
        _, record = self.make_record_with_attachment()
        response = self.client.get(reverse("tutoring:download_class_record_attachment", args=[record.pk]))
        self.assertNotEqual(response.status_code, 200)

    def test_record_without_attachment_is_not_downloadable(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutee, now=now)
        submit_class_record(session_id=session.pk, author=self.tutee, data=self.record_data("無附件"), now=now)
        record = ClassRecord.objects.get(session=session, author=self.tutee)
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:download_class_record_attachment", args=[record.pk]))
        self.assertEqual(response.status_code, 404)

    def test_participant_can_still_download_attachment_after_pairing_ends(self):
        """Item 9 (batch 3): download access mirrors class_detail's own access rule
        (_session_for_user), which doesn't gate on Pairing status — so this is already
        consistent with the existing "read-only history after pairing ends" behavior
        documented for messaging (CLAUDE.md 4.8), not a new policy decision."""
        _, record = self.make_record_with_attachment()
        self.pairing.status = PairingStatus.ENDED
        self.pairing.save()
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:download_class_record_attachment", args=[record.pk]))
        self.assertEqual(response.status_code, 200)

    def test_both_participants_use_evidence_links_instead_of_attachments(self):
        tutor_form = ClassRecordForm(author=self.tutor)
        self.assertNotIn("attachment", tutor_form.fields)
        self.assertIn("evidence_links", tutor_form.fields)
        self.assertTrue(tutor_form.fields["evidence_links"].required)
        self.assertIn("當次上課佐證連結", tutor_form.fields["evidence_links"].help_text)
        self.assertIn("共用檢視權限", tutor_form.fields["evidence_links"].help_text)
        self.assertIn("administrators", tutor_form.fields["evidence_links"].help_text)
        self.assertIn('class="evidence-help-points"', tutor_form.fields["evidence_links"].help_text)

        tutee_form = ClassRecordForm(author=self.tutee)
        self.assertNotIn("attachment", tutee_form.fields)
        self.assertIn("evidence_links", tutee_form.fields)
        # Tutee's evidence links are optional; Tutor's remain required (see below).
        self.assertFalse(tutee_form.fields["evidence_links"].required)
        self.assertIn("選填", tutee_form.fields["evidence_links"].label)
        self.assertIn("共用檢視權限", tutee_form.fields["evidence_links"].help_text)

    def test_tutor_record_requires_at_least_one_evidence_link(self):
        data = self.record_data("佐證連結測試")
        form = ClassRecordForm(data=data, author=self.tutor)
        self.assertFalse(form.is_valid())
        self.assertIn("evidence_links", form.errors)

    def test_tutee_record_evidence_link_is_optional(self):
        data = self.record_data("學生佐證連結測試")
        form = ClassRecordForm(data=data, author=self.tutee)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["evidence_links"], [])

    def test_tutee_record_still_capped_at_five_evidence_links(self):
        data = {
            **self.record_data("學生佐證連結上限測試"),
            "evidence_links": [f"https://drive.example.com/file{i}" for i in range(6)],
        }
        form = ClassRecordForm(data=data, author=self.tutee)
        self.assertFalse(form.is_valid())
        self.assertIn("最多只能提供 5 個佐證連結", str(form.errors["evidence_links"]))

    def test_class_detail_shows_optional_placeholder_for_tutee_skipped_evidence_links(self):
        """A tutee who legitimately skips the now-optional evidence links must not see the
        legacy "未上傳 / Not uploaded" attachment wording, which would wrongly imply they
        forgot a required upload."""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        now = self.aware(class_date, time(11, 5))
        check_in(session_id=session.pk, participant=self.tutee, now=now)
        submit_class_record(session_id=session.pk, author=self.tutee, data=self.record_data("無佐證連結"), now=now)

        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, "未提供（選填）/ Not provided (optional)")
        self.assertNotContains(response, "未上傳 / Not uploaded")

        admin = User.objects.create_superuser(username="RECORD-EVIDENCE-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, "未提供（選填）/ Not provided (optional)")
        self.assertNotContains(response, "未上傳 / Not uploaded")

    def test_tutor_record_rejects_more_than_five_links(self):
        data = {
            **self.record_data("佐證連結測試"),
            "evidence_links": [f"https://drive.example.com/file{i}" for i in range(6)],
        }
        form = ClassRecordForm(data=data, author=self.tutor)
        self.assertFalse(form.is_valid())
        self.assertIn("最多只能提供 5 個佐證連結", str(form.errors["evidence_links"]))

    def test_tutor_record_rejects_non_https_links(self):
        data = {**self.record_data("佐證連結測試"), "evidence_links": ["http://drive.example.com/file"]}
        form = ClassRecordForm(data=data, author=self.tutor)
        self.assertFalse(form.is_valid())
        self.assertIn("不是合法的 https 網址", str(form.errors["evidence_links"]))

    def test_tutor_record_accepts_one_to_five_https_links_from_any_domain(self):
        """Item 14: accepts any https:// URL, not just Google Drive/YouTube."""
        data = {
            **self.record_data("佐證連結測試"),
            "evidence_links": ["https://drive.example.com/a", "https://not-drive-or-youtube.example.org/b"],
        }
        form = ClassRecordForm(data=data, author=self.tutor)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.cleaned_data["evidence_links"],
            ["https://drive.example.com/a", "https://not-drive-or-youtube.example.org/b"],
        )

    def test_tutor_submits_evidence_links_in_entered_order_via_class_detail_view(self):
        # This posts through the real view (not the service layer directly, like the
        # other tests in this class), so submit_class_record() below uses real
        # timezone.now() with no override. 2026-09-16: records now only open once class
        # has ENDED (not just started), so the session must already be over by the time
        # this test runs — schedule it ~35 minutes in the past (floored to a 5-minute
        # mark) with a 0.5-hour duration, landing "now" comfortably past ends_at while
        # still inside check-in's own 30-minute on-time grace window. Creating it relative
        # to an hour-earlier "now" keeps it "in the future" at creation time.
        real_now = timezone.now()
        local_now = timezone.localtime(real_now)
        start_dt = local_now - timedelta(minutes=35)
        class_date = start_dt.date()
        start_time = time(start_dt.hour, (start_dt.minute // 5) * 5)
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=start_time, duration="0.5", now=real_now - timedelta(hours=2),
        )[0]
        check_in(session_id=session.pk, participant=self.tutor)
        self.client.force_login(self.tutor)
        links = ["https://drive.example.com/c", "https://youtube.example.com/watch", "https://third.example.net/x"]
        response = self.client.post(
            reverse("tutoring:class_detail", args=[session.pk]),
            {**self.record_data("課堂佐證"), "evidence_links": links},
        )
        self.assertRedirects(response, reverse("tutoring:class_detail", args=[session.pk]))
        record = ClassRecord.objects.get(session=session, author=self.tutor)
        self.assertEqual(record.evidence_links, links)

        self.client.force_login(self.tutee)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        for link in links:
            self.assertContains(response, f'href="{link}" target="_blank" rel="noopener noreferrer"')

    def test_makeup_reason_fields_only_shown_when_overdue(self):
        today = timezone.localdate()
        future_session = ClassSession.objects.create(
            pairing=self.pairing, class_date=today + timedelta(days=1), start_time=time(10, 0),
            duration=1, created_by=self.tutor,
        )
        overdue_session = ClassSession.objects.create(
            pairing=self.pairing, class_date=today - timedelta(days=3), start_time=time(10, 0),
            duration=1, created_by=self.tutor,
        )
        self.client.force_login(self.tutor)

        response = self.client.get(reverse("tutoring:class_detail", args=[future_session.pk]))
        self.assertNotContains(response, "逾時補簽原因")
        self.assertNotContains(response, "逾時補登原因")
        self.assertContains(response, "確認簽到 / Check in")
        # 2026-09-16(使用者要求):課堂紀錄表單在課堂結束前完全不顯示(不只是靠送出時的
        # 伺服器端驗證擋下),避免有人提早打好內容準備直接貼上。
        self.assertNotContains(response, "送出紀錄 / Submit record")
        self.assertContains(response, "課堂結束後才能提交課堂紀錄")
        self.assertNotContains(response, "補簽到 / Makeup check-in")
        self.assertNotContains(response, "補填課堂紀錄 / Makeup record")

        response = self.client.get(reverse("tutoring:class_detail", args=[overdue_session.pk]))
        self.assertContains(response, "逾時補簽原因")
        self.assertContains(response, "逾時補登原因")
        self.assertContains(response, "補簽到 / Makeup check-in")
        self.assertContains(response, "補填課堂紀錄 / Makeup record")
        self.assertNotContains(response, "確認簽到 / Check in")
        self.assertNotContains(response, "送出紀錄 / Submit record")

    def test_class_record_form_hidden_until_class_ends_then_appears(self):
        """2026-09-16(使用者要求):「課堂紀錄先不要顯示，課程結束再顯示，不然會有人偷寫」
        ——課堂紀錄表單本身在課堂結束前不顯示(不只是靠送出時的伺服器端驗證擋下),避免
        提早打好內容準備直接貼上;課堂結束後才出現表單。用真實的相對時間(不 mock
        timezone.now(),避免連帶影響 session/CSRF 等其他也依賴當下時間的中介軟體)建立
        一堂「進行中」與一堂「已結束」的課程分別驗證。"""
        real_now = timezone.now()
        local_now = timezone.localtime(real_now)

        # In progress: started ~10 minutes ago, a 30-minute class ends ~20 minutes from now.
        in_progress_start = local_now - timedelta(minutes=10)
        in_progress_time = time(in_progress_start.hour, (in_progress_start.minute // 5) * 5)
        in_progress_session = ClassSession.objects.create(
            pairing=self.pairing, class_date=in_progress_start.date(), start_time=in_progress_time,
            duration=Decimal("0.5"), created_by=self.tutor,
        )

        # Already ended: started ~40 minutes ago, a 30-minute class ended ~10 minutes ago.
        ended_start = local_now - timedelta(minutes=40)
        ended_time = time(ended_start.hour, (ended_start.minute // 5) * 5)
        ended_session = ClassSession.objects.create(
            pairing=self.pairing, class_date=ended_start.date(), start_time=ended_time,
            duration=Decimal("0.5"), created_by=self.tutor,
        )

        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:class_detail", args=[in_progress_session.pk]))
        self.assertNotContains(response, "送出紀錄 / Submit record")
        self.assertContains(response, "課堂結束後才能提交課堂紀錄")

        response = self.client.get(reverse("tutoring:class_detail", args=[ended_session.pk]))
        self.assertContains(response, "送出紀錄 / Submit record")
        self.assertNotContains(response, "課堂結束後才能提交課堂紀錄")

    def test_class_record_rejects_submission_before_class_ends(self):
        """2026-09-16(使用者要求):很多學生在課堂還沒結束前就先填寫課堂紀錄,開放時間點
        從「上課後」改成「下課後」。"""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        mid_class = self.aware(class_date, time(10, 30))
        check_in(session_id=session.pk, participant=self.tutor, now=mid_class)
        with self.assertRaises(ValidationError):
            submit_class_record(
                session_id=session.pk, author=self.tutor, data=self.record_data("太早填寫"), now=mid_class
            )

    def test_class_record_is_on_time_within_24_hours_after_class_ends(self):
        """2026-10-29(使用者要求):課堂紀錄在課堂結束後 24 小時內提交都不算補登,
        超過 24 小時才算補登(取代 2026-09-16 起「上課當天 23:59」的規則)。"""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(22), duration="1.0", now=self.aware(class_date, time(21)),
        )[0]
        next_day_evening = self.aware(class_date + timedelta(days=1), time(22, 30))
        record = submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("隔天晚上填寫"), now=next_day_evening
        )
        self.assertFalse(record.is_makeup)

    def test_makeup_limit_applies_to_tutor_but_not_tutee(self):
        """2026-11-19(使用者要求):補簽到/補課堂紀錄的每學期 5 次上限只限制老師,學生不限。"""
        class_date = timezone.localdate()
        late = self.aware(class_date, time(23, 0))
        sessions = [
            ClassSession.objects.create(
                pairing=self.pairing, class_date=class_date, start_time=time(hour), duration=Decimal("0.5"),
                created_by=self.tutor,
            )
            for hour in range(1, 8)
        ]
        for session in sessions[:5]:
            for person in (self.tutor, self.tutee):
                Attendance.objects.create(
                    session=session, participant=person, signed_at=late, is_makeup=True, makeup_reason="補簽",
                )
        with self.assertRaises(ValidationError):
            check_in(session_id=sessions[5].pk, participant=self.tutor, reason="補簽", now=late)
        attendance = check_in(session_id=sessions[5].pk, participant=self.tutee, reason="補簽", now=late)
        self.assertTrue(attendance.is_makeup)
        for session in sessions[:5]:
            for person in (self.tutor, self.tutee):
                ClassRecord.objects.create(
                    session=session, author=person, location="x", topic="x", content="x", reflection="x",
                    materials_used="x", individual_progress="x", is_makeup=True, makeup_reason="補登",
                )
        later = late + timedelta(days=2)
        with self.assertRaises(ValidationError):
            submit_class_record(
                session_id=sessions[5].pk, author=self.tutor, data=self.record_data("第六次"), reason="補登", now=later
            )
        record = submit_class_record(
            session_id=sessions[5].pk, author=self.tutee, data=self.record_data("第六次"), reason="補登", now=later
        )
        self.assertTrue(record.is_makeup)

    def test_class_record_becomes_makeup_after_24_hours(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(22), duration="1.0", now=self.aware(class_date, time(21)),
        )[0]
        late = self.aware(class_date + timedelta(days=1), time(23, 30))
        record = submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("超過24小時填寫"),
            reason="忘記在期限內填寫", now=late,
        )
        self.assertTrue(record.is_makeup)

    def test_class_review_actions_write_audit_log(self):
        """2026-09-16(使用者要求):課程審核的核准/不核准/撤回原本完全沒有稽核紀錄,補上。
        2026-10-02(撤回改為刪除單筆 ClassReviewDecision)起,撤回寫入的事件改為
        CLASS_REVIEW_DECISION_DELETED,metadata 另外帶 decision_status 記錄被刪除的是
        哪一種結果。"""
        class_date = timezone.localdate() + timedelta(days=1)
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date, start_time=time(10), duration="1.0"
        )[0]
        ClassReview.objects.create(session=session, status=ClassReviewStatus.PENDING)
        admin = User.objects.create_superuser(username="AUDIT-REVIEW-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED, note="已確認")
        log = AuditLog.objects.get(event_type="CLASS_REVIEWED")
        self.assertEqual(log.actor, admin)
        self.assertEqual(log.target_user, self.tutee)
        self.assertEqual(log.metadata["session_id"], session.pk)
        self.assertEqual(log.metadata["result"], ClassReviewStatus.APPROVED)

        decision = session.class_review.decisions.get()
        delete_class_review_decision(decision_id=decision.pk, admin=admin)
        revert_log = AuditLog.objects.get(event_type="CLASS_REVIEW_DECISION_DELETED")
        self.assertEqual(revert_log.actor, admin)
        self.assertEqual(revert_log.target_user, self.tutee)
        self.assertEqual(revert_log.metadata["session_id"], session.pk)
        self.assertEqual(revert_log.metadata["decision_status"], ClassReviewStatus.APPROVED)

    def test_makeup_record_requires_mutual_confirmation_and_admin_approval(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(8), duration="1.0", now=self.aware(class_date, time(7)),
        )[0]
        check_time = self.aware(class_date, time(8, 30))
        check_in(session_id=session.pk, participant=self.tutor, now=check_time)
        check_in(session_id=session.pk, participant=self.tutee, now=check_time)
        late = self.aware(class_date + timedelta(days=2), time(9))
        submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("老師補登"),
            reason="忘記在期限內填寫", now=late,
        )
        submit_class_record(
            session_id=session.pk, author=self.tutee, data=self.record_data("學生補登"),
            reason="忘記在期限內填寫", now=late,
        )
        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)
        session.class_review.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)
        self.assertFalse(class_is_valid(session))
        admin = User.objects.create_superuser(username="CLASS-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        detail = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "課程審核詳情")
        self.assertContains(detail, "老師補登")
        self.assertContains(detail, "忘記在期限內填寫")
        # Once both parties confirm, the review moves to PENDING and admins should see
        # "waiting for admin approval" wording, not the earlier "waiting for mutual
        # confirmation" state or a generic "pending review" label.
        self.assertContains(detail, "等待管理員核准")
        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dashboard, "等待管理員核准")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.APPROVED)
        session.class_review.refresh_from_db()
        self.assertTrue(class_is_valid(session))
        history = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(history, "通過")
        self.assertContains(history, "補課堂紀錄")

    def test_tutor_and_tutee_schedule_badge_reflects_class_review_status_not_generic_waiting(self):
        """Tutor/Tutee's own class list (class_schedule_group.html / class_history_list.html)
        computes its status badge from is_official/my_record/my_attendance alone, without
        looking at the actual ClassReview status. Once both parties confirm a makeup class,
        it should show the review's real "等待管理員核准" state, not the generic "等待雙方完成
        / Waiting" text that never changes even after admin approval is the only thing left."""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(8), duration="1.0", now=self.aware(class_date, time(7)),
        )[0]
        check_time = self.aware(class_date, time(8, 30))
        check_in(session_id=session.pk, participant=self.tutor, now=check_time)
        check_in(session_id=session.pk, participant=self.tutee, now=check_time)
        late = self.aware(class_date + timedelta(days=2), time(9))
        submit_class_record(
            session_id=session.pk, author=self.tutor, data=self.record_data("老師補登"),
            reason="忘記在期限內填寫", now=late,
        )
        submit_class_record(
            session_id=session.pk, author=self.tutee, data=self.record_data("學生補登"),
            reason="忘記在期限內填寫", now=late,
        )

        self.client.force_login(self.tutor)
        before = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(before, "等待雙方完成 / Waiting")

        confirm_counterpart(session_id=session.pk, reviewer=self.tutor, status=ConfirmationStatus.CONFIRMED)
        confirm_counterpart(session_id=session.pk, reviewer=self.tutee, status=ConfirmationStatus.CONFIRMED)
        session.class_review.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.PENDING)

        after_tutor = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(after_tutor, "等待管理員核准")
        self.assertNotContains(after_tutor, "等待雙方完成 / Waiting")

        self.client.force_login(self.tutee)
        after_tutee = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(after_tutee, "等待管理員核准")
        self.assertNotContains(after_tutee, "等待雙方完成 / Waiting")

        admin = User.objects.create_superuser(username="SCHEDULE-BADGE-ADMIN", password="Admin-password-2026")
        review_class_session(session_id=session.pk, admin=admin, decision=ClassReviewStatus.REJECTED, note="資料不完整")
        session.class_review.refresh_from_db()
        self.assertEqual(session.class_review.status, ClassReviewStatus.REJECTED)
        self.client.force_login(self.tutor)
        after_reject = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(after_reject, "未通過 / Rejected")
        self.assertContains(after_reject, 'class-status rejected')
        self.assertNotContains(after_reject, "等待雙方完成 / Waiting")

    def test_schedule_keeps_future_classes_and_moves_past_classes_to_hours_history(self):
        today = timezone.localdate()
        past = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=today - timedelta(days=1),
            start_time=time(10), duration="0.5", now=self.aware(today - timedelta(days=1), time(9)),
        )[0]
        upcoming = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=today + timedelta(days=2),
            start_time=time(10), duration="0.5",
        )[0]
        future = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=today + timedelta(days=10),
            start_time=time(10), duration="0.5",
        )[0]
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "即將課程")
        self.assertContains(response, "未來課程")
        self.assertContains(response, "學期課程")
        self.assertNotContains(response, "schedule-group-past")
        self.assertContains(response, "semester-hours-card")
        self.assertContains(response, "累積時數總覽")
        self.assertContains(response, "data-info-toggle")
        self.assertEqual([row.pk for row in response.context["upcoming_sessions"]], [upcoming.pk])
        self.assertEqual([row.pk for row in response.context["future_sessions"]], [future.pk])
        self.assertEqual([row.pk for row in response.context["past_sessions"]], [past.pk])

    def test_recent_missed_class_can_move_to_future_and_releases_old_week(self):
        today = timezone.localdate()
        old_date = today - timedelta(days=1)
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=old_date,
            start_time=time(10), duration="2.0", now=self.aware(old_date, time(9)),
        )[0]
        new_date = today + timedelta(days=8)
        changed = reschedule_class(
            session_id=session.pk,
            tutor=self.tutor,
            class_date=new_date,
            start_time=time(23),
            duration="1.5",
            now=self.aware(today, time(12)),
        )
        self.assertEqual(changed[0].class_date, new_date)
        self.assertEqual(changed[0].duration, 1.5)

    def test_class_alert_appears_for_admin_and_disappears_after_reporter_cancels(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        with self.assertRaises(ValidationError):
            report_class_alert(
                session_id=session.pk,
                reporter=self.tutor,
                reason=ClassAlertReason.CANNOT_REACH,
                now=self.aware(class_date, time(9, 55)),
            )
        alert = report_class_alert(
            session_id=session.pk,
            reporter=self.tutor,
            reason=ClassAlertReason.CANNOT_REACH,
            now=self.aware(class_date, time(10, 15)),
        )
        self.assertEqual(alert.subject, self.tutee)
        admin = User.objects.create_superuser(username="ALERT-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "課堂通報")
        self.assertContains(response, "聯絡不到對方")
        cancel_class_alert(alert_id=alert.pk, reporter=self.tutor)
        alert.refresh_from_db()
        self.assertEqual(alert.status, ClassAlertStatus.CANCELLED)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, "聯絡不到對方")

    def test_admin_can_resolve_class_alert_and_history_shows_note(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        alert = report_class_alert(
            session_id=session.pk,
            reporter=self.tutor,
            reason=ClassAlertReason.CANNOT_REACH,
            now=self.aware(class_date, time(10, 15)),
        )
        admin = User.objects.create_superuser(username="ALERT-RESOLVE-ADMIN", password="Admin-password-2026")
        resolved = resolve_class_alert(alert_id=alert.pk, admin=admin, note="已與雙方確認過情況")
        self.assertEqual(resolved.status, ClassAlertStatus.RESOLVED)
        self.assertEqual(resolved.resolved_by, admin)

        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "已與雙方確認過情況")
        self.assertContains(response, "目前沒有待處理的課堂通報")

    def test_reporter_sees_admin_note_after_class_alert_is_resolved(self):
        """2026-09-12(使用者要求):管理員標記課堂通報為已紀錄並留備註後,通報者本人在課程
        詳情頁仍應看得到這則備註,比照異常回報既有的做法——先前一旦標記已紀錄,own_alert
        (只抓 ACTIVE)就直接找不到這筆,備註完全不會顯示給通報者看。"""
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        alert = report_class_alert(
            session_id=session.pk,
            reporter=self.tutor,
            reason=ClassAlertReason.CANNOT_REACH,
            now=self.aware(class_date, time(10, 15)),
        )
        admin = User.objects.create_superuser(username="ALERT-NOTE-ADMIN", password="Admin-password-2026")
        resolve_class_alert(alert_id=alert.pk, admin=admin, note="已聯繫雙方確認情況")

        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:class_detail", args=[session.pk]))
        self.assertContains(response, "已紀錄")
        self.assertContains(response, "已聯繫雙方確認情況")

    def test_resolved_class_alert_cannot_be_cancelled_and_active_cannot_be_resolved_twice(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        alert = report_class_alert(
            session_id=session.pk,
            reporter=self.tutor,
            reason=ClassAlertReason.OTHER,
            note="其他狀況",
            now=self.aware(class_date, time(10, 15)),
        )
        admin = User.objects.create_superuser(username="ALERT-RESOLVE-ADMIN2", password="Admin-password-2026")
        resolve_class_alert(alert_id=alert.pk, admin=admin, note="")
        with self.assertRaises(ValidationError):
            cancel_class_alert(alert_id=alert.pk, reporter=self.tutor)
        with self.assertRaises(ValidationError):
            resolve_class_alert(alert_id=alert.pk, admin=admin, note="")

    def test_non_admin_cannot_resolve_class_alert(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        alert = report_class_alert(
            session_id=session.pk,
            reporter=self.tutor,
            reason=ClassAlertReason.OTHER,
            note="其他狀況",
            now=self.aware(class_date, time(10, 15)),
        )
        with self.assertRaises(ValidationError):
            resolve_class_alert(alert_id=alert.pk, admin=self.tutee, note="")
        self.client.force_login(self.tutor)
        response = self.client.post(reverse("tutoring:resolve_alert", args=[alert.pk]), {"note": ""})
        self.assertEqual(response.status_code, 404)

    def test_admin_can_revert_resolved_class_alert(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        alert = report_class_alert(
            session_id=session.pk, reporter=self.tutor, reason=ClassAlertReason.OTHER,
            note="其他狀況", now=self.aware(class_date, time(10, 15)),
        )
        admin = User.objects.create_superuser(username="ALERT-REVERT-ADMIN", password="Admin-password-2026")
        resolve_class_alert(alert_id=alert.pk, admin=admin, note="誤按")
        self.client.force_login(admin)
        response = self.client.post(reverse("tutoring:revert_alert", args=[alert.pk]))
        self.assertEqual(response.status_code, 302)
        alert.refresh_from_db()
        self.assertEqual(alert.status, ClassAlertStatus.ACTIVE)
        self.assertIsNone(alert.resolved_by)
        self.assertIsNone(alert.resolved_at)
        self.assertEqual(alert.resolution_note, "")
        self.assertTrue(AuditLog.objects.filter(event_type="CLASS_ALERT_RESOLUTION_REVERTED").exists())
        # 未處於已紀錄狀態時不能撤回
        with self.assertRaises(ValidationError):
            revert_class_alert_resolution(alert_id=alert.pk, admin=admin)

    def test_non_admin_cannot_revert_class_alert(self):
        class_date = timezone.localdate()
        session = schedule_classes(
            tutor=self.tutor, pairing=self.pairing, class_date=class_date,
            start_time=time(10), duration="1.0", now=self.aware(class_date, time(9)),
        )[0]
        alert = report_class_alert(
            session_id=session.pk, reporter=self.tutor, reason=ClassAlertReason.OTHER,
            note="其他狀況", now=self.aware(class_date, time(10, 15)),
        )
        admin = User.objects.create_superuser(username="ALERT-REVERT-ADMIN2", password="Admin-password-2026")
        resolve_class_alert(alert_id=alert.pk, admin=admin, note="")
        with self.assertRaises(ValidationError):
            revert_class_alert_resolution(alert_id=alert.pk, admin=self.tutee)
        self.client.force_login(self.tutor)
        response = self.client.post(reverse("tutoring:revert_alert", args=[alert.pk]))
        self.assertEqual(response.status_code, 404)

    def test_incident_report_is_not_restricted_to_class_time_window(self):
        """2026-09-11(使用者要求):IncidentReport 完全不綁定課程,任何時候都能送出。"""
        report = submit_incident_report(
            reporter=self.tutor,
            category=IncidentReportCategory.STUDENT_ABSENT,
            content="學生當天未出席，也聯絡不上。",
        )
        self.assertEqual(report.status, IncidentReportStatus.PENDING)
        self.assertEqual(report.reporter, self.tutor)

    def test_incident_report_requires_valid_category_and_content(self):
        with self.assertRaises(ValidationError):
            submit_incident_report(reporter=self.tutor, category="NOT_A_CATEGORY", content="測試")
        with self.assertRaises(ValidationError):
            submit_incident_report(reporter=self.tutor, category=IncidentReportCategory.OTHER, content="   ")
        with self.assertRaises(ValidationError):
            submit_incident_report(
                reporter=self.tutor,
                category=IncidentReportCategory.OTHER,
                content="偽造附件",
                attachment=SimpleUploadedFile("fake.pdf", b"not a real PDF", content_type="application/pdf"),
            )

    def test_incident_report_accepts_the_system_issue_category(self):
        """2026-09-11(使用者要求):新增「系統問題」分類。"""
        report = submit_incident_report(
            reporter=self.tutor, category=IncidentReportCategory.SYSTEM_ISSUE, content="下載時數證明時頁面出現錯誤。"
        )
        self.assertEqual(report.category, IncidentReportCategory.SYSTEM_ISSUE)

    def test_standalone_incident_report_can_be_submitted_from_the_dashboard(self):
        """2026-09-11(使用者要求):課程欄位完全拿掉——跟當堂課有關的問題已有 ClassAlert
        (課堂通報)可用,異常回報保留給其餘所有情境,不再需要選課程或配對對象。"""
        self.client.force_login(self.tutor)
        response = self.client.post(
            reverse("tutoring:incident_report"),
            {"category": "STUDENT_ABSENT", "content": "學生當天未出席。"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#incident-reports")
        report = IncidentReport.objects.get(reporter=self.tutor)
        self.assertEqual(report.category, "STUDENT_ABSENT")
        log = AuditLog.objects.get(event_type="INCIDENT_REPORT_SUBMITTED")
        self.assertEqual(log.actor, self.tutor)
        self.assertNotIn("session_id", log.metadata)

        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dashboard, "學生當天未出席")

    def test_tutor_and_tutee_can_upload_valid_incident_report_attachment(self):
        for index, user in enumerate((self.tutor, self.tutee), start=1):
            with self.subTest(role=user.role):
                self.client.force_login(user)
                upload = SimpleUploadedFile(
                    f"incident-{index}.pdf",
                    minimal_pdf_bytes(),
                    content_type="application/pdf",
                )
                response = self.client.post(
                    reverse("tutoring:incident_report"),
                    {
                        "category": IncidentReportCategory.SYSTEM_ISSUE,
                        "content": f"附件回報 {index}",
                        "attachment": upload,
                    },
                )
                self.assertRedirects(response, reverse("accounts:dashboard") + "#incident-reports")
                report = IncidentReport.objects.get(reporter=user, content=f"附件回報 {index}")
                self.assertEqual(report.attachment_filename, f"incident-{index}.pdf")
                self.assertTrue(report.attachment.name.startswith("incident_report_attachments/"))
                self.assertNotIn(f"incident-{index}", Path(report.attachment.name).name)

                dashboard = self.client.get(reverse("accounts:dashboard"))
                self.assertContains(
                    dashboard,
                    reverse("tutoring:download_incident_report_attachment", args=[report.pk]),
                )
                report.attachment.delete(save=False)

    def test_incident_report_attachment_uses_private_permission_checked_download(self):
        upload = SimpleUploadedFile("evidence.png", minimal_png_bytes(), content_type="image/png")
        report = submit_incident_report(
            reporter=self.tutor,
            category=IncidentReportCategory.OTHER,
            content="需要提供畫面佐證。",
            attachment=upload,
        )
        try:
            download_url = reverse("tutoring:download_incident_report_attachment", args=[report.pk])

            self.client.force_login(self.tutee)
            self.assertEqual(self.client.get(download_url).status_code, 404)

            self.client.force_login(self.tutor)
            response = self.client.get(download_url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Cache-Control"], "private, no-store")
            self.assertEqual(response["X-Content-Type-Options"], "nosniff")
            self.assertIn("attachment", response["Content-Disposition"])

            admin = User.objects.create_superuser(
                username="INCIDENT-DOWNLOAD-ADMIN", password="Admin-password-2026"
            )
            self.client.force_login(admin)
            dashboard = self.client.get(reverse("accounts:dashboard"))
            self.assertContains(dashboard, download_url)
            response = self.client.get(download_url)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(
                AuditLog.objects.filter(
                    event_type="INCIDENT_REPORT_ATTACHMENT_DOWNLOADED",
                    metadata__report_id=report.pk,
                ).exists()
            )
            resolve_incident_report(report_id=report.pk, admin=admin, note="已檢視附件")
            dashboard = self.client.get(reverse("accounts:dashboard"))
            self.assertContains(dashboard, download_url)
        finally:
            report.attachment.delete(save=False)

    def test_invalid_or_oversized_incident_report_attachment_is_rejected(self):
        self.client.force_login(self.tutor)
        invalid_uploads = (
            SimpleUploadedFile("fake.pdf", b"not a real PDF", content_type="application/pdf"),
            SimpleUploadedFile(
                "oversized.pdf",
                b"%PDF-1.4\n" + b"x" * 1_000_000,
                content_type="application/pdf",
            ),
        )
        for index, upload in enumerate(invalid_uploads, start=1):
            with self.subTest(index=index):
                response = self.client.post(
                    reverse("tutoring:incident_report"),
                    {
                        "category": IncidentReportCategory.SYSTEM_ISSUE,
                        "content": f"無效附件 {index}",
                        "attachment": upload,
                    },
                )
                self.assertRedirects(response, reverse("accounts:dashboard") + "#incident-reports")
                self.assertFalse(IncidentReport.objects.filter(content=f"無效附件 {index}").exists())

    def test_incident_report_form_declares_multipart_and_same_file_rules_as_qualification(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, 'enctype="multipart/form-data"')
        self.assertContains(response, 'accept=".pdf,.jpg,.jpeg,.png"')
        self.assertContains(response, 'data-max-file-bytes="1000000"')
        self.assertContains(response, "PDF、JPG、PNG，最大 1 MB。")

    def test_admin_can_resolve_incident_report_and_dashboard_history_updates(self):
        report = submit_incident_report(
            reporter=self.tutee, category=IncidentReportCategory.VENUE_ISSUE, content="教室臨時被佔用。"
        )
        admin = User.objects.create_superuser(username="INCIDENT-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "異常回報")
        self.assertContains(response, "教室臨時被佔用")
        self.assertContains(
            response,
            'class="panel review-status-group incident-report-group incident-report-pending" open',
        )
        self.assertContains(
            response,
            'class="panel review-status-group incident-report-group incident-report-history"',
        )
        # 2026-09-25(使用者要求):待處理列表的「通報者 / Reporter」旁邊要顯示學號，方便查找。
        self.assertContains(response, f"通報者 / Reporter：{self.tutee.bilingual_name}（{self.tutee.username}）")

        response = self.client.post(
            reverse("tutoring:resolve_incident_report", args=[report.pk]),
            {"note": "已協調改到 202 教室"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#incident-reports")
        report.refresh_from_db()
        self.assertEqual(report.status, IncidentReportStatus.RESOLVED)
        self.assertEqual(report.resolved_by, admin)
        self.assertEqual(report.resolution_note, "已協調改到 202 教室")

        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "已協調改到 202 教室")
        # 2026-09-25(使用者要求):「紀錄」表格的通報者欄位下方要有可展開的「細節」，
        # 點開才會看到通報內容(表格本身不逐字列出內容，避免欄位過寬)。
        content = response.content.decode()
        self.assertIn(f"<small>{self.tutee.username}</small>", content)
        self.assertIn('<details class="incident-report-detail"><summary>細節 / Details</summary>', content)
        detail_index = content.index('class="incident-report-detail"')
        self.assertIn("教室臨時被佔用", content[detail_index:detail_index + 200])
        # 2026-09-25(使用者接著要求):「細節」改成獨立一整列(不侷限在通報者欄位寬度內)，
        # 通報者欄位加寬，紀錄時間欄位改成日期/時間分兩行縮小。
        self.assertIn('<tr class="incident-report-detail-row"><td colspan="7">', content)
        self.assertIn('<th class="col-reporter">通報者 / Reporter</th>', content)
        self.assertIn(f"<time>{timezone.localtime(report.resolved_at).date()}</time><br>", content)

    def test_own_incident_report_card_shows_status_badge_and_admin_note(self):
        """2026-10-01(使用者要求):Tutor/Tutee「我送出的回報」卡片——已紀錄顯示綠色徽章、
        尚未紀錄顯示紅色徽章，管理員的回覆內容要跟自己送出的內容明顯區分開來。"""
        submit_incident_report(
            reporter=self.tutor, category=IncidentReportCategory.OTHER, content="尚未處理的回報內容"
        )
        resolved = submit_incident_report(
            reporter=self.tutor, category=IncidentReportCategory.OTHER, content="已處理的回報內容"
        )
        admin = User.objects.create_superuser(username="INCIDENT-BADGE-ADMIN", password="Admin-password-2026")
        resolve_incident_report(report_id=resolved.pk, admin=admin, note="已了解，謝謝回報")

        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()

        pending_index = content.index("尚未處理的回報內容")
        pending_card = content[max(0, pending_index - 400):pending_index]
        self.assertIn('<span class="status-badge status-rejected">尚未紀錄 / Not yet logged</span>', pending_card)
        self.assertNotIn("incident-report-admin-note", content[pending_index:pending_index + 200])

        resolved_index = content.index("已處理的回報內容")
        resolved_card = content[max(0, resolved_index - 400):resolved_index]
        self.assertIn('<span class="status-badge status-approved">已紀錄 / Logged</span>', resolved_card)
        admin_note_index = content.index("incident-report-admin-note", resolved_index)
        self.assertIn("已了解，謝謝回報", content[admin_note_index:admin_note_index + 300])

    def test_reporter_can_add_reply_to_own_report(self):
        report = submit_incident_report(
            reporter=self.tutor, category=IncidentReportCategory.OTHER, content="原始內容"
        )
        reply = add_incident_report_reply(report_id=report.pk, reporter=self.tutor, content="補充說明")
        self.assertEqual(reply.report_id, report.pk)
        self.assertEqual(IncidentReportReply.objects.filter(report=report).count(), 1)

    def test_cannot_reply_to_someone_elses_report(self):
        report = submit_incident_report(
            reporter=self.tutor, category=IncidentReportCategory.OTHER, content="原始內容"
        )
        with self.assertRaises(ValidationError):
            add_incident_report_reply(report_id=report.pk, reporter=self.tutee, content="不該成功")
        self.assertFalse(IncidentReportReply.objects.filter(report=report).exists())

    def test_reply_reopens_a_resolved_report_but_keeps_the_previous_note(self):
        """2026-10-01(使用者確認採用):追加回覆後自動改回「尚未紀錄」，提醒管理員有新內容，
        但 resolution_note/resolved_by 保留，讓管理員仍看得到先前處理紀錄。"""
        report = submit_incident_report(
            reporter=self.tutor, category=IncidentReportCategory.OTHER, content="原始內容"
        )
        admin = User.objects.create_superuser(username="REPLY-REOPEN-ADMIN", password="Admin-password-2026")
        resolve_incident_report(report_id=report.pk, admin=admin, note="已了解")
        add_incident_report_reply(report_id=report.pk, reporter=self.tutor, content="後續補充")
        report.refresh_from_db()
        self.assertEqual(report.status, IncidentReportStatus.PENDING)
        self.assertEqual(report.resolution_note, "已了解")
        self.assertEqual(report.resolved_by, admin)

    def test_reply_to_a_still_pending_report_does_not_change_status(self):
        report = submit_incident_report(
            reporter=self.tutor, category=IncidentReportCategory.OTHER, content="原始內容"
        )
        add_incident_report_reply(report_id=report.pk, reporter=self.tutor, content="補充")
        report.refresh_from_db()
        self.assertEqual(report.status, IncidentReportStatus.PENDING)

    def test_reply_view_end_to_end_and_admin_sees_it_in_pending_list(self):
        report = submit_incident_report(
            reporter=self.tutor, category=IncidentReportCategory.OTHER, content="原始內容"
        )
        self.client.force_login(self.tutor)
        response = self.client.post(
            reverse("tutoring:add_incident_report_reply", args=[report.pk]),
            {"content": "後續補充內容"},
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#incident-reports")
        self.assertTrue(IncidentReportReply.objects.filter(report=report, content="後續補充內容").exists())

        admin = User.objects.create_superuser(username="REPLY-VIEW-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        admin_response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(admin_response, "後續補充內容")

    def test_non_admin_cannot_resolve_incident_report(self):
        report = submit_incident_report(
            reporter=self.tutor, category=IncidentReportCategory.OTHER, content="測試內容"
        )
        with self.assertRaises(ValidationError):
            resolve_incident_report(report_id=report.pk, admin=self.tutee, note="")
        self.client.force_login(self.tutor)
        response = self.client.post(
            reverse("tutoring:resolve_incident_report", args=[report.pk]), {"note": ""}
        )
        self.assertEqual(response.status_code, 404)


    # --- 2026-11-18 返回原本位置(accounts/navigation.py) -------------------------------------
    def test_admin_class_detail_back_link_returns_to_the_page_the_admin_came_from(self):
        """使用者回報:在「等待管理員核准」第 2 頁點進某一堂課,按「← 返回」卻回到第 1 頁。
        帶有合格 `back` 時,返回連結必須指向原本的頁碼;沒有 `back` 時維持舊的預設連結。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="BACK-LINK-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        detail_url = reverse("tutoring:class_detail", args=[session.pk])
        back = "/dashboard/?ntnu_pending_page=2#class-review"

        with_back = self.client.get(detail_url, {"back": back})
        self.assertContains(with_back, f'class="back-link" href="{back}"')

        without_back = self.client.get(detail_url)
        self.assertContains(without_back, 'class="back-link" href="/dashboard/#class-review"')

    def test_admin_class_detail_back_link_ignores_external_back_urls(self):
        """`back` 是使用者可控的輸入,外部網址不可被當成返回目標(open redirect)。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="BACK-EVIL-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        detail_url = reverse("tutoring:class_detail", args=[session.pk])
        for evil in ("https://evil.example/steal", "//evil.example/steal", "javascript:alert(1)"):
            response = self.client.get(detail_url, {"back": evil})
            self.assertContains(response, 'class="back-link" href="/dashboard/#class-review"')
            self.assertNotContains(response, "evil.example")

    def test_review_decision_returns_admin_to_the_same_page_of_the_list(self):
        """審核送出後,導向要回到原本在看的頁碼,不是一律第 1 頁。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="BACK-REVIEW-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        back = "/dashboard/?ntnu_pending_page=2#class-review"
        response = self.client.post(
            reverse("tutoring:review_class", args=[session.pk]) + "?" + urlencode({"back": back}),
            {"action": "approve", "note": ""},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], back)

        # 沒有 back 時行為與以前完全相同
        session2 = self._confirmed_pending_session(class_date=timezone.localdate() - timedelta(days=1))
        response = self.client.post(
            reverse("tutoring:review_class", args=[session2.pk]), {"action": "approve", "note": ""}
        )
        self.assertEqual(response["Location"], "/dashboard/#class-review")

    def test_redirect_back_to_the_detail_page_keeps_the_back_param(self):
        """在詳情頁撤回審核紀錄後會導回同一個詳情頁——`back` 要接著帶下去,
        否則撤回之後再按「← 返回」又會回到第 1 頁。"""
        session = self._confirmed_pending_session()
        admin = User.objects.create_superuser(username="BACK-KEEP-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        back = "/dashboard/?ntnu_pending_page=2#class-review"
        self.client.post(
            reverse("tutoring:review_class", args=[session.pk]), {"action": "revise", "note": "請補充"}
        )
        decision = session.class_review.decisions.first()
        response = self.client.post(
            reverse("tutoring:delete_class_review_decision", args=[decision.pk]) + "?" + urlencode({"back": back})
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            reverse("tutoring:class_detail", args=[session.pk]) + "?" + urlencode({"back": back}),
        )


class V2FeatureTests(TestCase):
    def setUp(self):
        today = timezone.localdate()
        self.semester = Semester.objects.create(
            name_zh="目前學期", name_en="Current semester",
            starts_on=today - timedelta(days=20), ends_on=today + timedelta(days=20),
            is_active=True,
        )
        self.ntnu_program = PartnerProgram.objects.get(code="NTNU")
        tutor_roster = RosterEntry.objects.create(
            student_id="V2-TUTOR", name_zh="V2老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        tutee_roster = RosterEntry.objects.create(
            student_id="V2-TUTEE", name_zh="V2學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.ntnu_program,
        )
        self.tutor = User.objects.create_user(username="V2-TUTOR", password="Password-2026", role=Role.TUTOR, roster_entry=tutor_roster)
        self.tutee = User.objects.create_user(username="V2-TUTEE", password="Password-2026", role=Role.TUTEE, roster_entry=tutee_roster)
        self.pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)

    def test_active_pairing_can_message_and_ended_pairing_is_read_only(self):
        self.client.force_login(self.tutor)
        url = reverse("tutoring:pairing_messages", args=[self.pairing.pk])
        response = self.client.post(url, {"body": "明天見 / See you tomorrow"})
        self.assertRedirects(response, url)
        self.assertTrue(PairingMessage.objects.filter(pairing=self.pairing, sender=self.tutor).exists())
        self.pairing.status = PairingStatus.ENDED
        self.pairing.save(update_fields=["status"])
        response = self.client.post(url, {"body": "Should not send"}, follow=True)
        self.assertContains(response, "只能查看歷史訊息")
        self.assertEqual(PairingMessage.objects.filter(pairing=self.pairing).count(), 1)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "過往對話紀錄")
        self.assertContains(response, "查看紀錄 / View history")
        self.assertContains(response, url)
        response = self.client.get(url)
        self.assertContains(response, "明天見 / See you tomorrow")
        self.assertContains(response, "已結束 · 僅供查看")
        self.assertNotContains(response, reverse("accounts:matched_profile", args=[self.tutee.pk]))

    def test_messages_page_shows_counterparts_email_next_to_their_name(self):
        """Item 11: the messages page's counterpart name area shows their email."""
        self.tutee.email = "v2-tutee@example.com"
        self.tutee.save(update_fields=["email"])
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:pairing_messages", args=[self.pairing.pk]))
        self.assertContains(response, "（v2-tutee@example.com）")
        self.assertContains(response, '<small class="conversation-person-email">（v2-tutee@example.com）</small>', html=False)

        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, '<small class="conversation-person-email">（v2-tutee@example.com）</small>', html=False)

    def test_dashboard_shows_unread_badge_and_preview_then_clears_on_open(self):
        self.client.force_login(self.tutee)
        self.client.post(
            reverse("tutoring:pairing_messages", args=[self.pairing.pk]),
            {"body": "老師好，請問明天上課地點在哪裡？"},
        )
        message_url = reverse("tutoring:pairing_messages", args=[self.pairing.pk])

        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(response, "老師好，請問明天上課地點在哪裡？")
        self.assertContains(response, "私訊<small>Messages</small></b><em>1</em>", html=False)
        self.assertContains(response, '<b class="unread-badge">1</b>', html=False)

        self.client.get(message_url)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(response, 'unread-badge')

    def test_conversation_list_sorts_by_most_recent_message(self):
        other_tutee_roster = RosterEntry.objects.create(
            student_id="V2-TUTEE2", name_zh="V2學生二", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.ntnu_program,
        )
        other_tutee = User.objects.create_user(
            username="V2-TUTEE2", password="Password-2026", role=Role.TUTEE, roster_entry=other_tutee_roster,
        )
        other_pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=other_tutee)

        self.client.force_login(self.tutee)
        self.client.post(reverse("tutoring:pairing_messages", args=[self.pairing.pk]), {"body": "第一則訊息"})
        self.client.force_login(other_tutee)
        self.client.post(reverse("tutoring:pairing_messages", args=[other_pairing.pk]), {"body": "比較新的訊息"})

        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:dashboard"))
        content = response.content.decode()
        self.assertLess(content.index("比較新的訊息"), content.index("第一則訊息"))

    def test_unrelated_user_cannot_open_messages(self):
        outsider = User.objects.create_user(username="V2-OUT", password="Password-2026", role=Role.TUTEE)
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(reverse("tutoring:pairing_messages", args=[self.pairing.pk])).status_code, 404)

    def test_admin_class_overview_links_to_tutor_schedule(self):
        ClassSession.objects.create(
            pairing=self.pairing,
            class_date=timezone.localdate(),
            start_time=time(10, 0),
            duration=1,
            created_by=self.tutor,
        )
        admin = User.objects.create_superuser(username="CLASS-OVERVIEW-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:dashboard"))
        schedule_url = reverse("accounts:admin_tutor_schedule", args=[self.tutor.pk])
        self.assertContains(response, "老師名單")
        self.assertContains(response, schedule_url)
        self.assertNotContains(response, "Latest 100 classes")
        response = self.client.get(f"{schedule_url}?semester={self.semester.pk}")
        self.assertContains(response, "TUTOR SCHEDULE")
        self.assertContains(response, self.tutee.username)

    def test_non_admin_cannot_open_admin_tutor_schedule(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:admin_tutor_schedule", args=[self.tutor.pk]))
        self.assertEqual(response.status_code, 404)

    def test_admin_user_profile_aggregates_pairings_hours_and_reports(self):
        session = ClassSession.objects.create(
            pairing=self.pairing, class_date=timezone.localdate(), start_time=time(10, 0),
            duration=1, created_by=self.tutor,
        )
        ClassAlert.objects.create(
            session=session, reporter=self.tutor, subject=self.tutee, reason=ClassAlertReason.CANNOT_REACH,
        )
        # 2026-09-11(使用者要求):IncidentReport 不再綁定課程,行政檔案頁只依「本人送出過的回報」
        # 呈現,不再靠課程配對反查——因此這筆只會出現在 self.tutee(送出者)的頁面上。
        IncidentReport.objects.create(
            reporter=self.tutee, category=IncidentReportCategory.VENUE_ISSUE, content="教室有問題",
        )
        admin = User.objects.create_superuser(username="PROFILE-ADMIN", password="Admin-password-2026")
        HourAdjustment.objects.create(
            user=self.tutor, semester=self.semester, program=self.ntnu_program,
            hours=Decimal("2.5"), reason="舊紙本資料補登測試", created_by=admin,
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("accounts:admin_user_profile", args=[self.tutor.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.tutee.bilingual_name)
        self.assertContains(response, "舊紙本資料補登測試")
        self.assertContains(response, "+2.5 小時")

        response = self.client.get(reverse("accounts:admin_user_profile", args=[self.tutee.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.tutor.bilingual_name)
        self.assertContains(response, "場地問題 / Venue issue")

    def test_non_admin_cannot_open_admin_user_profile(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("accounts:admin_user_profile", args=[self.tutee.pk]))
        self.assertEqual(response.status_code, 404)

    def test_admin_export_defaults_to_xlsx_and_can_filter_by_program_semester_and_specific_user(self):
        session = ClassSession.objects.create(
            pairing=self.pairing,
            class_date=timezone.localdate(),
            start_time=time(11, 0), duration=1, created_by=self.tutor,
        )
        admin = User.objects.create_superuser(username="EXPORT-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(reverse("tutoring:export_excel"), {
            "program_id": self.ntnu_program.pk,
            "audience": "specific",
            "user_ids": [self.tutor.pk],
            "period_mode": "semester",
            "semester_id": self.semester.pk,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        workbook = openpyxl.load_workbook(BytesIO(response.content))
        rows = list(workbook.active.iter_rows(values_only=True))
        self.assertIn(str(session.class_date), rows[1])

    def test_admin_export_program_filter_excludes_same_tutors_other_program_classes(self):
        ntnu_session = ClassSession.objects.create(
            pairing=self.pairing,
            class_date=timezone.localdate(),
            start_time=time(11, 0), duration=1, created_by=self.tutor,
        )
        maryland = PartnerProgram.objects.get(code="MARYLAND")
        maryland_roster = RosterEntry.objects.create(
            student_id="EXPORT-MARYLAND", name_zh="馬里蘭學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE,
            identity_category=IdentityCategory.INTERNATIONAL, program=maryland,
        )
        maryland_tutee = User.objects.create_user(
            username="EXPORT-MARYLAND", password="Password-2026",
            role=Role.TUTEE, roster_entry=maryland_roster,
        )
        maryland_pairing = Pairing.objects.create(
            semester=self.semester, tutor=self.tutor, tutee=maryland_tutee,
        )
        ClassSession.objects.create(
            pairing=maryland_pairing, class_date=timezone.localdate(),
            start_time=time(12, 0), duration=1, created_by=self.tutor,
        )
        admin = User.objects.create_superuser(
            username="EXPORT-PROGRAM-ADMIN", password="Admin-password-2026"
        )
        self.client.force_login(admin)

        response = self.client.post(reverse("tutoring:export_excel"), {
            "program_id": self.ntnu_program.pk,
            "audience": "specific",
            "user_ids": [self.tutor.pk],
            "period_mode": "semester",
            "semester_id": self.semester.pk,
            "file_format": "xlsx",
        })

        self.assertEqual(response.status_code, 200)
        rows = list(openpyxl.load_workbook(BytesIO(response.content)).active.iter_rows(values_only=True))
        exported = " ".join(str(value) for row in rows for value in row if value is not None)
        self.assertIn(str(ntnu_session.class_date), exported)
        self.assertIn(self.tutee.username, exported)
        self.assertNotIn(maryland_tutee.username, exported)

    def test_admin_export_can_select_all_students_in_program(self):
        ClassSession.objects.create(
            pairing=self.pairing, class_date=timezone.localdate(),
            start_time=time(11, 0), duration=1, created_by=self.tutor,
        )
        admin = User.objects.create_superuser(
            username="EXPORT-TUTEES-ADMIN", password="Admin-password-2026"
        )
        self.client.force_login(admin)

        response = self.client.post(reverse("tutoring:export_excel"), {
            "program_id": self.ntnu_program.pk,
            "audience": "tutees",
            "period_mode": "semester",
            "semester_id": self.semester.pk,
            "file_format": "xlsx",
        })

        self.assertEqual(response.status_code, 200)
        rows = list(openpyxl.load_workbook(BytesIO(response.content)).active.iter_rows(values_only=True))
        self.assertEqual(rows[1][0], self.tutee.username)
        self.assertNotEqual(rows[1][0], self.tutor.username)

    def test_admin_export_rejects_specific_user_outside_selected_program(self):
        maryland = PartnerProgram.objects.get(code="MARYLAND")
        admin = User.objects.create_superuser(
            username="EXPORT-WRONG-PROGRAM-ADMIN", password="Admin-password-2026"
        )
        self.client.force_login(admin)

        response = self.client.post(reverse("tutoring:export_excel"), {
            "program_id": maryland.pk,
            "audience": "specific",
            "user_ids": [self.tutee.pk],
            "period_mode": "semester",
            "semester_id": self.semester.pk,
        })

        self.assertRedirects(response, f"{reverse('accounts:dashboard')}#export")

    def test_admin_export_can_produce_real_xlsx(self):
        session = ClassSession.objects.create(
            pairing=self.pairing,
            class_date=timezone.localdate(),
            start_time=time(11, 0), duration=1, created_by=self.tutor,
        )
        admin = User.objects.create_superuser(username="EXPORT-XLSX-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(reverse("tutoring:export_excel"), {
            "program_id": self.ntnu_program.pk,
            "audience": "specific",
            "user_ids": [self.tutor.pk],
            "period_mode": "semester",
            "semester_id": self.semester.pk,
            "file_format": "xlsx",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertTrue(response["Content-Disposition"].endswith('.xlsx"'))
        workbook = openpyxl.load_workbook(BytesIO(response.content))
        worksheet = workbook.active
        rows = list(worksheet.iter_rows(values_only=True))
        self.assertEqual(rows[0][0], "學號 Student ID")
        self.assertIn(str(session.class_date), rows[1])

    def test_admin_export_can_select_output_fields(self):
        session = ClassSession.objects.create(
            pairing=self.pairing,
            class_date=timezone.localdate(),
            start_time=time(11, 0), duration=1, created_by=self.tutor,
        )
        admin = User.objects.create_superuser(username="EXPORT-FIELDS-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)

        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dashboard, "選擇計畫")
        self.assertContains(dashboard, 'name="audience" value="tutors" checked', html=False)
        self.assertContains(dashboard, 'name="audience" value="tutees"', html=False)
        self.assertContains(dashboard, 'name="audience" value="specific"', html=False)
        self.assertContains(dashboard, "特定使用者")
        self.assertContains(dashboard, 'data-role="TUTOR"', html=False)
        self.assertContains(dashboard, 'data-role="TUTEE"', html=False)
        self.assertContains(dashboard, "選擇欄位")
        self.assertContains(dashboard, 'name="export_fields" value="date" checked', html=False)

        response = self.client.post(reverse("tutoring:export_excel"), {
            "program_id": self.ntnu_program.pk,
            "audience": "specific",
            "user_ids": [self.tutor.pk],
            "period_mode": "semester",
            "semester_id": self.semester.pk,
            "field_selection_present": "1",
            "export_fields": ["date", "hours"],
            "file_format": "xlsx",
        })
        self.assertEqual(response.status_code, 200)
        workbook = openpyxl.load_workbook(BytesIO(response.content))
        rows = list(workbook.active.iter_rows(values_only=True))
        self.assertEqual(rows[0], ("日期 Date", "時數 Hours"))
        self.assertEqual(rows[1], (str(session.class_date), "1.0"))

    def test_admin_export_includes_email_and_can_filter_by_registration(self):
        """匯出新增 Email 欄位與「全部/已註冊/未註冊」篩選:未註冊者來自名冊(無帳號、無 Email)。"""
        self.tutor.email = "tutor-export@example.com"
        self.tutor.save(update_fields=["email"])
        RosterEntry.objects.create(
            student_id="EXPORT-UNREG-TUTOR", name_zh="未註冊老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        admin = User.objects.create_superuser(username="EXPORT-REG-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dashboard, 'name="registration" value="unregistered"', html=False)
        self.assertContains(dashboard, 'name="export_fields" value="email" checked', html=False)
        self.assertContains(dashboard, 'name="roster_entry_ids"', html=False)

        def export(registration, **extra):
            response = self.client.post(reverse("tutoring:export_excel"), {
                "program_id": self.ntnu_program.pk, "audience": "tutors", "registration": registration,
                "period_mode": "semester", "semester_id": self.semester.pk,
                "field_selection_present": "1", "export_fields": ["student_id", "email", "status"],
                "file_format": "xlsx", **extra,
            })
            self.assertEqual(response.status_code, 200)
            return list(openpyxl.load_workbook(BytesIO(response.content)).active.iter_rows(values_only=True))

        registered = export("registered")
        self.assertEqual(registered[0], ("學號 Student ID", "Email", "狀態 Status"))
        self.assertIn(self.tutor.username, [row[0] for row in registered])
        self.assertIn("tutor-export@example.com", [row[1] for row in registered])
        self.assertNotIn("EXPORT-UNREG-TUTOR", [row[0] for row in registered])

        unregistered = export("unregistered")
        unregistered_by_id = {row[0]: row for row in unregistered[1:]}
        self.assertIn("EXPORT-UNREG-TUTOR", unregistered_by_id)
        self.assertEqual(unregistered_by_id["EXPORT-UNREG-TUTOR"][1:], (None, "尚未註冊 / Not registered"))
        self.assertNotIn("tutor-export@example.com", [row[1] for row in unregistered[1:]])

        everyone = [row[0] for row in export("all")[1:]]
        self.assertIn(self.tutor.username, everyone)
        self.assertIn("EXPORT-UNREG-TUTOR", everyone)

        entry = RosterEntry.objects.get(student_id="EXPORT-UNREG-TUTOR")
        specific = export("unregistered", audience="specific", roster_entry_ids=[entry.pk])
        self.assertEqual([row[0] for row in specific[1:]], ["EXPORT-UNREG-TUTOR"])

    def test_admin_export_collapses_to_one_row_per_person_without_session_fields(self):
        """沒勾任何課程欄位(日期/時間/時數/對方學號/輔導對象/狀態)時,同一人同一學期只出一列;
        有勾課程欄位則維持一堂課一列。"""
        for offset in range(3):
            ClassSession.objects.create(
                pairing=self.pairing, class_date=timezone.localdate() - timedelta(days=offset),
                start_time=time(11, 0), duration=1, created_by=self.tutor,
            )
        admin = User.objects.create_superuser(username="EXPORT-COMPACT-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)

        def export(fields):
            response = self.client.post(reverse("tutoring:export_excel"), {
                "program_id": self.ntnu_program.pk, "audience": "specific", "user_ids": [self.tutor.pk],
                "period_mode": "semester", "semester_id": self.semester.pk,
                "field_selection_present": "1", "export_fields": fields, "file_format": "xlsx",
            })
            return list(openpyxl.load_workbook(BytesIO(response.content)).active.iter_rows(values_only=True))[1:]

        compact = export(["student_id", "name_zh", "email", "role", "semester"])
        self.assertEqual(len(compact), 1)
        self.assertEqual(compact[0][0], self.tutor.username)
        self.assertEqual(len(export(["student_id", "semester", "hours"])), 3)
        self.assertEqual(len(export(["student_id", "date"])), 3)

    def test_admin_export_requires_at_least_one_selected_field(self):
        admin = User.objects.create_superuser(username="EXPORT-NO-FIELDS-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(reverse("tutoring:export_excel"), {
            "program_id": self.ntnu_program.pk,
            "audience": "tutors",
            "period_mode": "semester",
            "semester_id": self.semester.pk,
            "field_selection_present": "1",
            "file_format": "xlsx",
        })
        self.assertRedirects(response, f"{reverse('accounts:dashboard')}#export")

    def test_admin_export_can_produce_csv(self):
        session = ClassSession.objects.create(
            pairing=self.pairing,
            class_date=timezone.localdate(),
            start_time=time(11, 0), duration=1, created_by=self.tutor,
        )
        admin = User.objects.create_superuser(username="EXPORT-CSV-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(reverse("tutoring:export_excel"), {
            "program_id": self.ntnu_program.pk,
            "audience": "specific",
            "user_ids": [self.tutor.pk],
            "period_mode": "semester",
            "semester_id": self.semester.pk,
            "file_format": "csv",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertTrue(response["Content-Disposition"].endswith('.csv"'))
        decoded = response.content.decode("utf-8-sig")
        self.assertIn("學號 Student ID", decoded)
        self.assertIn(str(session.class_date), decoded)

    def test_admin_export_can_produce_pdf(self):
        ClassSession.objects.create(
            pairing=self.pairing,
            class_date=timezone.localdate(),
            start_time=time(11, 0), duration=1, created_by=self.tutor,
        )
        admin = User.objects.create_superuser(username="EXPORT-PDF-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(reverse("tutoring:export_excel"), {
            "program_id": self.ntnu_program.pk,
            "audience": "specific",
            "user_ids": [self.tutor.pk],
            "period_mode": "semester",
            "semester_id": self.semester.pk,
            "file_format": "pdf",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response["Content-Disposition"].endswith('.pdf"'))
        self.assertTrue(response.content.startswith(b"%PDF"))
        from pypdf import PdfReader
        from pypdf.constants import UserAccessPermissions
        reader = PdfReader(BytesIO(response.content))
        self.assertGreaterEqual(len(reader.pages), 1)
        # Item 3: exported administrative reports get the same copy/extraction restriction
        # as certificates — see test_certificate_pdf_restricts_copy_but_allows_printing.
        self.assertTrue(reader.is_encrypted)
        permissions = reader.user_access_permissions
        self.assertTrue(permissions & UserAccessPermissions.PRINT)
        self.assertFalse(permissions & UserAccessPermissions.EXTRACT)

    def test_admin_export_rejects_reversed_date_range(self):
        admin = User.objects.create_superuser(username="EXPORT-RANGE-ADMIN", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(reverse("tutoring:export_excel"), {
            "program_id": self.ntnu_program.pk, "audience": "tutors", "period_mode": "range",
            "starts_on": "2026-08-01", "ends_on": "2026-07-01",
        })
        self.assertRedirects(response, f"{reverse('accounts:dashboard')}#export")

    def test_archived_past_semester_remains_downloadable(self):
        today = timezone.localdate()
        past = Semester.objects.create(
            name_zh="過去學期", name_en="Past semester",
            starts_on=today - timedelta(days=100), ends_on=today - timedelta(days=20),
            is_active=False,
        )
        form = HoursDownloadForm()
        self.assertIn(past, list(form.fields["semester"].queryset))

    def test_semester_makeup_and_download_deadlines(self):
        self.assertEqual(self.semester.makeup_deadline_at.date(), self.semester.ends_on + timedelta(days=1))
        self.assertEqual(self.semester.hours_download_at.date(), self.semester.ends_on + timedelta(days=3))

    def test_tutor_certificate_is_summary_page_plus_detail_pages_and_form_has_no_version(self):
        from pypdf import PdfReader

        form = HoursDownloadForm(user=self.tutor)
        self.assertNotIn("version", form.fields)
        self.assertIn("detail_fields", form.fields)
        today = timezone.localdate()
        data = {
            "user": self.tutor, "starts_on": today - timedelta(days=30), "ends_on": today,
            "sections": [], "total": 0, "generated_at": timezone.now(),
        }
        combined = build_hours_pdf(data, version="combined", program=self.ntnu_program)
        reader = PdfReader(BytesIO(combined))
        self.assertEqual(len(reader.pages), 2)
        self.assertNotIn("輔導時數明細", "".join(reader.pages[0].extract_text().split()))
        self.assertIn("輔導時數明細", "".join(reader.pages[1].extract_text().split()))
        self.assertIn("2頁", "".join(reader.pages[1].extract_text().split()))

    def test_tutor_must_pick_at_least_one_detail_field_and_choice_controls_columns(self):
        from pypdf import PdfReader

        today = timezone.localdate()
        base = {"mode": "range", "starts_on": today - timedelta(days=200), "ends_on": today - timedelta(days=190), "language": "en"}
        form = HoursDownloadForm(base, user=self.tutor)
        self.assertFalse(form.is_valid())
        self.assertIn("detail_fields", form.errors)
        data = {
            "user": self.tutor, "starts_on": today - timedelta(days=30), "ends_on": today,
            "sections": [], "total": 0, "generated_at": timezone.now(),
        }
        content = build_hours_pdf(data, version="combined", detail_fields=["date", "hours"], program=self.ntnu_program, language="en")
        text = PdfReader(BytesIO(content)).pages[1].extract_text()
        self.assertIn("Date", text)
        self.assertIn("Hours", text)
        self.assertNotIn("Nationality", text)

    def test_summary_and_detailed_certificate_use_pdf_template(self):
        from pypdf import PdfReader

        today = timezone.localdate()
        data = {
            "user": self.tutor, "starts_on": today - timedelta(days=30), "ends_on": today,
            "sections": [], "total": 0, "generated_at": timezone.now(),
        }
        summary = build_hours_pdf(data, version="summary", program=self.ntnu_program)
        detailed = build_hours_pdf(data, version="detailed", detail_fields=["date", "hours"], program=self.ntnu_program)
        self.assertTrue(summary.startswith(b"%PDF"))
        self.assertTrue(detailed.startswith(b"%PDF"))
        self.assertEqual(len(PdfReader(BytesIO(summary)).pages), 1)
        self.assertIn("實習證明", "".join(PdfReader(BytesIO(summary)).pages[0].extract_text().split()))


class PartnerProgramCertificateTests(TestCase):
    def setUp(self):
        today = timezone.localdate()
        self.semester = Semester.objects.create(
            name_zh="方案測試學期", name_en="Program test semester",
            starts_on=today - timedelta(days=20), ends_on=today - timedelta(days=10),
            is_active=False,
        )
        self.ntnu_program = PartnerProgram.objects.get(code="NTNU")
        self.maryland_program = PartnerProgram.objects.get(code="MARYLAND")
        tutor_roster = RosterEntry.objects.create(
            student_id="PP-TUTOR", name_zh="方案老師", role=Role.TUTOR,
            education_level=EducationLevel.MASTER, identity_category=IdentityCategory.LOCAL,
        )
        tutee_roster = RosterEntry.objects.create(
            student_id="PP-TUTEE", name_zh="方案學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.ntnu_program,
        )
        self.tutor = User.objects.create_user(
            username="PP-TUTOR", password="Password-2026", role=Role.TUTOR, roster_entry=tutor_roster
        )
        self.tutee = User.objects.create_user(
            username="PP-TUTEE", password="Password-2026", role=Role.TUTEE, roster_entry=tutee_roster
        )
        self.pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=self.tutee)
        ClassSession.objects.create(
            pairing=self.pairing, class_date=today - timedelta(days=15),
            start_time=time(10), duration=1, created_by=self.tutor,
        )

    def test_semester_of_another_program_cannot_unlock_hours_download(self):
        """2026-12-26(正式站發現的漏洞):師大老師選了「已開放的馬里蘭學期」,用那個學期的日期範圍
        算出師大學期還沒開放的時數。學期須屬於老師自己的計畫(或共用學期),範圍檢查也只看該計畫的學期。"""
        today = timezone.localdate()
        # setUp 的學期已有配對不能刪;把它移到很久以前,不與下面的日期範圍重疊。
        self.semester.starts_on, self.semester.ends_on = today - timedelta(days=900), today - timedelta(days=800)
        self.semester.save()
        ntnu_open = Semester.objects.create(
            name_zh="師大未開放", name_en="NTNU not open", program=self.ntnu_program,
            starts_on=today - timedelta(days=60), ends_on=today + timedelta(days=30), is_active=True,
        )
        maryland_open = Semester.objects.create(
            name_zh="馬里蘭已開放", name_en="Maryland open", program=self.maryland_program,
            starts_on=today - timedelta(days=60), ends_on=today - timedelta(days=10), is_active=False,
        )
        self.assertFalse(ntnu_open.is_hours_downloadable)
        self.assertTrue(maryland_open.is_hours_downloadable)

        def form(**data):
            return HoursDownloadForm({"language": "zh", "version": "summary", "detail_fields": ["date", "nationality", "level", "hours"], **data}, user=self.tutor)

        bad = form(mode="semester", semester=maryland_open.pk)
        self.assertFalse(bad.is_valid())
        self.assertIn("semester", bad.errors)
        rng = {"mode": "range", "starts_on": maryland_open.starts_on, "ends_on": maryland_open.ends_on}
        self.assertFalse(form(**rng).is_valid())

    def test_certificate_open_date_overrides_default_opening(self):
        today = timezone.localdate()
        semester = Semester.objects.create(
            name_zh="指定開放日", name_en="Custom open", program=self.ntnu_program,
            starts_on=today - timedelta(days=60), ends_on=today - timedelta(days=30), is_active=False,
        )
        self.assertTrue(semester.is_hours_downloadable)
        semester.hours_download_opens_at = timezone.now() + timedelta(hours=1)
        self.assertFalse(semester.is_hours_downloadable)
        semester.hours_download_opens_at = timezone.now() - timedelta(minutes=1)
        self.assertTrue(semester.is_hours_downloadable)

    def test_admin_can_set_certificate_open_dates(self):
        admin = User.objects.create_superuser(username="PP-OPEN-ADMIN", password="Admin-password-2026")
        today = timezone.localdate()
        semester = Semester.objects.create(
            name_zh="開放日設定", name_en="Open date", program=self.ntnu_program,
            starts_on=today - timedelta(days=60), ends_on=today + timedelta(days=30), is_active=True,
        )
        url = reverse("tutoring:save_certificate_open_dates")
        self.client.force_login(self.tutor)
        self.assertEqual(self.client.post(url, {f"open_on_{semester.pk}": "2027-01-11T09:30"}).status_code, 404)
        self.client.force_login(admin)
        self.client.post(url, {f"open_on_{semester.pk}": "2027-01-11T09:30"})
        semester.refresh_from_db()
        self.assertEqual(
            timezone.localtime(semester.hours_download_opens_at).strftime("%Y-%m-%d %H:%M"), "2027-01-11 09:30"
        )
        self.client.post(url, {f"open_on_{semester.pk}": ""})
        semester.refresh_from_db()
        self.assertIsNone(semester.hours_download_opens_at)

    def test_ntnu_tutee_can_now_download_hours(self):
        self.assertTrue(user_has_hour_records(self.tutee))

    def test_certificate_pdf_restricts_copy_but_allows_printing(self):
        """Item 3: best-effort "no copy/extraction" PDF permission. No open password is
        set (extract_text() below succeeds without ever calling reader.decrypt()), and
        printing stays allowed — only text/graphics extraction is denied."""
        from pypdf import PdfReader
        from pypdf.constants import UserAccessPermissions

        data = {
            "user": self.tutor, "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
            "sections": [], "total": 2, "generated_at": timezone.now(),
        }
        content = build_hours_pdf(data, version="summary", program=self.ntnu_program)
        reader = PdfReader(BytesIO(content))
        self.assertTrue(reader.is_encrypted)
        self.assertTrue(reader.pages[0].extract_text().strip())
        permissions = reader.user_access_permissions
        self.assertTrue(permissions & UserAccessPermissions.PRINT)
        self.assertTrue(permissions & UserAccessPermissions.PRINT_TO_REPRESENTATION)
        self.assertFalse(permissions & UserAccessPermissions.EXTRACT)
        self.assertFalse(permissions & UserAccessPermissions.MODIFY)

    def test_tutor_available_programs_only_lists_programs_actually_tutored(self):
        codes = {program.code for program in tutor_available_programs(self.tutor)}
        self.assertEqual(codes, {"NTNU"})

        maryland_tutee_roster = RosterEntry.objects.create(
            student_id="PP-TUTEE-MD", name_zh="方案馬里蘭學生", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.maryland_program,
        )
        maryland_tutee = User.objects.create_user(
            username="PP-TUTEE-MD", password="Password-2026", role=Role.TUTEE, roster_entry=maryland_tutee_roster
        )
        maryland_pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=maryland_tutee)
        ClassSession.objects.create(
            pairing=maryland_pairing, class_date=timezone.localdate() - timedelta(days=15),
            start_time=time(14), duration=1, created_by=self.tutor,
        )
        codes = {program.code for program in tutor_available_programs(self.tutor)}
        self.assertEqual(codes, {"NTNU", "MARYLAND"})

    def test_program_selector_is_tutor_only_and_uses_practicum_label(self):
        tutor_form = HoursDownloadForm(user=self.tutor)
        self.assertEqual(tutor_form.fields["program"].label, "實習計劃 / Practicum program")
        self.assertNotIn("program", HoursDownloadForm(user=self.tutee).fields)

    def test_certificate_language_uses_select_menu(self):
        field = HoursDownloadForm(user=self.tutor).fields["language"]
        self.assertEqual(field.widget.__class__.__name__, "Select")
        self.assertEqual(list(field.choices), [("zh", "中文版 / Chinese"), ("en", "英文版 / English")])

    def test_download_hours_get_returns_to_hours_panel_after_login(self):
        self.client.force_login(self.tutor)
        response = self.client.get(reverse("tutoring:download_hours"))
        self.assertRedirects(response, f"{reverse('accounts:dashboard')}#hours")

    def test_tutor_program_is_locked_to_own_program(self):
        """2026-12-26:師大外籍生老師與馬里蘭老師不重疊,實習計劃固定為老師自己的計畫;
        送來的 program 一律忽略(disabled field),不給老師自選。"""
        today = timezone.localdate()
        form = HoursDownloadForm(user=self.tutor)
        self.assertEqual(list(form.fields["program"].queryset), [self.ntnu_program])
        self.assertTrue(form.fields["program"].disabled)
        bound = HoursDownloadForm(
            {"mode": "range", "starts_on": today - timedelta(days=10), "ends_on": today,
             "version": "summary", "detail_fields": ["date", "nationality", "level", "hours"], "language": "zh", "program": self.maryland_program.pk},
            user=self.tutor,
        )
        self.assertTrue(bound.is_valid(), bound.errors)
        self.assertEqual(bound.cleaned_data["program"], self.ntnu_program)

    def test_tutor_can_download_ntnu_certificate_via_dropdown(self):
        self.client.force_login(self.tutor)
        today = timezone.localdate()
        response = self.client.post(
            reverse("tutoring:download_hours"),
            {
                "mode": "range", "starts_on": today - timedelta(days=10), "ends_on": today,
                "version": "summary", "detail_fields": ["date", "nationality", "level", "hours"], "program": self.ntnu_program.pk, "language": "zh",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("attachment", response["Content-Disposition"])

    def test_tutor_can_preview_certificate_inline_without_forcing_download(self):
        self.client.force_login(self.tutor)
        today = timezone.localdate()
        response = self.client.post(
            reverse("tutoring:download_hours"),
            {
                "mode": "range", "starts_on": today - timedelta(days=10), "ends_on": today,
                "version": "summary", "detail_fields": ["date", "nationality", "level", "hours"], "program": self.ntnu_program.pk, "intent": "preview", "language": "zh",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("inline", response["Content-Disposition"])
        log = AuditLog.objects.get(event_type="HOURS_PDF_PREVIEWED")
        self.assertEqual(log.actor, self.tutor)

    def test_ntnu_tutee_downloads_tutee_specific_template(self):
        from pypdf import PdfReader

        self.client.force_login(self.tutee)
        today = timezone.localdate()
        response = self.client.post(
            reverse("tutoring:download_hours"),
            {
                "mode": "range", "starts_on": today - timedelta(days=10), "ends_on": today,
                "version": "summary", "detail_fields": ["date", "nationality", "level", "hours"], "language": "zh",
            },
        )
        self.assertEqual(response.status_code, 200)
        text = PdfReader(BytesIO(response.content)).pages[0].extract_text()
        compact = "".join(text.split())
        self.assertIn("完成華語學習", compact)
        self.assertIn("華語學習證明", compact)

    def test_tutee_certificate_is_summary_only_even_if_detailed_is_posted(self):
        """2026-12-24(使用者要求):學生不用詳細版,表單不提供版本選項,伺服器也忽略送來的 detailed。"""
        from pypdf import PdfReader

        form = HoursDownloadForm(user=self.tutee)
        self.assertNotIn("version", form.fields)
        self.assertNotIn("detail_fields", form.fields)
        self.client.force_login(self.tutee)
        today = timezone.localdate()
        response = self.client.post(
            reverse("tutoring:download_hours"),
            {
                "mode": "range", "starts_on": today - timedelta(days=10), "ends_on": today,
                "version": "detailed", "detail_fields": ["date", "hours"], "language": "zh",
            },
        )
        self.assertEqual(response.status_code, 200)
        compact = "".join(PdfReader(BytesIO(response.content)).pages[0].extract_text().split())
        self.assertNotIn("輔導時數明細", compact)
        self.assertIn("特此證明", compact)
        dashboard = self.client.get(reverse("accounts:dashboard"))
        self.assertNotContains(dashboard, "選擇證明版本")

    def test_ntnu_tutor_same_month_period_is_not_repeated(self):
        from pypdf import PdfReader

        data = {
            "user": self.tutor,
            "starts_on": date(2026, 7, 1),
            "ends_on": date(2026, 7, 31),
            "sections": [],
            "total": 0,
            "generated_at": timezone.now(),
        }
        content = build_hours_pdf(data, version="summary", program=self.ntnu_program)
        extracted = PdfReader(BytesIO(content)).pages[0].extract_text()
        compact_text = extracted.replace(" ", "")
        self.assertIn("民國115年7月", compact_text)
        self.assertNotIn("7月-7月", compact_text)
        self.assertIn("本系碩士班學生\nPP-TUTOR\n(學號：PP-TUTOR)\n", compact_text)
        self.assertNotIn("學號：PP-TUTOR\n）", compact_text)

    def test_maryland_tutor_detailed_table_has_exchange_label_and_no_level_column(self):
        """2026-12-24(使用者要求):馬里蘭老師詳細版標題為「語言交換時數明細」,且不列「學生程度」。"""
        from pypdf import PdfReader

        data = {
            "user": self.tutor, "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
            "sections": [], "total": 0, "generated_at": timezone.now(),
        }
        content = build_hours_pdf(
            data, version="detailed", detail_fields=("date", "nationality", "level", "hours"),
            program=self.maryland_program, language="zh",
        )
        text = "".join(PdfReader(BytesIO(content)).pages[0].extract_text().split())
        self.assertIn("語言交換時數明細", text)
        self.assertNotIn("輔導時數明細", text)
        self.assertNotIn("學生程度", text)
        self.assertIn("學生國籍", text)
        ntnu = build_hours_pdf(
            data, version="detailed", detail_fields=("date", "nationality", "level", "hours"),
            program=self.ntnu_program, language="zh",
        )
        ntnu_text = "".join(PdfReader(BytesIO(ntnu)).pages[0].extract_text().split())
        self.assertIn("輔導時數明細", ntnu_text)
        self.assertIn("學生程度", ntnu_text)

    def test_tutor_can_download_maryland_certificate_now_that_template_is_shared(self):
        from pypdf import PdfReader

        md_tutor_roster = RosterEntry.objects.create(
            student_id="PP-TUTOR-MD", name_zh="方案馬里蘭老師", role=Role.TUTOR,
            education_level=EducationLevel.BACHELOR, identity_category=IdentityCategory.LOCAL,
            program=self.maryland_program,
        )
        md_tutor = User.objects.create_user(
            username="PP-TUTOR-MD", password="Password-2026", role=Role.TUTOR, roster_entry=md_tutor_roster
        )
        maryland_tutee_roster = RosterEntry.objects.create(
            student_id="PP-TUTEE-MD2", name_zh="方案馬里蘭學生二", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.maryland_program,
        )
        maryland_tutee = User.objects.create_user(
            username="PP-TUTEE-MD2", password="Password-2026", role=Role.TUTEE, roster_entry=maryland_tutee_roster
        )
        maryland_pairing = Pairing.objects.create(semester=self.semester, tutor=md_tutor, tutee=maryland_tutee)
        ClassSession.objects.create(
            pairing=maryland_pairing, class_date=timezone.localdate() - timedelta(days=15),
            start_time=time(14), duration=1, created_by=md_tutor,
        )
        self.client.force_login(md_tutor)
        today = timezone.localdate()
        response = self.client.post(
            reverse("tutoring:download_hours"),
            {
                "mode": "range", "starts_on": today - timedelta(days=10), "ends_on": today,
                "version": "summary", "detail_fields": ["date", "nationality", "level", "hours"], "program": self.maryland_program.pk, "language": "zh",
            },
        )
        self.assertEqual(response.status_code, 200)
        text = "".join(PdfReader(BytesIO(response.content)).pages[0].extract_text().split())
        self.assertIn("語言交換服務證明", text)

    def _make_verified_session(self, pairing, other_party, class_date):
        session = ClassSession.objects.create(
            pairing=pairing, class_date=class_date, start_time=time(10), duration=1, created_by=self.tutor,
        )
        signed_at = self.aware_datetime(class_date, time(10, 5))
        for participant in (self.tutor, other_party):
            Attendance.objects.create(session=session, participant=participant, signed_at=signed_at)
        for author in (self.tutor, other_party):
            ClassRecord.objects.create(
                session=session, author=author, location="測試教室", topic="會話練習",
                content="練習內容", reflection="回饋內容",
            )
        for reviewer, subject in ((self.tutor, other_party), (other_party, self.tutor)):
            ClassConfirmation.objects.create(
                session=session, reviewer=reviewer, subject=subject,
                attendance_confirmed=True, record_confirmed=True, status=ConfirmationStatus.CONFIRMED,
            )
        # 2026-09-10: mutual confirmation alone no longer makes a class valid — it also
        # needs an approved ClassReview, so this "verified session" test helper creates
        # one directly (bypassing the confirm_counterpart()-driven WAITING/PENDING flow,
        # since these callers just want a finished, already-approved class).
        ClassReview.objects.create(session=session, status=ClassReviewStatus.APPROVED)
        return session

    def aware_datetime(self, day, clock):
        return timezone.make_aware(datetime.combine(day, clock), timezone.get_current_timezone())

    def test_download_hours_only_counts_selected_programs_sessions(self):
        maryland_tutee_roster = RosterEntry.objects.create(
            student_id="PP-TUTEE-MD3", name_zh="方案馬里蘭學生三", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.maryland_program,
        )
        maryland_tutee = User.objects.create_user(
            username="PP-TUTEE-MD3", password="Password-2026", role=Role.TUTEE, roster_entry=maryland_tutee_roster
        )
        maryland_pairing = Pairing.objects.create(semester=self.semester, tutor=self.tutor, tutee=maryland_tutee)
        past_date = timezone.localdate() - timedelta(days=12)
        self._make_verified_session(self.pairing, self.tutee, past_date)
        self._make_verified_session(maryland_pairing, maryland_tutee, past_date)

        self.client.force_login(self.tutor)
        today = timezone.localdate()
        response = self.client.post(
            reverse("tutoring:download_hours"),
            {
                "mode": "range", "starts_on": today - timedelta(days=20), "ends_on": today,
                "version": "summary", "detail_fields": ["date", "nationality", "level", "hours"], "program": self.ntnu_program.pk, "language": "zh",
            },
        )
        self.assertEqual(response.status_code, 200)
        from pypdf import PdfReader
        text = PdfReader(BytesIO(response.content)).pages[0].extract_text()
        self.assertIn("總計授課1小時", text)

    def test_hour_adjustment_rejects_non_positive_hours_and_wrong_role(self):
        admin = User.objects.create_superuser(username="ADJ-ADMIN", password="Admin-password-2026")
        adjustment = HourAdjustment(
            user=self.tutor, semester=self.semester, program=self.ntnu_program,
            hours=Decimal("0"), reason="測試", created_by=admin,
        )
        with self.assertRaises(ValidationError):
            adjustment.full_clean()

        admin_as_subject = HourAdjustment(
            user=admin, semester=self.semester, program=self.ntnu_program,
            hours=Decimal("1"), reason="測試", created_by=admin,
        )
        with self.assertRaises(ValidationError):
            admin_as_subject.full_clean()

    def test_hour_adjustment_raises_certificate_total_only_for_matching_program_and_semester(self):
        admin = User.objects.create_superuser(username="ADJ-ADMIN2", password="Admin-password-2026")
        past_date = timezone.localdate() - timedelta(days=12)
        self._make_verified_session(self.pairing, self.tutee, past_date)
        HourAdjustment.objects.create(
            user=self.tutor, semester=self.semester, program=self.ntnu_program,
            hours=Decimal("2.5"), reason="舊紙本資料補登", created_by=admin,
        )
        HourAdjustment.objects.create(
            user=self.tutor, semester=self.semester, program=self.maryland_program,
            hours=Decimal("9"), reason="不同計畫，不應被算入", created_by=admin,
        )

        self.client.force_login(self.tutor)
        today = timezone.localdate()
        response = self.client.post(
            reverse("tutoring:download_hours"),
            {
                "mode": "range", "starts_on": today - timedelta(days=20), "ends_on": today,
                "version": "summary", "detail_fields": ["date", "nationality", "level", "hours"], "program": self.ntnu_program.pk, "language": "zh",
            },
        )
        self.assertEqual(response.status_code, 200)
        from pypdf import PdfReader
        text = PdfReader(BytesIO(response.content)).pages[0].extract_text()
        self.assertIn("總計授課3.5小時", text)

    def test_tutor_available_programs_includes_adjustment_only_program(self):
        admin = User.objects.create_superuser(username="ADJ-ADMIN3", password="Admin-password-2026")
        self.assertNotIn("MARYLAND", {program.code for program in tutor_available_programs(self.tutor)})
        HourAdjustment.objects.create(
            user=self.tutor, semester=self.semester, program=self.maryland_program,
            hours=Decimal("4"), reason="舊紙本資料，無資料庫課程紀錄", created_by=admin,
        )
        self.assertIn("MARYLAND", {program.code for program in tutor_available_programs(self.tutor)})

    def test_admin_creating_hour_adjustment_writes_audit_log(self):
        admin = User.objects.create_superuser(username="ADJ-ADMIN4", password="Admin-password-2026")
        self.client.force_login(admin)
        response = self.client.post(
            reverse("admin:tutoring_houradjustment_add"),
            {
                "user": self.tutor.pk, "semester": self.semester.pk, "program": self.ntnu_program.pk,
                "hours": "2.0", "reason": "舊紙本資料補登",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(HourAdjustment.objects.filter(user=self.tutor).count(), 1)
        adjustment = HourAdjustment.objects.get(user=self.tutor)
        self.assertEqual(adjustment.created_by, admin)
        self.assertTrue(
            AuditLog.objects.filter(event_type="HOUR_ADJUSTMENT_CREATED", target_user=self.tutor).exists()
        )

    def test_certificate_language_field_controls_filename_and_audit_log(self):
        self.client.force_login(self.tutor)
        today = timezone.localdate()
        response = self.client.post(
            reverse("tutoring:download_hours"),
            {
                "mode": "range", "starts_on": today - timedelta(days=10), "ends_on": today,
                "version": "summary", "detail_fields": ["date", "nationality", "level", "hours"], "program": self.ntnu_program.pk, "language": "en",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"-en-{today}.pdf", response["Content-Disposition"])
        log = AuditLog.objects.get(event_type="HOURS_PDF_DOWNLOADED", target_user=self.tutor)
        self.assertEqual(log.metadata["language"], "en")

    def test_english_certificate_uses_only_english_text_and_gregorian_date(self):
        from pypdf import PdfReader

        data = {
            "user": self.tutor, "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
            "sections": [], "total": 2, "generated_at": timezone.now(),
        }
        content = build_hours_pdf(data, version="summary", program=self.ntnu_program, language="en")
        text = PdfReader(BytesIO(content)).pages[0].extract_text()
        # 標題以單字為單位拉開,抽出的文字每字一行,比對前先正規化空白。
        self.assertIn("Certificate of Mandarin Tutoring Practicum", " ".join(text.split()))
        self.assertNotIn("實習證明", text)
        self.assertNotIn("民國", text)

    def test_certificate_issue_date_uses_taiwan_local_date(self):
        from pypdf import PdfReader

        data = {
            "user": self.tutor, "starts_on": date(2026, 7, 1), "ends_on": date(2026, 8, 31),
            "sections": [], "total": 2,
            # 16:30 UTC is already the following calendar day in Taiwan.
            "generated_at": datetime.fromisoformat("2026-08-10T16:30:00+00:00"),
        }
        content = build_hours_pdf(data, version="summary", program=self.ntnu_program, language="zh")
        compact_text = PdfReader(BytesIO(content)).pages[0].extract_text().replace(" ", "").replace("\n", "")
        self.assertIn("中華民國115年8月11日", compact_text)

    def test_detailed_certificate_reserves_footer_after_six_rows(self):
        from pypdf import PdfReader

        session = ClassSession.objects.filter(pairing=self.pairing).first()
        detail_row = {
            "session": session,
            "counterpart": self.tutee,
            "topic": "會話練習",
            "student_nationality": "美國 / United States",
            "student_level": "TOCFL B1",
        }
        data = {
            "user": self.tutor, "starts_on": date(2026, 7, 1), "ends_on": date(2026, 8, 31),
            "sections": [{"semester": self.semester, "rows": [detail_row] * 7, "subtotal": 7}],
            "total": 7, "generated_at": timezone.now(),
        }
        content = build_hours_pdf(
            data, version="detailed", detail_fields=("date", "nationality", "level", "hours"),
            program=self.ntnu_program, language="zh",
        )
        self.assertEqual(len(PdfReader(BytesIO(content)).pages), 2)

    def test_private_certificate_assets_are_embedded_when_provisioned(self):
        from pypdf import PdfReader

        data = {
            "user": self.tutor, "starts_on": date(2026, 7, 1), "ends_on": date(2026, 8, 31),
            "sections": [], "total": 2, "generated_at": timezone.now(),
        }
        content = build_hours_pdf(data, version="summary", program=self.ntnu_program, language="zh")
        reader = PdfReader(BytesIO(content))
        page = reader.pages[0]
        font_names = {str(font.get_object().get("/BaseFont")) for font in page["/Resources"]["/Font"].values()}
        private_font_dir = Path(settings.BASE_DIR) / "assets/fonts"
        if (private_font_dir / "DFLiSongStd-W3.ttf").exists():
            self.assertTrue(any("DFLiSongStd-W3" in name for name in font_names))
        if (private_font_dir / "Helvetica Neue Condensed Bold.ttf").exists():
            self.assertTrue(any("HelveticaNeue-CondensedBold" in name for name in font_names))
        stamp_path = Path(settings.BASE_DIR) / "assets/certificates/CSL stamp.png"
        if stamp_path.exists():
            template_reader = PdfReader(
                Path(settings.BASE_DIR) / "tutoring/resources/certificate_templates/csl_template.pdf"
            )
            self.assertEqual(len(page.images), len(template_reader.pages[0].images) + 1)

    def test_certificate_shows_bilingual_name_when_both_names_present_in_both_languages(self):
        """Regression test: <b>陳安然</b> alone (no explicit font) renders blank inside an
        English-default Paragraph, because ReportLab resolves <b> through the paragraph's
        registered font family, and CertificateSerif's bold face has no CJK glyphs."""
        from pypdf import PdfReader

        self.tutor.name_zh = "陳安然"
        self.tutor.name_en = "Jamie Chen"
        self.tutor.save()
        data = {
            "user": self.tutor, "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
            "sections": [], "total": 2, "generated_at": timezone.now(),
        }
        for language in ("zh", "en"):
            content = build_hours_pdf(data, version="summary", program=self.ntnu_program, language=language)
            text = PdfReader(BytesIO(content)).pages[0].extract_text()
            # 師大老師版中文摘要的姓名行是逐字等距排列,抽出的文字會多出空白,比對前先去掉空白。
            compact = "".join(text.split())
            self.assertIn("陳安然", compact)
            self.assertIn("JamieChen", compact)

    def test_all_certificate_variants_put_opening_name_and_body_on_separate_lines(self):
        """Summary/detail and Chinese/English certificates share the same three-part lead:
        opening line, name plus student ID line, then the remaining certificate body."""
        from pypdf import PdfReader

        self.tutor.name_zh, self.tutor.name_en = "王小華", "Alex Wang"
        self.tutor.save()
        self.tutee.name_zh, self.tutee.name_en = "林安娜", "Anna Lin"
        self.tutee.save()
        base_data = {
            "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
            "sections": [], "total": 2, "generated_at": timezone.now(),
        }
        cases = (
            (self.tutor, "zh", "本系碩士班學生"),
            (self.tutor, "en", "This certifies that graduate (Master's) student"),
            (self.tutee, "zh", "茲證明"),
            (self.tutee, "en", "This is to certify that"),
        )
        for user, language, opening in cases:
            for version in ("summary", "detailed"):
                data = {**base_data, "user": user}
                content = build_hours_pdf(
                    data,
                    version=version,
                    detail_fields=("date", "hours"),
                    program=self.ntnu_program,
                    language=language,
                )
                lines = [line.strip() for line in PdfReader(BytesIO(content)).pages[0].extract_text().splitlines()]
                opening_index = lines.index(opening)
                self.assertNotIn(user.username, lines[opening_index])
                if version == "summary":
                    # 系辦指定的摘要版斷行:學制 / 姓名 / 學號各自一行,整體置中;姓名行逐字(中文)或
                    # 逐單字(英文)拉開,抽出的文字會被拆成多行,所以只驗證去掉空白後的順序。
                    compact = "".join(lines).replace(" ", "")
                    id_text = f"(學號：{user.username})" if language == "zh" else f"(StudentID:{user.username})"
                    name_text = "王小華/AlexWang" if user == self.tutor else "林安娜/AnnaLin"
                    self.assertIn(f"{opening.replace(' ', '')}{name_text}{id_text}", compact)
                    continue
                self.assertIn(user.username, lines[opening_index + 1])
                self.assertNotIn(user.username, lines[opening_index + 2])

    def test_generic_chinese_period_has_no_indent_and_mentions_roc_only_once(self):
        from pypdf import PdfReader

        data = {
            "user": self.tutee,
            "starts_on": date(2026, 7, 1),
            "ends_on": date(2026, 8, 31),
            "sections": [],
            "total": 2,
            "generated_at": timezone.now(),
        }
        for version in ("summary", "detailed"):
            content = build_hours_pdf(
                data,
                version=version,
                detail_fields=("date", "hours"),
                program=self.ntnu_program,
                language="zh",
            )
            text = PdfReader(BytesIO(content)).pages[0].extract_text()
            compact = text.replace(" ", "").replace("\n", "")
            self.assertIn("於民國115年7月1日至8月31日期間", compact)
            self.assertNotIn("日至民國", compact)
            body_line = next(line for line in text.splitlines() if "於民國" in line.replace(" ", ""))
            # pypdf >= 6.21 prefixes some extracted lines with a space even though the rendered
            # page is pixel-identical to the one produced under 6.16 (verified by rasterising
            # both), so only the extracted text's leading whitespace is normalised here.
            self.assertTrue(body_line.lstrip().startswith("於"))

    def test_certificate_single_name_shows_no_dangling_slash_in_both_languages(self):
        from pypdf import PdfReader

        self.tutor.name_zh = "陳安然"
        self.tutor.name_en = ""
        self.tutor.save()
        data = {
            "user": self.tutor, "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
            "sections": [], "total": 2, "generated_at": timezone.now(),
        }
        for language in ("zh", "en"):
            content = build_hours_pdf(data, version="summary", program=self.ntnu_program, language=language)
            text = PdfReader(BytesIO(content)).pages[0].extract_text()
            # 師大老師版中文摘要的姓名行逐字拉開,抽出的文字每字一行,比對前先去掉空白。
            self.assertIn("陳安然", "".join(text.split()))
            self.assertNotIn("/", text)

    def test_department_approved_english_certificate_wording(self):
        """系主任確認版英文文案:NTNU 老師版用 Mandarin tutor;其他版本用 organized by 與 {hours} 佔位符。"""
        from pypdf import PdfReader

        def page_text(user, program, hours=3):
            data = {
                "user": user, "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
                "sections": [], "total": hours, "generated_at": timezone.now(),
            }
            content = build_hours_pdf(data, version="summary", program=program, language="en")
            return " ".join(PdfReader(BytesIO(content)).pages[0].extract_text().split())

        tutor_text = page_text(self.tutor, self.ntnu_program)
        self.assertIn("served as a Mandarin tutor for international students", tutor_text)
        self.assertNotIn("This certifies the above", tutor_text)

        tutee_text = page_text(self.tutee, self.ntnu_program)
        self.assertIn("NTNU International Student Mandarin Tutoring Program", tutee_text)
        self.assertIn("organized by the Department of Chinese as a Second Language", tutee_text)
        self.assertIn("and completed a total of 3 hours of Mandarin learning.", tutee_text)
        self.assertIn("Certificate of Mandarin Learning", tutee_text)

        md_tutor_text = page_text(self.tutor, self.maryland_program)
        self.assertIn("Mandarin Language Exchange Program", md_tutor_text)
        self.assertIn(
            "provided a total of 3 hours of language exchange service.",
            md_tutor_text,
        )
        self.assertIn("Certificate of Language Exchange Service", md_tutor_text)

    def test_missing_english_certificate_text_raises_clear_error(self):
        # The NTNU tutor branch has hardcoded body text and never reads
        # plan_name_en/activity_text_en (see test_ntnu_tutor_certificate_ignores_unused_plan_name_and_activity_fields
        # below), so only its title can trigger this validation.
        self.ntnu_program.tutor_certificate_title_en = ""
        self.ntnu_program.save()
        data = {
            "user": self.tutor, "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
            "sections": [], "total": 2, "generated_at": timezone.now(),
        }
        with self.assertRaises(ValidationError) as ctx:
            build_hours_pdf(data, version="summary", program=self.ntnu_program, language="en")
        self.assertIn("請洽系辦設定", str(ctx.exception))

    def test_missing_english_certificate_text_raises_clear_error_for_generic_program(self):
        self.maryland_program.tutee_certificate_plan_name_en = ""
        self.maryland_program.save()
        maryland_tutee_roster = RosterEntry.objects.create(
            student_id="PP-TUTEE-MD4", name_zh="方案馬里蘭學生四", role=Role.TUTEE,
            education_level=EducationLevel.NOT_APPLICABLE, identity_category=IdentityCategory.INTERNATIONAL,
            program=self.maryland_program,
        )
        maryland_tutee = User.objects.create_user(
            username="PP-TUTEE-MD4", password="Password-2026", role=Role.TUTEE, roster_entry=maryland_tutee_roster
        )
        data = {
            "user": maryland_tutee, "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
            "sections": [], "total": 2, "generated_at": timezone.now(),
        }
        with self.assertRaises(ValidationError) as ctx:
            build_hours_pdf(data, version="summary", program=self.maryland_program, language="en")
        self.assertIn("請洽系辦設定", str(ctx.exception))

    def test_missing_chinese_plan_name_raises_clear_error_for_generic_program(self):
        """Item 16: the Chinese path only ever validated title_zh before this fix, so a
        program with a title but a blank plan_name/activity_text silently rendered a
        certificate with an empty '「」' clause instead of failing clearly."""
        self.ntnu_program.tutee_certificate_plan_name = ""
        self.ntnu_program.save()
        data = {
            "user": self.tutee, "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
            "sections": [], "total": 2, "generated_at": timezone.now(),
        }
        with self.assertRaises(ValidationError) as ctx:
            build_hours_pdf(data, version="summary", program=self.ntnu_program, language="zh")
        self.assertIn("請洽系辦設定", str(ctx.exception))

    def test_missing_chinese_activity_text_raises_clear_error_for_generic_program(self):
        self.ntnu_program.tutee_certificate_activity_text = ""
        self.ntnu_program.save()
        data = {
            "user": self.tutee, "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
            "sections": [], "total": 2, "generated_at": timezone.now(),
        }
        with self.assertRaises(ValidationError) as ctx:
            build_hours_pdf(data, version="summary", program=self.ntnu_program, language="zh")
        self.assertIn("請洽系辦設定", str(ctx.exception))

    def test_ntnu_tutor_certificate_ignores_unused_plan_name_and_activity_fields(self):
        """Item 16: validation must match what each branch actually renders. The NTNU
        tutor branch has its own fixed-format sentence and never reads plan_name/
        activity_text, so leaving those blank must NOT block the download in either
        language (regression guard against over-strict validation)."""
        from pypdf import PdfReader

        self.ntnu_program.tutor_certificate_plan_name = ""
        self.ntnu_program.tutor_certificate_activity_text = ""
        self.ntnu_program.tutor_certificate_plan_name_en = ""
        self.ntnu_program.tutor_certificate_activity_text_en = ""
        self.ntnu_program.save()
        data = {
            "user": self.tutor, "starts_on": date(2026, 2, 1), "ends_on": date(2026, 7, 31),
            "sections": [], "total": 2, "generated_at": timezone.now(),
        }
        for language in ("zh", "en"):
            content = build_hours_pdf(data, version="summary", program=self.ntnu_program, language=language)
            text = PdfReader(BytesIO(content)).pages[0].extract_text()
            self.assertTrue(text.strip())

    def test_english_detailed_certificate_uses_english_table_headers_and_pagination_label(self):
        from pypdf import PdfReader

        past_date = timezone.localdate() - timedelta(days=12)
        self._make_verified_session(self.pairing, self.tutee, past_date)
        self.client.force_login(self.tutor)
        today = timezone.localdate()
        response = self.client.post(
            reverse("tutoring:download_hours"),
            {
                "mode": "range", "starts_on": today - timedelta(days=20), "ends_on": today,
                "version": "detailed", "program": self.ntnu_program.pk, "language": "en",
                "detail_fields": ["date", "nationality", "level", "hours"],
            },
        )
        self.assertEqual(response.status_code, 200)
        pages = PdfReader(BytesIO(response.content)).pages
        # 老師:第 1 頁摘要、第 2 頁起為明細(2026-12-30),頁碼接續摘要頁。
        self.assertGreaterEqual(len(pages), 2)
        self.assertNotIn("Hours Detail", pages[0].extract_text())
        text = pages[1].extract_text()
        self.assertIn("Hours Detail", text)
        self.assertIn("Page 2 of 2", text)
        self.assertIn("Nationality", text)
        self.assertIn("Chinese level", text)
        self.assertNotIn("輔導時數明細", text)


class ClassDocumentTests(MatchingFixtureTestCase):
    """Item 5: 合作計畫「上課文件」. class_documents_enabled is only True for MARYLAND in
    this first phase (see accounts/migrations/0014_enable_maryland_class_documents.py)."""

    def make_document(self, program, *, is_active=True, semester=None):
        return ClassDocument.objects.create(
            program=program, semester=semester, title_zh="教材", title_en="Course material",
            file=SimpleUploadedFile("material.pdf", b"%PDF-1.4 test", content_type="application/pdf"),
            is_active=is_active,
        )

    def test_maryland_tutee_and_bachelor_tutor_see_the_maryland_program(self):
        self.assertEqual(visible_class_document_programs(self.maryland), [self.maryland_program])
        self.assertEqual(visible_class_document_programs(self.maryland_tutor), [self.maryland_program])

    def test_ntnu_tutee_and_ordinary_tutor_see_nothing(self):
        """NTNU does not have class_documents_enabled in this first phase, so neither an
        NTNU tutee nor an ordinary tutor (who implicitly serves NTNU) sees any program."""
        self.assertEqual(visible_class_document_programs(self.tutee), [])
        self.assertEqual(visible_class_document_programs(self.tutor), [])

    def test_maryland_roster_tutor_without_bachelor_level_sees_nothing(self):
        """Mirrors tutor_can_serve_program()'s Maryland bachelor's restriction (item 4):
        a tutor on the Maryland roster but not at bachelor's level still can't serve
        Maryland, so they shouldn't see Maryland's class documents either."""
        graduate_maryland_tutor = self.make_tutor(
            "MARYTUTOR-GRAD", "馬里蘭碩士老師", "Maryland Grad Tutor",
            program=self.maryland_program, education_level=EducationLevel.MASTER,
        )
        self.assertEqual(visible_class_document_programs(graduate_maryland_tutor), [])

    def test_visible_class_documents_excludes_inactive_and_ineligible_programs(self):
        active_doc = self.make_document(self.maryland_program)
        self.make_document(self.maryland_program, is_active=False)
        self.make_document(self.ntnu_program)
        self.assertEqual(list(visible_class_documents(self.maryland)), [active_doc])
        self.assertEqual(list(visible_class_documents(self.tutee)), [])

    def test_class_documents_page_lists_only_eligible_active_documents(self):
        active_doc = self.make_document(self.maryland_program)
        self.make_document(self.ntnu_program)
        self.client.force_login(self.maryland)
        response = self.client.get(reverse("accounts:class_documents"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["documents"]), [active_doc])

    def test_menu_visibility_matches_eligibility(self):
        self.client.force_login(self.maryland)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertTrue(response.context["class_documents_visible"])

        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertFalse(response.context["class_documents_visible"])

    def test_eligible_user_can_download_and_audit_log_is_written(self):
        document = self.make_document(self.maryland_program)
        self.client.force_login(self.maryland)
        response = self.client.get(reverse("accounts:download_class_document", args=[document.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("material.pdf", response["Content-Disposition"])
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        log = AuditLog.objects.get(event_type="CLASS_DOCUMENT_DOWNLOADED")
        self.assertEqual(log.actor, self.maryland)
        self.assertEqual(log.metadata["program"], "MARYLAND")

    def test_stored_filename_is_randomized_but_original_name_is_kept(self):
        """Batch 3 item 5, applied consistently to the third file type: Admin-uploaded
        class documents also get a UUID-based stored filename, with the original name
        preserved via ClassDocument.original_filename for display/Content-Disposition."""
        document = self.make_document(self.maryland_program)
        self.assertEqual(document.filename, "material.pdf")
        self.assertEqual(document.original_filename, "material.pdf")
        self.assertNotIn("material", document.file.name)

    def test_ineligible_user_cannot_download(self):
        document = self.make_document(self.maryland_program)
        self.client.force_login(self.tutee)
        response = self.client.get(reverse("accounts:download_class_document", args=[document.pk]))
        self.assertEqual(response.status_code, 404)

    def test_inactive_document_cannot_be_downloaded_even_by_eligible_user(self):
        document = self.make_document(self.maryland_program, is_active=False)
        self.client.force_login(self.maryland)
        response = self.client.get(reverse("accounts:download_class_document", args=[document.pk]))
        self.assertEqual(response.status_code, 404)

    def test_admin_can_download_any_document_regardless_of_active_state(self):
        """Admin bypass added alongside the dashboard upload UI: an Admin verifying a
        freshly uploaded (or intentionally deactivated) document shouldn't be blocked by
        the same eligibility/is_active gate that applies to Tutor/Tutee viewers."""
        admin = User.objects.create_superuser(username="ADMIN-CLASSDOC", password="Admin-password-2026")
        document = self.make_document(self.maryland_program, is_active=False)
        self.client.force_login(admin)
        response = self.client.get(reverse("accounts:download_class_document", args=[document.pk]))
        self.assertEqual(response.status_code, 200)


class ClassDocumentAdminUploadTests(MatchingFixtureTestCase):
    """Admin dashboard upload/edit/delete UI for ClassDocument (see CLAUDE.md 4.10, added
    after the initial Django-Admin-only launch)."""

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser(username="ADMIN-CLASSDOC-UI", password="Admin-password-2026")

    def make_upload(self, name="material.pdf"):
        return SimpleUploadedFile(name, minimal_pdf_bytes(), content_type="application/pdf")

    def test_admin_can_upload_a_class_document(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("tutoring:save_class_document"),
            {
                "program": self.maryland_program.pk,
                "semester": "",
                "title_zh": "教材",
                "title_en": "Course material",
                "file": self.make_upload(),
                "is_active": "on",
            },
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#class-documents")
        document = ClassDocument.objects.get(title_zh="教材")
        self.assertEqual(document.program, self.maryland_program)
        self.assertEqual(document.uploaded_by, self.admin)
        self.assertTrue(document.is_active)
        log = AuditLog.objects.get(event_type="CLASS_DOCUMENT_UPLOADED")
        self.assertEqual(log.actor, self.admin)
        self.assertEqual(log.metadata["program"], "MARYLAND")

    def test_non_admin_cannot_upload(self):
        self.client.force_login(self.maryland_tutor)
        response = self.client.post(
            reverse("tutoring:save_class_document"),
            {
                "program": self.maryland_program.pk, "semester": "", "title_zh": "教材",
                "title_en": "Course material", "file": self.make_upload(), "is_active": "on",
            },
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(ClassDocument.objects.exists())

    def test_semester_dropdown_distinguishes_identically_named_semesters_by_program(self):
        """2026-09-22(使用者回報):NTNU 和 Maryland 這學期剛好都叫「115學年度第1學期」,
        原本下拉選單直接用 Semester.__str__()(只有名稱,不含計畫),兩個選項長得一模一樣,
        完全看不出來哪個屬於哪個計畫。"""
        ntnu_semester = Semester.objects.create(
            name_zh="115學年度第1學期", name_en="115-1 Semester", program=self.ntnu_program,
            starts_on=date(2026, 9, 21), ends_on=date(2026, 12, 31), is_active=True,
        )
        maryland_semester = Semester.objects.create(
            name_zh="115學年度第1學期", name_en="115-1 Semester", program=self.maryland_program,
            starts_on=date(2026, 9, 21), ends_on=date(2026, 12, 31), is_active=True,
        )
        form = ClassDocumentUploadForm()
        ntnu_label = form.fields["semester"].label_from_instance(ntnu_semester)
        maryland_label = form.fields["semester"].label_from_instance(maryland_semester)
        self.assertNotEqual(ntnu_label, maryland_label)
        self.assertIn(self.ntnu_program.name_zh, ntnu_label)
        self.assertIn(self.maryland_program.name_zh, maryland_label)

    def test_semester_from_a_different_program_is_rejected(self):
        other_semester = Semester.objects.create(
            name_zh="其他計畫學期", name_en="Other program semester", program=self.ntnu_program,
            starts_on=date(2026, 9, 1), ends_on=date(2027, 1, 31), is_active=True,
        )
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("tutoring:save_class_document"),
            {
                "program": self.maryland_program.pk, "semester": other_semester.pk, "title_zh": "教材",
                "title_en": "Course material", "file": self.make_upload(), "is_active": "on",
            },
            follow=True,
        )
        self.assertFalse(ClassDocument.objects.exists())
        self.assertContains(response, "所選學期屬於其他合作計畫")

    def test_admin_can_edit_without_reuploading_file(self):
        document = ClassDocument.objects.create(
            program=self.maryland_program, title_zh="舊標題", title_en="Old title",
            file=self.make_upload(), uploaded_by=self.admin,
        )
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("tutoring:update_class_document", args=[document.pk]),
            {
                f"document-{document.pk}-program": self.maryland_program.pk,
                f"document-{document.pk}-semester": "",
                f"document-{document.pk}-title_zh": "新標題",
                f"document-{document.pk}-title_en": "New title",
                # deliberately no file field, to prove the existing upload is kept
                f"document-{document.pk}-is_active": "",
            },
        )
        self.assertRedirects(response, reverse("accounts:dashboard") + "#class-documents")
        document.refresh_from_db()
        self.assertEqual(document.title_zh, "新標題")
        self.assertFalse(document.is_active)
        self.assertTrue(document.file)
        self.assertEqual(AuditLog.objects.filter(event_type="CLASS_DOCUMENT_UPDATED").count(), 1)

    def test_admin_can_delete_a_document(self):
        document = ClassDocument.objects.create(
            program=self.maryland_program, title_zh="教材", title_en="Course material",
            file=self.make_upload(), uploaded_by=self.admin,
        )
        self.client.force_login(self.admin)
        response = self.client.post(reverse("tutoring:delete_class_document", args=[document.pk]))
        self.assertRedirects(response, reverse("accounts:dashboard") + "#class-documents")
        self.assertFalse(ClassDocument.objects.filter(pk=document.pk).exists())
        log = AuditLog.objects.get(event_type="CLASS_DOCUMENT_DELETED")
        self.assertEqual(log.metadata["title_zh"], "教材")

    def test_dashboard_shows_upload_form_and_existing_documents(self):
        document = ClassDocument.objects.create(
            program=self.maryland_program, title_zh="教材", title_en="Course material",
            file=self.make_upload(), uploaded_by=self.admin,
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertIn(document, response.context["class_document_rows"])
        self.assertContains(response, "上課文件")


READ_ONLY_ADMIN_CLASSES = [
    (PairingAdmin, Pairing),
    (MatchingInvitationAdmin, MatchingInvitation),
    (ClassSessionAdmin, ClassSession),
    (AttendanceAdmin, Attendance),
    (ClassRecordAdmin, ClassRecord),
    (ClassConfirmationAdmin, ClassConfirmation),
    (ClassReviewAdmin, ClassReview),
    (PairingReleaseRequestAdmin, PairingReleaseRequest),
]


class CoreModelAdminReadOnlyTests(TestCase):
    """Batch 4 item 3 (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md): the 8 core business
    models must be read-only in Django Admin so an Admin login can't add/change/delete
    records in a way that bypasses tutoring/services.py's quota, status, and locking
    rules. Checked two ways: directly against each ModelAdmin's permission methods (fast,
    covers all 8 without needing a fixture per model) below, then end-to-end through the
    test client for one representative model (PairingAdminViewTests) to confirm Django
    Admin actually enforces it at the HTTP layer, not just that the method returns False
    in isolation."""

    def setUp(self):
        self.admin_user = User.objects.create_superuser(username="ADMIN-RO-TEST", password="Admin-password-2026")
        self.request = RequestFactory().get("/system-admin/")
        self.request.user = self.admin_user

    def test_add_change_delete_all_denied_even_for_a_real_superuser(self):
        for admin_class, model in READ_ONLY_ADMIN_CLASSES:
            with self.subTest(model=model.__name__):
                instance = admin_class(model, django_admin.site)
                self.assertFalse(instance.has_add_permission(self.request))
                self.assertFalse(instance.has_change_permission(self.request))
                self.assertFalse(instance.has_change_permission(self.request, obj=object()))
                self.assertFalse(instance.has_delete_permission(self.request))
                self.assertFalse(instance.has_delete_permission(self.request, obj=object()))


class PairingAdminViewTests(TestCase):
    """End-to-end confirmation, for one representative model, that Django Admin itself
    enforces the ReadOnlyAdminMixin permissions (view/changelist still work, add/change/
    delete are blocked) rather than just the permission methods returning False."""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="ADMIN-PAIRING-RO", password="Admin-password-2026")
        semester = Semester.objects.create(
            name_zh="唯讀測試學期", name_en="Read-only test semester",
            starts_on=date(2026, 1, 1), ends_on=date(2026, 6, 30), is_active=True,
        )
        tutor = User.objects.create_user(username="RO-TUTOR", password="Test-password-2026", role=Role.TUTOR)
        tutee = User.objects.create_user(username="RO-TUTEE", password="Test-password-2026", role=Role.TUTEE)
        self.pairing = Pairing.objects.create(semester=semester, tutor=tutor, tutee=tutee)
        self.client.force_login(self.admin)

    def test_changelist_and_detail_are_still_viewable(self):
        response = self.client.get(reverse("admin:tutoring_pairing_changelist"))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse("admin:tutoring_pairing_change", args=[self.pairing.pk]))
        self.assertEqual(response.status_code, 200)

    def test_add_view_is_forbidden(self):
        response = self.client.get(reverse("admin:tutoring_pairing_add"))
        self.assertEqual(response.status_code, 403)

    def test_change_post_is_forbidden(self):
        response = self.client.post(reverse("admin:tutoring_pairing_change", args=[self.pairing.pk]), {})
        self.assertEqual(response.status_code, 403)
        self.pairing.refresh_from_db()
        self.assertEqual(self.pairing.status, PairingStatus.ACTIVE)

    def test_delete_view_is_forbidden(self):
        response = self.client.post(reverse("admin:tutoring_pairing_delete", args=[self.pairing.pk]), {"post": "yes"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Pairing.objects.filter(pk=self.pairing.pk).exists())


class SpreadsheetInjectionTests(TestCase):
    """Batch 6 item 2 (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md): CSV/XLSX exports must
    neutralize values that would be interpreted as spreadsheet formulas."""

    def setUp(self):
        self.tutor = User.objects.create_user(
            username="INJECT-TUTOR", password="Test-password-2026", role=Role.TUTOR,
            name_zh='=HYPERLINK("https://evil.example")', name_en="+SUM(1,2)",
        )

    def test_csv_export_escapes_formula_prefixed_values(self):
        content = build_export_csv([self.tutor])
        text = content.decode("utf-8-sig")
        self.assertIn("'=HYPERLINK", text)
        self.assertIn("'+SUM", text)

    def test_xlsx_export_stores_formula_prefixed_values_as_literal_text(self):
        content = build_excel_xlsx([self.tutor])
        workbook = openpyxl.load_workbook(BytesIO(content))
        data_rows = list(workbook.active.iter_rows(min_row=2))
        cell_values = {cell.value for row in data_rows for cell in row}
        self.assertIn('\'=HYPERLINK("https://evil.example")', cell_values)
        self.assertIn("'+SUM(1,2)", cell_values)
        # openpyxl only classifies a cell as a formula (data_type "f") when the raw value
        # it was given starts with "="; the leading apostrophe must prevent that.
        for row in data_rows:
            for cell in row:
                self.assertNotEqual(cell.data_type, "f")

    def test_ordinary_names_are_not_altered(self):
        ordinary = User.objects.create_user(
            username="ORDINARY-TUTOR", password="Test-password-2026", role=Role.TUTOR, name_zh="王小明",
        )
        content = build_export_csv([ordinary])
        text = content.decode("utf-8-sig")
        self.assertIn("王小明", text)
        self.assertNotIn("'王小明", text)


def minimal_png_bytes(size=(10, 10)):
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", size, color=(255, 0, 0)).save(buffer, format="PNG")
    return buffer.getvalue()


def minimal_docx_bytes():
    """A ZIP archive with the one manifest entry validate_class_document_file actually
    checks for — not a fully valid Word document, since the validator doesn't parse the
    document body, only that it's a real ZIP with that entry."""
    import zipfile

    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
    return buffer.getvalue()


class UploadContentValidationTests(TestCase):
    """Batch 6 item 1 (docs/VULNERABILITY_SCAN_IMPROVEMENTS.md): uploads must be validated
    by actual content, not just extension/size, so a renamed HTML/script file can't pass
    as a PDF/JPG/PNG/Office document."""

    def upload(self, name, content, content_type):
        return SimpleUploadedFile(name, content, content_type=content_type)

    def test_fake_pdf_content_is_rejected(self):
        upload = self.upload("fake.pdf", b"not actually a pdf", "application/pdf")
        with self.assertRaises(ValidationError):
            validate_qualification_file(upload)

    def test_real_pdf_content_is_accepted(self):
        upload = self.upload("real.pdf", minimal_pdf_bytes(), "application/pdf")
        validate_qualification_file(upload)

    def test_pdf_page_count_over_the_limit_is_rejected(self):
        from pypdf import PdfWriter

        writer = PdfWriter()
        for _ in range(3):
            writer.add_blank_page(width=72, height=72)
        buffer = BytesIO()
        writer.write(buffer)
        upload = self.upload("many-pages.pdf", buffer.getvalue(), "application/pdf")
        with self.assertRaises(ValidationError), patch("tutoring.models.MAX_PDF_PAGES", 2):
            validate_qualification_file(upload)

    def test_fake_image_content_is_rejected(self):
        upload = self.upload("fake.png", b"not actually a png", "image/png")
        with self.assertRaises(ValidationError):
            validate_qualification_file(upload)

    def test_real_image_content_is_accepted(self):
        upload = self.upload("real.png", minimal_png_bytes(), "image/png")
        validate_qualification_file(upload)

    def test_oversized_image_dimensions_are_rejected(self):
        upload = self.upload("huge.png", minimal_png_bytes(size=(6001, 2)), "image/png")
        with self.assertRaises(ValidationError):
            validate_class_record_attachment(upload)

    def test_fake_docx_content_is_rejected(self):
        upload = self.upload("fake.docx", b"not actually a docx", "application/octet-stream")
        with self.assertRaises(ValidationError):
            validate_class_document_file(upload)

    def test_real_docx_content_is_accepted(self):
        upload = self.upload("real.docx", minimal_docx_bytes(), "application/octet-stream")
        validate_class_document_file(upload)

    def test_fake_legacy_doc_content_is_rejected(self):
        upload = self.upload("fake.doc", b"not actually a doc", "application/octet-stream")
        with self.assertRaises(ValidationError):
            validate_class_document_file(upload)

    def test_real_legacy_doc_header_is_accepted(self):
        header = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        upload = self.upload("real.doc", header + b"\x00" * 100, "application/octet-stream")
        validate_class_document_file(upload)
