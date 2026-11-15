import secrets
import string
from datetime import date, datetime, time, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from .models import (
    AcademicCalendarDay,
    Attendance,
    AttendanceSession,
    Classroom,
    Student,
    Subject,
    SubjectAssignment,
    TimetableEntry,
    User,
)

# Period start and end times
PERIOD_TIMES = {
    1: (time(8, 40), time(9, 40)),
    2: (time(9, 40), time(10, 40)),
    3: (time(11, 0), time(12, 0)),
    4: (time(12, 0), time(13, 0)),
    5: (time(13, 45), time(14, 45)),
    6: (time(14, 45), time(15, 45)),
}


WEEKDAY_CODES = {
    0: "MON",
    1: "TUE",
    2: "WED",
    3: "THU",
    4: "FRI",
    5: "SAT",
    6: None,
}


def get_effective_timetable_weekday(class_date):
    """
    Returns the timetable weekday applicable to a date.

    Saturdays are holidays unless explicitly configured
    as working days in the academic calendar.
    """

    if class_date.weekday() != 5:
        return WEEKDAY_CODES[class_date.weekday()]

    calendar_day = AcademicCalendarDay.objects.filter(date=class_date).first()

    if not calendar_day:
        return None

    if calendar_day.day_type == AcademicCalendarDay.DayType.HOLIDAY:
        return None

    return calendar_day.timetable_weekday


def get_class_datetimes(timetable_entry, class_date):
    """Returns the scheduled start and end datetimes for a class."""
    start_time = PERIOD_TIMES[timetable_entry.period][0]

    if timetable_entry.assignment.subject.is_lab:
        end_time = PERIOD_TIMES[timetable_entry.period + 1][1]
    else:
        end_time = PERIOD_TIMES[timetable_entry.period][1]

    start_datetime = timezone.make_aware(datetime.combine(class_date, start_time))
    end_datetime = timezone.make_aware(datetime.combine(class_date, end_time))

    return start_datetime, end_datetime


def get_class_status(timetable_entry, class_date):
    """
    Returns:
    upcoming - class has not started
    editable - class has started and the 24-hour window is open
    locked - 24-hour editing window has expired
    """

    start_datetime, end_datetime = get_class_datetimes(
        timetable_entry,
        class_date,
    )

    now = timezone.localtime()

    if now < start_datetime:
        return "upcoming"

    if now <= end_datetime + timedelta(hours=24):
        return "editable"

    return "locked"


def get_accessible_classrooms(user):
    if user.role == User.Role.ADMIN:
        return Classroom.objects.all()

    if user.role == User.Role.TEACHER:
        return Classroom.objects.filter(
            Q(class_teacher=user) | Q(subject_assignments__teacher=user)
        ).distinct()

    return Classroom.objects.none()


def can_manage_classroom(user, classroom):
    return user.role == User.Role.ADMIN or (
        user.role == User.Role.TEACHER and classroom.class_teacher_id == user.id
    )


@login_required
def dashboard(request):
    classrooms = get_accessible_classrooms(request.user)

    return render(
        request,
        "attendance/dashboard.html",
        {
            "classrooms": classrooms,
            "user_role": request.user.role,
        },
    )


def generate_class_code():
    characters = string.ascii_uppercase + string.digits
    return "".join(secrets.choice(characters) for _ in range(8))


@login_required
def create_classroom(request):
    if request.user.role != User.Role.ADMIN:
        messages.error(request, "Only the college admin can create classrooms.")
        return redirect("dashboard")

    if request.method == "POST":
        name = request.POST.get("name", "").strip()

        if name:
            Classroom.objects.create(
                name=name,
                code=generate_class_code(),
                class_teacher=None,
            )

            messages.success(request, "Classroom created successfully.")

        else:
            messages.error(request, "Please enter a classroom name.")

        return redirect("dashboard")

    return render(request, "attendance/create_classroom.html")


@login_required
def classroom_detail(request, classroom_id):
    classroom = get_object_or_404(
        get_accessible_classrooms(request.user),
        id=classroom_id,
    )

    students = classroom.students.order_by("roll_no")

    return render(
        request,
        "attendance/classroom_detail.html",
        {
            "classroom": classroom,
            "students": students,
            "can_manage": can_manage_classroom(request.user, classroom),
        },
    )


