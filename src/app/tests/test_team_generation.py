"""
Tests of the team generation with a mocked algorithms API.

They check the request the backend sends, how it handles the answers of the API and
that the endpoints return the saved teams. The tests against the real API are in
test_team_generation_integration.py.
"""

import json
from datetime import timedelta
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import requests
from django.db import DatabaseError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from app.models.attribute import Attribute, AttributeManageType, AttributeValueType
from app.models.course import Course
from app.models.course_member import UserRole
from app.models.team import Team, TeamSet
from app.services.team_generation import (
    DEFAULT_ERROR_CODES,
    TEAM_GENERATION_API_CONNECT_TIMEOUT,
    TeamFormationCriterion,
    TeamGenerationError,
    TeamGenerationErrorCode,
    TeamGenerationParameters,
    build_criteria_priorities,
    build_payload,
    get_students,
    get_team_generation_lock_expiry,
)
from app.tests.data import (
    NUM_STUDENTS,
    assert_valid_team_set_response,
    create_test_data,
)

API_URL = "http://algorithms.test/api/generate/teams/"
API_KEY = "test-key"
POST_PATH = "app.services.team_generation.requests.post"


def fake_api_response(payload: Dict[str, Any], status_code: int = 200) -> MagicMock:
    """
    Answers like the algorithms API: the students are dealt to the teams in turn.
    """
    total_teams = payload["team_generation_options"]["total_teams"]
    teams = [
        {"id": i + 1, "name": f"Team {i + 1}", "students": []}
        for i in range(total_teams)
    ]
    for index, student in enumerate(payload["students"]):
        teams[index % total_teams]["students"].append({"id": student["id"]})
    return mock_response(
        status_code,
        {"teams": {"teams": teams}, "metadata": {}, "error": None},
    )


def mock_response(status_code: int, body=None, text: str = "") -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    if body is None:
        response.json.side_effect = ValueError("no json")
    else:
        response.json.return_value = body
    response.text = text
    return response


class TestBuildPayload(TestCase):
    def setUp(self):
        self.data = create_test_data()
        self.students = get_students(self.data.course)

    def build(self, **kwargs):
        return build_payload(
            self.data.course, self.students, TeamGenerationParameters(**kwargs)
        )

    def test_contains_all_students_with_attributes_and_relationships(self):
        payload = self.build()
        students = {s["id"]: s for s in payload["students"]}
        self.assertEqual(len(students), NUM_STUDENTS)

        anna = students[self.data.students[0].pk]
        self.assertEqual(anna["name"], "Anna Test")
        # number attribute keeps its value, string attribute is numbered by option
        self.assertEqual(anna["attributes"][str(self.data.experience.pk)], [1])
        self.assertEqual(anna["attributes"][str(self.data.study_program.pk)], [0])
        self.assertEqual(
            anna["relationships"], {str(self.data.students[1].pk): "friend"}
        )
        greta = students[self.data.students[6].pk]
        self.assertEqual(
            greta["relationships"], {str(self.data.students[7].pk): "enemy"}
        )

    def test_default_team_options(self):
        options = self.build()["team_generation_options"]
        self.assertEqual(
            options,
            {
                "initial_teams": [],
                "max_team_size": 5,
                "min_team_size": 3,
                # 15 students, at most 5 per team
                "total_teams": 3,
            },
        )

    def test_priority_is_default_with_derived_priorities(self):
        options = self.build()["algorithm_options"]
        self.assertEqual(options["algorithm_type"], "priority")
        self.assertEqual(options["max_project_preferences"], 0)
        self.assertEqual(
            options["priorities"],
            [
                {
                    "priority_type": "social_preference",
                    "max_num_friends": 1,
                    "max_num_enemies": 1,
                },
                {
                    "priority_type": "diversity",
                    "attribute_id": self.data.experience.pk,
                    "strategy": "diversify",
                },
                {
                    "priority_type": "diversity",
                    "attribute_id": self.data.study_program.pk,
                    "strategy": "diversify",
                },
            ],
        )

    def test_custom_priorities_are_passed_on(self):
        priorities = [{"priority_type": "project_requirement"}]
        options = self.build(priorities=priorities)["algorithm_options"]
        self.assertEqual(options["priorities"], priorities)

    def test_options_for_every_algorithm_type(self):
        self.assertEqual(
            self.build(algorithm_type="random")["algorithm_options"],
            {"algorithm_type": "random"},
        )
        for algorithm_type in ["weight", "social"]:
            options = self.build(algorithm_type=algorithm_type)["algorithm_options"]
            self.assertEqual(options["algorithm_type"], algorithm_type)
            self.assertEqual(
                options["attributes_to_diversify"],
                [self.data.experience.pk, self.data.study_program.pk],
            )
            self.assertNotIn("priorities", options)

    def test_selected_attributes_only(self):
        payload = self.build(attributes=[self.data.experience])
        for student in payload["students"]:
            self.assertEqual(
                list(student["attributes"].keys()), [str(self.data.experience.pk)]
            )

    def test_total_teams_can_be_set(self):
        payload = self.build(total_teams=4, min_team_size=3, max_team_size=4)
        self.assertEqual(payload["team_generation_options"]["total_teams"], 4)


