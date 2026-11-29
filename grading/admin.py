from django.contrib import admin

from .models import Classroom, Enrollment, Grade, Student, Unit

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
    list_display = ("name", "school")
    list_filter = ("school",)
    search_fields = ("name", "school")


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
