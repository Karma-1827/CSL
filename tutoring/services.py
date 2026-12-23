from datetime import datetime, timedelta
from decimal import Decimal
import uuid

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from accounts.models import AuditLog, EducationLevel, PartnerProgram, Role, RosterEntry, TuteeTag, User

from .richtext import MAX_RICH_NOTE_LENGTH, sanitize_rich_text
from .models import (
    InvitationStatus,
    MatchingExclusion,
    MatchingInvitation,
    Pairing,
    PairingReleaseReason,
    PairingReleaseRequest,
    PairingReleaseStatus,
    PairingStatus,
    QualificationDocument,
    QualificationStatus,
    Semester,
    TuteeProfile,
    TutorProfile,
    Attendance,
    ClassConfirmation,
    ClassAlert,
    ClassAlertReason,
    ClassAlertStatus,
    ClassDocument,
    ClassRecord,
    ClassRecordRevision,
    ClassReview,
    ClassReviewDecision,
    ClassReviewStatus,
    ClassSession,
    ClassSessionStatus,
    ConfirmationStatus,
    IncidentReport,
    IncidentReportCategory,
    IncidentReportReply,
    IncidentReportStatus,
    validate_qualification_file,
)


INVITATION_VALID_DAYS = 5
# 2026-09-16(使用者轉達助教需求):「學期設定前一週可以先瀏覽tutee名單以及配對，但還不能
# 安排課程」——配對(瀏覽候選人、送出/接受邀請)提前於學期正式 starts_on 開放,排課本身不
# 受影響,因為 schedule_classes() 檢查的是 pairing.semester 自己的起訖日,不經過這個常數。
MATCHING_EARLY_OPEN_DAYS = 7
MAX_ACTIVE_TUTEES_PER_TUTOR = 2
MAX_PENDING_INVITATIONS_PER_USER = 3
ALLOWED_DURATIONS = {Decimal("0.5"), Decimal("1.0"), Decimal("1.5"), Decimal("2.0")}
MAX_WEEKLY_PAIRING_HOURS = Decimal("2.0")
MAX_SEMESTER_PAIRING_HOURS = Decimal("32.0")
MAX_SEMESTER_TUTOR_HOURS = Decimal("64.0")
# 2026-11-19(使用者要求):補簽到/補課堂紀錄的學期次數上限只套用在老師,學生不限次數。
MAX_MAKEUP_PER_TYPE = 5
PAIRING_AUTO_RELEASE_HOURS = 48

LEVEL_LABELS = {
    "UNKNOWN": "不知道 / Unknown",
    "N": "TOCFL N",
    "A1": "TOCFL A1",
    "A2": "TOCFL A2",
    "B1": "TOCFL B1",
    "B2": "TOCFL B2",
    "C1": "TOCFL C1",
    "C2": "TOCFL C2",
    **{f"HSK{level}": f"HSK {level}" for level in range(1, 10)},
}
LEARNING_DURATION_LABELS = {
    "LT_3_MONTHS": "3 個月以下 / Less than 3 months",
    "3_TO_6_MONTHS": "3 個月～半年 / 3–6 months",
    "6_TO_12_MONTHS": "半年～1 年 / 6–12 months",
    "1_TO_2_YEARS": "1～2 年 / 1–2 years",
    "GT_2_YEARS": "2 年以上 / More than 2 years",
}
SKILL_LABELS = {
    "LISTENING": "聽力 / Listening",
    "SPEAKING": "口說 / Speaking",
    "READING": "閱讀 / Reading",
    "WRITING": "寫作 / Writing",
}
DAY_LABELS = {
    "MON": "週一 / Mon",
    "TUE": "週二 / Tue",
    "WED": "週三 / Wed",
    "THU": "週四 / Thu",
    "FRI": "週五 / Fri",
    "SAT": "週六 / Sat",
    "SUN": "週日 / Sun",
}


def active_semester(program=None, *, early_days=0):
    """The currently running period (today within start/end) for a given partner program.

    `program=None` looks up the legacy shared period (Semester.program IS NULL) — the only
    kind that existed before per-program periods (2026-08), so this is still the right call
    for any pairing/user that isn't scoped to a specific program yet. When a real `program` is
    passed, a period scoped to that exact program takes priority; if none is currently running,
    this falls back to an active legacy shared period so programs without their own dedicated
    period yet keep working exactly as before.

    `early_days`(預設 0,不影響既有呼叫端行為)讓「起始日」的判斷提前該天數,只給需要
    「配對可以提早開放,但排課不行」這條規則(2026-09-16,使用者轉達助教需求)的呼叫端
    使用,例如 `dashboard()` 的 matching 相關 context 與 `_validate_matching_window()`。
    """
    today = timezone.localdate()
    starts_before = today + timedelta(days=early_days) if early_days else today
    current = Semester.objects.filter(is_active=True, starts_on__lte=starts_before, ends_on__gte=today)
    if program is not None:
        specific = current.filter(program=program).order_by("starts_on").first()
        if specific:
            return specific
    return current.filter(program__isnull=True).order_by("starts_on").first()


def user_program(user):
    """The partner program a user is scoped to.

    Every Tutee has a program (required by RosterEntry.clean()). A Tutor only has an
    explicit one if they're on that program's own tutor roster (see
    tutor_can_serve_program() and MEETING_CHANGE_REQUIREMENTS_2026-08-04.md item 4) —
    an "ordinary" tutor with no roster program implicitly serves NTNU, so this resolves
    to the real NTNU PartnerProgram for them rather than returning bare None. Returning
    None there used to make active_semester(program=user_program(tutor)) silently look up
    the legacy shared period instead of an NTNU-scoped one, so an NTNU-specific semester
    an Admin just created would apply to NTNU tutees but not to ordinary NTNU tutors.
    """
    if user.role not in {Role.TUTEE, Role.TUTOR} or not user.roster_entry_id:
        return None
    program = user.roster_entry.program
    if program is not None or user.role == Role.TUTEE:
        return program
    return PartnerProgram.objects.filter(code="NTNU").first()


def tutor_can_serve_program(tutor, program):
    """Whether a tutor may see or pair with tutees belonging to `program`.

    Ordinary tutors (no program on their own roster entry) serve the default/legacy pool —
    today that's exactly the NTNU tutees, since every other tutee-facing program requires its
    own tutor roster. A tutor explicitly listed on a program's tutor roster (RosterEntry.program
    set on a TUTOR row, e.g. Maryland's course roster) may only serve that same program; for
    Maryland specifically they must also be a bachelor's student, since the language-exchange
    course is bachelor-only even if the roster entry were ever miskept (item 4).
    """
    roster_program = tutor.roster_entry.program if tutor.roster_entry_id else None
    if roster_program is None:
        return program is None or program.code == "NTNU"
    if program is None or roster_program.code != program.code:
        return False
    if roster_program.code == "MARYLAND" and tutor.roster_entry.education_level != EducationLevel.BACHELOR:
        return False
    return True


def export_users_for_program(program, role=None):
    """Users available to the Admin export for one partner program.

    Tutees belong to the program through their roster entry. Tutors use the same eligibility
    rule as matching, so an ordinary Tutor appears under NTNU while a program-specific Tutor
    appears only under that program. Returning a queryset keeps the export builders and audit
    count queries lazy and composable.
    """
    users = User.objects.exclude(role=Role.ADMIN).select_related(
        "roster_entry", "roster_entry__program"
    ).order_by("username")
    if role == Role.TUTEE:
        return users.filter(role=Role.TUTEE, roster_entry__program=program)

    tutors = users.filter(role=Role.TUTOR)
    tutor_ids = [tutor.pk for tutor in tutors if tutor_can_serve_program(tutor, program)]
    if role == Role.TUTOR:
        return users.filter(pk__in=tutor_ids)

    return users.filter(
        Q(pk__in=tutor_ids) | Q(role=Role.TUTEE, roster_entry__program=program)
    ).distinct()


def export_unregistered_roster_for_program(program, role=None):
    """Roster entries in `program` whose owner hasn't registered yet (no User exists).

    Tutees belong to a program via their roster entry. Ordinary tutors leave the roster
    program blank, which by convention means NTNU (see tutor_can_serve_program()), so they
    are included when `program` is NTNU; program-specific tutors match only their own program.
    """
    entries = RosterEntry.objects.filter(claimed_at__isnull=True).exclude(role=Role.ADMIN)
    tutee_q = Q(role=Role.TUTEE, program=program)
    tutor_q = Q(role=Role.TUTOR, program=program)
    if program.code == "NTNU":
        tutor_q |= Q(role=Role.TUTOR, program__isnull=True)
    if role == Role.TUTEE:
        return entries.filter(tutee_q).order_by("student_id")
    if role == Role.TUTOR:
        return entries.filter(tutor_q).order_by("student_id")
    return entries.filter(tutee_q | tutor_q).order_by("student_id")


def visible_class_document_programs(user):
    """Partner programs whose class documents `user` may see (item 5).

    Reuses the same eligibility rules already used for candidate browsing and invitations
    so "who can see documents" never drifts from "who belongs to this program": a Tutee's
    single program comes from their roster entry (user_program()); a Tutor's eligibility is
    checked against every program with the feature enabled via tutor_can_serve_program(),
    which also covers "ordinary tutors implicitly serve NTNU" and the Maryland bachelor's
    restriction — not just tutors with an explicit roster program.
    """
    if user.role == Role.TUTEE:
        program = user_program(user)
        return [program] if program and program.class_documents_enabled else []
    if user.role == Role.TUTOR:
        return [
            program for program in PartnerProgram.objects.filter(class_documents_enabled=True)
            if tutor_can_serve_program(user, program)
        ]
    return []


def visible_class_documents(user):
    programs = visible_class_document_programs(user)
    if not programs:
        return ClassDocument.objects.none()
    return ClassDocument.objects.filter(
        program__in=programs, is_active=True
    ).select_related("program", "semester")


def _six_months_before(value):
    """Return the same day six months earlier, clamped to that month's end."""
    import calendar

    month_index = value.year * 12 + value.month - 1 - 6
    year, month_zero_based = divmod(month_index, 12)
    month = month_zero_based + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def archive_expired_semesters(*, today=None):
    """Archive old settings while keeping linked classes and hour records."""
    today = today or timezone.localdate()
    cutoff = _six_months_before(today)
    return Semester.objects.filter(is_active=True, ends_on__lt=cutoff).update(is_active=False)


def synchronize_matching_state():
    now = timezone.now()
    expiring = list(
        MatchingInvitation.objects.filter(
            status=InvitationStatus.PENDING, expires_at__lte=now
        ).select_related("tutor", "tutee")
    )
    expired_invitations = MatchingInvitation.objects.filter(
        pk__in=[invitation.pk for invitation in expiring]
    ).update(
        status=InvitationStatus.EXPIRED, responded_at=now
    )
    for invitation in expiring:
        AuditLog.record(
            actor=None,
            target_user=invitation.tutee,
            event_type="INVITATION_EXPIRED",
            description="配對邀請已過期 / Matching invitation expired",
            metadata={
                "invitation_id": invitation.pk,
                "tutor": invitation.tutor.username,
                "tutee": invitation.tutee.username,
            },
        )
    auto_releases = process_pending_pairing_releases(now=now)
    archived_semesters = archive_expired_semesters(today=timezone.localdate())
    ending_pairing_ids = list(
        Pairing.objects.filter(
            status=PairingStatus.ACTIVE, semester__ends_on__lt=timezone.localdate()
        ).values_list("pk", flat=True)
    )
    ended_pairings = Pairing.objects.filter(pk__in=ending_pairing_ids).update(
        status=PairingStatus.ENDED, ended_at=now, end_reason="SEMESTER_END"
    )
    PairingReleaseRequest.objects.filter(
        pairing_id__in=ending_pairing_ids,
        status=PairingReleaseStatus.PENDING,
    ).update(
        status=PairingReleaseStatus.AUTO_APPROVED,
        reviewed_at=now,
        review_note="學期已結束，系統自動結束配對。 / Automatically ended with the semester.",
        updated_at=now,
    )
    return {
        "expired_invitations": expired_invitations,
        "ended_pairings": ended_pairings,
        "auto_releases": auto_releases,
        "archived_semesters": archived_semesters,
    }


