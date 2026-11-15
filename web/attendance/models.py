from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models


class User(AbstractUser):
    class Role(models.TextChoices):
        ADMIN = "ADMIN", "College Admin"
        TEACHER = "TEACHER", "Teacher"
        STUDENT = "STUDENT", "Student"

    class AttendanceMode(models.TextChoices):
        ABSENT_ROLL_NUMBERS = "ABSENT_ROLL", "Absent Roll Numbers"
        INDIVIDUAL = "INDIVIDUAL", "Individual Present/Absent"

    email = models.EmailField(unique=True)

    role = models.CharField(
        max_length=10,
        choices=Role.choices,
        default=Role.STUDENT,
    )

    attendance_mode = models.CharField(
        max_length=20,
        choices=AttendanceMode.choices,
        default=AttendanceMode.ABSENT_ROLL_NUMBERS,
    )

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["username"]


class Classroom(models.Model):
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=12, unique=True)

    department = models.CharField(
        max_length=100,
        blank=True,
        default="",
    )

    semester = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
    )

    class_teacher = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="managed_classrooms",
        limit_choices_to={"role": User.Role.TEACHER},
        null=True,
        blank=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)

    def clean(self):
        super().clean()

        if not self.pk or not self.class_teacher_id:
            return

        if not self.subject_assignments.filter(
            teacher_id=self.class_teacher_id
        ).exists():
            raise ValidationError(
                {
                    "class_teacher": (
                        "The class teacher must be assigned to at least one subject "
                        "in this classroom."
                    )
                }
            )

    def __str__(self):
        return self.name


class Subject(models.Model):
    name = models.CharField(max_length=100, unique=True)
    is_lab = models.BooleanField(default=False)

    def __str__(self):
        return self.name


class SubjectAssignment(models.Model):
    classroom = models.ForeignKey(
        Classroom,
        on_delete=models.CASCADE,
        related_name="subject_assignments",
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name="classroom_assignments",
    )
    teacher = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="subject_assignments",
        limit_choices_to={"role": User.Role.TEACHER},
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("classroom", "subject"),
                name="unique_subject_per_classroom",
            )
        ]

    def __str__(self):
        return f"{self.classroom} - {self.subject} ({self.teacher})"


class TimetableEntry(models.Model):
    class Weekday(models.TextChoices):
        MONDAY = "MON", "Monday"
        TUESDAY = "TUE", "Tuesday"
        WEDNESDAY = "WED", "Wednesday"
        THURSDAY = "THU", "Thursday"
        FRIDAY = "FRI", "Friday"

    assignment = models.ForeignKey(
        SubjectAssignment,
        on_delete=models.CASCADE,
        related_name="timetable_entries",
    )
    weekday = models.CharField(max_length=3, choices=Weekday.choices)
    period = models.PositiveSmallIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("assignment", "weekday", "period"),
                name="unique_assignment_timetable_slot",
            ),
            models.CheckConstraint(
                condition=models.Q(period__gte=1) & models.Q(period__lte=6),
                name="valid_timetable_period",
            ),
        ]
        ordering = ["weekday", "period"]

    def get_occupied_periods(self):
        """Return all periods occupied by this timetable entry."""
        periods = {self.period}

        if self.assignment.subject.is_lab:
            periods.add(self.period + 1)

        return periods

    def clean(self):
        super().clean()

        if not self.assignment_id:
            return

        is_lab = self.assignment.subject.is_lab

        if is_lab and self.period not in (1, 3, 5):
            raise ValidationError(
                {"period": "Labs can only start in periods 1, 3 or 5."}
            )

        current_periods = self.get_occupied_periods()

        conflicts = (
            TimetableEntry.objects.filter(weekday=self.weekday)
            .exclude(pk=self.pk)
            .select_related("assignment__subject")
        )

        for entry in conflicts:
            other_periods = entry.get_occupied_periods()

            if not current_periods.intersection(other_periods):
                continue

            if entry.assignment.classroom_id == self.assignment.classroom_id:
                raise ValidationError(
                    "This classroom already has a subject scheduled "
                    "during one of these periods."
                )

            if entry.assignment.teacher_id == self.assignment.teacher_id:
                raise ValidationError(
                    "This teacher is already assigned to another class "
                    "during one of these periods."
                )

    def __str__(self):
        return (
            f"{self.assignment} - "
            f"{self.get_weekday_display()} - Period {self.period}"
        )


