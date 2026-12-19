from django import forms
from django.contrib.auth.forms import UserCreationForm

from .models import Classroom, Student, User


class StudentSignupForm(UserCreationForm):
    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(attrs={"class": "form-input"}),
    )

    username = forms.CharField(
        required=True,
        widget=forms.TextInput(attrs={"class": "form-input"}),
    )

    classroom = forms.ModelChoiceField(
        queryset=Classroom.objects.all().order_by("name"),
        required=True,
        widget=forms.Select(attrs={"class": "form-input"}),
    )

    roll_no = forms.IntegerField(
        min_value=1,
        required=True,
        widget=forms.NumberInput(attrs={"class": "form-input"}),
    )

    class Meta:
        model = User
        fields = (
            "email",
            "username",
            "classroom",
            "roll_no",
            "password1",
            "password2",
        )

    def clean(self):
        cleaned_data = super().clean()
        classroom = cleaned_data.get("classroom")
        roll_no = cleaned_data.get("roll_no")

        if classroom and roll_no:
            student = Student.objects.filter(
                classroom=classroom,
                roll_no=roll_no,
            ).first()

            if not student:
                raise forms.ValidationError(
                    "No student record found for this classroom and roll number."
                )

            if student.user:
                raise forms.ValidationError(
                    "This student record is already linked to an account."
                )

        return cleaned_data

    def save(self, commit=True):
        user = super().save(commit=False)
        user.role = User.Role.STUDENT

        if commit:
            user.save()

        return user
