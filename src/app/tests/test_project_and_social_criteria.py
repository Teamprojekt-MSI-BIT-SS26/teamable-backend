"""
Tests of the criteria "project_preferences" and "social" of the team formation settings
(user story 5.2): the settings are validated, passed on to the algorithm (priorities,
friend/enemy switches, project teams) and the settings form gets the data it needs.
The algorithms API is mocked, see test_team_generation.py.
"""

from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import MyUser
from app.management.commands.create_team_formation_test_course import (
    NUM_PROJECT_CHOICES,
    PROJECTS,
    create_team_formation_test_course,
)
from app.models.course_member import CourseMember, UserRole
from app.models.relationship import Relationship, RelationshipType
from app.services.project_preferences import get_project_preferences
from app.services.team_generation import (
    TeamFormationCriterion,
    TeamGenerationParameters,
    build_payload,
    count_effective_relationships,
    get_students,
)
from app.tests.data import create_test_data
from app.tests.test_team_generation import (
    API_KEY,
    API_URL,
    POST_PATH,
    fake_api_response,
)

NUM_PROJECT_SLOTS = sum(number_of_teams for _, number_of_teams, _ in PROJECTS)


class TestSocialCriterionPayload(TestCase):
    def setUp(self):
        self.course = create_team_formation_test_course(num_students=24)
        self.students = get_students(self.course)
        self.experience = self.course.attributes.get(name="Programming experience")

    def build(self, criteria):
        return build_payload(
            self.course,
            self.students,
            TeamGenerationParameters(
                criteria=criteria, min_team_size=4, max_team_size=4, total_teams=6
            ),
        )

    def test_social_becomes_a_priority_at_its_position(self):
        payload = self.build(
            [
                TeamFormationCriterion(type="distribute", attribute=self.experience),
                TeamFormationCriterion(type="social"),
            ]
        )
        priorities = payload["algorithm_options"]["priorities"]
        self.assertEqual(
            [p["priority_type"] for p in priorities],
            ["diversity", "social_preference"],
        )
        # every student of a pair names one friend or one conflict
        self.assertEqual(priorities[1]["max_num_friends"], 1)
        self.assertEqual(priorities[1]["max_num_enemies"], 1)
        options = payload["algorithm_options"]
        self.assertEqual(options["friend_behaviour"], "enforce")
        self.assertEqual(options["enemy_behaviour"], "enforce")
        self.assertEqual(options["social_weight"], 1)

    def test_behaviours_are_passed_to_the_algorithm(self):
        payload = self.build(
            [
                TeamFormationCriterion(
                    type="social", friend_behaviour="invert", enemy_behaviour="ignore"
                )
            ]
        )
        options = payload["algorithm_options"]
        self.assertEqual(options["friend_behaviour"], "invert")
        self.assertEqual(options["enemy_behaviour"], "ignore")
        self.assertEqual(
            [p["priority_type"] for p in options["priorities"]], ["social_preference"]
        )

    def test_ignoring_both_adds_no_priority(self):
        payload = self.build(
            [
                TeamFormationCriterion(type="distribute", attribute=self.experience),
                TeamFormationCriterion(
                    type="social", friend_behaviour="ignore", enemy_behaviour="ignore"
                ),
            ]
        )
        options = payload["algorithm_options"]
        self.assertEqual(
            [p["priority_type"] for p in options["priorities"]], ["diversity"]
        )
        # the switches still apply to the starting team set
        self.assertEqual(options["friend_behaviour"], "ignore")
        self.assertEqual(options["enemy_behaviour"], "ignore")

    def test_without_the_criterion_no_switches_are_sent(self):
        payload = self.build(
            [TeamFormationCriterion(type="distribute", attribute=self.experience)]
        )
        self.assertNotIn("friend_behaviour", payload["algorithm_options"])

    def test_effective_counts_follow_the_switches(self):
        relationships = {
            1: {"2": "friend", "3": "friend", "4": "enemy"},
            2: {"1": "friend"},
        }
        self.assertEqual(
            count_effective_relationships(relationships, "enforce", "enforce"), (2, 1)
        )
        # inverted friends count as enemies, inverted enemies as friends
        self.assertEqual(
            count_effective_relationships(relationships, "invert", "invert"), (1, 2)
        )
        self.assertEqual(
            count_effective_relationships(relationships, "ignore", "enforce"), (0, 1)
        )


