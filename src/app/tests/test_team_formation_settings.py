"""
Tests of the team formation settings (user story "define team size and criteria"):
the criteria are validated, translated into priorities of the priority algorithm in the
order of the teacher, and the settings form gets its data from team-generation-options.
The algorithms API is mocked, see test_team_generation.py.
"""

from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from app.management.commands.create_team_formation_test_course import (
    create_team_formation_test_course,
)
from app.models.attribute import AttributeOption
from app.models.relationship import Relationship
from app.services.team_generation import (
    TeamFormationCriterion,
    TeamGenerationParameters,
    build_payload,
    get_students,
)
from app.tests.data import create_test_data
from app.tests.test_team_generation import (
    API_KEY,
    API_URL,
    POST_PATH,
    fake_api_response,
)


class TestCriteriaPayload(TestCase):
    def setUp(self):
        self.data = create_test_data()
        self.students = get_students(self.data.course)
        # 2nd option of "Study program": the API gets the value 1 for it
        self.bit = self.data.study_program.options.order_by("id")[1]

    def build(self, criteria, **kwargs):
        return build_payload(
            self.data.course,
            self.students,
            TeamGenerationParameters(criteria=criteria, **kwargs),
        )

    def test_criteria_become_priorities_in_the_given_order(self):
        payload = self.build(
            [
                TeamFormationCriterion("tokenism", self.data.study_program, self.bit),
                TeamFormationCriterion("cluster", self.data.study_program),
                TeamFormationCriterion("distribute", self.data.experience),
            ]
        )
        options = payload["algorithm_options"]
        self.assertEqual(
            options["priorities"],
            [
                {
                    "priority_type": "tokenization",
                    "attribute_id": self.data.study_program.pk,
                    "strategy": "diversify",
                    "direction": "min_of",
                    "threshold": 2,
                    "value": 1,
                },
                {
                    "priority_type": "diversity",
                    "attribute_id": self.data.study_program.pk,
                    "strategy": "concentrate",
                    "max_num_choices": 1,
                },
                {
                    "priority_type": "diversity",
                    "attribute_id": self.data.experience.pk,
                    "strategy": "diversify",
                },
            ],
        )
        self.assertEqual(options["attributes_to_diversify"], [self.data.experience.pk])
        self.assertEqual(
            options["attributes_to_concentrate"], [self.data.study_program.pk]
        )
        self.assertEqual(options["diversity_weight"], 1)

    def test_only_attributes_of_the_criteria_are_sent(self):
        payload = self.build(
            [TeamFormationCriterion("distribute", self.data.experience)]
        )
        for student in payload["students"]:
            self.assertEqual(
                list(student["attributes"].keys()), [str(self.data.experience.pk)]
            )

    def test_tokenism_min_count_is_the_threshold(self):
        payload = self.build(
            [
                TeamFormationCriterion(
                    "tokenism", self.data.study_program, self.bit, min_count=3
                )
            ]
        )
        priority = payload["algorithm_options"]["priorities"][0]
        self.assertEqual(priority["threshold"], 3)
        # tokenism alone neither diversifies nor concentrates an attribute
        self.assertEqual(payload["algorithm_options"]["diversity_weight"], 0)

    def test_tokenism_value_of_a_number_attribute_is_its_number(self):
        advanced = self.data.experience.options.get(value="3")
        payload = self.build(
            [TeamFormationCriterion("tokenism", self.data.experience, advanced)]
        )
        self.assertEqual(payload["algorithm_options"]["priorities"][0]["value"], 3)