class ClassCancellation(models.Model):
    timetable_entry = models.ForeignKey(
        TimetableEntry,
        on_delete=models.PROTECT,
        related_name="cancellations",
    )
    class_date = models.DateField()
    cancelled_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="class_cancellations",
    )
    reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("timetable_entry", "class_date"),
                name="unique_class_cancellation_per_date",
            )
        ]
        ordering = ["-class_date"]

    def clean(self):
        super().clean()

        if (
            not self.timetable_entry_id
            or not self.class_date
            or not self.cancelled_by_id
        ):
            return

        # Only the teacher assigned to this class or an admin
        # should be able to cancel it.
        if (
            self.cancelled_by.role != User.Role.ADMIN
            and self.cancelled_by_id != self.timetable_entry.assignment.teacher_id
        ):
            raise ValidationError(
                "Only the assigned teacher or an admin can cancel this class."
            )

        # A class cannot be cancelled on a date that doesn't
        # match its timetable weekday.
        effective_weekday = get_effective_timetable_weekday(self.class_date)
        if self.class_date.weekday() == 6:
            raise ValidationError("Sundays are holidays.")

        if effective_weekday != self.timetable_entry.weekday:
            raise ValidationError(
                "The selected date does not match the scheduled timetable weekday."
            )

        # Do not allow cancellation after attendance is submitted.
        if AttendanceSession.objects.filter(
            timetable_entry=self.timetable_entry,
            class_date=self.class_date,
        ).exists():
            raise ValidationError(
                "This class already has an attendance session and cannot be cancelled."
            )

    def __str__(self):
        return f"Cancelled: {self.timetable_entry} - {self.class_date}"


class ExtraClass(models.Model):
    classroom = models.ForeignKey(
        Classroom,
        on_delete=models.PROTECT,
        related_name="extra_classes",
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name="extra_classes",
    )
    teacher = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="conducted_extra_classes",
        limit_choices_to={"role": User.Role.TEACHER},
    )
    class_date = models.DateField()
    period = models.PositiveSmallIntegerField()
    created_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="created_extra_classes",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(period__gte=1) & models.Q(period__lte=6),
                name="valid_extra_class_period",
            ),
        ]
        ordering = ["-class_date", "period"]

    def get_occupied_periods(self):
        periods = {self.period}

        if self.subject.is_lab:
            periods.add(self.period + 1)

        return periods

    def clean(self):
        super().clean()

        if not self.classroom_id or not self.subject_id or not self.teacher_id:
            return

        if not self.class_date:
            return

        if self.period < 1 or self.period > 6:
            raise ValidationError({"period": "Period must be between 1 and 6."})

        # The subject must belong to the target classroom.
        if not SubjectAssignment.objects.filter(
            classroom_id=self.classroom_id,
            subject_id=self.subject_id,
        ).exists():
            raise ValidationError(
                "This subject is not assigned to the selected classroom."
            )

        # The conducting teacher must teach this subject somewhere.
        if not SubjectAssignment.objects.filter(
            teacher_id=self.teacher_id,
            subject_id=self.subject_id,
        ).exists():
            raise ValidationError(
                "The conducting teacher must be assigned to teach this subject."
            )

        # Validate the date.
        if self.class_date.weekday() == 6:
            raise ValidationError("Extra classes cannot be scheduled on Sundays.")

        effective_weekday = get_effective_timetable_weekday(self.class_date)

        if effective_weekday is None:
            raise ValidationError("Extra classes cannot be scheduled on holidays.")

        # Labs can only start in periods 1, 3 or 5.
        if self.subject.is_lab and self.period not in (1, 3, 5):
            raise ValidationError(
                {"period": "Labs can only start in periods 1, 3 or 5."}
            )

        # Determine all occupied periods.
        current_periods = self.get_occupied_periods()

        if max(current_periods) > 6:
            raise ValidationError(
                {"period": "This class extends beyond the last timetable period."}
            )

        # Check regular timetable entries.
        regular_entries = TimetableEntry.objects.filter(
            weekday=effective_weekday
        ).select_related("assignment__subject", "assignment__classroom")

        for entry in regular_entries:

            # A cancelled class frees its slot for this date.
            is_cancelled = ClassCancellation.objects.filter(
                timetable_entry=entry,
                class_date=self.class_date,
            ).exists()

            if is_cancelled:
                continue

            if not current_periods.intersection(entry.get_occupied_periods()):
                continue

            if entry.assignment.teacher_id == self.teacher_id:
                raise ValidationError(
                    "This teacher already has a regular class during this period."
                )

            if entry.assignment.classroom_id == self.classroom_id:
                raise ValidationError(
                    "This classroom already has a regular class during this period."
                )

        # Check other extra classes on the same date.
        existing_extra_classes = (
            ExtraClass.objects.filter(class_date=self.class_date)
            .exclude(pk=self.pk)
            .select_related("subject")
        )

        for extra_class in existing_extra_classes:

            if not current_periods.intersection(extra_class.get_occupied_periods()):
                continue

            if extra_class.teacher_id == self.teacher_id:
                raise ValidationError(
                    "This teacher already has another extra class during this period."
                )

            if extra_class.classroom_id == self.classroom_id:
                raise ValidationError(
                    "This classroom already has another extra class during this period."
                )

    def __str__(self):
        return (
            f"{self.subject} - {self.classroom} - "
            f"{self.class_date} - Period {self.period}"
        )