class TestProjectCriterionPayload(TestCase):
    def setUp(self):
        self.course = create_team_formation_test_course(num_students=24)
        self.students = get_students(self.course)
        project_preferences = get_project_preferences(self.course, self.students)
        assert project_preferences is not None
        self.project_preferences = project_preferences

    def build(self, total_teams, team_size):
        return build_payload(
            self.course,
            self.students,
            TeamGenerationParameters(
                criteria=[TeamFormationCriterion(type="project_preferences")],
                min_team_size=team_size,
                max_team_size=team_size,
                total_teams=total_teams,
            ),
        )

    def test_test_course_has_ranked_preferences(self):
        self.assertEqual(len(self.project_preferences.projects), len(PROJECTS))
        self.assertEqual(self.project_preferences.num_team_slots, NUM_PROJECT_SLOTS)
        for student in self.students:
            choices = self.project_preferences.preferences[student.pk]
            self.assertEqual(len(choices), NUM_PROJECT_CHOICES)
            self.assertEqual(len(set(choices)), NUM_PROJECT_CHOICES)

    def test_every_team_works_on_a_project(self):
        payload = self.build(total_teams=NUM_PROJECT_SLOTS, team_size=3)
        teams = payload["team_generation_options"]["initial_teams"]
        self.assertEqual(len(teams), NUM_PROJECT_SLOTS)
        self.assertEqual(len({team["id"] for team in teams}), NUM_PROJECT_SLOTS)
        # a project with 2 teams gets numbered names
        self.assertIn("Web app 1", [team["name"] for team in teams])
        self.assertIn("Web app 2", [team["name"] for team in teams])
        self.assertIn("Game", [team["name"] for team in teams])
        project_ids = {project.id for project in self.project_preferences.projects}
        self.assertEqual({team["project_id"] for team in teams}, project_ids)

    def test_preferences_and_priority_are_sent(self):
        payload = self.build(total_teams=NUM_PROJECT_SLOTS, team_size=3)
        options = payload["algorithm_options"]
        self.assertEqual(options["max_project_preferences"], NUM_PROJECT_CHOICES)
        self.assertEqual(options["preference_weight"], 1)
        self.assertEqual(
            options["priorities"],
            [
                {
                    "priority_type": "project_preference",
                    "direction": "include",
                    "max_project_preferences": NUM_PROJECT_CHOICES,
                }
            ],
        )
        first = self.students[0]
        student_data = next(s for s in payload["students"] if s["id"] == first.pk)
        # in the order the student ranked them
        self.assertEqual(
            student_data["project_preferences"],
            self.project_preferences.preferences[first.pk],
        )

    def test_fewer_teams_than_slots_use_the_most_wanted_projects(self):
        payload = self.build(total_teams=6, team_size=4)
        teams = payload["team_generation_options"]["initial_teams"]
        self.assertEqual(len(teams), 6)
        demand = self.project_preferences.demand()
        used = {team["project_id"] for team in teams}
        unused = {p.id for p in self.project_preferences.projects} - used
        # no project without a team is wanted more than a project with a team
        if unused:
            self.assertLessEqual(
                max(demand[p] for p in unused), max(demand[p] for p in used)
            )
        # preferences only refer to projects that have a team
        for student in payload["students"]:
            self.assertTrue(set(student["project_preferences"]) <= used)

    def test_without_the_criterion_no_projects_are_sent(self):
        payload = build_payload(
            self.course,
            self.students,
            TeamGenerationParameters(
                criteria=[
                    TeamFormationCriterion(
                        type="distribute",
                        attribute=self.course.attributes.get(name="Time slot"),
                    )
                ],
                min_team_size=4,
                max_team_size=4,
                total_teams=6,
            ),
        )
        self.assertEqual(payload["team_generation_options"]["initial_teams"], [])
        self.assertNotIn("project_preferences", payload["students"][0])
        self.assertEqual(payload["algorithm_options"]["max_project_preferences"], 0)


