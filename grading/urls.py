from django.urls import path

from . import views

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("healthz", views.healthcheck, name="healthcheck"),
    path("classrooms/", views.classroom_list, name="classroom-list"),
    path("classrooms/<int:pk>/", views.classroom_detail, name="classroom-detail"),
    path("classrooms/<int:pk>/students/add/", views.classroom_add_student, name="classroom-add-student"),
    path(
        "classrooms/<int:pk>/enrollments/<int:enrollment_id>/toggle/",
        views.toggle_enrollment_active,
        name="toggle-enrollment-active",
    ),
    path("daily/", views.daily_check_index, name="daily-check-index"),
    path("classrooms/<int:pk>/daily/", views.classroom_daily_check, name="classroom-daily-check"),
    path("clinic-photos/<int:photo_id>/", views.clinic_photo_image, name="clinic-photo-image"),
    path("clinic-photos/<int:photo_id>/delete/", views.delete_clinic_photo, name="delete-clinic-photo"),
    path("exams/new/", views.new_exam, name="new-exam"),
    path("exams/<int:pk>/review/", views.review_exam, name="review-exam"),
    path("exams/<int:pk>/extract/<str:kind>/", views.extract_document, name="extract-document"),
    path("exams/<int:pk>/", views.exam_results, name="exam-results"),
    path("exams/<int:pk>/close/", views.close_exam, name="close-exam"),
    path("exams/<int:pk>/reopen/", views.reopen_exam, name="reopen-exam"),
    path("exams/<int:pk>/delete/", views.delete_exam, name="delete-exam"),
    path("exams/<int:pk>/submissions/<int:submission_id>/", views.submission_detail, name="submission-detail"),
    path("exams/<int:pk>/submissions/<int:submission_id>/delete/", views.delete_submission, name="delete-submission"),
    path("students/", views.student_list, name="student-list"),
    path("students/<int:pk>/", views.student_detail, name="student-detail"),
    path("students/<int:pk>/attitude/", views.update_student_attitude, name="student-attitude-update"),
    path(
        "students/<int:pk>/clinic-photos/upload/",
        views.student_upload_clinic_photo,
        name="student-upload-clinic-photo",
    ),
    path("notices/", views.notice_composer, name="notice-composer"),
    path("notices/polish/", views.polish_parent_notice, name="notice-polish"),
    path("notices/templates/", views.save_notice_template, name="notice-template-save"),
    path("notices/<int:notice_id>/delete/", views.delete_parent_notice, name="notice-delete"),
    path("s/<uuid:public_id>/", views.student_exam, name="student-exam"),
    path("results/<str:token>/", views.student_result, name="student-result"),
]