def _cancel_unfinished_classes_for_pairing(*, pairing, actor, now):
    sessions = ClassSession.objects.select_for_update().filter(
        pairing=pairing,
        status=ClassSessionStatus.SCHEDULED,
    )
    cancelled = 0
    for session in sessions:
        if session.ends_at <= now:
            continue
        session.status = ClassSessionStatus.CANCELLED
        session.cancellation_reason = "配對已解除 / Pairing released"
        session.cancelled_by = actor
        session.cancelled_at = now
        session.save(
            update_fields=["status", "cancellation_reason", "cancelled_by", "cancelled_at", "updated_at"]
        )
        cancelled += 1
    return cancelled


def _end_pairing_for_release(*, release_request, actor, now):
    pairing = Pairing.objects.select_for_update().get(pk=release_request.pairing_id)
    if pairing.status != PairingStatus.ACTIVE:
        raise ValidationError("此配對已經結束。 / This pairing has already ended.")
    pairing.status = PairingStatus.ENDED
    pairing.ended_at = now
    pairing.end_reason = f"RELEASE:{release_request.reason}"
    pairing.save(update_fields=["status", "ended_at", "end_reason"])
    _cancel_unfinished_classes_for_pairing(pairing=pairing, actor=actor, now=now)
    return pairing


@transaction.atomic
def submit_pairing_release_request(*, pairing_id, requester, reason, note="", now=None):
    synchronize_matching_state()
    now = now or timezone.now()
    pairing = Pairing.objects.select_for_update().select_related("semester", "tutor", "tutee").get(pk=pairing_id)
    if pairing.status != PairingStatus.ACTIVE:
        raise ValidationError("只有進行中的配對可以申請解除。 / Only an active pairing can be released.")
    if requester.pk not in {pairing.tutor_id, pairing.tutee_id}:
        raise ValidationError("您不是這筆配對的參與者。 / You are not a participant in this pairing.")
    if reason not in PairingReleaseReason.values:
        raise ValidationError("請選擇解除原因。 / Select a release reason.")
    note = note.strip()
    if reason in {PairingReleaseReason.CONDUCT, PairingReleaseReason.OTHER} and not note:
        raise ValidationError("此原因必須補充說明。 / A note is required for this reason.")
    if PairingReleaseRequest.objects.filter(
        pairing=pairing, status=PairingReleaseStatus.PENDING
    ).exists():
        raise ValidationError("此配對已有等待處理的解除申請。 / A release request is already pending.")
    auto_resolve_at = (
        now + timedelta(hours=PAIRING_AUTO_RELEASE_HOURS)
        if reason in {
            PairingReleaseReason.NO_SHOW,
            PairingReleaseReason.UNREACHABLE,
            PairingReleaseReason.SCHEDULE_CONFLICT,
        }
        else None
    )
    release_request = PairingReleaseRequest(
        pairing=pairing,
        requested_by=requester,
        reason=reason,
        reason_note=note,
        auto_resolve_at=auto_resolve_at,
    )
    release_request.full_clean()
    release_request.save()
    AuditLog.record(
        actor=requester,
        target_user=pairing.tutee if requester.pk == pairing.tutor_id else pairing.tutor,
        event_type="PAIRING_RELEASE_REQUESTED",
        description="提出解除配對申請 / Pairing release requested",
        metadata={"pairing_id": pairing.pk, "request_id": release_request.pk, "reason": reason},
    )
    return release_request


@transaction.atomic
def review_pairing_release_request(*, request_id, admin, approve, note="", now=None):
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以審核解除申請。 / Only an administrator may review releases.")
    now = now or timezone.now()
    release_request = PairingReleaseRequest.objects.select_for_update().select_related(
        "pairing__tutor", "pairing__tutee", "requested_by"
    ).get(pk=request_id)
    if release_request.status != PairingReleaseStatus.PENDING:
        raise ValidationError("此解除申請已完成處理。 / This release request has already been processed.")
    if approve:
        _end_pairing_for_release(release_request=release_request, actor=admin, now=now)
        release_request.status = PairingReleaseStatus.APPROVED
    else:
        release_request.status = PairingReleaseStatus.REJECTED
    release_request.reviewed_by = admin
    release_request.reviewed_at = now
    release_request.review_note = note.strip()
    release_request.save(
        update_fields=["status", "reviewed_by", "reviewed_at", "review_note", "updated_at"]
    )
    AuditLog.record(
        actor=admin,
        target_user=release_request.requested_by,
        event_type="PAIRING_RELEASE_APPROVED" if approve else "PAIRING_RELEASE_REJECTED",
        description=(
            "核准解除配對 / Pairing release approved"
            if approve
            else "未核准解除配對 / Pairing release rejected"
        ),
        metadata={"pairing_id": release_request.pairing_id, "request_id": release_request.pk},
    )
    return release_request


@transaction.atomic
def revert_pairing_release_decision(*, request_id, admin):
    """2026-10-03(使用者誤按核准、其實要拒絕,要求補上跟口語能力審核/課程審核一致的
    撤回功能):跟那兩個撤回不同,解除配對的「核准」本身會連動修改 `Pairing.status`
    (改 `ENDED`)並取消配對底下尚未發生的課程,所以撤回除了把 `PairingReleaseRequest`
    退回 `PENDING` 以外,核准的情況還要把這兩個連動效果還原——否則光是退回審核狀態,
    配對實際上仍然維持已結束、課程仍然維持已取消,管理員重新審核時看到的畫面會跟
    真實狀態互相矛盾。拒絕(REJECTED)則完全沒有連動效果,撤回只需要退回審核狀態。"""
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以撤回解除配對審核。 / Only administrators may revert a pairing release decision.")
    release_request = PairingReleaseRequest.objects.select_for_update().select_related(
        "pairing__tutor", "pairing__tutee", "requested_by"
    ).get(pk=request_id)
    if release_request.status not in {PairingReleaseStatus.APPROVED, PairingReleaseStatus.REJECTED}:
        raise ValidationError(
            "此解除申請沒有可撤回的審核結果。 / This release request has no reviewed decision to revert."
        )
    previous_status = release_request.status
    reason = release_request.reason
    if previous_status == PairingReleaseStatus.APPROVED:
        pairing = Pairing.objects.select_for_update().get(pk=release_request.pairing_id)
        if pairing.status != PairingStatus.ENDED:
            raise ValidationError(
                "此配對狀態已變更，無法撤回。 / This pairing's status has changed and can no longer be reverted."
            )
        # 只還原「因為這次核准」才被取消的課程(比對取消原因與取消時間點,避免誤還原
        # 配對結束前本來就已經因為別的理由被取消的課程)。
        restored_sessions = ClassSession.objects.select_for_update().filter(
            pairing=pairing,
            status=ClassSessionStatus.CANCELLED,
            cancellation_reason="配對已解除 / Pairing released",
            cancelled_at=release_request.reviewed_at,
        )
        for session in restored_sessions:
            session.status = ClassSessionStatus.SCHEDULED
            session.cancellation_reason = ""
            session.cancelled_by = None
            session.cancelled_at = None
            session.save(
                update_fields=["status", "cancellation_reason", "cancelled_by", "cancelled_at", "updated_at"]
            )
        pairing.status = PairingStatus.ACTIVE
        pairing.ended_at = None
        pairing.end_reason = ""
        pairing.save(update_fields=["status", "ended_at", "end_reason"])
    release_request.status = PairingReleaseStatus.PENDING
    release_request.reviewed_by = None
    release_request.reviewed_at = None
    release_request.review_note = ""
    # 比照 submit_pairing_release_request() 原本的計算方式重新算一次,讓「等待處理」的
    # 48 小時自動解除計時從現在重新起算(而不是維持撤回前的舊時間點,舊時間點很可能
    # 早就已經過去)。
    release_request.auto_resolve_at = (
        timezone.now() + timedelta(hours=PAIRING_AUTO_RELEASE_HOURS)
        if reason in {
            PairingReleaseReason.NO_SHOW,
            PairingReleaseReason.UNREACHABLE,
            PairingReleaseReason.SCHEDULE_CONFLICT,
        }
        else None
    )
    release_request.save(
        update_fields=["status", "reviewed_by", "reviewed_at", "review_note", "auto_resolve_at", "updated_at"]
    )
    AuditLog.record(
        actor=admin,
        target_user=release_request.requested_by,
        event_type="PAIRING_RELEASE_REVERTED",
        description="解除配對審核已撤回 / Pairing release decision reverted",
        metadata={
            "pairing_id": release_request.pairing_id,
            "request_id": release_request.pk,
            "previous_status": previous_status,
        },
    )
    return release_request


@transaction.atomic
def acknowledge_pairing_release_notice(*, request_id, user):
    """Mark a resolved release request's outcome as seen by the counterpart (2026-09-10,
    user-requested): only the counterpart (not the requester, not an unrelated user) may
    acknowledge, and only once the admin has actually decided — the still-pending banner
    has nothing to acknowledge yet, it simply disappears on its own once resolved."""
    release_request = PairingReleaseRequest.objects.select_for_update().select_related(
        "pairing__tutor", "pairing__tutee"
    ).get(pk=request_id)
    if user.pk not in {release_request.pairing.tutor_id, release_request.pairing.tutee_id}:
        raise ValidationError("您不是這筆配對的參與者。 / You are not a participant in this pairing.")
    if release_request.requested_by_id == user.pk:
        raise ValidationError("此通知不是給申請人看的。 / This notice is not for the requester.")
    if release_request.status == PairingReleaseStatus.PENDING:
        raise ValidationError("此申請尚未有審核結果。 / This request has not been resolved yet.")
    if release_request.counterpart_acknowledged_at is None:
        release_request.counterpart_acknowledged_at = timezone.now()
        release_request.save(update_fields=["counterpart_acknowledged_at", "updated_at"])
    return release_request


@transaction.atomic
def process_pending_pairing_releases(*, now=None):
    now = now or timezone.now()
    release_requests = PairingReleaseRequest.objects.select_for_update().select_related(
        "pairing__tutor", "pairing__tutee", "requested_by"
    ).filter(
        status=PairingReleaseStatus.PENDING,
        auto_resolve_at__isnull=False,
        auto_resolve_at__lte=now,
        pairing__status=PairingStatus.ACTIVE,
    )
    processed = 0
    for release_request in release_requests:
        _end_pairing_for_release(release_request=release_request, actor=release_request.requested_by, now=now)
        release_request.status = PairingReleaseStatus.AUTO_APPROVED
        release_request.reviewed_at = now
        release_request.review_note = "管理員 48 小時內未處理，系統依原因自動解除。 / Automatically released after 48 hours."
        release_request.save(update_fields=["status", "reviewed_at", "review_note", "updated_at"])
        AuditLog.record(
            actor=None,
            target_user=release_request.requested_by,
            event_type="PAIRING_RELEASE_AUTO_APPROVED",
            description="系統自動解除配對 / Pairing automatically released",
            metadata={"pairing_id": release_request.pairing_id, "request_id": release_request.pk},
        )
        processed += 1
    return processed


def _validate_matching_window(semester):
    # 2026-09-16(使用者轉達助教需求):配對(送出/接受邀請)提前 MATCHING_EARLY_OPEN_DAYS
    # 天開放,排課不受影響(schedule_classes() 另外直接檢查 pairing.semester 的起訖日)。
    today = timezone.localdate()
    if not semester or not semester.is_active:
        raise ValidationError("目前沒有開放配對的學期。 / Matching is not open for a semester.")
    if today < semester.starts_on - timedelta(days=MATCHING_EARLY_OPEN_DAYS):
        raise ValidationError("本學期尚未開放配對。 / Matching has not opened for this semester.")
    if today > semester.ends_on:
        raise ValidationError("本學期的配對期間已結束。 / The matching period has ended.")


