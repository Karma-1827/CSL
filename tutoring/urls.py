from django.urls import path

from . import views

app_name = "tutoring"

urlpatterns = [
    path("semesters/save/", views.save_semester, name="save_semester"),
    path("semesters/<int:pk>/save/", views.save_semester, name="update_semester"),
    path("semesters/certificate-open-dates/", views.save_certificate_open_dates, name="save_certificate_open_dates"),
    path("semesters/<int:pk>/archive/", views.archive_semester, name="archive_semester"),
    path("semesters/<int:pk>/delete/", views.delete_semester, name="delete_semester"),
    path("class-documents/save/", views.save_class_document, name="save_class_document"),
    path("class-documents/<int:pk>/save/", views.save_class_document, name="update_class_document"),
    path("class-documents/<int:pk>/delete/", views.delete_class_document, name="delete_class_document"),
    path("pairings/<int:pk>/messages/", views.pairing_messages, name="pairing_messages"),
    path("hours/download/", views.download_hours, name="download_hours"),
    path("admin/export-excel/", views.export_excel, name="export_excel"),
    path("classes/schedule/", views.schedule_class, name="schedule_class"),
    path("invitations/tutee/<int:user_id>/send/", views.invite_tutee, name="invite_tutee"),
    path("invitations/tutor/<int:user_id>/send/", views.invite_tutor, name="invite_tutor"),
    path("invitations/<int:pk>/respond/", views.respond_invitation, name="respond_invitation"),
    path("invitations/<int:pk>/cancel/", views.cancel_pending_invitation, name="cancel_invitation"),
    path("pairings/admin-create/", views.create_pairing, name="create_pairing"),
    path("matching-exclusions/create/", views.create_exclusion, name="create_matching_exclusion"),
    path("matching-exclusions/<int:pk>/revoke/", views.revoke_exclusion, name="revoke_matching_exclusion"),
    path("pairings/<int:pk>/release/", views.request_pairing_release, name="request_pairing_release"),
    path(
        "pairing-release-requests/<int:pk>/review/",
        views.review_pairing_release,
        name="review_pairing_release",
    ),
    path(
        "pairing-release-requests/<int:pk>/acknowledge/",
        views.acknowledge_pairing_release,
        name="acknowledge_pairing_release",
    ),
    path(
        "pairing-release-requests/<int:pk>/revert/",
        views.revert_pairing_release,
        name="revert_pairing_release",
    ),
    path("classes/<int:pk>/", views.class_detail, name="class_detail"),
    path(
        "class-records/<int:pk>/attachment/download/",
        views.download_class_record_attachment,
        name="download_class_record_attachment",
    ),
    path("classes/<int:pk>/check-in/", views.class_check_in, name="class_check_in"),
    path("classes/<int:pk>/check-in/cancel/", views.class_cancel_check_in, name="class_cancel_check_in"),
    path("classes/<int:pk>/confirm/", views.class_confirm, name="class_confirm"),
    path("classes/<int:pk>/cancel/", views.class_cancel, name="class_cancel"),
    path("classes/<int:pk>/reschedule/", views.class_reschedule, name="class_reschedule"),
    path("classes/<int:pk>/alert/", views.class_alert, name="class_alert"),
    path("classes/<int:pk>/alert/<int:alert_id>/cancel/", views.cancel_alert, name="cancel_alert"),
    path("alerts/<int:alert_id>/resolve/", views.resolve_alert, name="resolve_alert"),
    path("alerts/<int:alert_id>/revert/", views.revert_alert, name="revert_alert"),
    path("incident-reports/submit/", views.incident_report, name="incident_report"),
    path(
        "incident-reports/<int:report_id>/attachment/download/",
        views.download_incident_report_attachment,
        name="download_incident_report_attachment",
    ),
    path(
        "incident-reports/<int:report_id>/resolve/",
        views.resolve_incident_report_view,
        name="resolve_incident_report",
    ),
    path(
        "incident-reports/<int:report_id>/reply/",
        views.add_incident_report_reply_view,
        name="add_incident_report_reply",
    ),
    path("classes/<int:pk>/review/", views.review_class, name="review_class"),
    path("classes/<int:pk>/review/unlock/", views.unlock_class_review_view, name="unlock_class_review"),
    path("classes/<int:pk>/review/discussion/", views.flag_class_review_discussion, name="flag_class_review_discussion"),
    path(
        "classes/review-decisions/<int:decision_pk>/delete/",
        views.delete_class_review_decision_view,
        name="delete_class_review_decision",
    ),
]
