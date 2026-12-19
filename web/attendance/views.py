import secrets
import string
from datetime import date, datetime, time, timedelta
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .forms import StudentSignupForm
from .models import (
    AcademicCalendarDay,
    Attendance,
    AttendanceSession,
    ClassCancellation,
    Classroom,
    ExtraClass,
    Student,
    Subject,
    SubjectAssignment,
    TimetableEntry,
    User,
    get_effective_timetable_weekday,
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


def get_extra_class_datetimes(extra_class):
    """Returns the scheduled start and end datetimes for an extra class."""
    start_time = PERIOD_TIMES[extra_class.period][0]

    if extra_class.subject.is_lab:
        end_time = PERIOD_TIMES[extra_class.period + 1][1]
    else:
        end_time = PERIOD_TIMES[extra_class.period][1]

    start_datetime = timezone.make_aware(
        datetime.combine(extra_class.class_date, start_time)
    )
    end_datetime = timezone.make_aware(
        datetime.combine(extra_class.class_date, end_time)
    )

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


def generate_classroom_excel(
    classroom, subject_classroom_reports, start_date, end_date
):
    workbook = Workbook()
    workbook.remove(workbook.active)

    # Colours
    navy = "1F4E78"
    blue = "D9EAF7"
    light_blue = "EAF2F8"
    white = "FFFFFF"
    grey = "666666"
    red = "F4CCCC"
    yellow = "FFF2CC"
    border_color = "D9E1F2"

    thin_border = Border(bottom=Side(style="thin", color=border_color))

    title_font = Font(
        name="Arial",
        size=18,
        bold=True,
        color=navy,
    )

    header_fill = PatternFill(
        fill_type="solid",
        fgColor=navy,
    )

    header_font = Font(
        name="Arial",
        bold=True,
        color=white,
        size=11,
    )

    for report in subject_classroom_reports:
        subject = report["subject"]

        worksheet = workbook.create_sheet(title=subject.name[:31])

        worksheet.sheet_view.showGridLines = False

        # --------------------------------------------------
        # Report heading
        # --------------------------------------------------

        worksheet.merge_cells("A1:F1")
        worksheet["A1"] = "ATTENDANCE REPORT"
        worksheet["A1"].font = title_font
        worksheet["A1"].alignment = Alignment(
            horizontal="center",
            vertical="center",
        )

        worksheet.row_dimensions[1].height = 35

        worksheet.merge_cells("A2:F2")
        worksheet["A2"] = f"Classroom: {classroom.name}"
        worksheet["A2"].font = Font(
            name="Arial",
            size=12,
            bold=True,
        )

        worksheet.merge_cells("A3:F3")
        worksheet["A3"] = f"Subject: {subject.name}"
        worksheet["A3"].font = Font(
            name="Arial",
            size=11,
        )

        # --------------------------------------------------
        # Actual session date range for this subject
        # --------------------------------------------------

        sessions = AttendanceSession.objects.filter(
            timetable_entry__assignment__classroom=classroom,
            timetable_entry__assignment__subject=subject,
        )

        if start_date:
            sessions = sessions.filter(class_date__gte=start_date)

        if end_date:
            sessions = sessions.filter(class_date__lte=end_date)

        first_session = (
            sessions.order_by("class_date").values_list("class_date", flat=True).first()
        )

        last_session = (
            sessions.order_by("-class_date")
            .values_list("class_date", flat=True)
            .first()
        )

        if first_session and last_session:
            date_range = (
                f"{first_session.strftime('%d %b %Y')} "
                f"to {last_session.strftime('%d %b %Y')}"
            )
        else:
            date_range = "No attendance sessions recorded"

        worksheet.merge_cells("A4:F4")
        worksheet["A4"] = f"Report period: {date_range}"
        worksheet["A4"].font = Font(
            name="Arial",
            size=10,
            italic=True,
            color=grey,
        )

        # --------------------------------------------------
        # Summary section
        # --------------------------------------------------

        student_reports = report["student_reports"]

        total_students = len(student_reports)
        total_sessions = report["total_sessions"]

        class_average = (
            round(
                sum(item["percentage"] for item in student_reports) / total_students,
                2,
            )
            if total_students
            else 0
        )

        summary_items = [
            ("A6:B6", "A7:B7", "TOTAL STUDENTS", total_students),
            ("C6:D6", "C7:D7", "TOTAL SESSIONS", total_sessions),
            ("E6:F6", "E7:F7", "CLASS AVERAGE", class_average),
        ]

        for label_range, value_range, label, value in summary_items:
            worksheet.merge_cells(label_range)
            worksheet.merge_cells(value_range)

            label_cell = worksheet[label_range.split(":")[0]]
            value_cell = worksheet[value_range.split(":")[0]]

            label_cell.value = label
            label_cell.fill = PatternFill(
                fill_type="solid",
                fgColor=navy,
            )
            label_cell.font = Font(
                bold=True,
                color=white,
                size=10,
            )
            label_cell.alignment = Alignment(
                horizontal="center",
                vertical="center",
            )

            value_cell.value = value
            value_cell.fill = PatternFill(
                fill_type="solid",
                fgColor=light_blue,
            )
            value_cell.font = Font(
                bold=True,
                size=15,
                color=navy,
            )
            value_cell.alignment = Alignment(
                horizontal="center",
                vertical="center",
            )

            if label == "CLASS AVERAGE":
                value_cell.number_format = '0.00"%"'

        worksheet.row_dimensions[6].height = 23
        worksheet.row_dimensions[7].height = 32

        # --------------------------------------------------
        # Student attendance table
        # --------------------------------------------------

        worksheet.merge_cells("A9:F9")
        worksheet["A9"] = "STUDENT ATTENDANCE DETAILS"
        worksheet["A9"].font = Font(
            bold=True,
            size=12,
            color=navy,
        )
        worksheet["A9"].alignment = Alignment(
            horizontal="left",
            vertical="center",
        )

        headers = [
            "Roll No.",
            "Student Name",
            "Present",
            "Absent",
            "Total Sessions",
            "Attendance %",
        ]

        header_row = 10

        for column, heading in enumerate(headers, start=1):
            cell = worksheet.cell(
                row=header_row,
                column=column,
                value=heading,
            )
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(
                horizontal="center",
                vertical="center",
            )

        worksheet.row_dimensions[header_row].height = 28

        for item in student_reports:
            student = item["student"]

            worksheet.append(
                [
                    student.roll_no,
                    student.name,
                    item["present"],
                    item["absent"],
                    item["total"],
                    item["percentage"],
                ]
            )

        first_data_row = header_row + 1
        last_data_row = worksheet.max_row

        # --------------------------------------------------
        # Student row formatting
        # --------------------------------------------------

        for row_number in range(first_data_row, last_data_row + 1):
            fill_color = white if row_number % 2 == 0 else light_blue

            for cell in worksheet[row_number]:
                cell.fill = PatternFill(
                    fill_type="solid",
                    fgColor=fill_color,
                )
                cell.border = thin_border
                cell.font = Font(
                    name="Arial",
                    size=10,
                )
                cell.alignment = Alignment(
                    vertical="center",
                    horizontal=("left" if cell.column == 2 else "center"),
                )

            worksheet.cell(
                row=row_number,
                column=6,
            ).number_format = '0.00"%"'

            worksheet.row_dimensions[row_number].height = 23

        # --------------------------------------------------
        # Attendance highlighting
        # --------------------------------------------------

        attendance_range = f"F{first_data_row}:F{last_data_row}"

        worksheet.conditional_formatting.add(
            attendance_range,
            CellIsRule(
                operator="lessThan",
                formula=["75"],
                fill=PatternFill(
                    fill_type="solid",
                    fgColor=red,
                ),
            ),
        )

        worksheet.conditional_formatting.add(
            attendance_range,
            CellIsRule(
                operator="between",
                formula=["75", "84.999999"],
                fill=PatternFill(
                    fill_type="solid",
                    fgColor=yellow,
                ),
            ),
        )

        # --------------------------------------------------
        # Table settings
        # --------------------------------------------------

        worksheet.freeze_panes = "A11"

        if last_data_row >= first_data_row:
            worksheet.auto_filter.ref = f"A{header_row}:F{last_data_row}"

        column_widths = {
            "A": 13,
            "B": 34,
            "C": 15,
            "D": 15,
            "E": 19,
            "F": 19,
        }

        for column, width in column_widths.items():
            worksheet.column_dimensions[column].width = width

        # Print settings
        worksheet.sheet_properties.pageSetUpPr.fitToPage = True
        worksheet.page_setup.fitToWidth = 1
        worksheet.page_setup.fitToHeight = 0
        worksheet.page_setup.orientation = "landscape"
        worksheet.page_setup.paperSize = worksheet.PAPERSIZE_A4

        worksheet.print_title_rows = "1:10"

    # ------------------------------------------------------
    # Save workbook
    # ------------------------------------------------------

    output = BytesIO()
    workbook.save(output)
    output.seek(0)

    return output


@login_required
def dashboard(request):
    if request.user.role == User.Role.STUDENT:
        student = (
            Student.objects.filter(user=request.user)
            .select_related("classroom")
            .first()
        )

        if not student:
            return render(
                request,
                "attendance/student_pending.html",
                {"registration_status": "UNLINKED"},
            )

        if student.registration_status != Student.RegistrationStatus.APPROVED:
            return render(
                request,
                "attendance/student_pending.html",
                {"registration_status": student.registration_status},
            )

        return redirect("student_portal")

    classrooms = get_accessible_classrooms(request.user)

    return render(
        request,
        "attendance/dashboard.html",
        {
            "classrooms": classrooms,
            "user_role": request.user.role,
        },
    )


def student_signup(request):
    if request.user.is_authenticated:
        return redirect("dashboard")

    if request.method == "POST":
        form = StudentSignupForm(request.POST)

        if form.is_valid():
            classroom = form.cleaned_data["classroom"]
            roll_no = form.cleaned_data["roll_no"]

            with transaction.atomic():
                user = form.save()

                student = Student.objects.select_for_update().get(
                    classroom=classroom,
                    roll_no=roll_no,
                )

                student.user = user
                student.registration_status = Student.RegistrationStatus.PENDING
                student.save(update_fields=["user", "registration_status"])

            messages.success(
                request,
                "Account created. Your student registration is awaiting staff approval.",
            )
            return redirect("login")
    else:
        form = StudentSignupForm()

    return render(
        request,
        "attendance/student_signup.html",
        {"form": form},
    )


@login_required
def student_portal(request):
    if request.user.role != User.Role.STUDENT:
        return redirect("dashboard")

    student = (
        Student.objects.filter(
            user=request.user,
        )
        .select_related("classroom")
        .first()
    )

    if not student:
        return render(
            request,
            "attendance/student_pending.html",
            {"registration_status": "UNLINKED"},
        )

    if student.registration_status != Student.RegistrationStatus.APPROVED:
        return render(
            request,
            "attendance/student_pending.html",
            {"registration_status": student.registration_status},
        )

    attendance_stats = student.attendance_records.aggregate(
        total=Count("id"),
        present=Count("id", filter=Q(status=Attendance.Status.PRESENT)),
        absent=Count("id", filter=Q(status=Attendance.Status.ABSENT)),
    )

    subject_records = student.attendance_records.select_related(
        "session__timetable_entry__assignment__subject",
        "session__extra_class__subject",
    )

    subject_totals = {}

    for record in subject_records:
        if record.session.timetable_entry_id:
            subject_name = record.session.timetable_entry.assignment.subject.name
        else:
            subject_name = record.session.extra_class.subject.name

        if subject_name not in subject_totals:
            subject_totals[subject_name] = {
                "name": subject_name,
                "total": 0,
                "present": 0,
                "absent": 0,
            }

        subject_totals[subject_name]["total"] += 1

        if record.status == Attendance.Status.PRESENT:
            subject_totals[subject_name]["present"] += 1
        else:
            subject_totals[subject_name]["absent"] += 1

    subject_stats = sorted(
        subject_totals.values(),
        key=lambda subject: subject["name"],
    )
    total = attendance_stats["total"]
    present = attendance_stats["present"]

    percentage = round((present / total) * 100, 2) if total else 0

    return render(
        request,
        "attendance/student_portal.html",
        {
            "student": student,
            "attendance_stats": attendance_stats,
            "attendance_percentage": percentage,
            "subject_stats": subject_stats,
        },
    )


@login_required
@require_POST
def review_student_registration(request, student_id, action):
    if request.user.role not in (User.Role.ADMIN, User.Role.TEACHER):
        messages.error(request, "You don't have permission to review registrations.")
        return redirect("dashboard")

    student = get_object_or_404(
        Student.objects.select_related("classroom", "user"),
        id=student_id,
    )

    if not can_manage_classroom(request.user, student.classroom):
        messages.error(request, "You don't have permission to manage this classroom.")
        return redirect("student_approvals")

    if (
        not student.user
        or student.registration_status != Student.RegistrationStatus.PENDING
    ):
        messages.error(request, "This registration is no longer pending.")
        return redirect("student_approvals")

    if action == "approve":
        student.registration_status = Student.RegistrationStatus.APPROVED
        student.save(update_fields=["registration_status"])
        messages.success(request, f"{student.name} has been approved.")

    elif action == "reject":
        rejected_user = student.user
        student_name = student.name

        student.registration_status = Student.RegistrationStatus.UNREGISTERED
        student.user = None
        student.save(update_fields=["user", "registration_status"])

        rejected_user.delete()

        messages.success(
            request,
            f"{student_name}'s account has been rejected and deleted. They can register again.",
        )

    else:
        messages.error(request, "Invalid review action.")

    return redirect("student_approvals")


@login_required
def student_approvals(request):
    if request.user.role not in (User.Role.ADMIN, User.Role.TEACHER):
        messages.error(request, "You don't have permission to review registrations.")
        return redirect("dashboard")

    pending_students = (
        Student.objects.filter(
            registration_status=Student.RegistrationStatus.PENDING,
            user__isnull=False,
        )
        .select_related("classroom", "user")
        .order_by("classroom__name", "roll_no")
    )

    if request.user.role == User.Role.TEACHER:
        pending_students = pending_students.filter(
            classroom__class_teacher=request.user
        )

    return render(
        request,
        "attendance/student_approvals.html",
        {"pending_students": pending_students},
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
        department = request.POST.get("department", "").strip()
        semester_value = request.POST.get("semester", "").strip()
        allowed_departments = {
            "CSE",
            "ECE",
            "EEE",
            "ME",
            "CE",
            "ISE",
        }

        if department not in allowed_departments:
            messages.error(request, "Please select a valid department.")
            return redirect("dashboard")
        if not name or not department or not semester_value:
            messages.error(
                request,
                "Please fill in the classroom name, department and semester.",
            )
            return redirect("dashboard")

        try:
            semester = int(semester_value)

            if semester < 1:
                raise ValueError

        except (ValueError, TypeError):
            messages.error(request, "Please enter a valid semester number.")
            return redirect("dashboard")

        Classroom.objects.create(
            name=name,
            code=generate_class_code(),
            department=department,
            semester=semester,
            class_teacher=None,
        )

        messages.success(request, "Classroom created successfully.")
        return redirect("dashboard")

    return redirect("dashboard")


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

    cancelled_slots = set(
        ClassCancellation.objects.filter(
            timetable_entry__in=entries,
            class_date__range=(today, today + timedelta(days=6)),
        ).values_list("timetable_entry_id", "class_date")
    )

    extra_classes = list(
        ExtraClass.objects.filter(
            teacher=request.user,
            class_date__range=(today, today + timedelta(days=6)),
        ).select_related(
            "classroom",
            "subject",
            "teacher",
        )
    )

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

            is_cancelled = (entry.id, class_date) in cancelled_slots

            status = (
                "cancelled" if is_cancelled else get_class_status(entry, class_date)
            )

            has_session = AttendanceSession.objects.filter(
                timetable_entry=entry,
                class_date=class_date,
            ).exists()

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
                    "show_mark": (
                        not is_cancelled and not has_session and status == "editable"
                    ),
                    "show_report": (
                        not is_cancelled and has_session and now >= end_datetime
                    ),
                    "show_edit": has_session and status == "editable",
                    "show_cancel": not is_cancelled and not has_session,
                    "is_next": False,
                    "display_status": display_status,
                    "is_cancelled": is_cancelled,
                }
            )

            # Add extra classes scheduled by this teacher.
    for extra_class in extra_classes:
        start_datetime, end_datetime = get_extra_class_datetimes(extra_class)
        has_session = AttendanceSession.objects.filter(
            extra_class=extra_class,
        ).exists()

        if now < start_datetime:
            status = "upcoming"
            display_status = "upcoming"
        elif now <= end_datetime:
            status = "editable"
            display_status = "ongoing"
        else:
            status = (
                "editable" if now <= end_datetime + timedelta(hours=24) else "locked"
            )
            display_status = "completed"

        scheduled_classes.append(
            {
                "entry": None,
                "extra_class": extra_class,
                "is_extra_class": True,
                "classroom": extra_class.classroom,
                "subject": extra_class.subject,
                "class_date": extra_class.class_date,
                "weekday": extra_class.class_date.strftime("%A"),
                "start_time": start_datetime.strftime("%H:%M"),
                "end_time": end_datetime.strftime("%H:%M"),
                "status": status,
                "is_current": start_datetime <= now <= end_datetime,
                "show_mark": not has_session and status == "editable",
                "show_report": False,
                "show_edit": has_session and status == "editable",
                "show_cancel": False,
                "is_next": False,
                "display_status": display_status,
                "is_cancelled": False,
            }
        )

    scheduled_classes.sort(
        key=lambda item: (
            item["class_date"],
            item["start_time"],
            (
                item["extra_class"].period
                if item.get("is_extra_class")
                else item["entry"].period
            ),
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
@require_POST
def cancel_class(request, timetable_entry_id):
    if request.user.role != User.Role.TEACHER:
        messages.error(request, "Only teachers can cancel classes.")
        return redirect("dashboard")

    entry = get_object_or_404(
        TimetableEntry.objects.select_related(
            "assignment__teacher",
            "assignment__classroom",
            "assignment__subject",
        ),
        pk=timetable_entry_id,
    )

    if entry.assignment.teacher_id != request.user.id:
        messages.error(request, "You cannot cancel another teacher's class.")
        return redirect("teacher_timetable")

    class_date_string = request.POST.get("class_date", "")

    try:
        class_date = datetime.strptime(
            class_date_string,
            "%Y-%m-%d",
        ).date()
    except ValueError:
        messages.error(request, "Invalid class date.")
        return redirect("teacher_timetable")

    start_datetime, _ = get_class_datetimes(entry, class_date)

    if timezone.localtime() >= start_datetime:
        messages.error(request, "A class cannot be cancelled after it has started.")
        return redirect("teacher_timetable")

    cancellation = ClassCancellation(
        timetable_entry=entry,
        class_date=class_date,
        cancelled_by=request.user,
    )

    try:
        cancellation.full_clean()
        cancellation.save()
        messages.success(request, "Class cancelled successfully.")
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    except IntegrityError:
        messages.error(request, "This class has already been cancelled.")

    return redirect("teacher_timetable")


@login_required
def schedule_extra_class(request):
    if request.user.role != User.Role.TEACHER:
        messages.error(request, "Only teachers can schedule extra classes.")
        return redirect("dashboard")

    # Subjects this teacher is qualified to teach.
    subject_ids = (
        SubjectAssignment.objects.filter(
            teacher=request.user,
        )
        .values_list("subject_id", flat=True)
        .distinct()
    )

    subjects = Subject.objects.filter(
        id__in=subject_ids,
    ).order_by("name")

    # Classrooms where at least one of those subjects is assigned.
    classroom_ids = (
        SubjectAssignment.objects.filter(
            subject_id__in=subject_ids,
        )
        .values_list("classroom_id", flat=True)
        .distinct()
    )

    classrooms = Classroom.objects.filter(
        id__in=classroom_ids,
    ).order_by("name")

    if request.method == "POST":
        class_date_string = request.POST.get("class_date", "")
        classroom_id = request.POST.get("classroom")
        subject_id = request.POST.get("subject")
        period_string = request.POST.get("period")

        try:
            class_date = date.fromisoformat(class_date_string)
            classroom = get_object_or_404(classrooms, pk=classroom_id)
            subject = get_object_or_404(subjects, pk=subject_id)
            period = int(period_string)

            extra_class = ExtraClass(
                classroom=classroom,
                subject=subject,
                teacher=request.user,
                class_date=class_date,
                period=period,
                created_by=request.user,
            )

            extra_class.full_clean()
            extra_class.save()

            messages.success(request, "Extra class scheduled successfully.")
            return redirect("teacher_timetable")

        except (ValueError, TypeError):
            messages.error(request, "Please enter valid extra-class details.")

        except ValidationError as error:
            messages.error(request, "; ".join(error.messages))

        except IntegrityError:
            messages.error(
                request,
                "This extra class conflicts with an existing schedule.",
            )

    return render(
        request,
        "attendance/schedule_extra_class.html",
        {
            "subjects": subjects,
            "classrooms": classrooms,
            "periods": range(1, 7),
            "form_data": request.POST if request.method == "POST" else {},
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
def mark_attendance(request, timetable_entry_id=None, extra_class_id=None):

    timetable_entry = None
    extra_class = None
    is_extra_class = extra_class_id is not None

    if is_extra_class:
        extra_class = get_object_or_404(
            ExtraClass.objects.select_related(
                "classroom",
                "subject",
                "teacher",
            ),
            id=extra_class_id,
        )

        classroom = extra_class.classroom

        if request.user.role == User.Role.TEACHER:
            if extra_class.teacher_id != request.user.id:
                messages.error(
                    request,
                    "You cannot mark attendance for this extra class.",
                )
                return redirect("dashboard")

        elif request.user.role != User.Role.ADMIN:
            return redirect("dashboard")

    else:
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
                messages.error(
                    request,
                    "You cannot mark attendance for this subject.",
                )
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

    if is_extra_class:
        selected_date = extra_class.class_date
    else:
        selected_date = request.GET.get(
            "date",
            timezone.localdate().isoformat(),
        )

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

    # Cancelled classes cannot have attendance marked.
    if not is_extra_class:
        is_cancelled = ClassCancellation.objects.filter(
            timetable_entry=timetable_entry,
            class_date=selected_date,
        ).exists()

        if is_cancelled:
            messages.error(request, "This class has been cancelled.")
            return redirect("teacher_timetable")

    # Determine the attendance editing window.
    if is_extra_class:
        start_datetime, end_datetime = get_extra_class_datetimes(extra_class)
        now = timezone.localtime()

        if now < start_datetime:
            class_status = "upcoming"
        elif now <= end_datetime + timedelta(hours=24):
            class_status = "editable"
        else:
            class_status = "locked"
    else:
        class_status = get_class_status(timetable_entry, selected_date)
    if is_extra_class:
        attendance_url = reverse(
            "extra_class_attendance",
            args=[extra_class.id],
        )
    else:
        attendance_url = reverse(
            "mark_attendance",
            args=[timetable_entry.id],
        )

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
        return redirect(f"{attendance_url}?date={selected_date.isoformat()}")

    if request.method == "POST":
        attendance_data = []

        # Mode 1: Teacher enters only absent roll numbers.
        if (
            request.user.role == User.Role.TEACHER
            and request.user.attendance_mode == User.AttendanceMode.ABSENT_ROLL_NUMBERS
        ):
            raw_roll_numbers = request.POST.get("absent_roll_numbers", "")

            entered_roll_numbers = [
                roll.strip()
                for roll in raw_roll_numbers.replace(",", " ").replace(";", " ").split()
                if roll.strip()
            ]

            # Detect duplicate entries.
            seen_roll_numbers = set()
            duplicate_roll_numbers = []

            for roll in entered_roll_numbers:
                normalized = roll.casefold()

                if normalized in seen_roll_numbers:
                    duplicate_roll_numbers.append(roll)
                else:
                    seen_roll_numbers.add(normalized)

            # Match entered roll numbers with students in this classroom.
            students_by_roll = {
                str(student.roll_no).strip().casefold(): student for student in students
            }

            invalid_roll_numbers = [
                roll
                for roll in entered_roll_numbers
                if roll.casefold() not in students_by_roll
            ]

            if duplicate_roll_numbers or invalid_roll_numbers:
                error_parts = []

                if duplicate_roll_numbers:
                    error_parts.append(
                        "Duplicate roll numbers: " + ", ".join(duplicate_roll_numbers)
                    )

                if invalid_roll_numbers:
                    error_parts.append(
                        "Invalid roll numbers: " + ", ".join(invalid_roll_numbers)
                    )

                messages.error(request, ". ".join(error_parts) + ".")

                return redirect(f"{attendance_url}?date={selected_date.isoformat()}")

            absent_roll_numbers = {roll.casefold() for roll in entered_roll_numbers}

            for student in students:
                status = (
                    "ABSENT"
                    if str(student.roll_no).strip().casefold() in absent_roll_numbers
                    else "PRESENT"
                )

                attendance_data.append((student, status))

        # Mode 2: Individual Present/Absent selection.
        else:
            for student in students:
                status = request.POST.get(f"status_{student.id}")

                if status not in ["PRESENT", "ABSENT"]:
                    messages.error(
                        request,
                        "Please mark every student as Present or Absent.",
                    )

                    return redirect(
                        f"{attendance_url}?date={selected_date.isoformat()}"
                    )

                attendance_data.append((student, status))

        # Save attendance using the existing database structure.
        with transaction.atomic():
            if is_extra_class:
                session, created = AttendanceSession.objects.get_or_create(
                    extra_class=extra_class,
                    defaults={"class_date": selected_date},
                )
            else:
                session, created = AttendanceSession.objects.get_or_create(
                    timetable_entry=timetable_entry,
                    class_date=selected_date,
                )

            session.full_clean()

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

        return redirect(f"{attendance_url}?date={selected_date.isoformat()}")

    if is_extra_class:
        session = AttendanceSession.objects.filter(
            extra_class=extra_class,
        ).first()
    else:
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
            "extra_class": extra_class,
            "is_extra_class": is_extra_class,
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


def generate_attendance_register(classroom, subject, sessions, students):
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Attendance Register"
    worksheet.sheet_view.showGridLines = False

    navy = "1F4E78"
    white = "FFFFFF"
    border_color = "808080"

    header_fill = PatternFill(fill_type="solid", fgColor=navy)
    header_font = Font(
        name="Arial",
        bold=True,
        color=white,
        size=10,
    )

    thin_border = Border(
        left=Side(style="thin", color=border_color),
        right=Side(style="thin", color=border_color),
        top=Side(style="thin", color=border_color),
        bottom=Side(style="thin", color=border_color),
    )

    # --------------------------------------------------
    # Title
    # --------------------------------------------------

    worksheet.merge_cells("A1:D1")
    worksheet["A1"] = "ATTENDANCE REGISTER"
    worksheet["A1"].font = Font(
        name="Arial",
        size=18,
        bold=True,
        color=navy,
    )
    worksheet["A1"].alignment = Alignment(horizontal="center")

    worksheet["A2"] = "Classroom:"
    worksheet["B2"] = classroom.name

    worksheet["A3"] = "Subject:"
    worksheet["B3"] = subject.name

    worksheet["A4"] = "Total Classes:"
    worksheet["B4"] = len(sessions)

    # --------------------------------------------------
    # Header rows
    # --------------------------------------------------

    header_row = 6
    number_row_1 = 7
    date_row_1 = 8
    number_row_2 = 9
    date_row_2 = 10

    session_start_col = 4
    classes_per_row = 25
    max_sessions = 50

    # Student information headers
    worksheet.cell(header_row, 1, "Sl No")
    worksheet.cell(header_row, 2, "USN")
    worksheet.cell(header_row, 3, "Name")

    for col in range(1, 4):
        worksheet.merge_cells(
            start_row=header_row,
            start_column=col,
            end_row=date_row_2,
            end_column=col,
        )

    # --------------------------------------------------
    # Class header: 1-25 first row, 26-50 second row
    # Only 25 physical columns are used
    # --------------------------------------------------

    for index in range(max_sessions):
        col = session_start_col + (index % classes_per_row)

        number_row = number_row_1 if index < 25 else number_row_2
        date_row = date_row_1 if index < 25 else date_row_2

        worksheet.cell(number_row, col, index + 1)

        if index < len(sessions):
            date_cell = worksheet.cell(
                date_row,
                col,
                sessions[index].class_date,
            )
            date_cell.number_format = "dd/mm"

    # --------------------------------------------------
    # Summary columns immediately after 25 class columns
    # --------------------------------------------------

    present_col = session_start_col + classes_per_row
    total_col = present_col + 1
    percentage_col = total_col + 1

    for col, label in (
        (present_col, "Present"),
        (total_col, "Total"),
        (percentage_col, "Attendance %"),
    ):
        worksheet.merge_cells(
            start_row=number_row_1,
            start_column=col,
            end_row=date_row_2,
            end_column=col,
        )

        worksheet.cell(number_row_1, col, label)

    # --------------------------------------------------
    # Load attendance records
    # --------------------------------------------------

    attendance_map = {}

    for session in sessions:
        records = Attendance.objects.filter(
            session=session,
        ).values_list("student_id", "status")

        attendance_map[session.id] = dict(records)

    # --------------------------------------------------
    # Student attendance rows
    # --------------------------------------------------

    student_start_row = 11

    for student_index, student in enumerate(students):
        row1 = student_start_row + student_index * 2
        row2 = row1 + 1

        # Merge student information across two rows
        for col in range(1, 4):
            worksheet.merge_cells(
                start_row=row1,
                start_column=col,
                end_row=row2,
                end_column=col,
            )

        worksheet.cell(row1, 1, student_index + 1)
        worksheet.cell(row1, 2, student.roll_no)
        worksheet.cell(row1, 3, student.name)

        for col in range(1, 4):
            worksheet.cell(row1, col).alignment = Alignment(
                horizontal="center",
                vertical="center",
            )

        present_count = 0

        # --------------------------------------------------
        # Attendance marks
        # --------------------------------------------------

        for index, session in enumerate(sessions):
            if index >= max_sessions:
                break

            # Reuse same 25 columns on both student rows
            col = session_start_col + (index % classes_per_row)

            target_row = row1 if index < 25 else row2

            status = attendance_map[session.id].get(
                student.id,
                Attendance.Status.ABSENT,
            )

            mark = "P" if status == Attendance.Status.PRESENT else "A"

            worksheet.cell(
                target_row,
                col,
                value=mark,
            )

            if mark == "P":
                present_count += 1

        # --------------------------------------------------
        # Student totals
        # --------------------------------------------------

        total_sessions = len(sessions)

        percentage = (
            round(present_count / total_sessions * 100, 2) if total_sessions else 0
        )

        for col in (
            present_col,
            total_col,
            percentage_col,
        ):
            worksheet.merge_cells(
                start_row=row1,
                start_column=col,
                end_row=row2,
                end_column=col,
            )

        worksheet.cell(row1, present_col, present_count)
        worksheet.cell(row1, total_col, total_sessions)
        worksheet.cell(row1, percentage_col, percentage)

        worksheet.cell(
            row1,
            percentage_col,
        ).number_format = '0.00"%"'

        # --------------------------------------------------
        # Student row styling
        # --------------------------------------------------

        for row in (row1, row2):
            for cell in worksheet[row]:
                cell.border = thin_border
                cell.font = Font(name="Arial", size=10)
                cell.alignment = Alignment(
                    horizontal="center",
                    vertical="center",
                )

        worksheet.row_dimensions[row1].height = 22
        worksheet.row_dimensions[row2].height = 22

    # --------------------------------------------------
    # Header styling
    # --------------------------------------------------

    for row in range(header_row, date_row_2 + 1):
        for cell in worksheet[row]:
            cell.fill = header_fill
            cell.font = header_font
            cell.border = thin_border
            cell.alignment = Alignment(
                horizontal="center",
                vertical="center",
                wrap_text=True,
            )

    # --------------------------------------------------
    # Column widths
    # --------------------------------------------------

    worksheet.column_dimensions["A"].width = 8
    worksheet.column_dimensions["B"].width = 16
    worksheet.column_dimensions["C"].width = 28

    for col in range(
        session_start_col,
        percentage_col + 1,
    ):
        worksheet.column_dimensions[get_column_letter(col)].width = 10

    worksheet.freeze_panes = "D11"

    # --------------------------------------------------
    # Print settings - A3 landscape
    # --------------------------------------------------

    worksheet.page_setup.orientation = "landscape"
    worksheet.page_setup.paperSize = worksheet.PAPERSIZE_A3
    worksheet.page_setup.fitToWidth = 1
    worksheet.page_setup.fitToHeight = 0

    worksheet.sheet_properties.pageSetUpPr.fitToPage = True

    worksheet.page_margins.left = 0.25
    worksheet.page_margins.right = 0.25
    worksheet.page_margins.top = 0.5
    worksheet.page_margins.bottom = 0.5

    worksheet.print_title_rows = "6:10"

    # --------------------------------------------------
    # Save
    # --------------------------------------------------

    output = BytesIO()
    workbook.save(output)
    output.seek(0)

    return output


@login_required
def download_attendance_register(request, teacher_id):
    teacher = get_object_or_404(
        User,
        id=teacher_id,
        role=User.Role.TEACHER,
    )

    if request.user.role == User.Role.ADMIN:
        assignments = SubjectAssignment.objects.filter(teacher=teacher)

    elif request.user.role == User.Role.TEACHER:
        if request.user.id == teacher.id:
            assignments = SubjectAssignment.objects.filter(
                Q(teacher=teacher) | Q(classroom__class_teacher=request.user)
            )
        else:
            assignments = SubjectAssignment.objects.filter(
                teacher=teacher,
                classroom__class_teacher=request.user,
            )

            if not assignments.exists():
                messages.error(
                    request,
                    "You don't have permission to download this register.",
                )
                return redirect("dashboard")
    else:
        return redirect("dashboard")

    assignments = assignments.select_related("classroom", "subject")

    classroom_id = request.GET.get("classroom_id", "").strip()
    subject_id = request.GET.get("subject_id", "").strip()

    if not classroom_id.isdigit() or not subject_id.isdigit():
        messages.error(request, "Please select a classroom and subject.")
        return redirect("teacher_report", teacher_id=teacher.id)

    assignment = assignments.filter(
        classroom_id=int(classroom_id),
        subject_id=int(subject_id),
    ).first()

    if not assignment:
        messages.error(
            request,
            "You don't have permission to access this classroom and subject.",
        )
        return redirect("teacher_report", teacher_id=teacher.id)

    classroom = assignment.classroom
    subject = assignment.subject

    sessions = AttendanceSession.objects.filter(
        Q(
            timetable_entry__assignment__classroom=classroom,
            timetable_entry__assignment__subject=subject,
        )
        | Q(
            extra_class__classroom=classroom,
            extra_class__subject=subject,
        ),
        class_date__lte=date.today(),
    ).order_by("class_date", "id")

    students = list(Student.objects.filter(classroom=classroom).order_by("roll_no"))

    excel_file = generate_attendance_register(
        classroom,
        subject,
        list(sessions),
        students,
    )

    response = HttpResponse(
        excel_file.getvalue(),
        content_type=(
            "application/vnd.openxmlformats-officedocument." "spreadsheetml.sheet"
        ),
    )

    response["Content-Disposition"] = (
        f'attachment; filename="{classroom.code}_{subject.name}_register.xlsx"'
    )

    return response


@login_required
def download_classroom_report_excel(request, teacher_id):
    teacher = get_object_or_404(
        User,
        id=teacher_id,
        role=User.Role.TEACHER,
    )

    # Apply the same report permissions as teacher_report().
    if request.user.role == User.Role.ADMIN:
        assignments = SubjectAssignment.objects.filter(teacher=teacher)

    elif request.user.role == User.Role.TEACHER:
        if request.user.id == teacher.id:
            assignments = SubjectAssignment.objects.filter(
                Q(teacher=teacher) | Q(classroom__class_teacher=request.user)
            )
        else:
            assignments = SubjectAssignment.objects.filter(
                teacher=teacher,
                classroom__class_teacher=request.user,
            )

            if not assignments.exists():
                messages.error(
                    request,
                    "You don't have permission to download this report.",
                )
                return redirect("dashboard")
    else:
        return redirect("dashboard")

    assignments = assignments.select_related("classroom", "subject")
    assignment_list = list(assignments)

    # Validate the selected classroom.
    classroom_id = request.GET.get("classroom_id", "").strip()

    if not classroom_id.isdigit():
        messages.error(request, "Please select a valid classroom.")
        return redirect("teacher_report", teacher_id=teacher.id)

    classroom_assignments = [
        assignment
        for assignment in assignment_list
        if assignment.classroom_id == int(classroom_id)
    ]

    if not classroom_assignments:
        messages.error(
            request,
            "You don't have permission to access this classroom.",
        )
        return redirect("teacher_report", teacher_id=teacher.id)

    classroom = classroom_assignments[0].classroom

    # Validate selected subjects against permitted assignments.
    available_subject_ids = {
        assignment.subject_id for assignment in classroom_assignments
    }

    if "subject_ids" in request.GET:
        requested_ids = request.GET.getlist("subject_ids")
        selected_ids = {int(value) for value in requested_ids if value.isdigit()}
    else:
        selected_ids = available_subject_ids

    selected_ids &= available_subject_ids

    report_assignments = [
        assignment
        for assignment in classroom_assignments
        if assignment.subject_id in selected_ids
    ]

    if not report_assignments:
        messages.error(request, "Please select at least one subject.")
        return redirect("teacher_report", teacher_id=teacher.id)

    # Validate the date range.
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

    # Generate the same per-subject student statistics as the report.
    students = list(Student.objects.filter(classroom=classroom).order_by("roll_no"))

    subject_classroom_reports = []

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
                student__classroom=classroom,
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

        student_reports = []

        for student in students:
            present_count = stats_by_student.get(student.id, 0)
            absent_count = max(total_subject_sessions - present_count, 0)

            percentage = (
                round(present_count / total_subject_sessions * 100, 2)
                if total_subject_sessions
                else 0
            )

            student_reports.append(
                {
                    "student": student,
                    "present": present_count,
                    "absent": absent_count,
                    "total": total_subject_sessions,
                    "percentage": percentage,
                }
            )

        student_reports.sort(
            key=lambda item: (
                item["percentage"],
                item["student"].roll_no,
            )
        )

        subject_classroom_reports.append(
            {
                "subject": assignment.subject,
                "total_sessions": total_subject_sessions,
                "student_reports": student_reports,
            }
        )

    # Create and return the Excel file.
    excel_file = generate_classroom_excel(
        classroom,
        subject_classroom_reports,
        start_date,
        end_date,
    )

    response = HttpResponse(
        excel_file.getvalue(),
        content_type=(
            "application/vnd.openxmlformats-officedocument." "spreadsheetml.sheet"
        ),
    )

    response["Content-Disposition"] = (
        f'attachment; filename="{classroom.code}_attendance_report.xlsx"'
    )

    return response


@login_required
def email_classroom_report(request, teacher_id):
    # The report must be sent to the currently logged-in user's email.
    if not request.user.email:
        messages.error(
            request,
            "Your account does not have an email address configured.",
        )
        return redirect("teacher_report", teacher_id=teacher_id)

    # Reuse the download view to perform all permission checks,
    # filtering, date validation, and Excel generation.
    excel_response = download_classroom_report_excel(request, teacher_id)

    # If validation failed, preserve the original redirect.
    if excel_response.status_code != 200:
        return excel_response

    # Extract the generated Excel filename.
    content_disposition = excel_response["Content-Disposition"]
    filename = content_disposition.split('filename="', 1)[1].rsplit('"', 1)[0]

    # Prepare the email with the Excel attachment.
    email = EmailMessage(
        subject="AttendanceLogger - Classroom Attendance Report",
        body=(
            "Hello,\n\n"
            "Please find your requested classroom attendance report "
            "attached as an Excel file.\n\n"
            "Regards,\n"
            "AttendanceLogger"
        ),
        to=[request.user.email],
    )

    email.attach(
        filename,
        excel_response.content,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    try:
        email.send(fail_silently=False)
        messages.success(
            request,
            f"Attendance report successfully emailed to {request.user.email}.",
        )
    except Exception:
        messages.error(
            request,
            "Unable to send the report email. Please try again later.",
        )

    return redirect("teacher_report", teacher_id=teacher_id)


@login_required
def settings_view(request):
    if request.method == "POST":
        if request.POST.get("form_type") == "attendance_preferences":
            if request.user.role != User.Role.TEACHER:
                messages.error(
                    request, "You are not allowed to change attendance preferences."
                )
                return redirect("settings")

            attendance_mode = request.POST.get("attendance_mode")

            valid_modes = [choice[0] for choice in User.AttendanceMode.choices]

            if attendance_mode not in valid_modes:
                messages.error(request, "Please select a valid attendance mode.")
                return redirect("settings")

            request.user.attendance_mode = attendance_mode
            request.user.save(update_fields=["attendance_mode"])

            messages.success(request, "Attendance preferences saved successfully.")
            return redirect("settings")

        if request.POST.get("form_type") == "account":
            if request.user.role != User.Role.ADMIN:
                messages.error(request, "You are not allowed to edit account details.")
                return redirect("settings")

            first_name = request.POST.get("first_name", "").strip()
            last_name = request.POST.get("last_name", "").strip()
            email = request.POST.get("email", "").strip()

            if not first_name or not email:
                messages.error(request, "First name and email are required.")
                return redirect("settings")

            if (
                User.objects.filter(email__iexact=email)
                .exclude(pk=request.user.pk)
                .exists()
            ):
                messages.error(request, "This email address is already in use.")
                return redirect("settings")

            request.user.first_name = first_name
            request.user.last_name = last_name
            request.user.email = email
            request.user.save()

            messages.success(request, "Account details updated successfully.")
            return redirect("settings")

    return render(
        request,
        "attendance/settings.html",
        {
            "account_user": request.user,
            "attendance_modes": User.AttendanceMode.choices,
        },
    )