def tutor_has_approved_qualification(tutor):
    return QualificationDocument.objects.filter(tutor=tutor, status=QualificationStatus.APPROVED).exists()


def tutor_has_capacity(tutor, semester):
    return Pairing.objects.filter(
        semester=semester, tutor=tutor, status=PairingStatus.ACTIVE
    ).count() < MAX_ACTIVE_TUTEES_PER_TUTOR


def _tutee_can_initiate_invitation(tutee):
    return bool(
        tutee.roster_entry
        and tutee.roster_entry.program_id
        and tutee.roster_entry.program.allow_tutee_initiate_invitation
    )


def _pending_invitation_count(user, semester):
    return MatchingInvitation.objects.filter(
        Q(tutor=user) | Q(tutee=user), semester=semester, status=InvitationStatus.PENDING
    ).count()


def matching_exclusion_exists(*, semester, tutor, tutee):
    return MatchingExclusion.objects.filter(
        semester=semester, tutor=tutor, tutee=tutee, is_active=True
    ).exists()


def _validate_not_matching_excluded(*, semester, tutor, tutee):
    if matching_exclusion_exists(semester=semester, tutor=tutor, tutee=tutee):
        # Deliberately generic: exclusion existence and its internal reason must not be
        # disclosed to either participant, including through a manually crafted POST.
        raise ValidationError(
            "此邀請目前無法送出，請重新整理後再試。 / "
            "This invitation cannot be sent right now. Please refresh and try again."
        )


@transaction.atomic
def send_invitation(*, initiator, tutor_id, tutee_id):
    synchronize_matching_state()
    tutor = User.objects.select_for_update().get(pk=tutor_id, role=Role.TUTOR, is_active=True)
    tutee = User.objects.select_for_update().get(pk=tutee_id, role=Role.TUTEE, is_active=True)
    # 2026-10-03(使用者回報真實學生誤邀到弱點掃描專用帳號,見
    # docs/VULNERABILITY_SCAN_ACCOUNT_SETUP.md「不得讓掃描帳號與真實使用者配對」):候選
    # 名單那層的排除(anonymous_tutee_candidates()/anonymous_tutor_candidates())只影響
    # 瀏覽畫面,不能擋下繞過畫面直接呼叫這個函式送出的邀請,所以這裡也要重複檢查一次,
    # 跟 tutor_can_serve_program() 等既有的「候選名單與送出邀請都要各自檢查一次」慣例
    # 一致。TEST- 開頭的學號是本專案既有的測試帳號慣例(見 _is_test_account()),掃描帳號
    # 之間既有的配對是透過 create_admin_pairing() 建立,不經過這個函式,不受影響。
    if _is_test_account(tutor) or _is_test_account(tutee):
        raise ValidationError("測試帳號不開放配對。 / Test accounts are not available for matching.")
    current = active_semester(program=user_program(tutee), early_days=MATCHING_EARLY_OPEN_DAYS)
    semester = Semester.objects.select_for_update().filter(pk=current.pk).first() if current else None
    _validate_matching_window(semester)
    if initiator.pk not in {tutor.pk, tutee.pk}:
        raise ValidationError("您不是這筆邀請的參與者。 / You are not a participant in this invitation.")
    if initiator.pk == tutee.pk and not _tutee_can_initiate_invitation(tutee):
        raise ValidationError("此 Tutee 類別不能主動邀請 Tutor。 / This tutee type cannot initiate invitations.")
    _validate_not_matching_excluded(semester=semester, tutor=tutor, tutee=tutee)
    if not tutor_can_serve_program(tutor, user_program(tutee)):
        raise ValidationError(
            "此 Tutor 不在該計畫的修課名單中，無法配對。 / This tutor is not on that program's course roster and cannot be matched."
        )
    if not tutor_has_approved_qualification(tutor):
        raise ValidationError("Tutor 尚未通過口語能力審查。 / The tutor's oral proficiency has not been approved.")
    if not tutor_has_capacity(tutor, semester):
        raise ValidationError("Tutor 本學期已有兩位 Tutee。 / The tutor already has two active tutees.")
    if Pairing.objects.filter(semester=semester, tutee=tutee, status=PairingStatus.ACTIVE).exists():
        raise ValidationError("Tutee 本學期已有 Tutor。 / The tutee already has an active tutor.")
    if Pairing.objects.filter(semester=semester, tutor=tutor, tutee=tutee).exists():
        raise ValidationError("本學期雙方已曾配對，無法再次配對。 / This pair cannot rematch in the same semester.")
    if MatchingInvitation.objects.filter(
        semester=semester, tutor=tutor, tutee=tutee, status=InvitationStatus.PENDING
    ).exists():
        raise ValidationError("雙方已有一筆等待回覆的邀請。 / A pending invitation already exists.")
    # A tutee can only ever end up with one active tutor (unlike a tutor, who has room
    # for two), so the first pending invitation reserves them: other tutors are blocked
    # from sending a competing invitation until it's accepted, declined, cancelled, or
    # expires (2026-09-10, user-requested — previously every tutor could independently
    # invite the same still-unmatched tutee at once).
    if MatchingInvitation.objects.filter(
        semester=semester, tutee=tutee, status=InvitationStatus.PENDING
    ).exclude(tutor=tutor).exists():
        raise ValidationError(
            "此學生已有其他老師送出的待回覆邀請，請等候該邀請結束後再試。 / "
            "This student already has a pending invitation from another tutor. Please wait until it is resolved."
        )
    if _pending_invitation_count(tutor, semester) >= MAX_PENDING_INVITATIONS_PER_USER:
        raise ValidationError("此 Tutor 待回覆邀請已達上限。 / This tutor has reached the pending invitation limit.")
    if _pending_invitation_count(tutee, semester) >= MAX_PENDING_INVITATIONS_PER_USER:
        raise ValidationError("此 Tutee 待回覆邀請已達上限。 / This tutee has reached the pending invitation limit.")
    invitation = MatchingInvitation.objects.create(
        semester=semester,
        tutor=tutor,
        tutee=tutee,
        initiated_by=initiator,
        expires_at=timezone.now() + timedelta(days=INVITATION_VALID_DAYS),
    )
    AuditLog.record(
        actor=initiator,
        target_user=tutee,
        event_type="INVITATION_SENT",
        description="配對邀請已送出 / Matching invitation sent",
        metadata={"invitation_id": invitation.pk, "tutor": tutor.username, "tutee": tutee.username, "semester_id": semester.pk},
    )
    return invitation


@transaction.atomic
def respond_to_invitation(*, invitation_id, responder, accept):
    synchronize_matching_state()
    invitation = MatchingInvitation.objects.select_for_update().select_related(
        "semester", "tutor", "tutee"
    ).get(pk=invitation_id)
    if invitation.status != InvitationStatus.PENDING or invitation.expires_at <= timezone.now():
        raise ValidationError("此邀請已無法回覆。 / This invitation can no longer be answered.")
    recipient_id = invitation.tutee_id if invitation.initiated_by_id == invitation.tutor_id else invitation.tutor_id
    if responder.pk != recipient_id:
        raise ValidationError("只有收件人可以回覆此邀請。 / Only the recipient may answer this invitation.")
    now = timezone.now()
    if not accept:
        invitation.status = InvitationStatus.REJECTED
        invitation.responded_at = now
        invitation.save(update_fields=["status", "responded_at", "updated_at"])
        AuditLog.record(
            actor=responder,
            target_user=invitation.tutee,
            event_type="INVITATION_REJECTED",
            description="配對邀請已婉拒 / Matching invitation declined",
            metadata={"invitation_id": invitation.pk, "tutor": invitation.tutor.username, "tutee": invitation.tutee.username},
        )
        return None
    _validate_matching_window(invitation.semester)
    list(User.objects.select_for_update().filter(pk__in=[invitation.tutor_id, invitation.tutee_id]))
    _validate_not_matching_excluded(
        semester=invitation.semester, tutor=invitation.tutor, tutee=invitation.tutee
    )
    if not tutor_has_approved_qualification(invitation.tutor):
        raise ValidationError("Tutor 尚未通過口語能力審查。 / The tutor's oral proficiency has not been approved.")
    if not tutor_has_capacity(invitation.tutor, invitation.semester):
        raise ValidationError("Tutor 的配對名額已滿。 / The tutor no longer has matching capacity.")
    if Pairing.objects.filter(
        semester=invitation.semester, tutee=invitation.tutee, status=PairingStatus.ACTIVE
    ).exists():
        raise ValidationError("Tutee 已和其他 Tutor 配對。 / The tutee is already paired with another tutor.")
    if Pairing.objects.filter(
        semester=invitation.semester, tutor=invitation.tutor, tutee=invitation.tutee
    ).exists():
        raise ValidationError("本學期雙方已曾配對。 / This pair has already matched this semester.")
    pairing = Pairing.objects.create(
        semester=invitation.semester,
        tutor=invitation.tutor,
        tutee=invitation.tutee,
        invitation=invitation,
    )
    invitation.status = InvitationStatus.ACCEPTED
    invitation.responded_at = now
    invitation.save(update_fields=["status", "responded_at", "updated_at"])
    AuditLog.record(
        actor=responder,
        target_user=invitation.tutee,
        event_type="INVITATION_ACCEPTED",
        description="配對邀請已接受，配對成立 / Matching invitation accepted, pairing created",
        metadata={"invitation_id": invitation.pk, "pairing_id": pairing.pk, "tutor": invitation.tutor.username, "tutee": invitation.tutee.username},
    )
    _auto_cancel_pending_invitations(
        pending=MatchingInvitation.objects.filter(
            semester=invitation.semester, tutee=invitation.tutee, status=InvitationStatus.PENDING,
        ).exclude(pk=invitation.pk),
        now=now,
    )
    if not tutor_has_capacity(invitation.tutor, invitation.semester):
        _auto_cancel_pending_invitations(
            pending=MatchingInvitation.objects.filter(
                semester=invitation.semester, tutor=invitation.tutor, status=InvitationStatus.PENDING,
            ).exclude(pk=invitation.pk),
            now=now,
        )
    return pairing


def _auto_cancel_pending_invitations(*, pending, now):
    """Cancel a queryset of now-moot pending invitations (side effect of another invitation
    being accepted) and audit-log each one, instead of a bare bulk .update() with no trail."""
    invitations = list(pending.select_related("tutor", "tutee"))
    MatchingInvitation.objects.filter(pk__in=[invitation.pk for invitation in invitations]).update(
        status=InvitationStatus.CANCELLED, responded_at=now
    )
    for invitation in invitations:
        AuditLog.record(
            actor=None,
            target_user=invitation.tutee,
            event_type="INVITATION_AUTO_CANCELLED",
            description="配對邀請因另一筆邀請成立而自動取消 / Matching invitation automatically cancelled after another invitation was accepted",
            metadata={"invitation_id": invitation.pk, "tutor": invitation.tutor.username, "tutee": invitation.tutee.username},
        )


@transaction.atomic
def cancel_invitation(*, invitation_id, actor):
    synchronize_matching_state()
    invitation = MatchingInvitation.objects.select_for_update().select_related("tutor", "tutee").get(pk=invitation_id)
    if invitation.initiated_by_id != actor.pk:
        raise ValidationError("只有發起人可以取消邀請。 / Only the initiator may cancel the invitation.")
    if invitation.status != InvitationStatus.PENDING:
        raise ValidationError("此邀請已無法取消。 / This invitation can no longer be cancelled.")
    invitation.status = InvitationStatus.CANCELLED
    invitation.responded_at = timezone.now()
    invitation.save(update_fields=["status", "responded_at", "updated_at"])
    AuditLog.record(
        actor=actor,
        target_user=invitation.tutee,
        event_type="INVITATION_CANCELLED",
        description="配對邀請已取消 / Matching invitation cancelled",
        metadata={"invitation_id": invitation.pk, "tutor": invitation.tutor.username, "tutee": invitation.tutee.username},
    )


