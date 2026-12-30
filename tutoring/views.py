from datetime import date, datetime, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from accounts.models import AuditLog, PartnerProgram, Role, RosterEntry, User

from .forms import (
    AdminMatchingExclusionForm, AdminPairingForm, ClassAlertForm, ClassDocumentUploadForm, ClassRecordForm, HoursDownloadForm,
    PairingMessageForm, RescheduleClassForm, ScheduleClassForm, SemesterCreateForm, SemesterSettingsForm,
    StandaloneIncidentReportForm,
)
from .models import (
    ClassAlert, ClassAlertStatus, ClassDocument, ClassRecord, ClassReviewStatus, ClassSession, IncidentReport,
    Pairing, PairingMessage, PairingStatus, Semester,
)
from .reporting import (
    build_excel_xlsx,
    build_export_csv,
    build_export_pdf,
    DEFAULT_DETAIL_FIELDS,
    build_hours_pdf,
    hour_report_data,
    normalize_export_fields,
    user_has_hour_records,
)
from .services import (
    set_class_review_discussion_flag,
    unlock_class_review,
    class_review_can_contact_office,
    acknowledge_pairing_release_notice,
    add_incident_report_reply,
    cancel_check_in,
    cancel_class,
    cancel_class_alert,
    cancel_invitation,
    check_in,
    class_is_valid,
    class_record_revision_diffs,
    confirm_counterpart,
    create_admin_pairing,
    create_matching_exclusion,
    delete_class_review_decision,
    export_unregistered_roster_for_program,
    export_users_for_program,
    respond_to_invitation,
    revoke_matching_exclusion,
    reschedule_class,
    report_class_alert,
    resolve_class_alert,
    revert_class_alert_resolution,
    resolve_incident_report,
    review_pairing_release_request,
    revert_pairing_release_decision,
    review_class_session,
    schedule_classes,
    send_invitation,
    submit_incident_report,
    submit_pairing_release_request,
    submit_class_record,
)


def _show_validation_error(request, error):
    messages.error(request, " ".join(error.messages))


@login_required
@require_POST
def save_semester(request, pk=None):
    if request.user.role != Role.ADMIN:
        raise Http404
    instance = get_object_or_404(Semester, pk=pk) if pk else None
    form_class = SemesterSettingsForm if instance else SemesterCreateForm
    form = form_class(request.POST, instance=instance, prefix=f"semester-{pk}" if pk else None)
    if form.is_valid():
        semester = form.save(commit=False)
        if instance is None:
            semester.is_active = True
        semester.save()
        form.save_m2m()
        AuditLog.record(
            actor=request.user,
            event_type="SEMESTER_UPDATED" if instance else "SEMESTER_CREATED",
            description="更新學期設定 / Semester settings saved",
            metadata={"semester_id": semester.pk},
        )
        messages.success(request, "學期設定已儲存。 / Semester settings saved.")
    else:
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
    return redirect(f"{reverse('accounts:dashboard')}#semesters")


@login_required
@require_POST
def save_certificate_open_dates(request):
    """Admin「證明開放日期」卡片:每個啟用學期各自指定證明開放下載日(空白=結束後第 3 天)。"""
    if request.user.role != Role.ADMIN:
        raise Http404
    parsed = {}
    for semester in Semester.objects.filter(is_active=True):
        key = f"open_on_{semester.pk}"
        if key not in request.POST:
            continue
        raw = request.POST.get(key, "").strip()
        try:
            parsed[semester.pk] = (semester, timezone.make_aware(datetime.strptime(raw, "%Y-%m-%dT%H:%M")) if raw else None)
        except ValueError:
            messages.error(request, f"{semester.name_zh}：日期時間格式不正確。 / Invalid date or time.")
            return redirect(f"{reverse('accounts:dashboard')}#semesters")
    changed = []
    for semester, value in parsed.values():
        if semester.hours_download_opens_at != value:
            old = semester.hours_download_opens_at
            semester.hours_download_opens_at = value
            semester.save(update_fields=["hours_download_opens_at"])
            changed.append({"semester_id": semester.pk, "old": old.isoformat() if old else None, "new": value.isoformat() if value else None})
    if changed:
        AuditLog.record(
            actor=request.user,
            event_type="SEMESTER_CERTIFICATE_OPEN_DATE_SET",
            description="設定證明開放下載日 / Certificate open dates set",
            metadata={"changes": changed},
        )
    messages.success(request, "證明開放日期已儲存。 / Certificate open dates saved.")
    return redirect(f"{reverse('accounts:dashboard')}#semesters")


@login_required
@require_POST
def archive_semester(request, pk):
    if request.user.role != Role.ADMIN:
        raise Http404
    semester = get_object_or_404(Semester, pk=pk, is_active=True)
    if semester.ends_on >= timezone.localdate():
        messages.error(request, "學期結束後才能刪除設定。 / Settings can be removed after the semester ends.")
    else:
        semester.is_active = False
        semester.save(update_fields=["is_active"])
        AuditLog.record(
            actor=request.user,
            event_type="SEMESTER_ARCHIVED",
            description="刪除過期學期設定 / Expired semester setting removed",
            metadata={"semester_id": semester.pk},
        )
        messages.success(request, "學期設定已刪除，歷史時數資料仍會保留。 / Setting removed; hour records were preserved.")
    return redirect(f"{reverse('accounts:dashboard')}#semesters")