@override_settings(TEAM_GENERATION_API_URL=API_URL, TEAM_GENERATION_API_KEY=API_KEY)
class TestProjectAndSocialCriteriaEndpoint(TestCase):
    def setUp(self):
        self.instructor = MyUser.objects.create_user(username="lecturer", password="x")
        self.course = create_team_formation_test_course(
            num_students=24, instructor=self.instructor
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.instructor)
        self.url = f"/api/v1/courses/{self.course.pk}/generate_teams/"

    def post(self, criteria, team_size=4):
        teams = 24 // team_size
        return self.client.post(
            self.url,
            {
                "min_team_size": team_size,
                "max_team_size": team_size,
                "total_teams": teams,
                "criteria": criteria,
            },
            format="json",
        )

    def assert_rejected(self, criteria, team_size=4, message=None):
        with patch(POST_PATH) as post:
            response = self.post(criteria, team_size)
        self.assertEqual(response.status_code, 400, response.content)
        post.assert_not_called()
        if message:
            self.assertIn(message, response.content.decode())

    def test_settings_reach_the_algorithm(self):
        with patch(
            POST_PATH, side_effect=lambda url, json, **kw: fake_api_response(json)
        ) as post:
            response = self.post(
                [
                    {
                        "type": "social",
                        "friend_behaviour": "enforce",
                        "enemy_behaviour": "invert",
                    },
                    {"type": "project_preferences"},
                ]
            )
        self.assertEqual(response.status_code, 200, response.content)
        options = post.call_args.kwargs["json"]["algorithm_options"]
        self.assertEqual(
            [p["priority_type"] for p in options["priorities"]],
            ["social_preference", "project_preference"],
        )
        self.assertEqual(options["enemy_behaviour"], "invert")

    def test_unknown_behaviour_is_rejected(self):
        self.assert_rejected([{"type": "social", "friend_behaviour": "maybe"}])

    def test_criterion_twice_is_rejected(self):
        self.assert_rejected(
            [{"type": "social"}, {"type": "social"}], message="selected twice"
        )

    def test_attribute_for_social_is_rejected(self):
        attribute = self.course.attributes.get(name="Gender")
        self.assert_rejected([{"type": "social", "attribute": attribute.pk}])

    def test_distribute_without_attribute_is_rejected(self):
        self.assert_rejected([{"type": "distribute"}], message="needs an attribute")

    def test_more_teams_than_project_places_are_rejected(self):
        # team size 2 -> 12 teams, but the projects offer only 8 places
        self.assert_rejected(
            [{"type": "project_preferences"}], team_size=2, message="team places"
        )

    def test_social_without_relationships_is_rejected(self):
        Relationship.objects.filter(from_member__course=self.course).delete()
        self.assert_rejected([{"type": "social"}], message="friends or conflicts")

    def test_projects_without_preferences_are_rejected(self):
        attribute = self.course.attributes.get(name="Project preferences")
        for option in attribute.options.all():
            option.attribute_responses.all().delete()
        self.assert_rejected(
            [{"type": "project_preferences"}], message="chosen a project"
        )


class TestProjectAndSocialCriteriaWithoutData(TestCase):
    """The base test data has no projects; without the criteria everything works."""

    def setUp(self):
        self.data = create_test_data()
        self.client = APIClient()
        self.client.force_authenticate(user=self.data.instructor)

    @override_settings(TEAM_GENERATION_API_URL=API_URL, TEAM_GENERATION_API_KEY=API_KEY)
    def test_project_criterion_without_projects_is_rejected(self):
        with patch(POST_PATH) as post:
            response = self.client.post(
                f"/api/v1/courses/{self.data.course.pk}/generate_teams/",
                {
                    "min_team_size": 5,
                    "max_team_size": 5,
                    "total_teams": 3,
                    "criteria": [{"type": "project_preferences"}],
                },
                format="json",
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("no projects", response.content.decode())
        post.assert_not_called()

    def test_options_without_projects(self):
        response = self.client.get(
            f"/api/v1/courses/{self.data.course.pk}/team-generation-options/"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["project_preferences"])


class TestTeamGenerationOptionsForProjectsAndRelationships(TestCase):
    def setUp(self):
        self.instructor = MyUser.objects.create_user(username="lecturer", password="x")
        self.course = create_team_formation_test_course(
            num_students=24, instructor=self.instructor
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.instructor)

    def get(self):
        response = self.client.get(
            f"/api/v1/courses/{self.course.pk}/team-generation-options/"
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_returns_the_projects(self):
        projects = self.get()["project_preferences"]
        self.assertEqual(projects["max_choices"], NUM_PROJECT_CHOICES)
        self.assertEqual(projects["num_students"], 24)
        self.assertEqual(projects["num_team_slots"], NUM_PROJECT_SLOTS)
        self.assertEqual(
            [(p["name"], p["number_of_teams"]) for p in projects["projects"]],
            [(name, number) for name, number, _ in PROJECTS],
        )
        self.assertEqual(sum(p["num_first_choices"] for p in projects["projects"]), 24)

    def test_project_preferences_are_no_attribute_criterion(self):
        names = [a["name"] for a in self.get()["attributes"]]
        self.assertNotIn("Project preferences", names)

    def test_returns_the_relationships(self):
        relationships = self.get()["relationships"]
        # 6 friend pairs and 3 conflict pairs, both students name each other
        self.assertEqual(relationships["num_friends"], 12)
        self.assertEqual(relationships["num_conflicts"], 6)
        self.assertEqual(relationships["num_students"], 18)

    def test_relationships_of_non_students_are_not_counted(self):
        instructor_member = CourseMember.objects.get(
            course=self.course, role=UserRole.INSTRUCTOR
        )
        Relationship.objects.create(
            from_member=instructor_member,
            to_member=get_students(self.course)[0],
            type=RelationshipType.FRIEND,
        )
        self.assertEqual(self.get()["relationships"]["num_friends"], 12)