@login_required
def assign_subject(request, classroom_id):
    classroom = get_object_or_404(
        Classroom,
        id=classroom_id,
    )

    if not can_manage_classroom(request.user, classroom):
        messages.error(request, "You don't have permission to manage assignments.")
        return redirect("classroom_detail", classroom_id=classroom.id)

    if request.method == "POST":
        subject_name = request.POST.get("subject", "").strip()
        teacher_id = request.POST.get("teacher", "").strip()

        teacher = (
            get_object_or_404(
                User,
                id=teacher_id,
                role=User.Role.TEACHER,
            )
            if teacher_id.isdigit()
            else None
        )

        if not subject_name or teacher is None:
            messages.error(request, "Please enter a subject and select a teacher.")

        else:
            subject, _ = Subject.objects.get_or_create(name=subject_name)

            if SubjectAssignment.objects.filter(
                classroom=classroom,
                subject=subject,
            ).exists():
                messages.error(
                    request, "This subject is already assigned to this classroom."
                )

            else:
                SubjectAssignment.objects.create(
                    classroom=classroom,
                    subject=subject,
                    teacher=teacher,
                )
                messages.success(request, "Subject assigned successfully.")

        return redirect("classroom_detail", classroom_id=classroom.id)

    return render(
        request,
        "attendance/assign_subject.html",
        {
            "classroom": classroom,
            "teachers": User.objects.filter(role=User.Role.TEACHER).order_by(
                "username"
            ),
        },
    )


@login_required
def assign_class_teacher(request, classroom_id):
    if request.user.role != User.Role.ADMIN:
        messages.error(request, "Only the college admin can assign class teachers.")
        return redirect("dashboard")

    classroom = get_object_or_404(Classroom, id=classroom_id)

    teachers = (
        User.objects.filter(
            role=User.Role.TEACHER,
            subject_assignments__classroom=classroom,
        )
        .distinct()
        .order_by("username")
    )

    if request.method == "POST":
        teacher_id = request.POST.get("teacher", "").strip()

        teacher = teachers.filter(id=teacher_id).first()

        if teacher is None:
            messages.error(
                request,
                "Please select a teacher assigned to this classroom.",
            )
        else:
            classroom.class_teacher = teacher
            classroom.save()

            messages.success(request, "Class teacher assigned successfully.")

        return redirect("classroom_detail", classroom_id=classroom.id)

    return render(
        request,
        "attendance/assign_class_teacher.html",
        {
            "classroom": classroom,
            "teachers": teachers,
        },
    )


@login_required
def manage_timetable(request, classroom_id):
    classroom = get_object_or_404(
        get_accessible_classrooms(request.user),
        id=classroom_id,
    )

    can_manage = can_manage_classroom(request.user, classroom)

    assignments = classroom.subject_assignments.select_related(
        "subject",
        "teacher",
    ).order_by("subject__name")

    # Only admins and the class teacher can make changes.
    if request.method == "POST":
        if not can_manage:
            messages.error(
                request,
                "You only have permission to view this timetable.",
            )
            return redirect(
                "manage_timetable",
                classroom_id=classroom.id,
            )

        assignment_id = request.POST.get("assignment")
        weekday = request.POST.get("weekday")
        period = request.POST.get("period")

        assignment = assignments.filter(id=assignment_id).first()

        valid_weekdays = [choice[0] for choice in TimetableEntry.Weekday.choices]

        if (
            assignment is None
            or weekday not in valid_weekdays
            or not period
            or not period.isdigit()
            or not 1 <= int(period) <= 6
        ):
            messages.error(request, "Please enter valid timetable details.")
            return redirect(
                "manage_timetable",
                classroom_id=classroom.id,
            )

        entry = TimetableEntry(
            assignment=assignment,
            weekday=weekday,
            period=int(period),
        )

        try:
            entry.full_clean()
            entry.save()
            messages.success(
                request,
                "Timetable period added successfully.",
            )

        except ValidationError as error:
            messages.error(request, error.messages[0])

        return redirect(
            "manage_timetable",
            classroom_id=classroom.id,
        )

    timetable_entries = (
        TimetableEntry.objects.filter(assignment__classroom=classroom)
        .select_related("assignment__subject", "assignment__teacher")
        .order_by("weekday", "period")
    )

    # Build a Monday-Friday timetable grid.
    weekday_codes = [choice[0] for choice in TimetableEntry.Weekday.choices]

    grid = {
        weekday: {period: None for period in range(1, 7)} for weekday in weekday_codes
    }

    for entry in timetable_entries:
        grid[entry.weekday][entry.period] = {
            "entry": entry,
            "is_continuation": False,
        }

        # Lab periods occupy two consecutive periods.
        if entry.assignment.subject.is_lab and entry.period < 6:
            grid[entry.weekday][entry.period + 1] = {
                "entry": entry,
                "is_continuation": True,
            }

    timetable_grid = []

    for period in range(1, 7):
        cells = []

        for weekday in weekday_codes:
            cells.append(grid[weekday][period])

        timetable_grid.append(
            {
                "period": period,
                "cells": cells,
            }
        )

    return render(
        request,
        "attendance/manage_timetable.html",
        {
            "classroom": classroom,
            "assignments": assignments,
            "timetable_entries": timetable_entries,
            "weekdays": TimetableEntry.Weekday.choices,
            "periods": range(1, 7),
            "timetable_grid": timetable_grid,
            "can_manage": can_manage,
        },
    )


