from django.contrib import admin

from .models import (
    Classroom,
    ClinicPhoto,
    DailyCheck,
    Enrollment,
    Grade,
    NoticeTemplate,
    ParentNotice,
    Student,
    Unit,
)

admin.site.site_header = "과학 채점 관리"
admin.site.site_title = "과학 채점 관리"
admin.site.index_title = "학원 정보"


@admin.register(Grade)
class GradeAdmin(admin.ModelAdmin):
    search_fields = ("name",)


@admin.register(Classroom)
class ClassroomAdmin(admin.ModelAdmin):
    list_display = ("name", "grade")
    list_select_related = ("grade",)
    list_filter = ("grade",)
    search_fields = ("name", "grade__name")

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.exam_set.exists():
            return ("grade",)
        return ()


@admin.register(Student)
class StudentAdmin(admin.ModelAdmin):
    list_display = ("name", "school", "has_attitude")
    list_filter = ("school",)
    search_fields = ("name", "school", "study_attitude")

    @admin.display(boolean=True, description="학습태도 기록")
    def has_attitude(self, obj):
        return bool(obj.study_attitude.strip())


@admin.register(Enrollment)
class EnrollmentAdmin(admin.ModelAdmin):
    list_display = ("submission_name", "student", "classroom", "active")
    list_select_related = ("student", "classroom__grade")
    list_filter = ("active", "classroom")
    search_fields = ("submission_name", "student__name")
    autocomplete_fields = ("student", "classroom")


@admin.register(Unit)
class UnitAdmin(admin.ModelAdmin):
    list_display = ("name", "grade")
    list_select_related = ("grade",)
    list_filter = ("grade",)
    search_fields = ("name",)

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.question_set.exists():
            return ("grade",)
        return ()


@admin.register(DailyCheck)
class DailyCheckAdmin(admin.ModelAdmin):
    list_display = ("date", "classroom", "student", "attendance", "late_minutes", "homework")
    list_select_related = ("classroom__grade", "student")
    list_filter = ("date", "classroom", "attendance", "homework")
    search_fields = ("student__name", "note")


@admin.register(ClinicPhoto)
class ClinicPhotoAdmin(admin.ModelAdmin):
    list_display = ("date", "student", "classroom", "caption", "filename", "uploaded_at")
    list_select_related = ("student", "classroom__grade")
    list_filter = ("date", "classroom")
    search_fields = ("student__name", "caption", "filename")
    exclude = ("image_data",)


@admin.register(NoticeTemplate)
class NoticeTemplateAdmin(admin.ModelAdmin):
    list_display = ("name", "is_default", "updated_at")
    list_filter = ("is_default",)
    search_fields = ("name", "body")


@admin.register(ParentNotice)
class ParentNoticeAdmin(admin.ModelAdmin):
    list_display = ("created_at", "student", "classroom", "title", "period_start", "period_end")
    list_select_related = ("student", "classroom__grade")
    list_filter = ("classroom",)
    search_fields = ("student__name", "title", "content")
