import math
from collections import Counter
from typing import Optional

from django.db import models
from django.db.models import Count, Q
from rest_framework import serializers

from app.models.attribute import Attribute, AttributeOption, AttributeValueType
from app.models.course import Course
from app.models.course_member import UserRole
from app.models.relationship import Relationship, RelationshipType
from app.services.project_preferences import get_project_preferences
from app.services.team_generation import (
    ALGORITHM_TYPES,
    ATTRIBUTE_CRITERION_TYPES,
    BEHAVIOUR_ENFORCE,
    CRITERION_CLUSTER,
    CRITERION_DISTRIBUTE,
    CRITERION_PROJECT_PREFERENCES,
    CRITERION_SOCIAL,
    CRITERION_TOKENISM,
    CRITERION_TYPES,
    DEFAULT_ALGORITHM_TYPE,
    DEFAULT_MAX_TEAM_SIZE,
    DEFAULT_MIN_TEAM_SIZE,
    DEFAULT_TOKENISM_MIN_COUNT,
    RELATIONSHIP_BEHAVIOURS,
    SINGLE_CRITERION_TYPES,
    TeamFormationCriterion,
    TeamGenerationError,
    TeamGenerationParameters,
    check_project_preferences,
    get_students,
)


class TeamFormationCriterionSerializer(serializers.Serializer):
    """
    One criterion of the team formation settings. The position in the list is the priority.
    """

    type = serializers.ChoiceField(choices=CRITERION_TYPES)
    # for distribute, cluster and tokenism
    attribute = serializers.PrimaryKeyRelatedField(
        queryset=Attribute.objects.all(), required=False, allow_null=True
    )
    # only for tokenism: the value (option) of the group to protect
    option = serializers.PrimaryKeyRelatedField(
        queryset=AttributeOption.objects.all(), required=False, allow_null=True
    )
    # only for tokenism: a team has none or at least min_count students of the group
    min_count = serializers.IntegerField(
        min_value=2, default=DEFAULT_TOKENISM_MIN_COUNT
    )
    # only for social: how friends and conflicts (enemies) are taken into account
    friend_behaviour = serializers.ChoiceField(
        choices=RELATIONSHIP_BEHAVIOURS, default=BEHAVIOUR_ENFORCE
    )
    enemy_behaviour = serializers.ChoiceField(
        choices=RELATIONSHIP_BEHAVIOURS, default=BEHAVIOUR_ENFORCE
    )

    def validate(self, attrs):
        option = attrs.get("option")
        if attrs["type"] in ATTRIBUTE_CRITERION_TYPES:
            if attrs.get("attribute") is None:
                raise serializers.ValidationError(
                    {"attribute": "This criterion needs an attribute."}
                )
        elif attrs.get("attribute") is not None:
            raise serializers.ValidationError(
                {"attribute": f'The criterion "{attrs["type"]}" has no attribute.'}
            )
        if attrs["type"] == CRITERION_TOKENISM:
            if option is None:
                raise serializers.ValidationError(
                    {
                        "option": "Tokenism protection needs the group (value) to protect."
                    }
                )
            if option.attribute_id != attrs["attribute"].pk:
                raise serializers.ValidationError(
                    {"option": "The value must belong to the selected attribute."}
                )
        elif option is not None:
            raise serializers.ValidationError(
                {"option": "A value can only be set for tokenism protection."}
            )
        return attrs