@login_required
def teacher_timetable(request):
    if request.user.role != User.Role.TEACHER:
        messages.error(request, "This page is only for teachers.")
        return redirect("dashboard")

    entries = list(
        TimetableEntry.objects.filter(
            assignment__teacher=request.user,
        ).select_related(
            "assignment__classroom",
            "assignment__subject",
        )
    )

    entries_by_weekday = {}

    for entry in entries:
        entries_by_weekday.setdefault(entry.weekday, []).append(entry)

    today = timezone.localdate()
    now = timezone.localtime()

    scheduled_classes = []

    # Show today's classes and the following six days.
    for day_offset in range(7):
        class_date = today + timedelta(days=day_offset)

        effective_weekday = get_effective_timetable_weekday(class_date)

        # Sundays and holidays have no classes.
        if effective_weekday is None:
            continue

        day_entries = entries_by_weekday.get(effective_weekday, [])

        for entry in day_entries:
            start_datetime, end_datetime = get_class_datetimes(
                entry,
                class_date,
            )

            status = get_class_status(entry, class_date)

            if now < start_datetime:
                display_status = "upcoming"
            elif now <= end_datetime:
                display_status = "ongoing"
            else:
                display_status = "completed"

            scheduled_classes.append(
                {
                    "entry": entry,
                    "class_date": class_date,
                    "weekday": class_date.strftime("%A"),
                    "start_time": start_datetime.strftime("%H:%M"),
                    "end_time": end_datetime.strftime("%H:%M"),
                    "status": status,
                    "is_current": start_datetime <= now <= end_datetime,
                    "show_mark": (status == "editable" and now >= start_datetime),
                    "show_report": now >= end_datetime,
                    "is_next": False,
                    "display_status": display_status,
                }
            )

    scheduled_classes.sort(
        key=lambda item: (
            item["class_date"],
            item["start_time"],
            item["entry"].period,
        )
    )

    # Highlight the running class, if there is one.
    current_class = next(
        (item for item in scheduled_classes if item["is_current"]),
        None,
    )

    if current_class is None:
        # Otherwise highlight the earliest upcoming class.
        next_class = next(
            (item for item in scheduled_classes if item["status"] == "upcoming"),
            None,
        )

        if next_class:
            next_class["is_next"] = True

    return render(
        request,
        "attendance/teacher_timetable.html",
        {
            "scheduled_classes": scheduled_classes,
        },
    )


@login_required
def add_student(request, classroom_id):
    classroom = get_object_or_404(
        get_accessible_classrooms(request.user),
        id=classroom_id,
    )
    if not can_manage_classroom(request.user, classroom):
        messages.error(request, "You don't have permission to manage students.")
        return redirect("classroom_detail", classroom_id=classroom.id)

    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        roll_no = request.POST.get("roll_no", "").strip()

        if not name or not roll_no.isdigit() or int(roll_no) < 1:
            messages.error(request, "Enter a valid name and roll number.")

        elif Student.objects.filter(classroom=classroom, roll_no=int(roll_no)).exists():
            messages.error(request, "This roll number already exists.")

        else:
            Student.objects.create(classroom=classroom, name=name, roll_no=int(roll_no))
            messages.success(request, "Student added successfully.")

    return redirect("classroom_detail", classroom_id=classroom.id)