@login_required
@require_POST
def delete_semester(request, pk):
    if request.user.role != Role.ADMIN:
        raise Http404
    semester = get_object_or_404(Semester, pk=pk)
    if Pairing.objects.filter(semester=semester).exists():
        messages.error(
            request,
            "此學期已有配對資料，無法刪除，請改用編輯修改日期。 / "
            "This semester already has pairings and cannot be deleted; use edit instead.",
        )
    else:
        semester_id = semester.pk
        semester.delete()
        AuditLog.record(
            actor=request.user,
            event_type="SEMESTER_DELETED",
            description="刪除學期設定（尚無配對資料） / Semester setting deleted (no pairings yet)",
            metadata={"semester_id": semester_id},
        )
        messages.success(request, "學期設定已刪除。 / Semester setting deleted.")
    return redirect(f"{reverse('accounts:dashboard')}#semesters")


@login_required
@require_POST
def save_class_document(request, pk=None):
    if request.user.role != Role.ADMIN:
        raise Http404
    instance = get_object_or_404(ClassDocument, pk=pk) if pk else None
    form = ClassDocumentUploadForm(
        request.POST, request.FILES, instance=instance, prefix=f"document-{pk}" if pk else None
    )
    if form.is_valid():
        document = form.save(commit=False)
        if instance is None:
            document.uploaded_by = request.user
        document.save()
        AuditLog.record(
            actor=request.user,
            event_type="CLASS_DOCUMENT_UPDATED" if instance else "CLASS_DOCUMENT_UPLOADED",
            description="更新上課文件 / Class document updated" if instance else "上傳上課文件 / Class document uploaded",
            metadata={"document_id": document.pk, "program": document.program.code, "title_zh": document.title_zh},
        )
        messages.success(request, "上課文件已儲存。 / Class document saved.")
    else:
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
    return redirect(f"{reverse('accounts:dashboard')}#class-documents")


@login_required
@require_POST
def delete_class_document(request, pk):
    if request.user.role != Role.ADMIN:
        raise Http404
    document = get_object_or_404(ClassDocument, pk=pk)
    document_id, program_code, title_zh = document.pk, document.program.code, document.title_zh
    document.delete()
    AuditLog.record(
        actor=request.user,
        event_type="CLASS_DOCUMENT_DELETED",
        description="刪除上課文件 / Class document deleted",
        metadata={"document_id": document_id, "program": program_code, "title_zh": title_zh},
    )
    messages.success(request, "上課文件已刪除。 / Class document deleted.")
    return redirect(f"{reverse('accounts:dashboard')}#class-documents")


def _pairing_for_participant(user, pk):
    pairing = get_object_or_404(
        Pairing.objects.select_related("semester", "tutor", "tutee"), pk=pk
    )
    if user.pk not in {pairing.tutor_id, pairing.tutee_id}:
        raise Http404
    return pairing


@login_required
@require_http_methods(["GET", "POST"])
def pairing_messages(request, pk):
    pairing = _pairing_for_participant(request.user, pk)
    counterpart = pairing.tutee if request.user.pk == pairing.tutor_id else pairing.tutor
    PairingMessage.objects.filter(pairing=pairing, read_at__isnull=True).exclude(sender=request.user).update(
        read_at=timezone.now()
    )
    form = PairingMessageForm(request.POST or None)
    if request.method == "POST":
        if pairing.status != PairingStatus.ACTIVE:
            messages.error(request, "已結束的配對只能查看歷史訊息。 / Ended pairings are read-only.")
        elif form.is_valid():
            row = form.save(commit=False)
            row.pairing, row.sender = pairing, request.user
            row.full_clean()
            row.save()
            return redirect("tutoring:pairing_messages", pk=pairing.pk)
    conversations = Pairing.objects.filter(
        Q(tutor=request.user) | Q(tutee=request.user)
    ).select_related("tutor", "tutee", "semester").order_by("-started_at")
    return render(request, "tutoring/messages.html", {
        "pairing": pairing, "counterpart": counterpart, "message_form": form,
        "message_rows": pairing.messages.select_related("sender"), "conversations": conversations,
    })


@login_required
@require_http_methods(["GET", "POST"])
def download_hours(request):
    # A signed-out user may submit the download form and then be redirected back
    # here with GET after login. Return them to the form instead of exposing a
    # confusing HTTP 405; actual PDF generation remains POST-only below.
    if request.method == "GET":
        return redirect(f"{reverse('accounts:dashboard')}#hours")
    if not user_has_hour_records(request.user):
        raise Http404
    form = HoursDownloadForm(request.POST, user=request.user)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect(f"{reverse('accounts:dashboard')}#hours")
    data = hour_report_data(
        request.user, form.cleaned_data["starts_on"], form.cleaned_data["ends_on"],
        program=form.cleaned_data.get("program"),
    )
    # 學生只有一頁摘要;老師第 1 頁摘要、第 2 頁起為時數明細(2026-12-30)。
    certificate_version = "summary" if request.user.role == Role.TUTEE else "combined"
    try:
        content = build_hours_pdf(
            data,
            version=certificate_version,
            detail_fields=form.cleaned_data.get("detail_fields") or DEFAULT_DETAIL_FIELDS,
            program=form.cleaned_data.get("program"),
            language=form.cleaned_data["language"],
        )
    except ValidationError as error:
        _show_validation_error(request, error)
        return redirect(f"{reverse('accounts:dashboard')}#hours")
    is_preview = request.POST.get("intent") == "preview"
    disposition = "inline" if is_preview else "attachment"
    response = HttpResponse(content, content_type="application/pdf")
    response["Content-Disposition"] = (
        f'{disposition}; filename="MPTS-certificate-{request.user.username}'
        f'-{form.cleaned_data["language"]}-{data["ends_on"]}.pdf"'
    )
    AuditLog.record(
        actor=request.user, target_user=request.user,
        event_type="HOURS_PDF_PREVIEWED" if is_preview else "HOURS_PDF_DOWNLOADED",
        description="預覽輔導時數紀錄 / Hours record previewed" if is_preview else "下載輔導時數紀錄 / Hours record downloaded",
        metadata={
            "starts_on": str(data["starts_on"]), "ends_on": str(data["ends_on"]),
            "hours": str(data["total"]), "version": certificate_version,
            "detail_fields": form.cleaned_data.get("detail_fields", []),
            "language": form.cleaned_data["language"],
        },
    )
    return response