# One extra active tutee, admin-assigned pairings only, and never for NTNU (item 12): the normal
# self-service invite/accept flow (tutor_has_capacity) is untouched and still caps every tutor at
# MAX_ACTIVE_TUTEES_PER_TUTOR regardless of program.
ADMIN_PAIRING_EXTRA_CAPACITY = 1


def tutor_has_admin_pairing_capacity(tutor, semester, program):
    """Whether Admin may create one more active pairing for this tutor in this semester.

    NTNU keeps the standard cap even through this path — the extra slot only exists for
    non-NTNU partner programs, since NTNU should never be over-matched by this feature
    (MEETING_CHANGE_REQUIREMENTS_2026-08-04.md item 12).
    """
    count = Pairing.objects.filter(semester=semester, tutor=tutor, status=PairingStatus.ACTIVE).count()
    limit = MAX_ACTIVE_TUTEES_PER_TUTOR
    if program is not None and program.code != "NTNU":
        limit += ADMIN_PAIRING_EXTRA_CAPACITY
    return count < limit


@transaction.atomic
def create_matching_exclusion(*, admin, tutor_id, tutee_id, semester_id, reason):
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以使用此功能。 / Only administrators may use this feature.")
    tutor = User.objects.select_for_update().get(pk=tutor_id, role=Role.TUTOR, is_active=True)
    tutee = User.objects.select_for_update().get(pk=tutee_id, role=Role.TUTEE, is_active=True)
    semester = Semester.objects.select_for_update().get(pk=semester_id)
    if Pairing.objects.filter(
        semester=semester, tutor=tutor, tutee=tutee, status=PairingStatus.ACTIVE
    ).exists():
        raise ValidationError(
            "雙方目前已有有效配對，請先完成解除配對。 / "
            "This pair is currently active; complete the pairing-release process first."
        )
    if matching_exclusion_exists(semester=semester, tutor=tutor, tutee=tutee):
        raise ValidationError("本學期已有相同的排除設定。 / This exclusion already exists for the semester.")
    exclusion = MatchingExclusion(
        semester=semester,
        tutor=tutor,
        tutee=tutee,
        reason=(reason or "").strip(),
        created_by=admin,
    )
    exclusion.full_clean()
    exclusion.save()

    now = timezone.now()
    pending = list(
        MatchingInvitation.objects.select_for_update().filter(
            semester=semester,
            tutor=tutor,
            tutee=tutee,
            status=InvitationStatus.PENDING,
        )
    )
    if pending:
        MatchingInvitation.objects.filter(pk__in=[row.pk for row in pending]).update(
            status=InvitationStatus.CANCELLED, responded_at=now
        )
        for invitation in pending:
            AuditLog.record(
                actor=admin,
                target_user=tutee,
                event_type="INVITATION_CANCELLED_BY_MATCHING_EXCLUSION",
                description="配對邀請因管理員設定配對排除而取消 / Invitation cancelled by an administrator matching exclusion",
                metadata={
                    "invitation_id": invitation.pk,
                    "matching_exclusion_id": exclusion.pk,
                    "tutor": tutor.username,
                    "tutee": tutee.username,
                    "semester_id": semester.pk,
                },
            )
    AuditLog.record(
        actor=admin,
        target_user=tutee,
        event_type="MATCHING_EXCLUSION_CREATED",
        description="管理員建立配對排除 / Matching exclusion created by admin",
        metadata={
            "matching_exclusion_id": exclusion.pk,
            "tutor": tutor.username,
            "tutee": tutee.username,
            "semester_id": semester.pk,
        },
    )
    return exclusion


@transaction.atomic
def revoke_matching_exclusion(*, admin, exclusion_id):
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以使用此功能。 / Only administrators may use this feature.")
    exclusion = MatchingExclusion.objects.select_for_update().select_related(
        "semester", "tutor", "tutee"
    ).get(pk=exclusion_id)
    if not exclusion.is_active:
        raise ValidationError("此排除設定已解除。 / This exclusion has already been revoked.")
    exclusion.is_active = False
    exclusion.revoked_by = admin
    exclusion.revoked_at = timezone.now()
    exclusion.full_clean()
    exclusion.save(update_fields=["is_active", "revoked_by", "revoked_at"])
    AuditLog.record(
        actor=admin,
        target_user=exclusion.tutee,
        event_type="MATCHING_EXCLUSION_REVOKED",
        description="管理員解除配對排除 / Matching exclusion revoked by admin",
        metadata={
            "matching_exclusion_id": exclusion.pk,
            "tutor": exclusion.tutor.username,
            "tutee": exclusion.tutee.username,
            "semester_id": exclusion.semester_id,
        },
    )
    return exclusion


@transaction.atomic
def create_admin_pairing(*, admin, tutor_id, tutee_id, semester_id):
    """Admin builds a pairing directly, skipping the invitation handshake entirely (item 12).

    First-stage scope: no extra reason field, no new per-program hour caps (those still fall
    back to the existing weekly/semester/tutor limits — see MAX_WEEKLY_PAIRING_HOURS etc.).
    The only capacity change is the one extra non-NTNU slot from
    tutor_has_admin_pairing_capacity(); every other eligibility rule (role, active status,
    program roster, existing active tutor, no repeat pairing) is identical to the normal flow so
    this can't be used to sneak in a pairing that browsing/inviting would have refused anyway.
    """
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以使用此功能。 / Only administrators may use this feature.")
    synchronize_matching_state()
    tutor = User.objects.select_for_update().get(pk=tutor_id, role=Role.TUTOR, is_active=True)
    tutee = User.objects.select_for_update().get(pk=tutee_id, role=Role.TUTEE, is_active=True)
    semester = Semester.objects.select_for_update().get(pk=semester_id)
    if matching_exclusion_exists(semester=semester, tutor=tutor, tutee=tutee):
        raise ValidationError(
            "此組合目前設有配對排除，請先解除排除設定。 / "
            "This pair is currently excluded; revoke the exclusion first."
        )
    tutee_program = user_program(tutee)
    if not tutor_can_serve_program(tutor, tutee_program):
        raise ValidationError(
            "此 Tutor 不在該計畫的修課名單中，無法配對。 / This tutor is not on that program's course roster and cannot be matched."
        )
    # 2026-10-29: 兩個計畫的學期可能同名,Admin 曾把馬里蘭學生配進師大學期。專屬某計畫的
    # 學期只接受該計畫的學生;舊版共用期間(program 為空)不受限制。
    if semester.program_id and tutee_program and semester.program_id != tutee_program.pk:
        raise ValidationError(
            "所選學期屬於其他合作計畫，與學生所屬計畫不符。 / "
            "The selected semester belongs to a different partner program than the tutee's."
        )
    if not tutor_has_approved_qualification(tutor):
        raise ValidationError("Tutor 尚未通過口語能力審查。 / The tutor's oral proficiency has not been approved.")
    if not tutor_has_admin_pairing_capacity(tutor, semester, tutee_program):
        raise ValidationError("此 Tutor 本學期配對名額已滿。 / The tutor has no remaining matching capacity this semester.")
    if Pairing.objects.filter(semester=semester, tutee=tutee, status=PairingStatus.ACTIVE).exists():
        raise ValidationError("Tutee 本學期已有 Tutor。 / The tutee already has an active tutor.")
    if Pairing.objects.filter(semester=semester, tutor=tutor, tutee=tutee).exists():
        raise ValidationError("本學期雙方已曾配對，無法再次配對。 / This pair cannot rematch in the same semester.")
    pairing = Pairing(semester=semester, tutor=tutor, tutee=tutee, created_by=admin)
    pairing.full_clean()
    pairing.save()
    AuditLog.record(
        actor=admin,
        target_user=tutee,
        event_type="ADMIN_PAIRING_CREATED",
        description="Admin 手動建立配對 / Pairing created directly by admin",
        metadata={"pairing_id": pairing.pk, "tutor": tutor.username, "tutee": tutee.username, "semester_id": semester.pk},
    )
    return pairing


def anonymous_tutee_candidates(*, semester, tutor, filters=None):
    if not semester:
        return []
    filters = filters or {}
    blocked_tutees = Pairing.objects.filter(semester=semester).filter(
        Q(status=PairingStatus.ACTIVE) | Q(tutor=tutor)
    ).values_list("tutee_id", flat=True)
    # A tutee with a pending invitation from a different tutor is locked (send_invitation()
    # now refuses a second, competing invitation — 2026-09-10), so don't show them as an
    # available candidate to anyone else either; the browsing tutor's *own* pending
    # invitations are deliberately not excluded here, since those candidates should still
    # show up (marked "pending" below) rather than disappear from their own list.
    locked_by_other_tutor = MatchingInvitation.objects.filter(
        semester=semester, status=InvitationStatus.PENDING
    ).exclude(tutor=tutor).values_list("tutee_id", flat=True)
    excluded_tutees = MatchingExclusion.objects.filter(
        semester=semester, tutor=tutor, is_active=True
    ).values_list("tutee_id", flat=True)
    # 2026-10-03(使用者要求「把這些測試tutor/tutee帳號都隱藏掉」):TEST- 開頭的學號是
    # 弱點掃描等測試專用帳號(見 docs/VULNERABILITY_SCAN_ACCOUNT_SETUP.md),原本只在候選
    # 卡片上加一個「TEST」提示標籤(_is_test_account()),沒有排除,真實使用者仍然能看到
    # 並邀請到這些帳號。改為直接從候選名單排除,send_invitation() 也加了對應的服務層
    # 檢查(見下方),避免繞過畫面直接呼叫 API 建立邀請。
    queryset = TuteeProfile.objects.exclude(tutee_id__in=blocked_tutees).exclude(
        tutee_id__in=locked_by_other_tutor
    ).exclude(tutee_id__in=excluded_tutees).exclude(
        tutee__roster_entry__student_id__startswith="TEST-"
    ).select_related("tutee__roster_entry").order_by("tutee_id")
    tutor_roster_program = tutor.roster_entry.program if tutor.roster_entry_id else None
    if tutor_roster_program is None:
        queryset = queryset.filter(tutee__roster_entry__program__code="NTNU")
    elif (
        tutor_roster_program.code == "MARYLAND"
        and tutor.roster_entry.education_level != EducationLevel.BACHELOR
    ):
        queryset = queryset.none()
    else:
        queryset = queryset.filter(tutee__roster_entry__program=tutor_roster_program)
    gender = filters.get("gender")
    if gender:
        queryset = queryset.filter(gender=gender)
    overall_level = filters.get("overall_level")
    if overall_level:
        queryset = queryset.filter(overall_level=overall_level)
    native_language = filters.get("native_language")
    if native_language:
        queryset = queryset.filter(native_language=native_language)
    target_skills = filters.get("target_skills") or []
    days = filters.get("days") or []
    time_slots = filters.get("time_slots") or []
    profiles = [
        profile for profile in queryset
        if (not target_skills or all(skill in profile.target_skills for skill in target_skills))
        and (not days or any(day in profile.preferred_days for day in days))
        and (not time_slots or any(slot in profile.preferred_time_slots for slot in time_slots))
    ]
    # 2026-11-19:Admin 寫的學生標籤只在「老師瀏覽候選學生」這一處帶出(配對後不顯示、
    # 學生本人永遠看不到),所以放在這個候選清單函式,不放進共用的 anonymous_tutee_profile()。
    tags_by_tutee = {}
    for tag in TuteeTag.objects.filter(tutee_id__in=[profile.tutee_id for profile in profiles]):
        tags_by_tutee.setdefault(tag.tutee_id, []).append(tag.text)
    results = []
    for profile in profiles:
        data = anonymous_tutee_profile(profile)
        data["tags"] = tags_by_tutee.get(profile.tutee_id, [])
        results.append(data)
    return results