@login_required
def edit_student(request, classroom_id, student_id):
    classroom = get_object_or_404(
        get_accessible_classrooms(request.user),
        id=classroom_id,
    )

    if not can_manage_classroom(request.user, classroom):
        messages.error(request, "You don't have permission to manage students.")
        return redirect("classroom_detail", classroom_id=classroom.id)
    student = get_object_or_404(Student, id=student_id, classroom=classroom)

    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        roll_no = request.POST.get("roll_no", "").strip()

        if not name or not roll_no.isdigit() or int(roll_no) < 1:
            messages.error(request, "Enter a valid name and roll number.")

        elif (
            Student.objects.filter(classroom=classroom, roll_no=int(roll_no))
            .exclude(id=student.id)
            .exists()
        ):
            messages.error(request, "This roll number already exists.")

        else:
            student.name = name
            student.roll_no = int(roll_no)
            student.save()

            messages.success(request, "Student updated successfully.")

    return redirect("classroom_detail", classroom_id=classroom.id)


@login_required
def delete_student(request, classroom_id, student_id):
    classroom = get_object_or_404(
        get_accessible_classrooms(request.user),
        id=classroom_id,
    )

    if not can_manage_classroom(request.user, classroom):
        messages.error(request, "You don't have permission to manage students.")
        return redirect("classroom_detail", classroom_id=classroom.id)
    student = get_object_or_404(Student, id=student_id, classroom=classroom)

    if request.method == "POST":
        student.delete()
        messages.success(request, "Student deleted successfully.")

    return redirect("classroom_detail", classroom_id=classroom.id)


@login_required
def mark_attendance(request, timetable_entry_id):
    timetable_entry = get_object_or_404(
        TimetableEntry.objects.select_related(
            "assignment__classroom",
            "assignment__subject",
            "assignment__teacher",
        ),
        id=timetable_entry_id,
    )

    assignment = timetable_entry.assignment
    classroom = assignment.classroom

    # Check permissions.
    if request.user.role == User.Role.TEACHER:
        if assignment.teacher_id != request.user.id:
            messages.error(request, "You cannot mark attendance for this subject.")
            return redirect("dashboard")

    elif request.user.role != User.Role.ADMIN:
        return redirect("dashboard")

    students = classroom.students.order_by("roll_no")

    if not students.exists():
        messages.error(
            request,
            "Add students to this classroom before marking attendance.",
        )
        return redirect("classroom_detail", classroom_id=classroom.id)

    selected_date = request.GET.get("date", timezone.localdate().isoformat())

    if request.method == "POST":
        selected_date = request.POST.get("class_date", "")

    try:
        selected_date = date.fromisoformat(selected_date)

        effective_weekday = get_effective_timetable_weekday(selected_date)

        if effective_weekday != timetable_entry.weekday:
            raise ValueError

    except (ValueError, TypeError):
        messages.error(request, "Please select a valid date for this class.")
        return redirect("teacher_timetable")

    class_status = get_class_status(timetable_entry, selected_date)

    # Upcoming classes cannot have attendance marked.
    if class_status == "upcoming":
        messages.error(
            request,
            "Attendance cannot be marked before the class starts.",
        )
        return redirect("teacher_timetable")

    # Once the 24-hour window expires, attendance is permanently read-only.
    is_locked = class_status == "locked"

    if is_locked and request.method == "POST":
        messages.error(
            request,
            "The 24-hour attendance editing window has expired. "
            "Attendance is now read-only.",
        )
        return redirect(
            f"{reverse('mark_attendance', args=[timetable_entry.id])}"
            f"?date={selected_date.isoformat()}"
        )

    if request.method == "POST":
        attendance_data = []

        for student in students:
            status = request.POST.get(f"status_{student.id}")

            if status not in ["PRESENT", "ABSENT"]:
                messages.error(
                    request,
                    "Please mark every student as Present or Absent.",
                )

                return redirect(
                    f"{reverse('mark_attendance', args=[timetable_entry.id])}"
                    f"?date={selected_date.isoformat()}"
                )

            attendance_data.append((student, status))

        with transaction.atomic():
            session, created = AttendanceSession.objects.get_or_create(
                timetable_entry=timetable_entry,
                class_date=selected_date,
            )

            for student, status in attendance_data:
                attendance, created = Attendance.objects.get_or_create(
                    session=session,
                    student=student,
                    defaults={"status": status},
                )

                if not created:
                    attendance.status = status

                attendance.full_clean()
                attendance.save()

        messages.success(request, "Attendance submitted successfully.")

        return redirect(
            f"{reverse('mark_attendance', args=[timetable_entry.id])}"
            f"?date={selected_date.isoformat()}"
        )

    session = AttendanceSession.objects.filter(
        timetable_entry=timetable_entry,
        class_date=selected_date,
    ).first()

    existing_attendance = {}

    if session:
        existing_attendance = {
            record.student_id: record.status
            for record in session.attendance_records.all()
        }

    attendance_list = [
        {
            "student": student,
            "status": existing_attendance.get(student.id, ""),
        }
        for student in students
    ]

    return render(
        request,
        "attendance/mark_attendance.html",
        {
            "classroom": classroom,
            "timetable_entry": timetable_entry,
            "attendance_list": attendance_list,
            "selected_date": selected_date,
            "session": session,
            "is_locked": is_locked,
        },
    )