@login_required
@require_POST
def export_excel(request):
    if request.user.role != Role.ADMIN:
        raise Http404
    program = PartnerProgram.objects.filter(pk=request.POST.get("program_id")).first()
    if not program:
        messages.error(request, "請選擇合作計畫。 / Select a partner program.")
        return redirect(f"{reverse('accounts:dashboard')}#export")

    audience = request.POST.get("audience", "tutors")
    registration = request.POST.get("registration", "all")
    if registration not in {"all", "registered", "unregistered"}:
        registration = "all"
    include_registered = registration in {"all", "registered"}
    include_unregistered = registration in {"all", "unregistered"}
    roster_entries = RosterEntry.objects.none()
    if audience in {"tutors", "tutees"}:
        audience_role = Role.TUTOR if audience == "tutors" else Role.TUTEE
        users = export_users_for_program(program, audience_role)
        if include_unregistered:
            roster_entries = export_unregistered_roster_for_program(program, audience_role)
    elif audience == "specific":
        user_ids = request.POST.getlist("user_ids") if include_registered else []
        roster_entry_ids = request.POST.getlist("roster_entry_ids") if include_unregistered else []
        users = export_users_for_program(program).filter(pk__in=user_ids)
        roster_entries = export_unregistered_roster_for_program(program).filter(pk__in=roster_entry_ids)
        if not users.exists() and not roster_entries.exists():
            messages.error(
                request,
                "請至少選擇一位屬於此計畫的使用者。 / Select at least one user in this program.",
            )
            return redirect(f"{reverse('accounts:dashboard')}#export")
    else:
        messages.error(request, "請選擇匯出對象。 / Select an export audience.")
        return redirect(f"{reverse('accounts:dashboard')}#export")
    if not include_registered:
        users = User.objects.none()
    period_mode = request.POST.get("period_mode", "semester")
    starts_on = ends_on = None
    semester = None
    if period_mode == "semester":
        semester = Semester.objects.filter(pk=request.POST.get("semester_id")).filter(
            Q(program=program) | Q(program__isnull=True)
        ).first()
        if not semester:
            messages.error(request, "請選擇學期。 / Select a semester.")
            return redirect(f"{reverse('accounts:dashboard')}#export")
        starts_on, ends_on = semester.starts_on, semester.ends_on
    elif period_mode == "range":
        try:
            starts_on = date.fromisoformat(request.POST.get("starts_on", ""))
            ends_on = date.fromisoformat(request.POST.get("ends_on", ""))
        except ValueError:
            messages.error(request, "請填寫完整日期範圍。 / Enter a complete date range.")
            return redirect(f"{reverse('accounts:dashboard')}#export")
        if starts_on > ends_on:
            messages.error(request, "開始日期不可晚於結束日期。 / Start date cannot be after end date.")
            return redirect(f"{reverse('accounts:dashboard')}#export")
    else:
        messages.error(request, "請選擇匯出期間。 / Select an export period.")
        return redirect(f"{reverse('accounts:dashboard')}#export")
    fields_were_submitted = request.POST.get("field_selection_present") == "1"
    export_fields = normalize_export_fields(
        request.POST.getlist("export_fields") if fields_were_submitted else None
    )
    if fields_were_submitted and not export_fields:
        messages.error(request, "請至少選擇一個匯出欄位。 / Select at least one export field.")
        return redirect(f"{reverse('accounts:dashboard')}#export")
    file_format = request.POST.get("file_format", "xlsx")
    if file_format == "csv":
        content = build_export_csv(
            users, starts_on=starts_on, ends_on=ends_on, fields=export_fields, program=program,
            roster_entries=roster_entries,
        )
        content_type = "text/csv"
    elif file_format == "pdf":
        content = build_export_pdf(
            users, starts_on=starts_on, ends_on=ends_on, fields=export_fields, program=program,
            roster_entries=roster_entries,
        )
        content_type = "application/pdf"
    else:
        file_format = "xlsx"
        content = build_excel_xlsx(
            users, starts_on=starts_on, ends_on=ends_on, fields=export_fields, program=program,
            roster_entries=roster_entries,
        )
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="MPTS-export-{timezone.localdate()}.{file_format}"'
    AuditLog.record(
        actor=request.user, event_type="ADMIN_EXCEL_EXPORTED",
        description="匯出輔導資料 / Tutoring data exported", metadata={
            "program_id": program.pk, "program_code": program.code,
            "audience": audience, "registration": registration, "users": users.count(),
            "unregistered_roster_entries": roster_entries.count(), "period_mode": period_mode,
            "semester_id": semester.pk if semester else None,
            "starts_on": str(starts_on), "ends_on": str(ends_on), "file_format": file_format,
            "fields": export_fields,
        },
    )
    return response