def tutee_attendance_summary(now=None):
    """每位學生的簽到/課堂紀錄次數(累計全部學期,已取消的課不算)。

    回傳 `{tutee_id: {...}}`,鍵:checkin_on_time/late/absent、record_on_time/late/absent。
    「缺席」= 課堂已結束、學生沒有簽到(或沒有課堂紀錄);補簽/補登的算遲交,不算缺席。
    """
    now = now or timezone.now()
    summary = {}

    def bucket(tutee_id):
        return summary.setdefault(tutee_id, {
            "checkin_on_time": 0, "checkin_late": 0, "checkin_absent": 0,
            "record_on_time": 0, "record_late": 0, "record_absent": 0,
        })

    sessions = ClassSession.objects.exclude(status=ClassSessionStatus.CANCELLED).filter(
        pairing__tutee__role=Role.TUTEE
    ).only("id", "class_date", "start_time", "duration", "pairing__tutee_id").select_related("pairing")
    ended = {}
    for session in sessions:
        if session.ends_at <= now:
            ended[session.pk] = session.pairing.tutee_id
    checked_in = set()
    for session_id, participant_id, is_makeup in Attendance.objects.filter(
        participant__role=Role.TUTEE
    ).exclude(session__status=ClassSessionStatus.CANCELLED).values_list("session_id", "participant_id", "is_makeup"):
        bucket(participant_id)["checkin_late" if is_makeup else "checkin_on_time"] += 1
        checked_in.add(session_id)
    recorded = set()
    for session_id, author_id, is_makeup in ClassRecord.objects.filter(
        author__role=Role.TUTEE
    ).exclude(session__status=ClassSessionStatus.CANCELLED).values_list("session_id", "author_id", "is_makeup"):
        bucket(author_id)["record_late" if is_makeup else "record_on_time"] += 1
        recorded.add(session_id)
    for session_id, tutee_id in ended.items():
        data = bucket(tutee_id)
        if session_id not in checked_in:
            data["checkin_absent"] += 1
        if session_id not in recorded:
            data["record_absent"] += 1
    return summary


def _is_test_account(user):
    """Whether `user`'s roster entry uses the project's established TEST- student ID
    prefix (see docs/SECURITY_CHECKLIST.md's note on seed_test_roster.py using the same
    convention). Only used to show a "TEST" hint on anonymous candidate cards during
    manual QA — it never exposes the actual student ID, just a boolean derived from it."""
    return bool(user.roster_entry_id) and user.roster_entry.student_id.startswith("TEST-")


def anonymous_tutee_profile(profile):
    return {
        "user_id": profile.tutee_id,
        "is_test": _is_test_account(profile.tutee),
        "gender": profile.get_gender_display(),
        "native_language": profile.native_language,
        "nationality": profile.nationality,
        "overall_level": LEVEL_LABELS.get(profile.overall_level, profile.overall_level),
        "target_skills": [SKILL_LABELS.get(skill, skill) for skill in profile.target_skills],
        "learning_duration": LEARNING_DURATION_LABELS.get(profile.learning_duration, profile.learning_duration),
        "notes": profile.skills_to_improve,
        "days": [DAY_LABELS.get(day, day) for day in profile.preferred_days],
        "time_slots": profile.preferred_time_slots,
    }


def anonymous_tutor_candidates(*, semester, tutee, filters=None):
    if not semester:
        return []
    filters = filters or {}
    previous_tutors = Pairing.objects.filter(semester=semester, tutee=tutee).values_list("tutor_id", flat=True)
    full_tutors = Pairing.objects.filter(semester=semester, status=PairingStatus.ACTIVE).values("tutor_id").annotate(
        total=Count("id")
    ).filter(total__gte=MAX_ACTIVE_TUTEES_PER_TUTOR).values_list("tutor_id", flat=True)
    approved = QualificationDocument.objects.filter(status=QualificationStatus.APPROVED).values_list(
        "tutor_id", flat=True
    )
    excluded_tutors = MatchingExclusion.objects.filter(
        semester=semester, tutee=tutee, is_active=True
    ).values_list("tutor_id", flat=True)
    # 2026-10-03(使用者要求「把這些測試tutor/tutee帳號都隱藏掉」):同上
    # anonymous_tutee_candidates() 的說明,TEST- 開頭的測試帳號不應該出現在真實使用者的
    # 候選名單裡。
    queryset = TutorProfile.objects.filter(tutor_id__in=approved).exclude(
        Q(tutor_id__in=previous_tutors) | Q(tutor_id__in=full_tutors)
    ).exclude(tutor_id__in=excluded_tutors).exclude(
        tutor__roster_entry__student_id__startswith="TEST-"
    ).select_related("tutor__roster_entry").order_by("tutor_id")
    tutee_program = tutee.roster_entry.program if tutee.roster_entry_id else None
    if tutee_program and tutee_program.code == "MARYLAND":
        queryset = queryset.filter(
            tutor__roster_entry__program__code="MARYLAND",
            tutor__roster_entry__education_level=EducationLevel.BACHELOR,
        )
    elif tutee_program and tutee_program.code != "NTNU":
        queryset = queryset.filter(tutor__roster_entry__program=tutee_program)
    else:
        queryset = queryset.filter(
            Q(tutor__roster_entry__program__isnull=True) | Q(tutor__roster_entry__program__code="NTNU")
        )
    gender = filters.get("gender")
    if gender:
        queryset = queryset.filter(gender=gender)
    native_language = filters.get("native_language")
    if native_language:
        queryset = queryset.filter(native_language=native_language)
    days = filters.get("days") or []
    time_slots = filters.get("time_slots") or []
    profiles = [
        profile for profile in queryset
        if (not days or any(day in profile.available_days for day in days))
        and (not time_slots or any(slot in profile.available_time_slots for slot in time_slots))
    ]
    return [anonymous_tutor_profile(profile) for profile in profiles]


def anonymous_tutor_profile(profile):
    return {
        "user_id": profile.tutor_id,
        "is_test": _is_test_account(profile.tutor),
        "gender": profile.get_gender_display(),
        "native_language": profile.native_language,
        "nationality": profile.nationality,
        "levels": [
            {"label": "聽力教學", "label_en": "Listening", "score": profile.level_listening},
            {"label": "口說教學", "label_en": "Speaking", "score": profile.level_speaking},
            {"label": "閱讀教學", "label_en": "Reading", "score": profile.level_reading},
            {"label": "寫作教學", "label_en": "Writing", "score": profile.level_writing},
        ],
        "notes": profile.teaching_notes,
        "days": [DAY_LABELS.get(day, day) for day in profile.available_days],
        "time_slots": profile.available_time_slots,
    }


def annotate_conversation_summaries(pairings, *, viewer):
    """Attach last_message/last_activity_at/unread_count to each pairing, sorted by most recent activity."""
    pairings = list(pairings)
    for pairing in pairings:
        last_message = pairing.messages.select_related("sender").order_by("-created_at", "-pk").first()
        pairing.last_message = last_message
        pairing.last_activity_at = last_message.created_at if last_message else pairing.started_at
        pairing.unread_count = pairing.messages.filter(read_at__isnull=True).exclude(sender=viewer).count()
    return sorted(pairings, key=lambda pairing: pairing.last_activity_at, reverse=True)


def _participants(session):
    return {session.pairing.tutor_id, session.pairing.tutee_id}


def _counterpart(session, user):
    if user.pk == session.pairing.tutor_id:
        return session.pairing.tutee
    if user.pk == session.pairing.tutee_id:
        return session.pairing.tutor
    raise ValidationError("您不是這堂課的參與者。 / You are not a participant in this class.")


def _scheduled_hours(queryset):
    return queryset.exclude(status=ClassSessionStatus.CANCELLED).aggregate(total=Sum("duration"))["total"] or Decimal("0")


def _validate_schedule_quota(*, pairing, class_date, duration, exclude_session=None, exclude_session_ids=None):
    sessions = ClassSession.objects.select_for_update().exclude(status=ClassSessionStatus.CANCELLED)
    if exclude_session:
        sessions = sessions.exclude(pk=exclude_session.pk)
    if exclude_session_ids:
        sessions = sessions.exclude(pk__in=exclude_session_ids)
    week_start = class_date - timedelta(days=class_date.weekday())
    week_end = week_start + timedelta(days=6)
    if _scheduled_hours(sessions.filter(pairing=pairing, class_date__range=(week_start, week_end))) + duration > MAX_WEEKLY_PAIRING_HOURS:
        raise ValidationError("同一組每週排課不可超過 2 小時。 / A pair may schedule at most 2 hours per week.")
    if _scheduled_hours(sessions.filter(pairing=pairing, pairing__semester=pairing.semester)) + duration > MAX_SEMESTER_PAIRING_HOURS:
        raise ValidationError("同一組每學期排課不可超過 32 小時。 / A pair may schedule at most 32 hours per semester.")
    if _scheduled_hours(sessions.filter(pairing__tutor=pairing.tutor, pairing__semester=pairing.semester)) + duration > MAX_SEMESTER_TUTOR_HOURS:
        raise ValidationError("老師每學期排課不可超過 64 小時。 / A teacher may schedule at most 64 hours per semester.")


@transaction.atomic
def schedule_classes(*, tutor, pairing, class_date, start_time, duration, repeat_until=None, now=None):
    pairing = Pairing.objects.select_for_update().select_related("semester", "tutor", "tutee").get(pk=pairing.pk)
    if tutor.pk != pairing.tutor_id or pairing.status != PairingStatus.ACTIVE:
        raise ValidationError("只有目前配對的老師可以排課。 / Only the currently paired teacher may schedule classes.")
    duration = Decimal(str(duration))
    now = now or timezone.now()
    if duration not in ALLOWED_DURATIONS:
        raise ValidationError("課程時數須為 0.5、1、1.5 或 2 小時。 / Duration must be 0.5, 1, 1.5, or 2 hours.")
    if start_time.minute % 5 != 0 or start_time.second:
        raise ValidationError("開始時間請以 5 分鐘為單位。 / Start time must use five-minute increments.")
    if class_date < pairing.semester.starts_on or class_date > pairing.semester.ends_on:
        # 2026-09-16(使用者要求):附上確切的學期起訖日,不要只說「須在本學期內」卻不講
        # 範圍是什麼。
        raise ValidationError(
            f"上課日期須在本學期內（{pairing.semester.starts_on.isoformat()}～"
            f"{pairing.semester.ends_on.isoformat()}）。 / The class date must be within "
            f"the semester ({pairing.semester.starts_on.isoformat()} to "
            f"{pairing.semester.ends_on.isoformat()})."
        )
    first_start = timezone.make_aware(datetime.combine(class_date, start_time), timezone.get_current_timezone())
    if first_start <= now:
        raise ValidationError("新課程必須安排在未來。 / A new class must be scheduled in the future.")
    if repeat_until and repeat_until < class_date:
        raise ValidationError("重複結束日不可早於第一堂課。 / Repeat end cannot precede the first class.")
    final_date = min(repeat_until or class_date, pairing.semester.ends_on)
    dates = []
    cursor = class_date
    while cursor <= final_date:
        dates.append(cursor)
        cursor += timedelta(days=7)
    group = uuid.uuid4() if len(dates) > 1 else None
    created = []
    for date_value in dates:
        _validate_schedule_quota(pairing=pairing, class_date=date_value, duration=duration)
        session = ClassSession(
            pairing=pairing,
            class_date=date_value,
            start_time=start_time,
            duration=duration,
            recurrence_group=group,
            created_by=tutor,
        )
        session.full_clean()
        session.save()
        created.append(session)
    return created


@transaction.atomic
def cancel_class(*, session_id, actor, reason):
    session = ClassSession.objects.select_for_update().select_related("pairing__semester").get(pk=session_id)
    if actor.pk != session.pairing.tutor_id:
        raise ValidationError("只有老師可以取消課程。 / Only the teacher may cancel a class.")
    if session.status == ClassSessionStatus.CANCELLED:
        raise ValidationError("此課程已取消。 / This class is already cancelled.")
    now = timezone.now()
    if session.attendances.exists() or session.class_records.exists():
        raise ValidationError("已有簽到或課堂紀錄，請洽管理員處理。 / Contact an administrator because activity already exists.")
    if now > session.ends_at + timedelta(days=21):
        raise ValidationError("課程結束超過三週，無法取消。 / A class cannot be cancelled more than three weeks later.")
    session.status = ClassSessionStatus.CANCELLED
    session.cancellation_reason = reason.strip()
    session.cancelled_by = actor
    session.cancelled_at = now
    session.save(update_fields=["status", "cancellation_reason", "cancelled_by", "cancelled_at", "updated_at"])
    return session


