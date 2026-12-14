"""
Export a team set to Moodle as one grouping with one group per team, using the
lecturer's own web service token.
"""

from typing import List

from accounts.models import MyUser
from app.models.course import Course
from app.models.course_member import UserRole
from app.models.moodle_token import MoodleToken
from app.models.team import TeamSet
from app.moodle.web_service import MoodleWebServiceError, call

TOKEN_MISSING = "moodle_token_missing"
TOKEN_INVALID = "moodle_token_invalid"


class MoodleExportError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def save_moodle_token(course: Course, user: MyUser, token: str) -> None:
    """Checks that the token is valid and belongs to the user, then stores it."""
    try:
        site_info = call(course.organization, token, "core_webservice_get_site_info")
    except MoodleWebServiceError as e:
        if e.errorcode == "connection_failed":
            raise MoodleExportError(e.errorcode, str(e), status_code=502) from e
        raise MoodleExportError(
            TOKEN_INVALID, f"Moodle does not accept this token: {e}"
        ) from e

    # lms_id of an instructor is the Moodle user id from the LTI launch
    member = course.course_members.filter(user=user, role=UserRole.INSTRUCTOR).first()
    if member is None or str(site_info.get("userid")) != member.lms_id:
        raise MoodleExportError(
            TOKEN_INVALID,
            "This token belongs to a different Moodle user. Please enter your own token.",
        )

    stored = MoodleToken.objects.filter(
        user=user, organization=course.organization
    ).first() or MoodleToken(user=user, organization=course.organization)
    stored.token = token
    stored.moodle_user_id = member.lms_id
    stored.save()


def delete_moodle_token(course: Course, user: MyUser) -> None:
    MoodleToken.objects.filter(user=user, organization=course.organization).delete()


def export_team_to_moodle(team_set: TeamSet, user: MyUser) -> None:
    course = team_set.course
    organization = course.organization
    stored = MoodleToken.objects.filter(user=user, organization=organization).first()
    if stored is None:
        raise MoodleExportError(TOKEN_MISSING, "Please enter your Moodle token first.")
    token = stored.token

    def ws(function: str, **params):
        try:
            return call(organization, token, function, **params)
        except MoodleWebServiceError as e:
            if e.errorcode == "invalidtoken":
                stored.delete()
                raise MoodleExportError(
                    TOKEN_INVALID,
                    "Moodle no longer accepts your token. Please enter a new one.",
                ) from e
            if e.errorcode == "invalidparameter":
                # Moodle gives no details without debugging, these are the known causes
                raise MoodleExportError(
                    e.errorcode,
                    "Moodle rejected the export. The team set may have been exported "
                    "already, or a student is no longer enrolled in the course.",
                ) from e
            status_code = 502 if e.errorcode == "connection_failed" else 400
            raise MoodleExportError(
                e.errorcode, f"Moodle error: {e}", status_code
            ) from e

    teams = list(team_set.teams.prefetch_related("members"))
    if not teams:
        raise MoodleExportError("no_teams", "The team set has no teams.")

    # Moodle needs an idnumber, otherwise it creates the grouping but reports an error
    groupings = ws(
        "core_group_create_groupings",
        groupings=[
            {
                "courseid": course.lms_course_id,
                "name": team_set.name,
                "description": "Created by Teamable",
                "idnumber": "",
            }
        ],
    )
    grouping_id = groupings[0]["id"]
    group_ids: List[int] = []
    try:
        # group names must be unique in the course, so they include the team set
        groups = ws(
            "core_group_create_groups",
            groups=[
                {
                    "courseid": course.lms_course_id,
                    "name": f"{team_set.name}: {team.name}",
                    "description": "",
                }
                for team in teams
            ],
        )
        group_ids = [group["id"] for group in groups]
        ws(
            "core_group_assign_grouping",
            assignments=[
                {"groupingid": grouping_id, "groupid": group_id}
                for group_id in group_ids
            ],
        )
        members = [
            {"groupid": group_id, "userid": member.lms_id}
            for team, group_id in zip(teams, group_ids)
            for member in team.members.all()
            if member.lms_id
        ]
        if members:
            ws("core_group_add_group_members", members=members)
    except MoodleExportError:
        _remove_partial_export(organization, token, grouping_id, group_ids)
        raise


def _remove_partial_export(organization, token, grouping_id, group_ids) -> None:
    """There is no transaction in Moodle: remove what was already created."""
    try:
        if group_ids:
            call(organization, token, "core_group_delete_groups", groupids=group_ids)
        call(
            organization,
            token,
            "core_group_delete_groupings",
            groupingids=[grouping_id],
        )
    except MoodleWebServiceError:
        pass