@login_required
@require_POST
def invite_tutee(request, user_id):
    if request.user.role != Role.TUTOR:
        raise Http404
    try:
        send_invitation(initiator=request.user, tutor_id=request.user.pk, tutee_id=user_id)
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "邀請已送出，對方需於五天內回覆。 / Invitation sent and will expire in five days.")
    return redirect(f"{reverse('accounts:dashboard')}#find-tutee")


@login_required
@require_POST
def invite_tutor(request, user_id):
    if request.user.role != Role.TUTEE:
        raise Http404
    try:
        send_invitation(initiator=request.user, tutor_id=user_id, tutee_id=request.user.pk)
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "邀請已送出，對方需於五天內回覆。 / Invitation sent and will expire in five days.")
    return redirect(f"{reverse('accounts:dashboard')}#find-tutor")


@login_required
@require_POST
def respond_invitation(request, pk):
    action = request.POST.get("action")
    if action not in {"accept", "reject"}:
        raise Http404
    try:
        pairing = respond_to_invitation(invitation_id=pk, responder=request.user, accept=action == "accept")
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        if pairing:
            messages.success(request, "已建立輔導配對！ / Tutoring match created!")
        else:
            messages.success(request, "已婉拒邀請。 / Invitation declined.")
    return redirect(f"{reverse('accounts:dashboard')}#invitations")


@login_required
@require_POST
def cancel_pending_invitation(request, pk):
    try:
        cancel_invitation(invitation_id=pk, actor=request.user)
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "邀請已取消。 / Invitation cancelled.")
    return redirect(f"{reverse('accounts:dashboard')}#invitations")


@login_required
@require_POST
def create_pairing(request):
    if request.user.role != Role.ADMIN:
        raise Http404
    form = AdminPairingForm(request.POST)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect(f"{reverse('accounts:dashboard')}#matching")
    try:
        create_admin_pairing(
            admin=request.user,
            tutor_id=form.cleaned_data["tutor"].pk,
            tutee_id=form.cleaned_data["tutee"].pk,
            semester_id=form.cleaned_data["semester"].pk,
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "已建立配對。 / Pairing created.")
    return redirect(f"{reverse('accounts:dashboard')}#matching")


@login_required
@require_POST
def create_exclusion(request):
    if request.user.role != Role.ADMIN:
        raise Http404
    form = AdminMatchingExclusionForm(request.POST)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect(f"{reverse('accounts:dashboard')}#matching-exclusions")
    try:
        create_matching_exclusion(
            admin=request.user,
            tutor_id=form.cleaned_data["tutor"].pk,
            tutee_id=form.cleaned_data["tutee"].pk,
            semester_id=form.cleaned_data["semester"].pk,
            reason=form.cleaned_data["reason"],
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "配對排除已生效。 / Matching exclusion is now active.")
    return redirect(f"{reverse('accounts:dashboard')}#matching-exclusions")


@login_required
@require_POST
def revoke_exclusion(request, pk):
    if request.user.role != Role.ADMIN:
        raise Http404
    try:
        revoke_matching_exclusion(admin=request.user, exclusion_id=pk)
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "配對排除已解除。 / Matching exclusion revoked.")
    return redirect(f"{reverse('accounts:dashboard')}#matching-exclusions")


@login_required
@require_POST
def request_pairing_release(request, pk):
    if request.user.role not in {Role.TUTOR, Role.TUTEE}:
        raise Http404
    try:
        release_request = submit_pairing_release_request(
            pairing_id=pk,
            requester=request.user,
            reason=request.POST.get("reason", ""),
            note=request.POST.get("note", ""),
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        if release_request.auto_resolve_at:
            messages.success(
                request,
                "解除申請已送出；若管理員 48 小時內未處理，系統將自動解除。\n"
                "Your request was submitted and will be released automatically after 48 hours if not reviewed.",
            )
        else:
            messages.success(
                request,
                "解除申請已送出，需由管理員審核。 / Your release request is awaiting administrator review.",
            )
    return redirect(f"{reverse('accounts:dashboard')}#overview")


@login_required
@require_POST
def acknowledge_pairing_release(request, pk):
    if request.user.role not in {Role.TUTOR, Role.TUTEE}:
        raise Http404
    try:
        acknowledge_pairing_release_notice(request_id=pk, user=request.user)
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    return redirect(f"{reverse('accounts:dashboard')}#overview")


@login_required
@require_POST
def review_pairing_release(request, pk):
    if request.user.role != Role.ADMIN:
        raise Http404
    action = request.POST.get("action")
    if action not in {"approve", "reject"}:
        raise Http404
    try:
        review_pairing_release_request(
            request_id=pk,
            admin=request.user,
            approve=action == "approve",
            note=request.POST.get("note", ""),
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "解除申請已完成處理。 / Pairing release request reviewed.")
    return redirect(f"{reverse('accounts:dashboard')}#pairing-releases")


@login_required
@require_POST
def revert_pairing_release(request, pk):
    if request.user.role != Role.ADMIN:
        raise Http404
    try:
        revert_pairing_release_decision(request_id=pk, admin=request.user)
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "已撤回這筆解除配對審核。 / This pairing release decision has been reverted.")
    return redirect(f"{reverse('accounts:dashboard')}#pairing-releases")