@transaction.atomic
def reschedule_class(*, session_id, tutor, class_date, start_time, duration, scope="single", now=None):
    now = now or timezone.now()
    session = ClassSession.objects.select_for_update().select_related("pairing__semester", "pairing__tutor").get(pk=session_id)
    if tutor.pk != session.pairing.tutor_id or session.status != ClassSessionStatus.SCHEDULED:
        raise ValidationError("只有配對老師可以修改未取消的課程。 / Only the paired teacher may edit a scheduled class.")
    if session.attendances.exists() or session.class_records.exists():
        raise ValidationError("已有簽到或課堂紀錄，請洽管理員處理。 / Contact an administrator because activity already exists.")
    if now > session.ends_at + timedelta(days=21):
        raise ValidationError("課程結束超過三週，無法修改。 / A class cannot be edited more than three weeks later.")
    duration = Decimal(str(duration))
    if duration not in ALLOWED_DURATIONS or start_time.minute % 5 != 0 or start_time.second:
        raise ValidationError("請選擇有效時數，開始時間須以 5 分鐘為單位。 / Select a valid duration and a start time in five-minute increments.")
    new_start = timezone.make_aware(datetime.combine(class_date, start_time), timezone.get_current_timezone())
    if new_start <= now:
        raise ValidationError("修改後的課程必須安排在未來。 / A rescheduled class must be in the future.")
    targets = [session]
    if scope == "following" and session.recurrence_group:
        targets = list(
            ClassSession.objects.select_for_update().filter(
                recurrence_group=session.recurrence_group,
                class_date__gte=session.class_date,
                status=ClassSessionStatus.SCHEDULED,
            ).order_by("class_date", "start_time")
        )
        if any(target.attendances.exists() or target.class_records.exists() for target in targets):
            raise ValidationError("後續課程已有活動紀錄，請改為只修改這堂。 / A later class already has activity; edit this class only.")
    target_ids = [target.pk for target in targets]
    day_shift = class_date - session.class_date
    updated = []
    for target in targets:
        target_date = target.class_date + day_shift
        if target_date > target.pairing.semester.ends_on or target_date < target.pairing.semester.starts_on:
            raise ValidationError("修改後的日期超出本學期。 / A changed date falls outside the semester.")
        _validate_schedule_quota(
            pairing=target.pairing,
            class_date=target_date,
            duration=duration,
            exclude_session_ids=target_ids,
        )
        target.class_date = target_date
        target.start_time = start_time
        target.duration = duration
        target.full_clean()
        target.save(update_fields=["class_date", "start_time", "duration", "updated_at"])
        updated.append(target)
        target_ids.remove(target.pk)
    return updated


def _makeup_count(*, user, semester, model):
    return model.objects.filter(
        **{"participant" if model is Attendance else "author": user},
        session__pairing__semester=semester,
        is_makeup=True,
    ).count()


@transaction.atomic
def check_in(*, session_id, participant, reason="", now=None):
    now = now or timezone.now()
    session = ClassSession.objects.select_for_update().select_related("pairing__semester", "pairing__tutor", "pairing__tutee").get(pk=session_id)
    _counterpart(session, participant)
    if session.status != ClassSessionStatus.SCHEDULED:
        raise ValidationError("已取消的課程無法簽到。 / A cancelled class cannot be checked into.")
    if Attendance.objects.filter(session=session, participant=participant).exists():
        raise ValidationError("您已完成簽到。 / You have already checked in.")
    if now < session.starts_at - timedelta(minutes=10):
        raise ValidationError("上課前 10 分鐘才開放簽到。 / Check-in opens 10 minutes before class.")
    if now > session.pairing.semester.makeup_deadline_at:
        raise ValidationError("已超過補簽到截止時間。 / The makeup check-in deadline has passed.")
    is_makeup = now > session.ends_at + timedelta(minutes=30)
    if is_makeup:
        if not reason.strip():
            raise ValidationError("補簽到請填寫原因。 / A reason is required for makeup check-in.")
        if participant.role == Role.TUTOR and not session.pairing.semester.makeup_extended_until and _makeup_count(user=participant, semester=session.pairing.semester, model=Attendance) >= MAX_MAKEUP_PER_TYPE:
            raise ValidationError("本學期補簽到已達 5 次上限。 / The semester limit of five makeup check-ins has been reached.")
    attendance = Attendance.objects.create(
        session=session, participant=participant, signed_at=now, is_makeup=is_makeup, makeup_reason=reason.strip()
    )
    return attendance


@transaction.atomic
def cancel_check_in(*, session_id, actor, target):
    """老師取消已簽到的紀錄(自己或學生的)。已填課堂紀錄或審核通過後不可取消。"""
    session = ClassSession.objects.select_for_update().select_related("pairing__semester", "pairing__tutor", "pairing__tutee").get(pk=session_id)
    if actor.pk != session.pairing.tutor_id:
        raise ValidationError("只有老師可以取消簽到。 / Only the teacher can cancel a check-in.")
    if target.pk not in (session.pairing.tutor_id, session.pairing.tutee_id):
        raise ValidationError("對象不是這堂課的參與者。 / The target is not a participant in this class.")
    if session.status != ClassSessionStatus.SCHEDULED:
        raise ValidationError("已取消的課程無法變更簽到。 / A cancelled class cannot be changed.")
    attendance = Attendance.objects.filter(session=session, participant=target).first()
    if attendance is None:
        raise ValidationError("此人尚未簽到。 / This person has not checked in.")
    if ClassRecord.objects.filter(session=session, author=target).exists():
        raise ValidationError("已填寫課堂紀錄，無法取消簽到。 / A class record already exists, so the check-in cannot be cancelled.")
    review = getattr(session, "class_review", None)
    if review and review.status == ClassReviewStatus.APPROVED:
        raise ValidationError("審核通過的課堂無法取消簽到。 / An approved class cannot have its check-in cancelled.")
    attendance_id = attendance.pk
    was_makeup = attendance.is_makeup
    attendance.delete()
    AuditLog.record(
        actor=actor,
        target_user=target,
        event_type="CLASS_CHECK_IN_CANCELLED",
        description="老師取消簽到 / Teacher cancelled a check-in",
        metadata={"session_id": session.pk, "attendance_id": attendance_id, "was_makeup": was_makeup, "own": actor.pk == target.pk},
    )


@transaction.atomic
def submit_class_record(*, session_id, author, data, reason="", now=None):
    now = now or timezone.now()
    session = ClassSession.objects.select_for_update().select_related("pairing__semester", "pairing__tutor", "pairing__tutee").get(pk=session_id)
    _counterpart(session, author)
    if session.status != ClassSessionStatus.SCHEDULED:
        raise ValidationError("已取消的課程無法提交紀錄。 / A cancelled class cannot receive records.")
    if now < session.ends_at:
        raise ValidationError("課堂結束後才可提交課堂紀錄。 / Class records open after class ends.")
    existing = ClassRecord.objects.filter(session=session, author=author).first()
    # 2026-10-05(使用者要求「如果審核通過的課堂時數，就不能再更新，不然會有人一直送」):
    # 一旦管理員審核通過,課堂時數已經算入有效時數,編輯自己的紀錄不應該再把審核打回重審
    # (舊規則允許無限次編輯,每次都會把 ClassReview 退回 WAITING 要求重新走一次互相確認
    # +管理員審核,等於開放無上限重送)。只鎖 APPROVED——REJECTED/REVISE 本來就需要
    # (或至少允許)重新編輯補正,不受影響。管理員若透過「撤回」把這筆決定刪除,狀態會退回
    # PENDING,鎖定自然解除,不需要另外處理。
    if existing:
        review = getattr(session, "class_review", None)
        if review and review.status == ClassReviewStatus.CONTACT_OFFICE and author.role == Role.TUTOR:
            raise ValidationError(
                "此課堂紀錄已鎖定，須先聯繫管理員預約諮詢後才能再次補正送審。 / "
                "This record is locked — contact the administrator for a consultation before resubmitting."
            )
        if review and review.status == ClassReviewStatus.APPROVED:
            raise ValidationError(
                "審核通過的課堂紀錄無法再修改,如需更正請聯絡系辦撤回審核結果。 / "
                "An approved class record can no longer be edited — contact the department office to revert the decision first."
            )
    # 2026-09-16:課堂紀錄須在課堂結束後才可提交(防止提早偷寫)。
    # 2026-10-29(使用者要求):「是否算補登」的界線改回下課後 24 小時內都算準時,
    # 取代 2026-09-16 起的「上課當天 23:59:59 前」規則;超過 24 小時才算補登。
    is_makeup = now > session.ends_at + timedelta(hours=24)
    if now > session.pairing.semester.makeup_deadline_at:
        raise ValidationError("已超過補課堂紀錄截止時間。 / The makeup record deadline has passed.")
    if is_makeup and not existing:
        if not reason.strip():
            raise ValidationError("補課堂紀錄請填寫原因。 / A reason is required for a makeup record.")
        if author.role == Role.TUTOR and not session.pairing.semester.makeup_extended_until and _makeup_count(user=author, semester=session.pairing.semester, model=ClassRecord) >= MAX_MAKEUP_PER_TYPE:
            raise ValidationError("本學期補課堂紀錄已達 5 次上限。 / The semester limit of five makeup records has been reached.")
    record, _ = ClassRecord.objects.update_or_create(
        session=session,
        author=author,
        defaults={**data, "is_makeup": existing.is_makeup if existing else is_makeup, "makeup_reason": existing.makeup_reason if existing else reason.strip()},
    )
    # 2026-10-05(使用者要求「重新送審時列出 tutor/tutee 所有編輯/更新內容,前後都要,這樣
    # 比較好對比」):每次成功儲存(含第一次建立)都留一筆快照,而不是只在「編輯」時才存——
    # 這樣畫面上把連續兩筆快照放在一起比對,就能看出最初版本跟後來改了什麼,不需要額外的
    # diff 邏輯或另外處理「第一筆沒有前一版可比」的特殊情況。
    ClassRecordRevision.objects.create(
        record=record,
        author=author,
        location=record.location,
        topic=record.topic,
        content=record.content,
        materials_used=record.materials_used,
        individual_progress=record.individual_progress,
        remarks=record.remarks,
        evidence_links=record.evidence_links,
    )
    if existing:
        # 2026-10-19(使用者要求「第一次填寫課堂紀錄需要雙方確認，過後的每一次更新就
        # 不用等待雙方確認」,取代 2026-09-10/2026-10-01 的舊規則):只有「第一次送出」
        # (existing 為 None,這是該作者第一次對這堂課提交紀錄)才需要走完整的互相確認
        # 流程——`existing` 非空代表這是對已存在紀錄的「更新」(不論第幾次編輯),一律
        # 不再要求重新等待對方確認:不刪除對方既有的確認,也不把狀態退回 WAITING。若審
        # 核已經是終局決定(REJECTED/REVISE;APPROVED 在上方已被擋下不可編輯,不會走到
        # 這裡),直接退回 PENDING 讓管理員依最新內容重新審核,略過「等待雙方重新確認」
        # 這個中間狀態——`review_class_session()` 一律只從 PENDING 狀態受理決定,所以
        # 這裡進入 REJECTED/REVISE 之前一定已經有過 2 筆有效確認,直接退回 PENDING 跟
        # 下面 `_sync_class_review()` 依現有(未被刪除)確認筆數重新計算的結果一致,不會
        # 錯誤放行尚未真正確認過的課程。
        review, _ = ClassReview.objects.get_or_create(session=session)
        if review.status in {ClassReviewStatus.REJECTED, ClassReviewStatus.REVISE}:
            review.status = ClassReviewStatus.PENDING
            review.reviewed_by = None
            # review_note 清空不會遺失過去的意見——每次 review_class_session() 成功時
            # 都會在 ClassReviewDecision 另外留一筆快照,畫面上的「上一則留言」與「完整
            # 審核紀錄」改讀那張表,不再依賴這裡保留一份容易混淆語意的殘留值(review_note
            # 清空後才真正代表「目前沒有決定中的意見」)。
            review.review_note = ""
            review.reviewed_at = None
            review.save(update_fields=["status", "reviewed_by", "review_note", "reviewed_at", "updated_at"])
    # 2026-10-19 起,第一次送出(existing 為 None)不再需要主動刪除對方的確認——
    # confirm_counterpart() 本來就要求「對方的紀錄已經存在」才能確認,第一次送出時這筆
    # 紀錄根本還不存在,不可能已經有對方對它的確認,這裡的刪除向來是沒有實際效果的
    # 防禦寫法,直接省略。`_sync_class_review()` 一律呼叫,讓審核狀態永遠跟目前真正的
    # 確認筆數同步(對編輯而言,確認筆數現在維持不變;對第一次送出而言,維持原本的計算)。
    _sync_class_review(session)
    return record