@override_settings(TEAM_GENERATION_API_URL=API_URL, TEAM_GENERATION_API_KEY=API_KEY)
class TestGenerateTeamsWithCriteria(TestCase):
    def setUp(self):
        self.data = create_test_data()
        self.client = APIClient()
        self.client.force_authenticate(user=self.data.instructor)
        self.url = f"/api/v1/courses/{self.data.course.pk}/generate_teams/"
        self.bit = self.data.study_program.options.order_by("id")[1]

    def post(self, data):
        return self.client.post(self.url, data, format="json")

    def test_settings_are_passed_to_the_algorithm(self):
        with patch(
            POST_PATH, side_effect=lambda url, json, **kw: fake_api_response(json)
        ) as post:
            response = self.post(
                {
                    "min_team_size": 5,
                    "max_team_size": 5,
                    "total_teams": 3,
                    "criteria": [
                        {"type": "cluster", "attribute": self.data.study_program.pk},
                        {"type": "distribute", "attribute": self.data.experience.pk},
                        {
                            "type": "tokenism",
                            "attribute": self.data.study_program.pk,
                            "option": self.bit.pk,
                        },
                    ],
                }
            )
        self.assertEqual(response.status_code, 200, response.data)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["team_generation_options"]["total_teams"], 3)
        self.assertEqual(
            [p["priority_type"] for p in payload["algorithm_options"]["priorities"]],
            ["diversity", "diversity", "tokenization"],
        )
        self.assertEqual(
            payload["algorithm_options"]["priorities"][0]["strategy"], "concentrate"
        )

    def assert_rejected(self, data, field=None):
        with patch(POST_PATH) as post:
            response = self.post(data)
        self.assertEqual(response.status_code, 400, response.data)
        post.assert_not_called()
        if field:
            self.assertIn(field, response.data)
        return response

    def test_empty_criteria_are_rejected(self):
        self.assert_rejected({"criteria": []}, "criteria")

    def test_distribute_and_cluster_of_the_same_attribute_are_rejected(self):
        attribute = self.data.experience.pk
        self.assert_rejected(
            {
                "criteria": [
                    {"type": "distribute", "attribute": attribute},
                    {"type": "cluster", "attribute": attribute},
                ]
            },
            "criteria",
        )

    def test_duplicate_criterion_is_rejected(self):
        criterion = {"type": "distribute", "attribute": self.data.experience.pk}
        self.assert_rejected({"criteria": [criterion, criterion]}, "criteria")

    def test_tokenism_needs_an_option_of_the_attribute(self):
        self.assert_rejected(
            {"criteria": [{"type": "tokenism", "attribute": self.data.experience.pk}]},
            "criteria",
        )
        self.assert_rejected(
            {
                "criteria": [
                    {
                        "type": "tokenism",
                        "attribute": self.data.experience.pk,
                        "option": self.bit.pk,
                    }
                ]
            },
            "criteria",
        )

    def test_tokenism_group_larger_than_the_team_is_rejected(self):
        self.assert_rejected(
            {
                "max_team_size": 5,
                "criteria": [
                    {
                        "type": "tokenism",
                        "attribute": self.data.study_program.pk,
                        "option": self.bit.pk,
                        "min_count": 6,
                    }
                ],
            },
            "criteria",
        )

    def test_team_size_that_does_not_fit_the_students_is_rejected(self):
        # 15 students do not fit into 2 teams of at most 5
        self.assert_rejected(
            {
                "min_team_size": 4,
                "max_team_size": 5,
                "total_teams": 2,
                "criteria": [
                    {"type": "distribute", "attribute": self.data.experience.pk}
                ],
            },
            "max_team_size",
        )
        # team size larger than the course
        self.assert_rejected(
            {
                "min_team_size": 16,
                "max_team_size": 16,
                "criteria": [
                    {"type": "distribute", "attribute": self.data.experience.pk}
                ],
            },
            "max_team_size",
        )

    def test_criteria_cannot_be_combined_with_priorities(self):
        self.assert_rejected(
            {
                "priorities": [],
                "criteria": [
                    {"type": "distribute", "attribute": self.data.experience.pk}
                ],
            },
            "criteria",
        )


class TestTeamGenerationOptionsEndpoint(TestCase):
    def setUp(self):
        self.data = create_test_data()
        self.client = APIClient()
        self.client.force_authenticate(user=self.data.instructor)

    def test_returns_students_and_attributes_with_options(self):
        response = self.client.get(
            f"/api/v1/courses/{self.data.course.pk}/team-generation-options/"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["num_students"], 15)
        attributes = {a["name"]: a for a in response.data["attributes"]}
        self.assertEqual(set(attributes), {"Programming experience", "Study program"})
        experience = attributes["Programming experience"]
        self.assertEqual(
            [(o["label"], o["num_students"]) for o in experience["options"]],
            [("Beginner", 5), ("Intermediate", 5), ("Advanced", 5)],
        )

    def test_only_instructors_can_read_it(self):
        self.client.force_authenticate(user=None)
        response = self.client.get(
            f"/api/v1/courses/{self.data.course.pk}/team-generation-options/"
        )
        self.assertIn(response.status_code, (401, 403))


class TestTeamFormationTestCourse(TestCase):
    def test_creates_students_with_all_attributes(self):
        course = create_team_formation_test_course(num_students=24)
        students = get_students(course)
        self.assertEqual(len(students), 24)
        # the project preferences are tested in test_project_and_social_criteria.py
        attributes = list(
            course.attributes.exclude(name="Project preferences").order_by("id")
        )
        self.assertEqual(
            [a.name for a in attributes],
            [
                "Programming experience",
                "Time slot",
                "Gender",
                "Study program",
            ],
        )
        for attribute in attributes:
            # every student has exactly one value per attribute
            self.assertEqual(
                sum(o.attribute_responses.count() for o in attribute.options.all()), 24
            )
        # every group of the tokenism attribute has at least 2 students, so the
        # tokenism protection can be fulfilled for each of them
        gender = attributes[2]
        counts = {o.label: o.attribute_responses.count() for o in gender.options.all()}
        self.assertEqual(counts, {"female": 6, "male": 16, "diverse": 2})

    def test_same_data_on_every_run(self):
        first = create_team_formation_test_course()
        second = create_team_formation_test_course()

        def values(course):
            return [
                (m.first_name, r.attribute_option.label)
                for m in get_students(course)
                # by id: for the project preferences, the order is the ranking
                for r in m.attribute_responses.order_by(
                    "attribute_option__attribute_id", "id"
                )
            ]

        def relationships(course):
            return sorted(
                (r.from_member.first_name, r.to_member.first_name, r.type)
                for r in Relationship.objects.filter(from_member__course=course)
            )

        self.assertEqual(values(first), values(second))
        self.assertEqual(relationships(first), relationships(second))
        # 4 attributes with 3 values each, and 5 projects
        self.assertEqual(
            AttributeOption.objects.filter(attribute__course=first).count(), 17
        )