@login_required
@require_POST
def schedule_class(request):
    if request.user.role != Role.TUTOR:
        raise Http404
    form = ScheduleClassForm(request.POST, tutor=request.user)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect(f"{reverse('accounts:dashboard')}#schedule")
    try:
        sessions = schedule_classes(
            tutor=request.user,
            pairing=form.cleaned_data["pairing"],
            class_date=form.cleaned_data["class_date"],
            start_time=form.cleaned_data["start_time"],
            duration=form.cleaned_data["duration"],
            repeat_until=form.cleaned_data["repeat_until"] if form.cleaned_data["repeat_weekly"] else None,
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, f"已排入 {len(sessions)} 堂課。 / {len(sessions)} class(es) scheduled.")
    return redirect(f"{reverse('accounts:dashboard')}#schedule")


def _session_for_user(user, pk):
    queryset = ClassSession.objects.select_related(
        "pairing__semester", "pairing__tutor", "pairing__tutee"
    ).prefetch_related("attendances", "class_records", "confirmations")
    session = get_object_or_404(queryset, pk=pk)
    if user.role != Role.ADMIN and user.pk not in {session.pairing.tutor_id, session.pairing.tutee_id}:
        raise Http404
    return session


@login_required
def download_class_record_attachment(request, pk):
    record = get_object_or_404(ClassRecord.objects.select_related("session__pairing"), pk=pk)
    # Reuses the same session-participant-or-admin check as class_detail (which is where
    # this download link lives), so access to an attachment always matches access to the
    # class page it's shown on — including after the pairing has ended, since
    # _session_for_user doesn't gate on pairing status (batch 3 item 9: this mirrors the
    # existing "view class details after pairing ends" behavior rather than introducing a
    # new, undecided policy).
    _session_for_user(request.user, record.session_id)
    if not record.attachment:
        raise Http404
    AuditLog.record(
        actor=request.user, target_user=request.user, event_type="CLASS_RECORD_ATTACHMENT_DOWNLOADED",
        description="下載課堂紀錄附件 / Class record attachment downloaded",
        metadata={"record_id": record.pk, "session_id": record.session_id},
    )
    response = FileResponse(record.attachment.open("rb"), as_attachment=True, filename=record.attachment_filename)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