@login_required
def daily_report(request, timetable_entry_id):
    timetable_entry = get_object_or_404(
        TimetableEntry.objects.select_related(
            "assignment__classroom",
            "assignment__subject",
            "assignment__teacher",
        ),
        id=timetable_entry_id,
    )

    assignment = timetable_entry.assignment
    classroom = assignment.classroom

    if request.user.role == User.Role.TEACHER:
        if assignment.teacher_id != request.user.id:
            messages.error(request, "You cannot view this report.")
            return redirect("dashboard")

    elif request.user.role != User.Role.ADMIN:
        return redirect("dashboard")

    selected_date = request.GET.get(
        "date",
        timezone.localdate().isoformat(),
    )

    try:
        selected_date = date.fromisoformat(selected_date)

        effective_weekday = get_effective_timetable_weekday(selected_date)

        if effective_weekday != timetable_entry.weekday:
            raise ValueError

    except (ValueError, TypeError):
        messages.error(request, "Please select a valid date.")
        return redirect("teacher_timetable")

    session = AttendanceSession.objects.filter(
        timetable_entry=timetable_entry,
        class_date=selected_date,
    ).first()

    if session:
        attendance_records = session.attendance_records.select_related(
            "student"
        ).order_by("student__roll_no")
    else:
        attendance_records = Attendance.objects.none()

    total = attendance_records.count()
    present = attendance_records.filter(status=Attendance.Status.PRESENT).count()
    absent = attendance_records.filter(status=Attendance.Status.ABSENT).count()
    unmarked = classroom.students.count() - total

    return render(
        request,
        "attendance/daily_report.html",
        {
            "classroom": classroom,
            "timetable_entry": timetable_entry,
            "selected_date": selected_date,
            "session": session,
            "attendance_records": attendance_records,
            "total": total,
            "present": present,
            "absent": absent,
            "unmarked": unmarked,
        },
    )


