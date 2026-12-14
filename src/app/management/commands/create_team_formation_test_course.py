"""
Creates a test course for the team formation settings (user story "define team size and
criteria for team formation").

The students get attributes that make every criterion of the settings form visible:

- "Programming experience" (Number 1-3)    -> distribute: mix beginners and experts
- "Time slot" (String, 3 time slots)        -> cluster: same time slot in one team
- "Gender" (String, small minority groups)  -> tokenism protection, e.g. "female"
- "Study program" (String, MSI/BIT/WIN)     -> second attribute to distribute

For the criteria "project preferences" and "friends & conflicts" (user story 5.2):

- 5 projects with 8 team places in total; every student ranks 3 of them
  ("Project preferences", an attribute of type TeamTemplateSlug, see
  app/services/project_preferences.py). Some projects are more popular than others.
- Friend pairs and conflict pairs between students (both students name each other).

The values are dealt with fixed seeds, so every run creates the same data.

Usage (in src):
    python manage.py create_team_formation_test_course --instructor-email you@example.com
"""

import random
import uuid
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
from app.models.relationship import Relationship, RelationshipType
from app.models.team import TeamSetTemplate, TeamTemplate

DEFAULT_NUM_STUDENTS = 24
SEED = 2026
# separate seeds, so the attributes stay the same as before projects and relationships
PROJECT_SEED = 5201
RELATIONSHIP_SEED = 5202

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
        "Programming experience",
        AttributeValueType.NUMBER,
        [("Beginner", "1"), ("Intermediate", "2"), ("Expert", "3")],
        [0.375, 0.375, 0.25],
    ),
    (
        "Time slot",
        AttributeValueType.STRING,
        [
            ("Monday morning", "MO_AM"),
            ("Wednesday afternoon", "WE_PM"),
            ("Friday morning", "FR_AM"),
        ],
        [1 / 3, 1 / 3, 1 / 3],
    ),
    (
        "Gender",
        AttributeValueType.STRING,
        [("female", "f"), ("male", "m"), ("diverse", "d")],
        # minority groups, so tokenism protection makes a difference
        [0.25, 0.667, 0.083],
    ),
    (
        "Study program",
        AttributeValueType.STRING,
        [("MSI", "MSI"), ("BIT", "BIT"), ("WIN", "WIN")],
        [0.5, 0.25, 0.25],
    ),
]


# (name, number of teams that can work on it, popularity)
PROJECTS: List[Tuple[str, int, float]] = [
    ("Web app", 2, 0.30),
    ("Data analysis", 2, 0.25),
    ("Mobile app", 1, 0.20),
    ("Game", 1, 0.15),
    ("Chatbot", 2, 0.10),
]
NUM_PROJECT_CHOICES = 3
# share of the students in a friend pair and in a conflict pair
FRIEND_PAIR_SHARE = 0.5
CONFLICT_PAIR_SHARE = 0.25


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

    create_projects(course, students)
    create_relationships(students)
    return course


def create_projects(course: Course, students: List[CourseMember]):
    """
    The projects (a TeamSetTemplate with one TeamTemplate per project) and the
    project preferences of the students, first choice first.
    """
    project_set = TeamSetTemplate.objects.create(name=f"Projects of {course.name}")
    preference_attribute = Attribute.objects.create(
        course=course,
        name="Project preferences",
        question="Which projects would you like to work on? Rank your top 3.",
        value_type=AttributeValueType.TEAM_TEMPLATE_SLUG,
        max_selections=NUM_PROJECT_CHOICES,
        manage_type=AttributeManageType.USER_MANAGED,
        team_set_template=project_set,
    )
    options = []
    for name, number_of_teams, _ in PROJECTS:
        project = TeamTemplate.objects.create(
            description=name,
            slug=uuid.uuid4(),
            number_of_teams=number_of_teams,
            max_people=5,
            min_people=2,
            team_set=project_set,
        )
        options.append(
            AttributeOption.objects.create(
                attribute=preference_attribute, label=name, value=str(project.slug)
            )
        )

    rng = random.Random(PROJECT_SEED)
    popularity = [share for _, _, share in PROJECTS]
    for student in students:
        # rank NUM_PROJECT_CHOICES different projects, popular ones more often first
        remaining = list(range(len(options)))
        for _ in range(NUM_PROJECT_CHOICES):
            index = rng.choices(remaining, [popularity[i] for i in remaining])[0]
            remaining.remove(index)
            # created one after the other: the order of the responses is the ranking
            AttributeResponse.objects.create(
                course_member=student, attribute_option=options[index]
            )


def create_relationships(students: List[CourseMember]):
    """Friend pairs and conflict pairs; both students of a pair name each other."""
    rng = random.Random(RELATIONSHIP_SEED)
    shuffled = list(students)
    rng.shuffle(shuffled)
    num_friend_pairs = int(len(students) * FRIEND_PAIR_SHARE) // 2
    num_conflict_pairs = int(len(students) * CONFLICT_PAIR_SHARE) // 2
    pairs = [
        (shuffled[i], shuffled[i + 1])
        for i in range(0, 2 * (num_friend_pairs + num_conflict_pairs), 2)
    ]
    for index, (a, b) in enumerate(pairs):
        relationship_type = (
            RelationshipType.FRIEND
            if index < num_friend_pairs
            else RelationshipType.ENEMY
        )
        Relationship.objects.create(from_member=a, to_member=b, type=relationship_type)
        Relationship.objects.create(from_member=b, to_member=a, type=relationship_type)


class Command(BaseCommand):
    help = (
        "Creates a test course with students, attributes, project preferences and "
        "friends/conflicts for trying out the team formation criteria."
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
        relationships = Relationship.objects.filter(from_member__course=course)
        self.stdout.write(
            f"  Friends: {relationships.filter(type=RelationshipType.FRIEND).count() // 2} pairs, "
            f"conflicts: {relationships.filter(type=RelationshipType.ENEMY).count() // 2} pairs"
        )
        if instructor is None:
            self.stdout.write(
                self.style.WARNING(
                    "No instructor given: add one with --instructor-email to open the course in the frontend."
                )
            )