@require_http_methods(["GET", "POST"])
def class_detail(request, pk):
    session = _session_for_user(request.user, pk)
    if request.user.role == Role.ADMIN:
        tutor_attendance = next(
            (row for row in session.attendances.all() if row.participant_id == session.pairing.tutor_id), None
        )
        tutee_attendance = next(
            (row for row in session.attendances.all() if row.participant_id == session.pairing.tutee_id), None
        )
        tutor_record = next(
            (row for row in session.class_records.all() if row.author_id == session.pairing.tutor_id), None
        )
        tutee_record = next(
            (row for row in session.class_records.all() if row.author_id == session.pairing.tutee_id), None
        )
        # 2026-10-01(使用者回報「tutee沒有填寫課堂紀錄，tutor還可以確認無誤」):原本用
        # reviewer_id 篩選,等於拿「這個人審核別人的那筆確認」秀在「這個人自己提交資料」的
        # 卡片上——跟 admin_record_card.html 的 heading（老師/學生提交資料）語意顛倒。這裡
        # 要顯示的是「這個人的提交內容有沒有被對方確認」,必須用 subject_id(ClassConfirmation
        # 裡「被確認的對象」)篩選,才會跟卡片上顯示的那份紀錄對得起來。
        tutor_confirmation = next(
            (row for row in session.confirmations.all() if row.subject_id == session.pairing.tutor_id), None
        )
        tutee_confirmation = next(
            (row for row in session.confirmations.all() if row.subject_id == session.pairing.tutee_id), None
        )
        # 2026-10-05(使用者先要求「重新送審時列出 tutor/tutee 所有編輯/更新內容,前後都要,
        # 這樣比較好對比」,隨後又要求「只要顯示更新的欄位，第一次填寫就不用顯示，這樣看
        # 起來才不會亂亂的」):改用 class_record_revision_diffs() 算出「相鄰兩版之間真的
        # 變動的欄位」,只列出有變動的欄位,且天然排除最早那一筆(初次填寫,沒有更早版本
        # 可比較)——沒有任何編輯事件時回傳空清單,卡片整段不顯示。
        tutor_record_diffs = class_record_revision_diffs(tutor_record) if tutor_record else []
        tutee_record_diffs = class_record_revision_diffs(tutee_record) if tutee_record else []
        class_review = getattr(session, "class_review", None)
        class_review_history = list(class_review.decisions.all()) if class_review else []
        can_contact_office = bool(class_review and class_review_can_contact_office(class_review))
        # 2026-10-02(使用者要求「如果是待補正重新送審后，在審核中多一個標籤：已補正＋
        # 日期時間」):`class_review_history` 依 -created_at 排序,所以第一筆就是「最近一次
        # 真正的審核決定」——如果那筆是「待補正」,但目前的即時狀態已經不是待補正了
        # (2026-10-19 起,更新課堂紀錄不再需要重新互相確認,改完會直接變成 PENDING;
        # WAITING 理論上只會出現在「第一次送出就還沒走完雙方確認」這個更早的階段),
        # 就代表課堂紀錄已經被改過並重新送審一輪,不是單純卡在「待補正」原地沒動。用兩筆
        # 課堂紀錄裡,發生在那筆「待補正」決定之後的最新一次 updated_at 當作「已補正」時間;
        # 如果撤回的剛好是這筆「待補正」決定本身(見 delete_class_review_decision()),該筆
        # 會直接從歷史表裡消失,不會再被誤判成「已補正」。
        revise_resubmitted_at = None
        if class_review and class_review.status != ClassReviewStatus.REVISE and class_review_history:
            latest_decision = class_review_history[0]
            if latest_decision.status == ClassReviewStatus.REVISE:
                resubmission_times = [
                    record.updated_at
                    for record in (tutor_record, tutee_record)
                    if record and record.updated_at > latest_decision.created_at
                ]
                if resubmission_times:
                    revise_resubmitted_at = max(resubmission_times)
        return render(
            request,
            "tutoring/admin_class_detail.html",
            {
                "session": session,
                "tutor_attendance": tutor_attendance,
                "tutee_attendance": tutee_attendance,
                "tutor_record": tutor_record,
                "tutee_record": tutee_record,
                "tutor_confirmation": tutor_confirmation,
                "tutee_confirmation": tutee_confirmation,
                "class_review": class_review,
                # 2026-10-01(使用者要求「如果是通過/待補正也要接列出所有審核紀錄」):
                # 完整審核歷程,不受 ClassReview 本身重置/撤回影響,見 ClassReviewDecision。
                "class_review_history": class_review_history,
                "can_contact_office": can_contact_office,
                "tutor_record_diffs": tutor_record_diffs,
                "tutee_record_diffs": tutee_record_diffs,
                "revise_resubmitted_at": revise_resubmitted_at,
                "is_valid_class": class_is_valid(session, viewer=request.user),
            },
        )
    counterpart = session.pairing.tutee if request.user.pk == session.pairing.tutor_id else session.pairing.tutor
    class_review = getattr(session, "class_review", None)
    own_record = next((row for row in session.class_records.all() if row.author_id == request.user.pk), None)
    counterpart_record = next((row for row in session.class_records.all() if row.author_id == counterpart.pk), None)
    own_attendance = next((row for row in session.attendances.all() if row.participant_id == request.user.pk), None)
    counterpart_attendance = next((row for row in session.attendances.all() if row.participant_id == counterpart.pk), None)
    own_confirmation = next((row for row in session.confirmations.all() if row.reviewer_id == request.user.pk), None)
    own_alert = ClassAlert.objects.filter(
        session=session, reporter=request.user, status=ClassAlertStatus.ACTIVE
    ).first()
    # 2026-09-12(使用者要求):管理員標記課堂通報為「已紀錄」時留的備註,原本一旦標記
    # 就從 own_alert(只抓 ACTIVE)消失,通報者完全看不到——比照異常回報既有的做法補上,
    # 讓通報者仍能看到已紀錄的通報與管理員備註;不含自己取消的通報,因為本人已經知情。
    own_resolved_alerts = list(
        ClassAlert.objects.filter(
            session=session, reporter=request.user, status=ClassAlertStatus.RESOLVED
        ).order_by("-resolved_at")
    )
    now = timezone.now()
    form = ClassRecordForm(request.POST or None, request.FILES or None, instance=own_record, author=request.user)
    reschedule_form = RescheduleClassForm(
        session=session,
        initial={
            "class_date": session.class_date,
            "start_time": session.start_time,
            "duration": str(session.duration),
            "scope": "single",
        },
    )
    if request.method == "POST" and form.is_valid():
        try:
            submit_class_record(
                session_id=session.pk,
                author=request.user,
                data=form.cleaned_data,
                reason=request.POST.get("makeup_reason", ""),
            )
        except ValidationError as error:
            _show_validation_error(request, error)
        else:
            messages.success(request, "課堂紀錄已儲存。 / Class record saved.")
            return redirect("tutoring:class_detail", pk=pk)
    return render(
        request,
        "tutoring/class_detail.html",
        {
            "session": session,
            "counterpart": counterpart,
            "record_form": form,
            "reschedule_form": reschedule_form,
            "own_record": own_record,
            "counterpart_record": counterpart_record,
            "own_attendance": own_attendance,
            "counterpart_attendance": counterpart_attendance,
            "own_confirmation": own_confirmation,
            "own_alert": own_alert,
            "own_resolved_alerts": own_resolved_alerts,
            "alert_form": ClassAlertForm(),
            "checkin_requires_makeup_reason": now > session.ends_at + timedelta(minutes=30),
            "record_requires_makeup_reason": own_record is None and now > session.ends_at + timedelta(hours=24),
            # 2026-09-16(使用者要求):課堂紀錄表單本身在課堂結束前不顯示,只顯示「尚未開放」
            # 提示——避免有人提早打好內容準備直接貼上("偷寫"),不只是靠送出當下的伺服器端
            # 驗證擋下。這是本次唯一在畫面上加的時間限制,submit_class_record() 原本就有的
            # 伺服器端驗證(now < session.ends_at)維持不變、繼續當最終把關。
            "record_window_open": now >= session.ends_at,
            "alert_window_open": session.starts_at <= now <= session.ends_at,
            "is_valid_class": class_is_valid(session, viewer=request.user),
            # 2026-10-01(使用者要求):管理員的審核意見原本只有 Admin 自己看得到
            # (admin_class_detail.html),Tutor/Tutee 完全看不到審核結果或備註。
            "class_review": class_review,
            "class_review_history": list(class_review.decisions.all()) if class_review else [],
        },
    )


