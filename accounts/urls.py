from django.contrib.auth.views import LogoutView
from django.urls import path

from . import views

app_name = "accounts"

urlpatterns = [
    path("", views.CSLLoginView.as_view(), name="login"),
    path("register/", views.register, name="register"),
    path("register/confirm/", views.register_confirm, name="register_confirm"),
    path("register/tutor/", views.register_tutor, name="register_tutor"),
    path("register/tutee/", views.register_tutee, name="register_tutee"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("dashboard/", views.dashboard, name="dashboard"),
    path("dashboard/tutors/<int:user_id>/schedule/", views.admin_tutor_schedule, name="admin_tutor_schedule"),
    path("dashboard/users/<int:user_id>/profile/", views.admin_user_profile, name="admin_user_profile"),
    path("profile/", views.profile, name="profile"),
    path("profile/update/", views.update_profile, name="update_profile"),
    path("matching/profile/<int:user_id>/", views.matched_profile, name="matched_profile"),
    path("handbook/", views.handbook, name="handbook"),
    path("class-documents/", views.class_documents, name="class_documents"),
    path("class-documents/<int:pk>/download/", views.download_class_document, name="download_class_document"),
    path("qualification/upload/", views.upload_qualification, name="upload_qualification"),
    path("qualification/<int:pk>/download/", views.download_qualification, name="download_qualification"),
    path("qualification/<int:pk>/review/", views.review_qualification, name="review_qualification"),
    path("oral-exam/tutor/<int:tutor_pk>/review/", views.review_oral_exam_tutor, name="review_oral_exam_tutor"),
    path("name-correction/submit/", views.name_correction_submit, name="name_correction_submit"),
    path("name-correction/<int:pk>/pdf/", views.name_correction_pdf, name="name_correction_pdf"),
    path("name-correction/setting/", views.name_correction_save_setting, name="name_correction_save_setting"),
    path("roster/import/", views.roster_import, name="roster_import"),
    path("roster/import/quick/<str:category_code>/", views.roster_import_quick, name="roster_import_quick"),
    path("roster/import/template/<str:file_format>/", views.download_roster_template, name="roster_import_template"),
    path("qualification/oral-exam-pass-list/import/", views.import_oral_exam_pass_list, name="import_oral_exam_pass_list"),
    path("announcements/save/", views.save_announcement, name="save_announcement"),
    path("announcements/<int:pk>/save/", views.save_announcement, name="update_announcement"),
    path("announcements/<int:pk>/delete/", views.delete_announcement, name="delete_announcement"),
    path("tutee-tags/<int:pk>/add/", views.add_tutee_tag, name="add_tutee_tag"),
    path("tutee-tags/<int:pk>/delete/", views.delete_tutee_tag, name="delete_tutee_tag"),
    path("announcements/mark-read/", views.mark_announcements_read, name="mark_announcements_read"),
    path("oral-exam-announcement/save/", views.save_oral_exam_announcement, name="save_oral_exam_announcement"),
    path(
        "oral-exam-announcement/attachment/download/",
        views.download_oral_exam_attachment,
        name="download_oral_exam_attachment",
    ),
    path(
        "oral-exam-registration/submit/",
        views.submit_oral_exam_registration,
        name="submit_oral_exam_registration",
    ),
    path(
        "oral-exam-registration/<int:pk>/payment-proof/download/",
        views.download_oral_exam_payment_proof,
        name="download_oral_exam_payment_proof",
    ),
    path(
        "oral-exam-registration/<int:pk>/review/",
        views.review_oral_exam_registration,
        name="review_oral_exam_registration",
    ),
    path(
        "oral-exam-registration/<int:pk>/revert/",
        views.revert_oral_exam_registration,
        name="revert_oral_exam_registration",
    ),
    path("oral-exam-registration/schedule/", views.schedule_oral_exam, name="schedule_oral_exam"),
    path("oral-exam-registration/schedule/save/", views.save_oral_exam_schedule, name="save_oral_exam_schedule"),
    path("oral-exam-registration/schedule/publish/", views.publish_oral_exam_schedule, name="publish_oral_exam_schedule"),
    path("oral-exam-registration/schedule/unpublish/", views.unpublish_oral_exam_schedule, name="unpublish_oral_exam_schedule"),
    path("oral-exam-registration/<int:pk>/arrange/", views.arrange_oral_exam_registration, name="arrange_oral_exam_registration"),
    path(
        "oral-exam-registration/<int:pk>/meet-link/save/",
        views.save_oral_exam_meet_link,
        name="save_oral_exam_meet_link",
    ),
    path(
        "dashboard/mark-read/<str:section>/",
        views.mark_dashboard_section_read,
        name="mark_dashboard_section_read",
    ),
    path("recover/", views.recover_account, name="recover"),
    path("recover/new-password/", views.set_recovered_password, name="set_recovered_password"),
]

urlpatterns += [
    path("preview/tutor/", views.preview_tutor, name="preview_tutor"),
    path("preview/tutee/", views.preview_tutee, name="preview_tutee"),
]