@override_settings(TEAM_GENERATION_API_URL=API_URL, TEAM_GENERATION_API_KEY=API_KEY)
class TestGenerateTeamsEndpoint(TestCase):
    def setUp(self):
        self.data = create_test_data()
        self.client = APIClient()
        self.client.force_authenticate(user=self.data.instructor)
        self.url = f"/api/v1/courses/{self.data.course.pk}/generate_teams/"

    def post(self, data=None):
        return self.client.post(self.url, data or {}, format="json")

    def get_team_set(self, team_set_id):
        response = self.client.get(
            f"/api/v1/courses/{self.data.course.pk}/team-sets/{team_set_id}/"
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_generates_and_saves_teams(self):
        with patch(
            POST_PATH, side_effect=lambda *a, **kw: fake_api_response(kw["json"])
        ) as post:
            response = self.post()

        self.assertEqual(response.status_code, 200, response.content)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], API_URL)
        self.assertEqual(post.call_args.kwargs["headers"], {"X-Api-Key": API_KEY})

        team_set = TeamSet.objects.get(pk=response.json()["team_set_id"])
        self.assertEqual(team_set.name, "Team Set 1 (priority)")
        assert_valid_team_set_response(
            self,
            self.get_team_set(team_set.pk),
            self.data.students,
            total_teams=3,
            min_team_size=3,
            max_team_size=5,
        )

    def test_passes_request_parameters(self):
        with patch(
            POST_PATH, side_effect=lambda *a, **kw: fake_api_response(kw["json"])
        ) as post:
            response = self.post(
                {
                    "algorithm_type": "weight",
                    "min_team_size": 3,
                    "max_team_size": 4,
                    "total_teams": 4,
                    "attributes": [self.data.study_program.pk],
                }
            )

        self.assertEqual(response.status_code, 200, response.content)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["algorithm_options"]["algorithm_type"], "weight")
        self.assertEqual(
            payload["algorithm_options"]["attributes_to_diversify"],
            [self.data.study_program.pk],
        )
        self.assertEqual(payload["team_generation_options"]["total_teams"], 4)
        self.assertEqual(payload["team_generation_options"]["max_team_size"], 4)

    def test_legacy_attribute_parameter_still_works(self):
        with patch(
            POST_PATH, side_effect=lambda *a, **kw: fake_api_response(kw["json"])
        ) as post:
            response = self.post({"attribute": self.data.experience.pk})

        self.assertEqual(response.status_code, 200, response.content)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(
            payload["algorithm_options"]["attributes_to_diversify"],
            [self.data.experience.pk],
        )

    def test_invalid_parameters_are_rejected_without_calling_the_api(self):
        invalid_requests = [
            {"min_team_size": 5, "max_team_size": 3},
            {"algorithm_type": "unknown"},
            {"algorithm_type": "weight", "priorities": []},
            {"attributes": [999999]},
        ]
        with patch(POST_PATH) as post:
            for data in invalid_requests:
                with self.subTest(data=data):
                    self.assertEqual(self.post(data).status_code, 400)
        post.assert_not_called()

    def test_attribute_of_another_course_is_rejected(self):
        other_course = Course.objects.create(
            name="Other course", organization=self.data.course.organization
        )
        other_attribute = Attribute.objects.create(
            course=other_course,
            name="Other attribute",
            value_type=AttributeValueType.NUMBER,
            max_selections=1,
            manage_type=AttributeManageType.USER_MANAGED,
        )
        with patch(POST_PATH) as post:
            response = self.post({"attributes": [other_attribute.pk]})
        self.assertEqual(response.status_code, 400)
        post.assert_not_called()

    def test_api_errors_return_an_error_and_save_nothing(self):
        cases = [
            # the API rejects the input, e.g. team sizes that do not fit
            (mock_response(400, {"teams": None, "error": "does not fit"}), 400),
            (mock_response(401, text="Invalid API key provided"), 502),
            (mock_response(500, {"teams": None, "error": "boom"}), 502),
            (requests.ConnectionError("refused"), 502),
            (requests.Timeout("too slow"), 504),
        ]
        for api_answer, expected_status in cases:
            with self.subTest(api_answer=api_answer):
                with patch(POST_PATH, side_effect=[api_answer]):
                    response = self.post()
                self.assertEqual(response.status_code, expected_status)
                self.assertIn("error", response.json())
        self.assertFalse(TeamSet.objects.exists())

    def test_invalid_result_of_the_api_is_rejected(self):
        def drop_one_student(*args, **kwargs):
            response = fake_api_response(kwargs["json"])
            response.json.return_value["teams"]["teams"][0]["students"].pop()
            return response

        with patch(POST_PATH, side_effect=drop_one_student):
            response = self.post()

        self.assertEqual(response.status_code, 502)
        self.assertIn("unassigned", response.json()["error"])
        self.assertFalse(TeamSet.objects.exists())

    def test_a_second_generation_is_refused_while_one_runs_for_the_course(self):
        # e.g. after a reload, from a second tab or by a second lecturer
        second_responses = []

        def answer_after_a_second_request(*args, **kwargs):
            second_responses.append(self.post())
            return fake_api_response(kwargs["json"])

        with patch(POST_PATH, side_effect=answer_after_a_second_request) as post:
            response = self.post()

        self.assertEqual(response.status_code, 200, response.content)
        post.assert_called_once()
        self.assertEqual(second_responses[0].status_code, 409)
        self.assertEqual(second_responses[0].json()["code"], "already_running")
        self.assertEqual(TeamSet.objects.count(), 1)

    @override_settings(TEAM_GENERATION_API_TIMEOUT=90)
    def test_the_lock_outlasts_the_longest_request_to_the_api(self):
        with patch(
            POST_PATH, side_effect=lambda *a, **kw: fake_api_response(kw["json"])
        ) as post:
            self.post()

        connect_timeout, read_timeout = post.call_args.kwargs["timeout"]
        self.assertEqual(connect_timeout, TEAM_GENERATION_API_CONNECT_TIMEOUT)
        self.assertEqual(read_timeout, 90)
        # requests applies each timeout on its own, so the request can take their sum
        self.assertGreater(
            get_team_generation_lock_expiry(),
            timedelta(seconds=connect_timeout + read_timeout),
        )

    def test_the_rejection_of_the_api_tells_what_to_do(self):
        with patch(POST_PATH, side_effect=[mock_response(400, {"error": "no"})]):
            response = self.post()
        self.assertEqual(response.json()["code"], "invalid_input")
        self.assertIn("Change the settings and try again.", response.json()["error"])

    def test_the_next_generation_can_start_once_one_has_ended(self):
        with patch(POST_PATH, side_effect=requests.ConnectionError("refused")):
            self.assertEqual(self.post().status_code, 502)
        with patch(
            POST_PATH, side_effect=lambda *a, **kw: fake_api_response(kw["json"])
        ):
            self.assertEqual(self.post().status_code, 200)
            self.assertEqual(self.post().status_code, 200)
        self.assertEqual(TeamSet.objects.count(), 2)

    @override_settings(TEAM_GENERATION_API_KEY=None)
    def test_missing_configuration_returns_503(self):
        with patch(POST_PATH) as post:
            response = self.post()
        self.assertEqual(response.status_code, 503)
        post.assert_not_called()

    def generate_with(self, api_answer):
        with patch(POST_PATH, side_effect=[api_answer]):
            return self.post()

    def test_returns_the_number_of_generated_teams(self):
        with patch(
            POST_PATH, side_effect=lambda *a, **kw: fake_api_response(kw["json"])
        ):
            response = self.post({"max_team_size": 4, "total_teams": 4})

        self.assertEqual(response.json()["num_teams"], 4)

    def test_every_error_has_a_code(self):
        cases = [
            (mock_response(400, {"error": "does not fit"}), "invalid_input"),
            (mock_response(400, text="No API key provided"), "unavailable"),
            (mock_response(401, text="Invalid API key provided"), "unavailable"),
            (mock_response(500, {"error": "boom"}), "unavailable"),
            (mock_response(200, {"teams": None, "error": "boom"}), "unavailable"),
            (mock_response(502, text="<html>Bad Gateway</html>"), "unavailable"),
            (requests.ConnectionError("refused"), "unavailable"),
            (requests.Timeout("too slow"), "timeout"),
        ]
        for api_answer, expected_code in cases:
            with self.subTest(api_answer=api_answer, expected_code=expected_code):
                response = self.generate_with(api_answer)
                self.assertEqual(response.json().get("code"), expected_code)

    def test_invalid_result_has_a_code(self):
        response = self.generate_with(
            mock_response(200, {"teams": {"teams": []}, "error": None})
        )
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json().get("code"), "invalid_result")

    @override_settings(TEAM_GENERATION_API_KEY=None)
    def test_missing_configuration_has_a_code_and_names_no_settings(self):
        response = self.post()
        self.assertEqual(response.json().get("code"), "not_configured")
        self.assertNotIn("TEAM_GENERATION", response.json()["error"])

    def test_course_without_students_has_a_code(self):
        self.data.course.course_members.filter(role=UserRole.STUDENT).delete()
        with patch(POST_PATH) as post:
            response = self.post()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json().get("code"), "no_students")
        post.assert_not_called()

    def test_students_that_do_not_fit_are_rejected_without_calling_the_api(self):
        cases = [
            # 15 students: 4 teams of at least 4 need 16, 2 teams of at most 5 hold 10
            {"min_team_size": 4, "max_team_size": 5, "total_teams": 4},
            {"min_team_size": 3, "max_team_size": 5, "total_teams": 2},
            # total_teams is derived: ceil(15 / 8) = 2 teams of at least 8 need 16
            {"min_team_size": 8, "max_team_size": 8},
            {"total_teams": 10**30},
        ]
        for data in cases:
            with self.subTest(data=data):
                with patch(POST_PATH) as post:
                    response = self.post(data)
                self.assertEqual(response.status_code, 400, response.content)
                # checked by GenerateTeamsSerializer (user story 4.2), as a field error
                self.assertIn("max_team_size", response.json())
                post.assert_not_called()

    def test_students_that_just_fit_are_accepted(self):
        cases = [
            {"min_team_size": 5, "max_team_size": 5},
            {"min_team_size": 3, "max_team_size": 3, "total_teams": 5},
        ]
        for data in cases:
            with self.subTest(data=data):
                with patch(
                    POST_PATH,
                    side_effect=lambda *a, **kw: fake_api_response(kw["json"]),
                ):
                    response = self.post(data)
                self.assertEqual(response.status_code, 200, response.content)

    def test_malformed_results_are_rejected_and_nothing_is_saved(self):
        malformed_teams = [
            5,
            {"id": 1},
            ["team", "team", "team"],
            [{"id": 1}] * 3,
            [{"students": None}] * 3,
            [{"students": [{}]}] * 3,
            [{"students": [7]}] * 3,
            [{"students": [{"id": []}]}] * 3,
        ]
        self.client.raise_request_exception = False
        for teams in malformed_teams:
            with self.subTest(teams=teams):
                response = self.generate_with(
                    mock_response(200, {"teams": {"teams": teams}, "error": None})
                )
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json().get("code"), "invalid_result")
        self.assertFalse(TeamSet.objects.exists())

    def test_invalid_team_names_are_rejected(self):
        for name in ({"de": "Team"}, 7, "x" * 251):
            with self.subTest(name=name):

                def rename_first_team(*args, **kwargs):
                    response = fake_api_response(kwargs["json"])
                    response.json.return_value["teams"]["teams"][0]["name"] = name
                    return response

                with patch(POST_PATH, side_effect=rename_first_team):
                    response = self.post()
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json().get("code"), "invalid_result")
        self.assertFalse(TeamSet.objects.exists())

    def test_errors_do_not_expose_internals(self):
        secret_text = "internal-host:8001 Traceback"
        api_answers = [
            mock_response(400, {"error": secret_text}),
            mock_response(401, text=secret_text),
            mock_response(500, {"error": secret_text}),
            mock_response(502, text=secret_text),
            requests.ConnectionError(secret_text),
            requests.Timeout(secret_text),
        ]
        for api_answer in api_answers:
            with self.subTest(api_answer=api_answer):
                content = self.generate_with(api_answer).content.decode()
                for internal in (secret_text, API_URL, "algorithms.test", API_KEY):
                    self.assertNotIn(internal, content)

    def test_api_failures_are_logged_without_key_and_student_names(self):
        api_answers = [
            mock_response(400, {"error": "Anna Test is invalid"}),
            mock_response(401, text=f"{API_KEY} rejected"),
            mock_response(500, {"error": "Anna Test broke it"}),
            requests.ConnectionError("refused"),
            requests.Timeout("too slow"),
        ]
        for api_answer in api_answers:
            with self.subTest(api_answer=api_answer):
                with self.assertLogs("app.services.team_generation") as logs:
                    self.generate_with(api_answer)
                output = "\n".join(logs.output)
                self.assertNotIn(API_KEY, output)
                self.assertNotIn("Anna", output)

    def test_rejected_api_key_is_named_in_the_log(self):
        for status_code in (400, 401):
            with self.subTest(status_code=status_code):
                with self.assertLogs("app.services.team_generation") as logs:
                    self.generate_with(mock_response(status_code, text="Invalid key"))
                self.assertIn("TEAM_GENERATION_API_KEY", "\n".join(logs.output))

    def test_invalid_result_is_logged_with_the_reason(self):
        with self.assertLogs("app.services.team_generation") as logs:
            self.generate_with(
                mock_response(200, {"teams": {"teams": []}, "error": None})
            )
        self.assertIn("Expected 3 teams", "\n".join(logs.output))

    def test_failure_while_saving_leaves_no_partial_team_set(self):
        self.client.raise_request_exception = False
        create_team = Team.objects.create
        calls = []

        def fail_on_second_team(**kwargs):
            calls.append(kwargs)
            if len(calls) == 2:
                raise DatabaseError("disk full")
            return create_team(**kwargs)

        with patch(
            POST_PATH, side_effect=lambda *a, **kw: fake_api_response(kw["json"])
        ), patch.object(Team.objects, "create", side_effect=fail_on_second_team):
            response = self.post()

        self.assertEqual(response.status_code, 500)
        self.assertEqual(len(calls), 2)
        self.assertFalse(TeamSet.objects.exists())
        self.assertFalse(Team.objects.exists())