@login_required
def classroom_report(request, classroom_id):
    classroom = get_object_or_404(
        get_accessible_classrooms(request.user),
        id=classroom_id,
    )

    if not can_manage_classroom(request.user, classroom):
        messages.error(
            request,
            "You don't have permission to view this classroom report.",
        )
        return redirect("classroom_detail", classroom_id=classroom.id)

    start_date = request.GET.get("start_date", "").strip()
    end_date = request.GET.get("end_date", "").strip()

    sessions = AttendanceSession.objects.filter(
        timetable_entry__assignment__classroom=classroom,
    )

    try:
        if start_date:
            start_date = date.fromisoformat(start_date)
            sessions = sessions.filter(class_date__gte=start_date)

        if end_date:
            end_date = date.fromisoformat(end_date)
            sessions = sessions.filter(class_date__lte=end_date)

        if start_date and end_date and start_date > end_date:
            raise ValueError

    except (ValueError, TypeError):
        messages.error(request, "Please select a valid date range.")
        return redirect("classroom_report", classroom_id=classroom.id)

    sessions = sessions.annotate(record_count=Count("attendance_records")).filter(
        record_count__gt=0
    )

    attendance_records = Attendance.objects.filter(session__in=sessions)

    subject_records = (
        attendance_records.values("session__timetable_entry__assignment__subject__name")
        .annotate(
            total=Count("id"),
            present_count=Count(
                "id",
                filter=Q(status=Attendance.Status.PRESENT),
            ),
        )
        .order_by("session__timetable_entry__assignment__subject__name")
    )

    subject_reports = []

    for record in subject_records:
        percentage = (
            record["present_count"] / record["total"] * 100
            if record["total"] > 0
            else 0
        )

        subject_reports.append(
            {
                "name": record["session__timetable_entry__assignment__subject__name"],
                "total": record["total"],
                "present": record["present_count"],
                "absent": record["total"] - record["present_count"],
                "percentage": round(percentage, 2),
            }
        )

    present = attendance_records.filter(status=Attendance.Status.PRESENT).count()

    absent = attendance_records.filter(status=Attendance.Status.ABSENT).count()

    total_records = present + absent
    total_sessions = sessions.count()

    attendance_percentage = (present / total_records) * 100 if total_records > 0 else 0

    return render(
        request,
        "attendance/classroom_report.html",
        {
            "classroom": classroom,
            "start_date": start_date,
            "end_date": end_date,
            "total_sessions": total_sessions,
            "total_records": total_records,
            "present": present,
            "absent": absent,
            "attendance_percentage": round(attendance_percentage, 2),
            "subject_reports": subject_reports,
        },
    )


@login_required
def student_report(request, student_id):
    student = get_object_or_404(
        Student.objects.select_related("classroom"),
        id=student_id,
    )

    classroom = student.classroom

    if request.user.role == User.Role.ADMIN:
        records = Attendance.objects.filter(student=student)

    elif request.user.role == User.Role.TEACHER:
        if classroom.class_teacher_id == request.user.id:
            records = Attendance.objects.filter(student=student)

        elif classroom.subject_assignments.filter(teacher=request.user).exists():
            records = Attendance.objects.filter(
                student=student,
                session__timetable_entry__assignment__teacher=request.user,
            )

        else:
            messages.error(
                request,
                "You don't have permission to view this report.",
            )
            return redirect("dashboard")

    else:
        return redirect("dashboard")

    start_date = request.GET.get("start_date", "").strip()
    end_date = request.GET.get("end_date", "").strip()

    try:
        if start_date:
            start_date = date.fromisoformat(start_date)
            records = records.filter(session__class_date__gte=start_date)

        if end_date:
            end_date = date.fromisoformat(end_date)
            records = records.filter(session__class_date__lte=end_date)

        if start_date and end_date and start_date > end_date:
            raise ValueError

    except (ValueError, TypeError):
        messages.error(request, "Please select a valid date range.")
        return redirect("student_report", student_id=student.id)

    records = records.select_related(
        "session__timetable_entry__assignment__subject",
        "session__timetable_entry__assignment__teacher",
    ).order_by("-session__class_date")

    total = records.count()
    present = records.filter(status=Attendance.Status.PRESENT).count()
    absent = total - present

    percentage = (present / total * 100) if total else 0

    return render(
        request,
        "attendance/student_report.html",
        {
            "student": student,
            "records": records,
            "total": total,
            "present": present,
            "absent": absent,
            "percentage": round(percentage, 2),
            "start_date": start_date,
            "end_date": end_date,
        },
    )