class AttendanceSession(models.Model):
    timetable_entry = models.ForeignKey(
        TimetableEntry,
        on_delete=models.PROTECT,
        related_name="sessions",
        null=True,
        blank=True,
    )
    extra_class = models.OneToOneField(
        ExtraClass,
        on_delete=models.PROTECT,
        related_name="attendance_session",
        null=True,
        blank=True,
    )
    class_date = models.DateField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(timetable_entry__isnull=False, extra_class__isnull=True)
                    | models.Q(timetable_entry__isnull=True, extra_class__isnull=False)
                ),
                name="session_has_exactly_one_class_source",
            ),
            models.UniqueConstraint(
                fields=("timetable_entry", "class_date"),
                condition=models.Q(timetable_entry__isnull=False),
                name="unique_session_per_timetable_date",
            ),
        ]
        ordering = ["-class_date"]

    def clean(self):
        super().clean()

        if not self.class_date:
            return

        # Exactly one class source must be provided.
        if bool(self.timetable_entry_id) == bool(self.extra_class_id):
            raise ValidationError(
                "An attendance session must belong to exactly one class."
            )

        if self.timetable_entry_id:
            expected_weekday = self.timetable_entry.weekday

            # A cancelled class cannot have an attendance session.
            if ClassCancellation.objects.filter(
                timetable_entry=self.timetable_entry,
                class_date=self.class_date,
            ).exists():
                raise ValidationError(
                    "This class was cancelled and cannot have an attendance session."
                )

            # Validate the date against the timetable weekday.
            actual_weekday = get_effective_timetable_weekday(self.class_date)

            if actual_weekday != expected_weekday:
                raise ValidationError(
                    "The selected date does not match the scheduled timetable weekday."
                )

        elif self.extra_class_id:
            if self.extra_class.class_date != self.class_date:
                raise ValidationError(
                    "The attendance date must match the extra class date."
                )

    def __str__(self):
        if self.timetable_entry_id:
            return f"{self.timetable_entry.assignment.subject} - {self.class_date}"

        return f"{self.extra_class.subject} - {self.class_date} (Extra Class)"