class GenerateTeamsSerializer(serializers.Serializer):
    """
    Parameters of POST /courses/{id}/generate_teams/. Every field is optional.
    The course is passed as instance.
    """

    algorithm_type = serializers.ChoiceField(
        choices=ALGORITHM_TYPES, default=DEFAULT_ALGORITHM_TYPE
    )
    min_team_size = serializers.IntegerField(min_value=1, default=DEFAULT_MIN_TEAM_SIZE)
    max_team_size = serializers.IntegerField(min_value=1, default=DEFAULT_MAX_TEAM_SIZE)
    total_teams = serializers.IntegerField(min_value=1, required=False)
    attributes = serializers.PrimaryKeyRelatedField(
        queryset=Attribute.objects.all(), many=True, required=False
    )
    # single attribute, as sent by the frontend so far; same as attributes=[attribute]
    attribute = serializers.PrimaryKeyRelatedField(
        queryset=Attribute.objects.all(), required=False
    )
    priorities = serializers.ListField(child=serializers.DictField(), required=False)
    # team formation settings of the teacher, most important criterion first
    criteria = TeamFormationCriterionSerializer(many=True, required=False)

    def _validate_course_attribute(self, attribute: Attribute) -> Attribute:
        if attribute.course != self.instance:
            raise serializers.ValidationError("Attribute must belong to the course")
        return attribute

    def validate_attribute(self, value):
        return self._validate_course_attribute(value)

    def validate_attributes(self, value):
        return [self._validate_course_attribute(attribute) for attribute in value]

    def validate_criteria(self, value):
        if not value:
            raise serializers.ValidationError("Select at least one criterion.")

        seen = set()
        types_by_attribute = {}
        for criterion in value:
            if criterion["type"] in SINGLE_CRITERION_TYPES:
                if criterion["type"] in seen:
                    raise serializers.ValidationError(
                        f'The criterion "{criterion["type"]}" is selected twice.'
                    )
                seen.add(criterion["type"])
                continue
            attribute = self._validate_course_attribute(criterion["attribute"])
            option = criterion.get("option")
            key = (criterion["type"], attribute.pk, option.pk if option else None)
            if key in seen:
                raise serializers.ValidationError(
                    f'The criterion "{criterion["type"]}" for "{attribute.name}" is selected twice.'
                )
            seen.add(key)
            types = types_by_attribute.setdefault(attribute.pk, set())
            types.add(criterion["type"])
            if {CRITERION_DISTRIBUTE, CRITERION_CLUSTER} <= types:
                raise serializers.ValidationError(
                    f'"{attribute.name}" cannot be distributed and clustered at the same time.'
                )
        return value

    def validate(self, attrs):
        if attrs["min_team_size"] > attrs["max_team_size"]:
            raise serializers.ValidationError(
                {"min_team_size": "min_team_size cannot be greater than max_team_size."}
            )
        if "attribute" in attrs and "attributes" in attrs:
            raise serializers.ValidationError(
                "Pass either attribute or attributes, not both."
            )
        if "priorities" in attrs and attrs["algorithm_type"] != "priority":
            raise serializers.ValidationError(
                {
                    "priorities": "priorities can only be used with algorithm_type=priority."
                }
            )
        if "criteria" in attrs:
            self._validate_criteria_combination(attrs)
        self._validate_team_sizes_fit_students(attrs)
        return attrs

    def _validate_criteria_combination(self, attrs):
        if {"attribute", "attributes", "priorities"} & attrs.keys():
            raise serializers.ValidationError(
                {
                    "criteria": "criteria cannot be combined with attribute, attributes or priorities."
                }
            )
        if attrs["algorithm_type"] == "random":
            raise serializers.ValidationError(
                {"criteria": "criteria cannot be used with algorithm_type=random."}
            )
        for criterion in attrs["criteria"]:
            if (
                criterion["type"] == CRITERION_TOKENISM
                and criterion["min_count"] > attrs["max_team_size"]
            ):
                raise serializers.ValidationError(
                    {
                        "criteria": "The minimum group size of the tokenism protection cannot be larger than the team size."
                    }
                )
        course: Course = self.instance  # type: ignore
        types = {criterion["type"] for criterion in attrs["criteria"]}
        if CRITERION_SOCIAL in types and not course_has_relationships(course):
            raise serializers.ValidationError(
                {
                    "criteria": "No student of this course has named friends or conflicts."
                }
            )
        if CRITERION_PROJECT_PREFERENCES in types:
            students = get_students(course)
            total_teams = attrs.get("total_teams") or math.ceil(
                len(students) / attrs["max_team_size"]
            )
            try:
                check_project_preferences(
                    get_project_preferences(course, students), total_teams
                )
            except TeamGenerationError as error:
                raise serializers.ValidationError({"criteria": str(error)})

    def _validate_team_sizes_fit_students(self, attrs):
        """
        The students must fit into the teams: total_teams * min <= students <= total_teams * max.
        A course without students is handled by the team generation itself.
        """
        course: Course = self.instance  # type: ignore
        num_students = len(get_students(course))
        if num_students == 0:
            return
        min_size, max_size = attrs["min_team_size"], attrs["max_team_size"]
        total_teams = attrs.get("total_teams") or math.ceil(num_students / max_size)
        if not total_teams * min_size <= num_students <= total_teams * max_size:
            raise serializers.ValidationError(
                {
                    "max_team_size": f"{num_students} students cannot be split into {total_teams} "
                    f"teams of {min_size} to {max_size} students."
                }
            )

    def to_parameters(self) -> TeamGenerationParameters:
        data = self.validated_data
        attributes = data.get("attributes")  # type: ignore
        if "attribute" in data:  # type: ignore
            attributes = [data["attribute"]]  # type: ignore
        criteria = None
        if "criteria" in data:  # type: ignore
            criteria = [
                TeamFormationCriterion(
                    type=criterion["type"],
                    attribute=criterion.get("attribute"),
                    option=criterion.get("option"),
                    min_count=criterion["min_count"],
                    friend_behaviour=criterion["friend_behaviour"],
                    enemy_behaviour=criterion["enemy_behaviour"],
                )
                for criterion in data["criteria"]  # type: ignore
            ]
        return TeamGenerationParameters(
            algorithm_type=data["algorithm_type"],  # type: ignore
            min_team_size=data["min_team_size"],  # type: ignore
            max_team_size=data["max_team_size"],  # type: ignore
            total_teams=data.get("total_teams"),  # type: ignore
            attributes=attributes,
            priorities=data.get("priorities"),  # type: ignore
            criteria=criteria,
        )