CLASS_RECORD_DIFF_FIELDS = [
    ("location", "上課地點 / Location"),
    ("topic", "本次教學目標 / Teaching goal"),
    ("content", "本日教學範圍與完整流程 / Teaching scope and complete process"),
    ("materials_used", "使用之教材、教具及設備 / Materials and equipment used"),
    ("individual_progress", "個別學習情形 / Individual learning progress"),
    ("remarks", "心得回饋或改善方法 / Reflections and improvement methods"),
    ("evidence_links", "佐證連結 / Evidence links"),
]


def class_record_revision_diffs(record):
    """2026-10-05(使用者要求「只要顯示更新的欄位，第一次填寫就不用顯示，這樣看起來才
    不會亂亂的」):`ClassRecordRevision.objects.all()`(見 `submit_class_record()`)是
    每次儲存的完整內容快照,不是 diff——這裡把連續兩筆快照相減,只留下真的有變動的欄位,
    且**跳過最早那一筆**(沒有更早的版本可以比較,不算「更新」,是初次填寫)。相鄰兩筆
    內容完全相同(極少見,例如重新送出但什麼都沒改)時這筆也不會出現在結果裡,因為沒有
    任何欄位真的變動。回傳依時間新到舊排序(與 `.revisions.all()` 既有排序一致)。"""
    revisions = list(record.revisions.all())
    diffs = []
    for newer, older in zip(revisions, revisions[1:]):
        changes = []
        for field, label in CLASS_RECORD_DIFF_FIELDS:
            old_value = getattr(older, field)
            new_value = getattr(newer, field)
            if field == "evidence_links":
                old_value = "\n".join(old_value)
                new_value = "\n".join(new_value)
            if old_value != new_value:
                changes.append({"label": label, "old": old_value, "new": new_value})
        if changes:
            diffs.append({"created_at": newer.created_at, "changes": changes})
    return diffs


def _sync_class_review(session):
    """Keep the session's ClassReview status in step with mutual confirmation.

    2026-09-10 (user-requested): every class now needs admin approval on top of mutual
    confirmation to count as valid hours, not just late/makeup ones as before — so this
    runs unconditionally for every session, not only when a makeup attendance/record is
    involved (see the removed has_makeup gate in prior versions of this function)."""
    review, _ = ClassReview.objects.get_or_create(session=session)
    if review.tutor_side_only:
        tutor_id = session.pairing.tutor_id
        confirmed = (
            session.attendances.filter(participant_id=tutor_id).exists()
            and session.class_records.filter(author_id=tutor_id).exists()
        )
    else:
        confirmed = session.confirmations.filter(
            status=ConfirmationStatus.CONFIRMED, attendance_confirmed=True, record_confirmed=True
        ).count() == 2
    target = ClassReviewStatus.PENDING if confirmed else ClassReviewStatus.WAITING
    decided_statuses = {
        ClassReviewStatus.APPROVED, ClassReviewStatus.REJECTED, ClassReviewStatus.REVISE, ClassReviewStatus.CONTACT_OFFICE,
    }
    if review.status not in decided_statuses and review.status != target:
        review.status = target
        # 離開 PENDING 就不再是「待討論」,避免之後又回到 PENDING 時殘留舊標記。
        review.discussion_flagged_at = None
        review.discussion_flagged_by = None
        review.save(update_fields=["status", "discussion_flagged_at", "discussion_flagged_by", "updated_at"])


@transaction.atomic
def confirm_counterpart(*, session_id, reviewer, status, note=""):
    session = ClassSession.objects.select_for_update().select_related("pairing__tutor", "pairing__tutee").get(pk=session_id)
    subject = _counterpart(session, reviewer)
    # 2026-10-05(使用者要求「確認對方的簽到與課堂紀錄的三個按鈕也可以隱藏，只要留確認
    # 紀錄結果就好，以防有人手癢去點」):比照 submit_class_record() 同一道鎖
    # (ClassReview.status == APPROVED 後不可再變更),理由相同——課堂時數已經算入有效
    # 時數,不該再被重新確認觸發任何變動。伺服器端這道擋同時也是畫面上隱藏按鈕背後真正
    # 的把關,不只是前端不顯示而已。
    review = getattr(session, "class_review", None)
    if review and review.status == ClassReviewStatus.APPROVED:
        raise ValidationError(
            "審核通過的課堂時數無法再變更確認結果。 / Hours already approved can no longer be re-confirmed."
        )
    if status not in ConfirmationStatus.values:
        raise ValidationError("確認狀態不正確。 / Invalid confirmation status.")
    if not Attendance.objects.filter(session=session, participant=subject).exists() or not ClassRecord.objects.filter(session=session, author=subject).exists():
        raise ValidationError("對方尚未完成簽到與課堂紀錄。 / The other participant has not completed attendance and record.")
    if status != ConfirmationStatus.CONFIRMED and not note.strip():
        raise ValidationError("請說明需要修改或回報的問題。 / Please describe the revision or issue.")
    confirmation, _ = ClassConfirmation.objects.update_or_create(
        session=session,
        reviewer=reviewer,
        defaults={
            "subject": subject,
            "attendance_confirmed": status == ConfirmationStatus.CONFIRMED,
            "record_confirmed": status == ConfirmationStatus.CONFIRMED,
            "status": status,
            "note": note.strip(),
        },
    )
    _sync_class_review(session)
    return confirmation


def class_is_valid(session, viewer=None):
    """2026-09-10 (user-requested): every session now requires an approved ClassReview
    to count as valid hours, in addition to mutual confirmation — regardless of whether
    it was completed on time or as a makeup. Previously only makeup sessions needed this
    extra admin approval step; on-time sessions became valid as soon as both parties
    confirmed. See CLAUDE.md 4.6."""
    if session.status != ClassSessionStatus.SCHEDULED:
        return False
    review = getattr(session, "class_review", None)
    if review is not None and review.tutor_side_only:
        # 僅認列老師端:學生(viewer 為該堂學生)不承認、不計時數;其餘情況看老師端是否齊全。
        if viewer is not None and viewer.pk == session.pairing.tutee_id:
            return False
        tutor_id = session.pairing.tutor_id
        return (
            any(a.participant_id == tutor_id for a in session.attendances.all())
            and any(r.author_id == tutor_id for r in session.class_records.all())
            and review.status == ClassReviewStatus.APPROVED
        )
    if session.attendances.count() != 2 or session.class_records.count() != 2:
        return False
    if session.confirmations.filter(
        status=ConfirmationStatus.CONFIRMED, attendance_confirmed=True, record_confirmed=True
    ).count() != 2:
        return False
    return hasattr(session, "class_review") and session.class_review.status == ClassReviewStatus.APPROVED


#: 2026-10-01(使用者要求新增「待補正 / Revise」,跟「未通過」區分開來):
#: Admin 審核課程時可以選擇的三種終局結果。
CLASS_REVIEW_DECISIONS = {
    ClassReviewStatus.APPROVED, ClassReviewStatus.REJECTED, ClassReviewStatus.REVISE, ClassReviewStatus.CONTACT_OFFICE,
}

#: 2026-11-01(使用者要求):單堂課累計幾次待補正後,管理員可選「請聯繫系辦」。
CONTACT_OFFICE_REVISE_THRESHOLD = 5
CONTACT_OFFICE_NOTE = (
    "此課堂紀錄經管理員退回補正達5次，須先聯繫管理員預約諮詢（mpts.tcsl2026@gmail.com），"
    "完成諮詢後，方可再次補正送審。"
)
CONTACT_OFFICE_UNLOCK_NOTE = "已完成諮詢，請依諮詢結果補正課堂紀錄後再次送審。"


def class_review_can_contact_office(review):
    """累計待補正達門檻、且這堂課從未被鎖過(解鎖後的最後一次送審不再出現這個選項)。"""
    statuses = list(review.decisions.values_list("status", flat=True))
    return (
        statuses.count(ClassReviewStatus.REVISE) >= CONTACT_OFFICE_REVISE_THRESHOLD
        and ClassReviewStatus.CONTACT_OFFICE not in statuses
    )


@transaction.atomic
def review_class_session(*, session_id, admin, decision, note=""):
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以審核課程。 / Only administrators may review classes.")
    if decision not in CLASS_REVIEW_DECISIONS:
        raise ValidationError("請選擇有效的審核結果。 / Select a valid review decision.")
    review = ClassReview.objects.select_for_update().select_related(
        "session__pairing__tutor", "session__pairing__tutee"
    ).get(session_id=session_id)
    if review.status != ClassReviewStatus.PENDING:
        raise ValidationError("此課程尚未進入可審核狀態。 / This class is not ready for review.")
    # 2026-10-21(使用者要求審核意見支援粗體/斜體/顏色):前端送來的是 HTML,一律用白名單
    # 重建後才存,不信任前端內容。
    if decision == ClassReviewStatus.CONTACT_OFFICE:
        if not class_review_can_contact_office(review):
            raise ValidationError("此課程尚未達到可請聯繫系辦的條件。 / This class is not eligible for the contact-admin step.")
        note = CONTACT_OFFICE_NOTE
    note = sanitize_rich_text(note)
    if len(note) > MAX_RICH_NOTE_LENGTH:
        raise ValidationError("審核意見過長。 / Review comments are too long.")
    review.status = decision
    review.reviewed_by = admin
    review.review_note = note
    review.reviewed_at = timezone.now()
    review.discussion_flagged_at = None
    review.discussion_flagged_by = None
    review.contact_unlocked_at = None
    review.save(update_fields=[
        "status", "reviewed_by", "review_note", "reviewed_at",
        "discussion_flagged_at", "discussion_flagged_by", "contact_unlocked_at", "updated_at",
    ])
    # 2026-10-01(使用者要求「如果是通過/待補正也要接列出所有審核紀錄」):額外寫入一筆
    # 不受後續重置/撤回影響的歷史快照,讓畫面能列出這堂課完整的審核歷程(例如先被要求
    # 補正兩次、第三次才通過),不是只看得到「目前這一次」的決定。
    ClassReviewDecision.objects.create(review=review, status=review.status, note=review.review_note, reviewed_by=admin)
    # 2026-09-16(使用者要求):課程審核的核准/不核准/撤回原本完全沒有稽核紀錄,補上與其餘
    # 審核類操作(口語能力審核、解除配對)一致的 AuditLog;比照 create_admin_pairing() 的
    # 既有慣例,target_user 用 tutee、metadata 另外帶 tutor/tutee 學號方便查詢。
    AuditLog.record(
        actor=admin,
        target_user=review.session.pairing.tutee,
        event_type="CLASS_REVIEWED",
        description="課程審核完成 / Class review completed",
        metadata={
            "session_id": review.session_id,
            "tutor": review.session.pairing.tutor.username,
            "tutee": review.session.pairing.tutee.username,
            "result": review.status,
        },
    )
    return review