class Student(models.Model):
    class RegistrationStatus(models.TextChoices):
        UNREGISTERED = "UNREGISTERED", "Unregistered"
        PENDING = "PENDING", "Pending"
        APPROVED = "APPROVED", "Approved"

    classroom = models.ForeignKey(
        Classroom, on_delete=models.CASCADE, related_name="students"
    )
    roll_no = models.PositiveIntegerField()
    name = models.CharField(max_length=150)
    user = models.OneToOneField(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="student_profile",
    )
    registration_status = models.CharField(
        max_length=12,
        choices=RegistrationStatus.choices,
        default=RegistrationStatus.UNREGISTERED,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("classroom", "roll_no"), name="unique_roll_no_per_class"
            )
        ]

    def __str__(self):
        return f"{self.roll_no} - {self.name}"


class Attendance(models.Model):
    class Status(models.TextChoices):
        PRESENT = "PRESENT", "Present"
        ABSENT = "ABSENT", "Absent"

    session = models.ForeignKey(
        AttendanceSession,
        on_delete=models.CASCADE,
        related_name="attendance_records",
    )
    student = models.ForeignKey(
        Student,
        on_delete=models.CASCADE,
        related_name="attendance_records",
    )
    status = models.CharField(max_length=7, choices=Status.choices)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("session", "student"),
                name="unique_student_per_attendance_session",
            )
        ]

    def clean(self):
        super().clean()

        if not self.session_id or not self.student_id:
            return

        if self.session.timetable_entry_id:
            session_classroom_id = self.session.timetable_entry.assignment.classroom_id
        else:
            session_classroom_id = self.session.extra_class.classroom_id

        if self.student.classroom_id != session_classroom_id:
            raise ValidationError(
                "This student does not belong to the classroom for this session."
            )

    def __str__(self):
        return f"{self.student} - {self.session} - {self.status}"


class AcademicCalendarDay(models.Model):
    class DayType(models.TextChoices):
        HOLIDAY = "HOLIDAY", "Holiday"
        WORKING = "WORKING", "Working Day"

    class TimetableWeekday(models.TextChoices):
        MONDAY = "MON", "Monday Timetable"
        TUESDAY = "TUE", "Tuesday Timetable"
        WEDNESDAY = "WED", "Wednesday Timetable"
        THURSDAY = "THU", "Thursday Timetable"
        FRIDAY = "FRI", "Friday Timetable"

    date = models.DateField(unique=True)
    day_type = models.CharField(
        max_length=10,
        choices=DayType.choices,
    )
    timetable_weekday = models.CharField(
        max_length=3,
        choices=TimetableWeekday.choices,
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ["date"]
        verbose_name = "Academic Calendar Day"
        verbose_name_plural = "Academic Calendar Days"

    def clean(self):
        super().clean()

        if self.day_type == self.DayType.WORKING and not self.timetable_weekday:
            raise ValidationError("Select which timetable to follow for a working day.")

        if self.day_type == self.DayType.HOLIDAY and self.timetable_weekday:
            raise ValidationError("A holiday cannot have a timetable assigned.")

    def __str__(self):
        if self.day_type == self.DayType.HOLIDAY:
            return f"{self.date} - Holiday"

        return f"{self.date} - {self.get_timetable_weekday_display()}"


WEEKDAY_CODES = {
    0: "MON",
    1: "TUE",
    2: "WED",
    3: "THU",
    4: "FRI",
}


def get_effective_timetable_weekday(class_date):
    """
    Returns the timetable weekday applicable to a date.

    Saturdays are holidays unless explicitly configured
    as working days in the academic calendar.
    """

    if class_date.weekday() != 5:
        return WEEKDAY_CODES.get(class_date.weekday())

    calendar_day = AcademicCalendarDay.objects.filter(date=class_date).first()

    if not calendar_day:
        return None

    if calendar_day.day_type == AcademicCalendarDay.DayType.HOLIDAY:
        return None

    return calendar_day.timetable_weekday
