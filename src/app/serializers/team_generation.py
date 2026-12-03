import math

from django.db.models import Count, Q
from rest_framework import serializers

from app.models.attribute import Attribute, AttributeOption, AttributeValueType
from app.models.course import Course
from app.models.course_member import UserRole
from app.services.team_generation import (
    ALGORITHM_TYPES,
    CRITERION_CLUSTER,
    CRITERION_DISTRIBUTE,
    CRITERION_TOKENISM,
    CRITERION_TYPES,
    DEFAULT_ALGORITHM_TYPE,
    DEFAULT_MAX_TEAM_SIZE,
    DEFAULT_MIN_TEAM_SIZE,
    DEFAULT_TOKENISM_MIN_COUNT,
    TeamFormationCriterion,
    TeamGenerationParameters,
    get_students,
)


class TeamFormationCriterionSerializer(serializers.Serializer):
    """
    One criterion of the team formation settings. The position in the list is the priority.
    """

    type = serializers.ChoiceField(choices=CRITERION_TYPES)
    attribute = serializers.PrimaryKeyRelatedField(queryset=Attribute.objects.all())
    # only for tokenism: the value (option) of the group to protect
    option = serializers.PrimaryKeyRelatedField(
        queryset=AttributeOption.objects.all(), required=False, allow_null=True
    )
    # only for tokenism: a team has none or at least min_count students of the group
    min_count = serializers.IntegerField(
        min_value=2, default=DEFAULT_TOKENISM_MIN_COUNT
    )

    def validate(self, attrs):
        option = attrs.get("option")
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

    def _validate_team_sizes_fit_students(self, attrs):
        """
        The students must fit into the teams: total_teams * min <= students <= total_teams * max.
        A course without students is handled by the team generation itself.
        """
        num_students = len(get_students(self.instance))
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
                    attribute=criterion["attribute"],
                    option=criterion.get("option"),
                    min_count=criterion["min_count"],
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


def get_team_generation_options(course: Course) -> dict:
    """
    What the team formation settings form needs: the number of students and the
    attributes (with their values) the teacher can use as criteria.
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
    return {
        "num_students": len(get_students(course)),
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