@login_required
def teacher_report(request, teacher_id):
    teacher = get_object_or_404(
        User,
        id=teacher_id,
        role=User.Role.TEACHER,
    )

    # Determine which assignments the requester is allowed to see.
    if request.user.role == User.Role.ADMIN:
        assignments = SubjectAssignment.objects.filter(teacher=teacher)

    elif request.user.role == User.Role.TEACHER:
        if request.user.id == teacher.id:
            # A teacher sees their own subjects and all subjects
            # in classrooms where they are the class teacher.
            assignments = SubjectAssignment.objects.filter(
                Q(teacher=teacher) | Q(classroom__class_teacher=request.user)
            )
        else:
            # A class teacher can inspect another teacher's assignments
            # only within their own classroom(s).
            assignments = SubjectAssignment.objects.filter(
                teacher=teacher,
                classroom__class_teacher=request.user,
            )

            if not assignments.exists():
                messages.error(
                    request,
                    "You don't have permission to view this report.",
                )
                return redirect("dashboard")

    else:
        return redirect("dashboard")

    assignments = assignments.select_related(
        "classroom",
        "subject",
        "teacher",
    )

    assignment_list = list(assignments)

    # Build the classroom choices from permitted assignments only.
    classrooms_by_id = {}

    for assignment in assignment_list:
        classrooms_by_id[assignment.classroom_id] = assignment.classroom

    classrooms = sorted(
        classrooms_by_id.values(),
        key=lambda classroom: classroom.name,
    )

    # Validate the daily report date.
    daily_date_value = request.GET.get("daily_date", "").strip()

    try:
        daily_date = (
            date.fromisoformat(daily_date_value)
            if daily_date_value
            else timezone.localdate()
        )
    except (ValueError, TypeError):
        messages.error(request, "Please select a valid daily report date.")
        return redirect("teacher_report", teacher_id=teacher.id)

    # Validate the classroom report date range.
    start_date_value = request.GET.get("start_date", "").strip()
    end_date_value = request.GET.get("end_date", "").strip()

    try:
        start_date = date.fromisoformat(start_date_value) if start_date_value else None
        end_date = date.fromisoformat(end_date_value) if end_date_value else None

        if start_date and end_date and start_date > end_date:
            raise ValueError

    except (ValueError, TypeError):
        messages.error(request, "Please select a valid date range.")
        return redirect("teacher_report", teacher_id=teacher.id)

    # ---------------------------------------------------------
    # DAILY REPORT
    # ---------------------------------------------------------

    daily_sessions = (
        AttendanceSession.objects.filter(
            timetable_entry__assignment__in=assignments,
            class_date=daily_date,
        )
        .select_related(
            "timetable_entry__assignment__classroom",
            "timetable_entry__assignment__subject",
        )
        .prefetch_related(
            "attendance_records__student",
        )
        .order_by(
            "timetable_entry__assignment__classroom__name",
            "timetable_entry__period",
        )
    )

    daily_reports = []

    for session in daily_sessions:
        records = list(session.attendance_records.all())

        present_records = [
            record for record in records if record.status == Attendance.Status.PRESENT
        ]

        absent_records = [
            record for record in records if record.status == Attendance.Status.ABSENT
        ]

        assignment = session.timetable_entry.assignment

        daily_reports.append(
            {
                "session": session,
                "classroom": assignment.classroom,
                "subject": assignment.subject,
                "period": session.timetable_entry.period,
                "total": len(records),
                "present": len(present_records),
                "absent": len(absent_records),
                "absentees": [
                    record.student
                    for record in sorted(
                        absent_records,
                        key=lambda record: record.student.roll_no,
                    )
                ],
            }
        )

    # ---------------------------------------------------------
    # CLASSROOM REPORT
    # ---------------------------------------------------------

    selected_classroom_id = request.GET.get("classroom_id", "").strip()

    selected_classroom = None

    if selected_classroom_id.isdigit():
        selected_classroom = classrooms_by_id.get(int(selected_classroom_id))

    if selected_classroom is None and classrooms:
        selected_classroom = classrooms[0]

    classroom_assignments = [
        assignment
        for assignment in assignment_list
        if selected_classroom and assignment.classroom_id == selected_classroom.id
    ]

    # Get subjects available to this teacher in the selected classroom.
    available_subjects = [assignment.subject for assignment in classroom_assignments]

    # Read multiple selected subject IDs.
    if "subject_ids" in request.GET:
        requested_subject_ids = request.GET.getlist("subject_ids")
        selected_subject_ids = {
            int(value) for value in requested_subject_ids if value.isdigit()
        }
    else:
        # Select all permitted subjects by default.
        selected_subject_ids = {subject.id for subject in available_subjects}

    # Restrict selection to subjects the requester is allowed to see.
    selected_subjects = [
        subject for subject in available_subjects if subject.id in selected_subject_ids
    ]

    selected_subject_id_set = {subject.id for subject in selected_subjects}

    report_assignments = [
        assignment
        for assignment in classroom_assignments
        if assignment.subject_id in selected_subject_id_set
    ]

    subject_classroom_reports = []

    if selected_classroom:
        students = list(
            Student.objects.filter(classroom=selected_classroom).order_by("roll_no")
        )

        for assignment in report_assignments:
            subject_sessions = AttendanceSession.objects.filter(
                timetable_entry__assignment=assignment,
            )

            if start_date:
                subject_sessions = subject_sessions.filter(class_date__gte=start_date)

            if end_date:
                subject_sessions = subject_sessions.filter(class_date__lte=end_date)

            total_subject_sessions = subject_sessions.count()

            student_stats = (
                Attendance.objects.filter(
                    session__in=subject_sessions,
                    student__classroom=selected_classroom,
                )
                .values("student_id")
                .annotate(
                    present_count=Count(
                        "id",
                        filter=Q(status=Attendance.Status.PRESENT),
                    ),
                )
            )

            stats_by_student = {
                item["student_id"]: item["present_count"] for item in student_stats
            }

            subject_student_reports = []

            for student in students:
                present_count = stats_by_student.get(student.id, 0)

                absent_count = max(
                    total_subject_sessions - present_count,
                    0,
                )

                percentage = (
                    round(
                        present_count / total_subject_sessions * 100,
                        2,
                    )
                    if total_subject_sessions
                    else 0
                )

                subject_student_reports.append(
                    {
                        "student": student,
                        "present": present_count,
                        "absent": absent_count,
                        "total": total_subject_sessions,
                        "percentage": percentage,
                    }
                )

            subject_student_reports.sort(
                key=lambda item: (
                    item["percentage"],
                    item["student"].roll_no,
                )
            )

            subject_classroom_reports.append(
                {
                    "subject": assignment.subject,
                    "total_sessions": total_subject_sessions,
                    "student_reports": subject_student_reports,
                }
            )

    total_classroom_sessions = sum(
        report["total_sessions"] for report in subject_classroom_reports
    )

    # ---------------------------------------------------------
    # EXISTING TEACHER REPORT SUMMARY
    # Keep these values for compatibility with the current template.
    # ---------------------------------------------------------

    sessions = AttendanceSession.objects.filter(
        timetable_entry__assignment__in=assignments,
    )

    if start_date:
        sessions = sessions.filter(class_date__gte=start_date)

    if end_date:
        sessions = sessions.filter(class_date__lte=end_date)

    attendance_records = Attendance.objects.filter(
        session__in=sessions,
    )

    subject_records = (
        attendance_records.values(
            "session__timetable_entry__assignment__classroom__name",
            "session__timetable_entry__assignment__subject__name",
        )
        .annotate(
            total=Count("id"),
            present_count=Count(
                "id",
                filter=Q(status=Attendance.Status.PRESENT),
            ),
        )
        .order_by(
            "session__timetable_entry__assignment__classroom__name",
            "session__timetable_entry__assignment__subject__name",
        )
    )

    subject_reports = []

    for record in subject_records:
        subject_reports.append(
            {
                "classroom": record[
                    "session__timetable_entry__assignment__classroom__name"
                ],
                "subject": record[
                    "session__timetable_entry__assignment__subject__name"
                ],
                "total": record["total"],
                "present": record["present_count"],
                "absent": record["total"] - record["present_count"],
                "percentage": (
                    round(
                        record["present_count"] / record["total"] * 100,
                        2,
                    )
                    if record["total"]
                    else 0
                ),
            }
        )

    total_sessions = sessions.count()
    total = attendance_records.count()

    present = attendance_records.filter(status=Attendance.Status.PRESENT).count()

    absent = total - present
    percentage = (present / total * 100) if total else 0

    return render(
        request,
        "attendance/teacher_report.html",
        {
            "teacher": teacher,
            "assignments": assignment_list,
            "classrooms": classrooms,
            "available_subjects": available_subjects,
            "selected_classroom": selected_classroom,
            "daily_date": daily_date,
            "daily_reports": daily_reports,
            "start_date": start_date,
            "end_date": end_date,
            "total_sessions": total_sessions,
            "total": total,
            "present": present,
            "absent": absent,
            "percentage": round(percentage, 2),
            "subject_reports": subject_reports,
            "selected_subjects": selected_subjects,
            "subject_classroom_reports": subject_classroom_reports,
            "total_classroom_sessions": total_classroom_sessions,
        },
    )