@login_required
@require_POST
def class_check_in(request, pk):
    _session_for_user(request.user, pk)
    try:
        attendance = check_in(
            session_id=pk, participant=request.user, reason=request.POST.get("makeup_reason", "")
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        label = "補簽到已送出" if attendance.is_makeup else "簽到完成"
        messages.success(request, f"{label}。 / Check-in submitted.")
    return redirect("tutoring:class_detail", pk=pk)


@login_required
@require_POST
def class_cancel_check_in(request, pk):
    session = _session_for_user(request.user, pk)
    pairing = session.pairing
    which = request.POST.get("target", "own")
    target = pairing.tutee if which == "counterpart" else pairing.tutor
    try:
        cancel_check_in(session_id=pk, actor=request.user, target=target)
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "已取消簽到。 / Check-in cancelled.")
    return redirect("tutoring:class_detail", pk=pk)


@login_required
@require_POST
def class_confirm(request, pk):
    _session_for_user(request.user, pk)
    status = request.POST.get("status", "")
    try:
        confirm_counterpart(
            session_id=pk, reviewer=request.user, status=status, note=request.POST.get("note", "")
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "確認結果已送出。 / Confirmation submitted.")
    return redirect("tutoring:class_detail", pk=pk)


@login_required
@require_POST
def class_cancel(request, pk):
    _session_for_user(request.user, pk)
    try:
        cancel_class(session_id=pk, actor=request.user, reason=request.POST.get("reason", ""))
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "課程已取消，時數額度已釋放。 / Class cancelled and reserved hours released.")
    return redirect(f"{reverse('accounts:dashboard')}#schedule")


@login_required
@require_POST
def class_reschedule(request, pk):
    session = _session_for_user(request.user, pk)
    if request.user.role != Role.TUTOR:
        raise Http404
    form = RescheduleClassForm(request.POST, session=session)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect("tutoring:class_detail", pk=pk)
    try:
        rows = reschedule_class(
            session_id=session.pk,
            tutor=request.user,
            class_date=form.cleaned_data["class_date"],
            start_time=form.cleaned_data["start_time"],
            duration=form.cleaned_data["duration"],
            scope=form.cleaned_data["scope"],
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, f"已更新 {len(rows)} 堂課。 / {len(rows)} class(es) updated.")
    return redirect("tutoring:class_detail", pk=pk)


@login_required
@require_POST
def review_class(request, pk):
    if request.user.role != Role.ADMIN:
        raise Http404
    action = request.POST.get("action")
    # 2026-10-01(使用者要求新增「待補正 / Revise」):三個終局結果各自對應一個按鈕
    # value,不再是單純的 approve/reject 布林值。
    decisions = {
        "approve": ClassReviewStatus.APPROVED,
        "reject": ClassReviewStatus.REJECTED,
        "revise": ClassReviewStatus.REVISE,
        "contact": ClassReviewStatus.CONTACT_OFFICE,
    }
    try:
        review_class_session(
            session_id=pk,
            admin=request.user,
            decision=decisions.get(action),
            note=request.POST.get("note", ""),
        )
        messages.success(request, "課程審核已完成。 / Class review completed.")
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    if request.POST.get("next") == "detail":
        return redirect("tutoring:class_detail", pk=pk)
    return redirect(f"{reverse('accounts:dashboard')}#class-review")


@login_required
@require_POST
def unlock_class_review_view(request, pk):
    # 2026-11-01(使用者要求):解鎖「聯繫管理員」的課堂,老師可補交一次。
    if request.user.role != Role.ADMIN:
        raise Http404
    try:
        unlock_class_review(session_id=pk, admin=request.user)
        messages.success(request, "已解鎖，老師可再補正送審一次。 / Unlocked; the tutor may resubmit once more.")
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    return redirect("tutoring:class_detail", pk=pk)


