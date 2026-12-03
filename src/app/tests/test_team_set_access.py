"""
Who may generate, view and export the teams of a course, and for which LMS the export exists.
"""

from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import MyUser
from app.models.course import Course
from app.models.course_member import CourseMember, UserRole
from app.models.organization import LMSTypeOptions
from app.models.team import TeamSet
from app.tests.data import create_test_data

EXPORT_PATH = "app.views.course.export_team_to_canvas"
POST_PATH = "app.services.team_generation.requests.post"


class TeamSetTestCase(TestCase):
    def setUp(self):
        self.data = create_test_data()
        self.course = self.data.course
        self.team_set = TeamSet.objects.create(course=self.course, name="Team Set 1")
        self.other_course = Course.objects.create(
            name="Other course", organization=self.course.organization
        )
        self.other_team_set = TeamSet.objects.create(
            course=self.other_course, name="Other team set"
        )

    def client_for(self, user=None):
        client = APIClient()
        if user:
            client.force_authenticate(user=user)
        return client

    def create_member(self, username, course, role):
        user = MyUser.objects.create_user(username=username, password="test")
        CourseMember.objects.create(user=user, course=course, role=role)
        return user

    def generate(self, client):
        return client.post(
            f"/api/v1/courses/{self.course.pk}/generate_teams/", {}, format="json"
        )

    def view(self, client, team_set):
        return client.get(f"/api/v1/courses/{self.course.pk}/team-sets/{team_set.pk}/")

    def export(self, client, team_set):
        return client.post(
            f"/api/v1/courses/{self.course.pk}/export_team_to_lms/",
            {"team_set": team_set.pk},
            format="json",
        )


class TestTeamSetAccess(TeamSetTestCase):
    def assert_denied(self, client, status_code):
        with patch(POST_PATH) as post, patch(EXPORT_PATH) as export:
            self.assertEqual(self.generate(client).status_code, status_code)
            self.assertEqual(self.view(client, self.team_set).status_code, status_code)
            self.assertEqual(
                self.export(client, self.team_set).status_code, status_code
            )
        post.assert_not_called()
        export.assert_not_called()

    def test_anonymous_users_are_rejected(self):
        self.assert_denied(self.client_for(), 401)

    def test_students_of_the_course_are_rejected(self):
        student = self.create_member("student", self.course, UserRole.STUDENT)
        self.assert_denied(self.client_for(student), 403)

    def test_instructors_of_another_course_are_rejected(self):
        instructor = self.create_member(
            "other-instructor", self.other_course, UserRole.INSTRUCTOR
        )
        self.assert_denied(self.client_for(instructor), 403)

    def test_team_set_of_another_course_is_not_found(self):
        client = self.client_for(self.data.instructor)
        self.assertEqual(self.view(client, self.other_team_set).status_code, 404)

    def test_team_set_of_another_course_is_not_exported(self):
        client = self.client_for(self.data.instructor)
        with patch(EXPORT_PATH) as export:
            response = self.export(client, self.other_team_set)
        self.assertEqual(response.status_code, 400)
        export.assert_not_called()


class TestExport(TeamSetTestCase):
    def set_lms(self, lms_type):
        self.course.organization.lms_type = lms_type
        self.course.organization.save()

    def test_canvas_course_is_exported(self):
        with patch(EXPORT_PATH) as export:
            response = self.export(self.client_for(self.data.instructor), self.team_set)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(export.call_args.kwargs["team_set"], self.team_set)

    def test_other_lms_answers_that_the_export_is_not_supported(self):
        for lms_type in (LMSTypeOptions.MOODLE, None):
            with self.subTest(lms_type=lms_type):
                self.set_lms(lms_type)
                with patch(EXPORT_PATH) as export:
                    response = self.export(
                        self.client_for(self.data.instructor), self.team_set
                    )
                self.assertEqual(response.status_code, 501)
                self.assertEqual(response.json()["code"], "export_not_supported")
                export.assert_not_called()