class TestTeamGenerationError(TestCase):
    """
    Older code raises TeamGenerationError(message, status_code) without a code, e.g. the
    team formation settings (user story 4.2). These calls keep their status and get a code.
    """

    def test_call_without_code_keeps_its_status(self):
        data = create_test_data()
        criterion = TeamFormationCriterion("tokenism", data.study_program, option=None)
        with self.assertRaises(TeamGenerationError) as context:
            build_criteria_priorities([criterion], {})
        self.assertEqual(context.exception.status_code, 400)
        self.assertEqual(context.exception.code, "invalid_input")

    def test_code_is_derived_from_the_status(self):
        cases = [
            (400, "invalid_input"),
            (502, "unavailable"),
            (503, "not_configured"),
            (504, "timeout"),
        ]
        for status_code, code in cases:
            with self.subTest(status_code=status_code):
                error = TeamGenerationError("message", status_code)
                self.assertEqual(error.status_code, status_code)
                self.assertEqual(error.code, code)

    def test_all_codes_are_listed(self):
        # the frontend has a text for each listed code
        listed = {code.value for code in TeamGenerationErrorCode}
        self.assertLessEqual(set(DEFAULT_ERROR_CODES.values()), listed)
        self.assertIn(TeamGenerationError("message").code, listed)

    def test_codes_are_answered_as_plain_text(self):
        error = TeamGenerationError(
            "message", status_code=409, code=TeamGenerationErrorCode.ALREADY_RUNNING
        )
        self.assertEqual(
            json.dumps({"code": error.code}), '{"code": "already_running"}'
        )

    def test_default_is_unavailable_with_502(self):
        error = TeamGenerationError("message")
        self.assertEqual(error.status_code, 502)
        self.assertEqual(error.code, "unavailable")

    def test_explicit_code_is_kept(self):
        error = TeamGenerationError("message", status_code=400, code="no_students")
        self.assertEqual(error.status_code, 400)
        self.assertEqual(error.code, "no_students")