def course_has_relationships(course: Course) -> bool:
    return _student_relationships(course).exists()


def _student_relationships(course: Course):
    return Relationship.objects.filter(
        from_member__course=course,
        from_member__role=UserRole.STUDENT,
        to_member__course=course,
        to_member__role=UserRole.STUDENT,
    ).exclude(from_member=models.F("to_member"))


def get_relationship_summary(course: Course) -> dict:
    """How many friendships and conflicts the students of the course named."""
    relationships = _student_relationships(course)
    return {
        "num_friends": relationships.filter(type=RelationshipType.FRIEND).count(),
        "num_conflicts": relationships.filter(type=RelationshipType.ENEMY).count(),
        "num_students": relationships.values("from_member").distinct().count(),
    }


def get_project_preference_summary(course: Course, students) -> Optional[dict]:
    """The projects and how many students chose them, or None without projects."""
    project_preferences = get_project_preferences(course, students)
    if project_preferences is None:
        return None
    first_choices = Counter(
        choices[0] for choices in project_preferences.preferences.values() if choices
    )
    return {
        "max_choices": project_preferences.max_choices,
        "num_students": sum(
            1 for choices in project_preferences.preferences.values() if choices
        ),
        "num_team_slots": project_preferences.num_team_slots,
        "projects": [
            {
                "id": project.id,
                "name": project.name,
                "number_of_teams": project.number_of_teams,
                "num_first_choices": first_choices[project.id],
            }
            for project in project_preferences.projects
        ],
    }


def get_team_generation_options(course: Course) -> dict:
    """
    What the team formation settings form needs: the number of students, the
    attributes (with their values) the teacher can use as criteria, and the project
    preferences and relationships, if the course has them.
    """
    student_responses = Q(
        attribute_responses__course_member__role=UserRole.STUDENT,
        attribute_responses__course_member__course=course,
    )
    attributes = (
        course.attributes.exclude(value_type=AttributeValueType.TEAM_TEMPLATE_SLUG)
        .filter(options__isnull=False)
        .distinct()
        .order_by("id")
    )
    students = get_students(course)
    return {
        "num_students": len(students),
        "project_preferences": get_project_preference_summary(course, students),
        "relationships": get_relationship_summary(course),
        "attributes": [
            {
                "id": attribute.pk,
                "name": attribute.name,
                "question": attribute.question,
                "value_type": attribute.value_type,
                "manage_type": attribute.manage_type,
                "max_selections": attribute.max_selections,
                "options": [
                    {
                        "id": option.pk,
                        "label": option.label,
                        "value": option.value,
                        "num_students": option.num_students,  # type: ignore
                    }
                    for option in attribute.options.annotate(
                        num_students=Count(
                            "attribute_responses__course_member",
                            filter=student_responses,
                            distinct=True,
                        )
                    ).order_by("id")
                ],
            }
            for attribute in attributes
        ],
    }
