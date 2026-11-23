"""
Creates a test course for the team formation settings (user story "define team size and
criteria for team formation").

The students get attributes that make every criterion of the settings form visible:

- "Vorkenntnisse Programmierung" (Number 1-3)   -> distribute: mix beginners and experts
- "Zeitfenster" (String, 3 time slots)          -> cluster: same time slot in one team
- "Geschlecht" (String, small minority groups)  -> tokenism protection, e.g. "weiblich"
- "Studiengang" (String, MSI/BIT/WIN)            -> second attribute to distribute

The values are dealt with a fixed seed, so every run creates the same data.

Usage (in src):
    python manage.py create_team_formation_test_course --instructor-email you@example.com
"""

import random
from typing import List, Optional, Tuple

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import MyUser
from app.models.attribute import (
    Attribute,
    AttributeManageType,
    AttributeOption,
    AttributeResponse,
    AttributeValueType,
)
from app.models.course import Course
from app.models.course_member import CourseMember, UserRole
from app.models.organization import LMSTypeOptions, Organization

DEFAULT_NUM_STUDENTS = 24
SEED = 2026

FIRST_NAMES = [
    "Anna", "Ben", "Clara", "David", "Emma", "Felix", "Greta", "Hannes",
    "Ida", "Jonas", "Klara", "Lukas", "Mia", "Noah", "Olivia", "Paul",
    "Quirin", "Rosa", "Samuel", "Tara", "Uwe", "Vera", "Wim", "Xenia",
    "Yusuf", "Zoe", "Alex", "Charlie", "Kim", "Robin",
]  # fmt: skip
LAST_NAMES = [
    "Müller", "Schmidt", "Schneider", "Fischer", "Weber", "Meyer",
    "Wagner", "Becker", "Schulz", "Hoffmann", "Koch", "Richter",
]  # fmt: skip

# (name, value type, options as (label, value), share of the students per option)
ATTRIBUTES: List[Tuple[str, str, List[Tuple[str, str]], List[float]]] = [
    (
        "Vorkenntnisse Programmierung",
        AttributeValueType.NUMBER,
        [("Anfänger", "1"), ("Fortgeschritten", "2"), ("Experte", "3")],
        [0.375, 0.375, 0.25],
    ),
    (
        "Zeitfenster",
        AttributeValueType.STRING,
        [
            ("Montag vormittags", "MO_AM"),
            ("Mittwoch nachmittags", "MI_PM"),
            ("Freitag vormittags", "FR_AM"),
        ],
        [1 / 3, 1 / 3, 1 / 3],
    ),
    (
        "Geschlecht",
        AttributeValueType.STRING,
        [("weiblich", "w"), ("männlich", "m"), ("divers", "d")],
        # minority groups, so tokenism protection makes a difference
        [0.25, 0.667, 0.083],
    ),
    (
        "Studiengang",
        AttributeValueType.STRING,
        [("MSI", "MSI"), ("BIT", "BIT"), ("WIN", "WIN")],
        [0.5, 0.25, 0.25],
    ),
]


def _split(num_students: int, shares: List[float]) -> List[int]:
    """Number of students per option, rounding differences go to the largest share."""
    counts = [round(num_students * share) for share in shares]
    counts[shares.index(max(shares))] += num_students - sum(counts)
    return counts


@transaction.atomic
def create_team_formation_test_course(
    num_students: int = DEFAULT_NUM_STUDENTS,
    instructor: Optional[MyUser] = None,
    name: str = "Testkurs Teambildung",
) -> Course:
    organization, _ = Organization.objects.get_or_create(
        name="Teamable Testdaten", defaults={"lms_type": LMSTypeOptions.CANVAS}
    )
    course = Course.objects.create(name=name, organization=organization)
    if instructor is not None:
        CourseMember.objects.create(
            user=instructor, course=course, role=UserRole.INSTRUCTOR
        )

    students = [
        CourseMember.objects.create(
            course=course,
            role=UserRole.STUDENT,
            first_name=FIRST_NAMES[index % len(FIRST_NAMES)],
            last_name=LAST_NAMES[index % len(LAST_NAMES)],
            lms_id=f"test-{index + 1}",
            sis_user_id=f"9{index + 1:05d}",
        )
        for index in range(num_students)
    ]

    rng = random.Random(SEED)
    for attribute_name, value_type, options, shares in ATTRIBUTES:
        attribute = Attribute.objects.create(
            course=course,
            name=attribute_name,
            value_type=value_type,
            max_selections=1,
            manage_type=AttributeManageType.USER_MANAGED,
        )
        option_objects = [
            AttributeOption.objects.create(
                attribute=attribute, label=label, value=value
            )
            for label, value in options
        ]
        values = [
            option
            for option, count in zip(option_objects, _split(num_students, shares))
            for _ in range(count)
        ]
        rng.shuffle(values)
        AttributeResponse.objects.bulk_create(
            AttributeResponse(course_member=student, attribute_option=option)
            for student, option in zip(students, values)
        )
    return course


class Command(BaseCommand):
    help = (
        "Creates a test course with students and attributes for trying out the team "
        "formation criteria (distribute, cluster, tokenism protection)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--students",
            type=int,
            default=DEFAULT_NUM_STUDENTS,
            help=f"Number of students (default {DEFAULT_NUM_STUDENTS})",
        )
        parser.add_argument(
            "--instructor-email",
            help="E-mail of the user who becomes instructor of the course",
        )
        parser.add_argument(
            "--instructor-password",
            help="Creates the instructor with this password if the user does not exist",
        )

    def handle(self, *args, **options):
        if options["students"] < 2:
            raise CommandError("The course needs at least 2 students.")

        instructor = None
        email = options["instructor_email"]
        if email:
            instructor = MyUser.objects.filter(email=email).first()
            if instructor is None:
                if not options["instructor_password"]:
                    raise CommandError(
                        f"No user with e-mail {email}. Pass --instructor-password to create one."
                    )
                instructor = MyUser.objects.create_user(
                    username=email, email=email, password=options["instructor_password"]
                )
                self.stdout.write(f"Created instructor {email}.")

        course = create_team_formation_test_course(options["students"], instructor)
        self.stdout.write(
            self.style.SUCCESS(
                f'Created course "{course.name}" (id {course.pk}) with '
                f"{options['students']} students."
            )
        )
        for attribute in course.attributes.order_by("id"):
            counts = ", ".join(
                f"{option.label}: {option.attribute_responses.count()}"
                for option in attribute.options.order_by("id")
            )
            self.stdout.write(f"  {attribute.name} (id {attribute.pk}) - {counts}")
        if instructor is None:
            self.stdout.write(
                self.style.WARNING(
                    "No instructor given: add one with --instructor-email to open the course in the frontend."
                )
            )