@transaction.atomic
def set_class_review_discussion_flag(*, session_id, admin, flagged):
    """2026-10-21(使用者要求):把有問題、要留到開會討論的 PENDING 課程移進/移出 Admin 專屬的
    「待討論」放置區。只動一個內部標記,不改 status,老師/學生端完全看不出差別。"""
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以整理課程審核。 / Only administrators may organize class reviews.")
    review = ClassReview.objects.select_for_update().select_related(
        "session__pairing__tutor", "session__pairing__tutee"
    ).get(session_id=session_id)
    if review.status != ClassReviewStatus.PENDING:
        raise ValidationError("只有等待管理員核准的課程可以移到待討論。 / Only classes awaiting admin approval can be moved to discussion.")
    if flagged:
        review.discussion_flagged_at = timezone.now()
        review.discussion_flagged_by = admin
    else:
        review.discussion_flagged_at = None
        review.discussion_flagged_by = None
    review.save(update_fields=["discussion_flagged_at", "discussion_flagged_by", "updated_at"])
    AuditLog.record(
        actor=admin,
        target_user=review.session.pairing.tutee,
        event_type="CLASS_REVIEW_DISCUSSION_FLAGGED" if flagged else "CLASS_REVIEW_DISCUSSION_UNFLAGGED",
        description="課程移到待討論 / Class moved to discussion" if flagged else "課程移回等待核准 / Class moved back to pending",
        metadata={
            "session_id": review.session_id,
            "tutor": review.session.pairing.tutor.username,
            "tutee": review.session.pairing.tutee.username,
        },
    )
    return review


@transaction.atomic
def delete_class_review_decision(*, decision_id, admin):
    # 2026-10-02(使用者要求「每個紀錄都要放撤回按鈕」「審核建議送出了，撤回這一筆，就
    # 不要留紀錄」):撤回不再只是把 ClassReview 本身的即時狀態退回 PENDING、同時在
    # ClassReviewDecision 留一筆「被撤回的決定」當歷史(舊版 revert_class_review() 的
    # 行為)——使用者要的是撤回這一筆意見後,這筆意見本身就不該再出現在審核紀錄裡,所以
    # 這裡直接把選定的 ClassReviewDecision 整筆刪除,取代原本只針對「目前這一次」的
    # session 層級撤回。每一筆歷史紀錄都各自可以撤回,不是只有最新一筆才有撤回按鈕。
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以撤回課程審核。 / Only administrators may revert a class review.")
    decision = ClassReviewDecision.objects.select_related(
        "review__session__pairing__tutor", "review__session__pairing__tutee"
    ).select_for_update().get(pk=decision_id)
    review = ClassReview.objects.select_for_update().get(pk=decision.review_id)
    latest = review.decisions.order_by("-created_at").first()
    is_latest = latest is not None and latest.pk == decision.pk
    session = decision.review.session
    tutor = session.pairing.tutor
    tutee = session.pairing.tutee
    decision_status = decision.status
    decision.delete()
    # 只有「撤回的剛好是目前這筆決定(最新一筆,而且目前狀態就是它造成的)」時,才需要把
    # ClassReview 本身退回 PENDING——撤回一筆已經被後面的決定蓋過去的舊紀錄(例如先被
    # 要求補正、後來通過了,這時撤回那筆「補正」)純粹只是清掉歷史,不影響目前的通過狀態。
    if is_latest and review.status in CLASS_REVIEW_DECISIONS:
        review.status = ClassReviewStatus.PENDING
        review.reviewed_by = None
        review.review_note = ""
        review.reviewed_at = None
        review.contact_unlocked_at = None
        review.save(update_fields=["status", "reviewed_by", "review_note", "reviewed_at", "contact_unlocked_at", "updated_at"])
    AuditLog.record(
        actor=admin,
        target_user=tutee,
        event_type="CLASS_REVIEW_DECISION_DELETED",
        description="課程審核紀錄已撤回刪除 / Class review decision reverted and deleted",
        metadata={
            "session_id": session.pk,
            "tutor": tutor.username,
            "tutee": tutee.username,
            "decision_status": decision_status,
        },
    )
    return review


@transaction.atomic
def report_class_alert(*, session_id, reporter, reason, note="", now=None):
    now = now or timezone.now()
    session = ClassSession.objects.select_for_update().select_related(
        "pairing__tutor", "pairing__tutee"
    ).get(pk=session_id)
    subject = _counterpart(session, reporter)
    if session.status != ClassSessionStatus.SCHEDULED:
        raise ValidationError("已取消的課程無法通報。 / A cancelled class cannot be reported.")
    if reason not in ClassAlertReason.values:
        raise ValidationError("請選擇通報原因。 / Select an alert reason.")
    if now < session.starts_at or now > session.ends_at:
        raise ValidationError("課堂通報僅於上課時間內開放。 / Class alerts are available only during class time.")
    if ClassAlert.objects.filter(session=session, reporter=reporter, status=ClassAlertStatus.ACTIVE).exists():
        raise ValidationError("您已有一筆待處理的課堂通報。 / You already have an active class alert.")
    if reason == ClassAlertReason.OTHER and not note.strip():
        raise ValidationError("選擇其他緊急狀況時請填寫說明。 / Add a note when selecting another urgent issue.")
    return ClassAlert.objects.create(
        session=session, reporter=reporter, subject=subject, reason=reason, note=note.strip()
    )


@transaction.atomic
def cancel_class_alert(*, alert_id, reporter):
    alert = ClassAlert.objects.select_for_update().get(pk=alert_id)
    if alert.reporter_id != reporter.pk or alert.status != ClassAlertStatus.ACTIVE:
        raise ValidationError("此課堂通報無法取消。 / This class alert cannot be cancelled.")
    alert.status = ClassAlertStatus.CANCELLED
    alert.cancelled_at = timezone.now()
    alert.save(update_fields=["status", "cancelled_at"])
    return alert


@transaction.atomic
def resolve_class_alert(*, alert_id, admin, note=""):
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以處理課堂通報。 / Only administrators may resolve class alerts.")
    alert = ClassAlert.objects.select_for_update().get(pk=alert_id)
    if alert.status != ClassAlertStatus.ACTIVE:
        raise ValidationError("此課堂通報已無法標記為已處理。 / This class alert can no longer be resolved.")
    alert.status = ClassAlertStatus.RESOLVED
    alert.resolved_by = admin
    alert.resolved_at = timezone.now()
    alert.resolution_note = note.strip()
    alert.save(update_fields=["status", "resolved_by", "resolved_at", "resolution_note"])
    return alert


@transaction.atomic
def revert_class_alert_resolution(*, alert_id, admin):
    """撤回「已紀錄」:誤按時退回待處理(ACTIVE),清空紀錄人/時間/備註。"""
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以撤回課堂通報紀錄。 / Only administrators may revert class alert logs.")
    alert = ClassAlert.objects.select_for_update().get(pk=alert_id)
    if alert.status != ClassAlertStatus.RESOLVED:
        raise ValidationError("此課堂通報不是已紀錄狀態，無法撤回。 / This class alert is not logged, so it cannot be reverted.")
    # 部分唯一約束:同一通報者對同一堂課只能有一筆 ACTIVE
    if ClassAlert.objects.filter(
        session_id=alert.session_id, reporter_id=alert.reporter_id, status=ClassAlertStatus.ACTIVE
    ).exists():
        raise ValidationError(
            "通報者對這堂課已有另一筆待處理通報，無法撤回。 / The reporter already has another active alert for this class."
        )
    alert.status = ClassAlertStatus.ACTIVE
    alert.resolved_by = None
    alert.resolved_at = None
    alert.resolution_note = ""
    alert.save(update_fields=["status", "resolved_by", "resolved_at", "resolution_note"])
    return alert


@transaction.atomic
def submit_incident_report(*, reporter, category, content, attachment=None):
    # 2026-09-11(使用者要求):不接受任何課程/對象——跟當堂課有關的問題已有 ClassAlert
    # (課堂通報)可用,異常回報保留給其餘所有情境,完全自由填寫分類與內容。
    if category not in IncidentReportCategory.values:
        raise ValidationError("請選擇回報分類。 / Select a report category.")
    content = content.strip()
    if not content:
        raise ValidationError("請填寫回報內容。 / Report content is required.")
    if attachment:
        validate_qualification_file(attachment)
    return IncidentReport.objects.create(
        reporter=reporter,
        category=category,
        content=content,
        attachment=attachment,
    )


@transaction.atomic
def add_incident_report_reply(*, report_id, reporter, content):
    """通報者在自己送出的回報下方追加補充內容(2026-10-01 新增,使用者要求)。

    只有原通報者可以追加,管理員不透過這裡回應(仍用既有的 `resolve_incident_report()`
    留言)。若這則回報先前已被標記「已紀錄」,追加回覆會把狀態改回「待處理」,提醒
    管理員有新內容(2026-10-01 使用者確認採用這個行為)——`resolution_note`/
    `resolved_by`/`resolved_at` 刻意保留不清空,讓管理員仍看得到先前的處理紀錄。
    """
    report = IncidentReport.objects.select_for_update().get(pk=report_id)
    if report.reporter_id != reporter.pk:
        raise ValidationError("只能在自己送出的回報下方追加回覆。 / You may only reply to your own report.")
    content = content.strip()
    if not content:
        raise ValidationError("請填寫回覆內容。 / Reply content is required.")
    reply = IncidentReportReply.objects.create(report=report, content=content)
    if report.status == IncidentReportStatus.RESOLVED:
        report.status = IncidentReportStatus.PENDING
        report.save(update_fields=["status"])
    return reply


@transaction.atomic
def resolve_incident_report(*, report_id, admin, note=""):
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以處理異常回報。 / Only administrators may resolve incident reports.")
    report = IncidentReport.objects.select_for_update().get(pk=report_id)
    if report.status != IncidentReportStatus.PENDING:
        raise ValidationError("此異常回報已處理過。 / This incident report has already been resolved.")
    report.status = IncidentReportStatus.RESOLVED
    report.resolved_by = admin
    report.resolved_at = timezone.now()
    report.resolution_note = note.strip()
    report.save(update_fields=["status", "resolved_by", "resolved_at", "resolution_note"])
    return report


@transaction.atomic
def unlock_class_review(*, session_id, admin):
    """2026-11-01(使用者要求):管理員手動解鎖「聯繫管理員」的課堂,回到待補正讓老師補交一次。"""
    if admin.role != Role.ADMIN:
        raise ValidationError("只有管理員可以解鎖。 / Only administrators may unlock.")
    review = ClassReview.objects.select_for_update().select_related(
        "session__pairing__tutor", "session__pairing__tutee"
    ).get(session_id=session_id)
    if review.status != ClassReviewStatus.CONTACT_OFFICE:
        raise ValidationError("此課程目前沒有被鎖定。 / This class is not locked.")
    # 2026-11-01(使用者要求):解鎖視同一筆「待補正」決定,意見固定為諮詢完成的提醒,
    # 並寫入審核紀錄;課程繼續留在「聯繫管理員」區塊直到下一次審核決定。
    now = timezone.now()
    review.status = ClassReviewStatus.REVISE
    review.reviewed_by = admin
    review.review_note = CONTACT_OFFICE_UNLOCK_NOTE
    review.reviewed_at = now
    review.contact_unlocked_at = now
    review.save(update_fields=["status", "reviewed_by", "review_note", "reviewed_at", "contact_unlocked_at", "updated_at"])
    ClassReviewDecision.objects.create(
        review=review, status=ClassReviewStatus.REVISE, note=CONTACT_OFFICE_UNLOCK_NOTE, reviewed_by=admin
    )
    session = review.session
    AuditLog.record(
        actor=admin,
        target_user=session.pairing.tutor,
        event_type="CLASS_REVIEW_UNLOCKED",
        description="管理員解鎖課堂紀錄,老師可補交一次 / Admin unlocked the class record for one more resubmission",
        metadata={"session_id": session.pk, "tutor": session.pairing.tutor.username, "tutee": session.pairing.tutee.username},
    )