@login_required
@require_POST
def flag_class_review_discussion(request, pk):
    # 2026-10-21(使用者要求):Admin 專屬的「待討論」整理動作,不改審核狀態。
    if request.user.role != Role.ADMIN:
        raise Http404
    flagged = request.POST.get("action") == "flag"
    try:
        set_class_review_discussion_flag(session_id=pk, admin=request.user, flagged=flagged)
        messages.success(
            request,
            "已移到待討論。 / Moved to discussion." if flagged else "已移回等待核准。 / Moved back to pending.",
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    return redirect("tutoring:class_detail", pk=pk)


@login_required
@require_POST
def delete_class_review_decision_view(request, decision_pk):
    # 2026-10-02(使用者要求「每個紀錄都要放撤回按鈕」「審核建議送出了，撤回這一筆，就
    # 不要留紀錄」):每一筆審核紀錄都能各自撤回——直接刪除該筆 ClassReviewDecision,不是
    # 只有最新一筆才有撤回能力(舊版 action="revert" 是對整個 session 操作,已移除)。
    if request.user.role != Role.ADMIN:
        raise Http404
    try:
        review = delete_class_review_decision(decision_id=decision_pk, admin=request.user)
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
        return redirect(f"{reverse('accounts:dashboard')}#class-review")
    messages.success(request, "已撤回這筆審核紀錄。 / This review record has been reverted.")
    return redirect("tutoring:class_detail", pk=review.session_id)


@login_required
@require_POST
def class_alert(request, pk):
    _session_for_user(request.user, pk)
    form = ClassAlertForm(request.POST)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect("tutoring:class_detail", pk=pk)
    try:
        report_class_alert(
            session_id=pk,
            reporter=request.user,
            reason=form.cleaned_data["reason"],
            note=form.cleaned_data["note"],
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "課堂通報已送交管理員。 / Class alert sent to the administrator.")
    return redirect("tutoring:class_detail", pk=pk)


@login_required
@require_POST
def cancel_alert(request, pk, alert_id):
    _session_for_user(request.user, pk)
    try:
        cancel_class_alert(alert_id=alert_id, reporter=request.user)
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        messages.success(request, "課堂通報已取消。 / Class alert cancelled.")
    return redirect("tutoring:class_detail", pk=pk)


@login_required
@require_POST
def resolve_alert(request, alert_id):
    if request.user.role != Role.ADMIN:
        raise Http404
    try:
        alert = resolve_class_alert(alert_id=alert_id, admin=request.user, note=request.POST.get("note", ""))
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        AuditLog.record(
            actor=request.user,
            event_type="CLASS_ALERT_RESOLVED",
            description="課堂通報已紀錄 / Class alert logged",
            metadata={"alert_id": alert.pk},
        )
        messages.success(request, "課堂通報已標記為已紀錄。 / Class alert marked as logged.")
    return redirect(f"{reverse('accounts:dashboard')}#class-alerts")


@login_required
@require_POST
def revert_alert(request, alert_id):
    if request.user.role != Role.ADMIN:
        raise Http404
    try:
        alert = revert_class_alert_resolution(alert_id=alert_id, admin=request.user)
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        AuditLog.record(
            actor=request.user,
            event_type="CLASS_ALERT_RESOLUTION_REVERTED",
            description="課堂通報紀錄已撤回 / Class alert log reverted",
            metadata={"alert_id": alert.pk},
        )
        messages.success(request, "已撤回，通報回到待處理。 / Reverted; the alert is active again.")
    return redirect(f"{reverse('accounts:dashboard')}#class-alerts")


@login_required
@require_POST
def incident_report(request):
    """Standalone dashboard version (2026-09-10): originally only reachable from a
    specific class's detail page; now filed from the "異常回報 / Incident reports"
    dashboard tab, unrelated to any single class — 2026-09-11(使用者要求):the class
    field was removed entirely, since a report about the current class belongs in that
    class's own ClassAlert (課堂通報) instead."""
    if request.user.role not in {Role.TUTOR, Role.TUTEE}:
        raise Http404
    form = StandaloneIncidentReportForm(request.POST, request.FILES)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect(f"{reverse('accounts:dashboard')}#incident-reports")
    try:
        report = submit_incident_report(
            reporter=request.user,
            category=form.cleaned_data["category"],
            content=form.cleaned_data["content"],
            attachment=form.cleaned_data.get("attachment"),
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        AuditLog.record(
            actor=request.user,
            event_type="INCIDENT_REPORT_SUBMITTED",
            description="送出異常回報 / Incident report submitted",
            metadata={"report_id": report.pk, "category": report.category},
        )
        messages.success(request, "異常回報已送出。 / Incident report submitted.")
    return redirect(f"{reverse('accounts:dashboard')}#incident-reports")


@login_required
@require_POST
def add_incident_report_reply_view(request, report_id):
    """2026-10-01(使用者要求):讓通報者可以在自己的回報下方追加補充內容,不是雙向對話——
    管理員仍只透過 `resolve_incident_report_view()` 的備註回應,見 service 的說明。"""
    if request.user.role not in {Role.TUTOR, Role.TUTEE}:
        raise Http404
    try:
        add_incident_report_reply(
            report_id=report_id, reporter=request.user, content=request.POST.get("content", "")
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        AuditLog.record(
            actor=request.user,
            event_type="INCIDENT_REPORT_REPLY_ADDED",
            description="異常回報追加回覆 / Incident report reply added",
            metadata={"report_id": report_id},
        )
        messages.success(request, "回覆已送出。 / Reply sent.")
    return redirect(f"{reverse('accounts:dashboard')}#incident-reports")


@login_required
def download_incident_report_attachment(request, report_id):
    report = get_object_or_404(IncidentReport, pk=report_id)
    if request.user.role != Role.ADMIN and report.reporter_id != request.user.pk:
        raise Http404
    if not report.attachment:
        raise Http404
    AuditLog.record(
        actor=request.user,
        target_user=report.reporter,
        event_type="INCIDENT_REPORT_ATTACHMENT_DOWNLOADED",
        description="下載異常回報附件 / Incident report attachment downloaded",
        metadata={"report_id": report.pk},
    )
    response = FileResponse(
        report.attachment.open("rb"),
        as_attachment=True,
        filename=report.attachment_filename,
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
@require_POST
def resolve_incident_report_view(request, report_id):
    if request.user.role != Role.ADMIN:
        raise Http404
    try:
        report = resolve_incident_report(
            report_id=report_id, admin=request.user, note=request.POST.get("note", "")
        )
    except (ValidationError, ObjectDoesNotExist) as error:
        _show_validation_error(request, error)
    else:
        AuditLog.record(
            actor=request.user,
            event_type="INCIDENT_REPORT_RESOLVED",
            description="異常回報已紀錄 / Incident report logged",
            metadata={"report_id": report.pk},
        )
        messages.success(request, "異常回報已標記為已紀錄。 / Incident report marked as logged.")
    return redirect(f"{reverse('accounts:dashboard')}#incident-reports")
