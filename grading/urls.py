from django.urls import path

from . import views

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("healthz", views.healthcheck, name="healthcheck"),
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
    path("s/<uuid:public_id>/", views.student_exam, name="student-exam"),
    path("results/<str:token>/", views.student_result, name="student-result"),
]
