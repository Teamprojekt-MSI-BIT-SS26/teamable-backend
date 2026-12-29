"""
Team generation with the Teamable algorithms API (repository "algorithms").

The backend collects the students of a course, their attribute responses and their
relationships, sends them to POST /api/generate/teams/ of the algorithms API and saves
the returned teams as a TeamSet. The interface is documented in docs/team_generation.md.
"""

import logging
import math
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, TypeGuard

import requests
from django.conf import settings
from django.db import transaction

from app.models.attribute import (
    Attribute,
    AttributeOption,
    AttributeResponse,
    AttributeValueType,
)
from app.models.course import Course
from app.models.course_member import CourseMember, UserRole
from app.models.relationship import Relationship, RelationshipType
from app.models.team import Team, TeamSet
from app.services.course_lock import CourseLocked, course_lock
from app.services.project_preferences import (
    ProjectPreferences,
    get_project_preferences,
    select_project_teams,
)

logger = logging.getLogger(__name__)

ALGORITHM_TYPES = ["priority", "weight", "social", "random"]
DEFAULT_ALGORITHM_TYPE = "priority"
DEFAULT_MIN_TEAM_SIZE = 3
DEFAULT_MAX_TEAM_SIZE = 5
# without the criterion "project_preferences" no project preferences are sent,
# but the API requires the value
MAX_PROJECT_PREFERENCES = 0
# max_length of Team.name
MAX_TEAM_NAME_LENGTH = 250

# kinds of team formation criteria the teacher can choose (see TeamFormationCriterion)
CRITERION_DISTRIBUTE = "distribute"
CRITERION_CLUSTER = "cluster"
CRITERION_TOKENISM = "tokenism"
CRITERION_PROJECT_PREFERENCES = "project_preferences"
CRITERION_SOCIAL = "social"
# these criteria refer to an attribute of the course
ATTRIBUTE_CRITERION_TYPES = [
    CRITERION_DISTRIBUTE,
    CRITERION_CLUSTER,
    CRITERION_TOKENISM,
]
# these criteria can be in the list only once
SINGLE_CRITERION_TYPES = [CRITERION_PROJECT_PREFERENCES, CRITERION_SOCIAL]
CRITERION_TYPES = ATTRIBUTE_CRITERION_TYPES + SINGLE_CRITERION_TYPES
# tokenism protection: a team has none or at least this many students of the group
DEFAULT_TOKENISM_MIN_COUNT = 2

RELATIONSHIP_VALUES = {
    RelationshipType.FRIEND: "friend",
    RelationshipType.ENEMY: "enemy",
}

# how the algorithm treats friends and conflicts (enemies), see Paper 1:
# enforce = as named, invert = the opposite, ignore = not at all
BEHAVIOUR_ENFORCE = "enforce"
BEHAVIOUR_INVERT = "invert"
BEHAVIOUR_IGNORE = "ignore"
RELATIONSHIP_BEHAVIOURS = [BEHAVIOUR_ENFORCE, BEHAVIOUR_INVERT, BEHAVIOUR_IGNORE]


# only one team generation per course at a time (see app.services.course_lock)
TEAM_GENERATION_TASK = "generate_teams"
# time a team generation may take besides the request to the API, e.g. to save the teams
TEAM_GENERATION_LOCK_MARGIN = timedelta(minutes=1)

# seconds to connect to the algorithms API. TEAM_GENERATION_API_TIMEOUT is the time it
# may take to answer. requests applies both on their own, see get_team_generation_lock_expiry
TEAM_GENERATION_API_CONNECT_TIMEOUT = 10


class TeamGenerationErrorCode(str, Enum):
    """
    Reasons of a failed team generation, answered as "code" next to "error". Clients
    explain each code with their own text, so add a text to the frontend
    (lib/team-generation.ts) for a new code.
    """

    # the course has no students
    NO_STUDENTS = "no_students"
    # the settings do not fit the course. Only this message is written for the lecturer
    INVALID_INPUT = "invalid_input"
    # a team generation of the course has not ended yet
    ALREADY_RUNNING = "already_running"
    # the algorithms API failed or cannot be reached
    UNAVAILABLE = "unavailable"
    # the algorithms API returned teams that do not fit the request, nothing was saved
    INVALID_RESULT = "invalid_result"
    # the backend has no URL or key of the algorithms API
    NOT_CONFIGURED = "not_configured"
    # the algorithms API did not answer in time
    TIMEOUT = "timeout"


# code of an error that was raised without one, by its HTTP status
DEFAULT_ERROR_CODES = {
    400: TeamGenerationErrorCode.INVALID_INPUT,
    503: TeamGenerationErrorCode.NOT_CONFIGURED,
    504: TeamGenerationErrorCode.TIMEOUT,
}


class TeamGenerationError(Exception):
    """
    Team generation failed. The message can be shown to the user, status_code is the
    HTTP status the backend answers with and code tells clients the reason.

    code is optional and comes last, so that calls with (message, status_code) keep
    working. Without it, the code is derived from status_code.
    """

    def __init__(
        self, message: str, status_code: int = 502, code: Optional[str] = None
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code or DEFAULT_ERROR_CODES.get(
            status_code, TeamGenerationErrorCode.UNAVAILABLE
        )


@dataclass
class TeamFormationCriterion:
    """
    A criterion the teacher chose in the team formation settings.

    - distribute: mix the values of the attribute across the teams (heterogeneous teams)
    - cluster: put students with the same value into the same team (homogeneous teams)
    - tokenism: no student of the group "attribute == option" is alone in a team,
      a team has none or at least min_count of them
    - project_preferences: students get a project they chose (no attribute)
    - social: friends and conflicts the students named are taken into account as set
      in friend_behaviour and enemy_behaviour (no attribute)
    """

    type: str
    attribute: Optional[Attribute] = None
    option: Optional[AttributeOption] = None
    min_count: int = DEFAULT_TOKENISM_MIN_COUNT
    friend_behaviour: str = BEHAVIOUR_ENFORCE
    enemy_behaviour: str = BEHAVIOUR_ENFORCE


@dataclass
class TeamGenerationParameters:
    algorithm_type: str = DEFAULT_ALGORITHM_TYPE
    min_team_size: int = DEFAULT_MIN_TEAM_SIZE
    max_team_size: int = DEFAULT_MAX_TEAM_SIZE
    # None: as few teams as possible, i.e. ceil(number of students / max_team_size)
    total_teams: Optional[int] = None
    # None: all attributes of the course that have options
    attributes: Optional[List[Attribute]] = None
    # only for "priority". None: derived from the course data, see build_default_priorities
    priorities: Optional[List[Dict[str, Any]]] = None
    # criteria of the team formation settings, most important first. If set, the
    # priorities are built from them (see build_criteria_priorities)
    criteria: Optional[List[TeamFormationCriterion]] = None


def generate_teams(
    course: Course, parameters: Optional[TeamGenerationParameters] = None
) -> TeamSet:
    """
    Generates teams for all students of the course and saves them as a new TeamSet.

    Raises TeamGenerationError if the input is invalid, the API fails or returns an invalid result,
    and with the code "already_running" if a team generation of the course has not ended yet.
    """
    try:
        with course_lock(
            course, TEAM_GENERATION_TASK, get_team_generation_lock_expiry()
        ):
            return _generate_teams(course, parameters)
    except CourseLocked:
        raise TeamGenerationError(
            "Teams are already being generated for this course.",
            status_code=409,
            code=TeamGenerationErrorCode.ALREADY_RUNNING,
        )


def get_team_generation_lock_expiry() -> timedelta:
    # the request to the API takes at most both timeouts, the rest is fast
    return (
        timedelta(
            seconds=TEAM_GENERATION_API_CONNECT_TIMEOUT
            + settings.TEAM_GENERATION_API_TIMEOUT
        )
        + TEAM_GENERATION_LOCK_MARGIN
    )


def _generate_teams(
    course: Course, parameters: Optional[TeamGenerationParameters]
) -> TeamSet:
    parameters = parameters or TeamGenerationParameters()
    students = get_students(course)
    payload = build_payload(course, students, parameters)
    teams = request_teams(payload)
    try:
        validate_teams(
            teams,
            students,
            total_teams=payload["team_generation_options"]["total_teams"],
            min_team_size=parameters.min_team_size,
            max_team_size=parameters.max_team_size,
        )
    except TeamGenerationError as e:
        logger.error("Invalid result: %s", e)
        raise
    return save_team_set(course, teams, students, parameters)


def get_students(course: Course) -> List[CourseMember]:
    return list(course.course_members.filter(role=UserRole.STUDENT).order_by("id"))


def get_default_attributes(course: Course) -> List[Attribute]:
    return list(
        course.attributes.exclude(value_type=AttributeValueType.TEAM_TEMPLATE_SLUG)
        .filter(options__isnull=False)
        .distinct()
        .order_by("id")
    )


def get_attribute_values(attribute: Attribute) -> Dict[int, int]:
    """
    Maps the option ids of an attribute to the integer values the algorithms expect.

    Number attributes keep their value if every option is an integer. All other attributes
    are numbered by option, which is enough because the algorithms only compare the values.
    """
    options = list(attribute.options.order_by("id"))
    if attribute.value_type == AttributeValueType.NUMBER:
        try:
            return {option.pk: int(option.value) for option in options}
        except ValueError:
            pass
    return {option.pk: index for index, option in enumerate(options)}


def build_payload(
    course: Course,
    students: List[CourseMember],
    parameters: TeamGenerationParameters,
) -> Dict[str, Any]:
    """
    Builds the request body for POST /api/generate/teams/ of the algorithms API.
    """
    if not students:
        raise TeamGenerationError(
            "The course has no students.",
            code=TeamGenerationErrorCode.NO_STUDENTS,
            status_code=400,
        )

    if parameters.attributes is not None:
        attributes = parameters.attributes
    elif parameters.criteria:
        attributes = get_criteria_attributes(parameters.criteria)
    else:
        attributes = get_default_attributes(course)
    attribute_values = {
        attribute.pk: get_attribute_values(attribute) for attribute in attributes
    }

    student_attributes: Dict[int, Dict[str, List[int]]] = defaultdict(
        lambda: defaultdict(list)
    )
    responses = AttributeResponse.objects.filter(
        course_member__in=students,
        attribute_option__attribute__in=attributes,
    ).select_related("attribute_option")
    for response in responses:
        option = response.attribute_option
        attribute_id: int = option.attribute_id  # type: ignore
        student_attributes[response.course_member_id][  # type: ignore
            str(attribute_id)
        ].append(attribute_values[attribute_id][option.pk])

    student_relationships: Dict[int, Dict[str, str]] = defaultdict(dict)
    relationships = Relationship.objects.filter(
        from_member__in=students, to_member__in=students
    )
    for relationship in relationships:
        from_id: int = relationship.from_member_id  # type: ignore
        to_id: int = relationship.to_member_id  # type: ignore
        if from_id != to_id:
            student_relationships[from_id][str(to_id)] = RELATIONSHIP_VALUES[
                RelationshipType(relationship.type)
            ]

    total_teams = parameters.total_teams or math.ceil(
        len(students) / parameters.max_team_size
    )

    project_preferences = None
    initial_teams: List[Dict[str, Any]] = []
    if _has_criterion(parameters, CRITERION_PROJECT_PREFERENCES):
        project_preferences = get_project_preferences(course, students)
        check_project_preferences(project_preferences, total_teams)
        initial_teams = build_project_teams(project_preferences, total_teams)  # type: ignore
    project_ids = {team["project_id"] for team in initial_teams}

    students_data = []
    for student in students:
        student_data: Dict[str, Any] = {
            "id": student.pk,
            "attributes": {
                attribute_id: sorted(values)
                for attribute_id, values in student_attributes[student.pk].items()
            },
            "relationships": student_relationships[student.pk],
        }
        if project_preferences is not None:
            # projects without a team are left out, the algorithms only know the teams' projects
            student_data["project_preferences"] = [
                project_id
                for project_id in project_preferences.preferences.get(student.pk, [])
                if project_id in project_ids
            ]
        name = " ".join(filter(None, [student.first_name, student.last_name]))
        if name:
            student_data["name"] = name
        students_data.append(student_data)

    return {
        "algorithm_options": build_algorithm_options(
            parameters,
            attribute_ids=list(attribute_values.keys()),
            relationships=dict(student_relationships),
            attribute_values=attribute_values,
            project_preferences=project_preferences,
        ),
        "students": students_data,
        "team_generation_options": {
            "initial_teams": initial_teams,
            "max_team_size": parameters.max_team_size,
            "min_team_size": parameters.min_team_size,
            "total_teams": total_teams,
        },
    }


def get_criteria_attributes(criteria: List[TeamFormationCriterion]) -> List[Attribute]:
    """
    The attributes used by the criteria, each once, in the order of the criteria.
    """
    attributes: Dict[int, Attribute] = {}
    for criterion in criteria:
        if criterion.attribute is not None:
            attributes.setdefault(criterion.attribute.pk, criterion.attribute)
    return list(attributes.values())


def _has_criterion(parameters: TeamGenerationParameters, criterion_type: str) -> bool:
    return any(c.type == criterion_type for c in parameters.criteria or [])


def _get_criterion(
    criteria: List[TeamFormationCriterion], criterion_type: str
) -> Optional[TeamFormationCriterion]:
    return next((c for c in criteria if c.type == criterion_type), None)


def check_project_preferences(
    project_preferences: Optional[ProjectPreferences], total_teams: int
):
    """
    Raises TeamGenerationError (400) if the criterion "project_preferences" cannot be used:
    the course has no projects, no student chose a project, or there are fewer project
    slots than teams.
    """
    if project_preferences is None:
        raise TeamGenerationError("This course has no projects.", 400)
    if not any(project_preferences.preferences.values()):
        raise TeamGenerationError(
            "No student of this course has chosen a project yet.", 400
        )
    if total_teams > project_preferences.num_team_slots:
        raise TeamGenerationError(
            f"The projects offer only {project_preferences.num_team_slots} team places, "
            f"but {total_teams} teams are formed. Choose a larger team size.",
            400,
        )


def build_project_teams(
    project_preferences: ProjectPreferences, total_teams: int
) -> List[Dict[str, Any]]:
    """
    The teams sent as initial_teams: each team works on a project. A project with
    several teams gets numbered team names ("Web app 1", "Web app 2").
    """
    projects = select_project_teams(project_preferences, total_teams)
    teams_per_project = {p.id: projects.count(p) for p in projects}
    numbers: Dict[int, int] = defaultdict(int)
    teams = []
    for index, project in enumerate(projects, start=1):
        numbers[project.id] += 1
        name = project.name
        if teams_per_project[project.id] > 1:
            name = f"{project.name} {numbers[project.id]}"
        teams.append(
            {"id": index, "name": name, "project_id": project.id, "requirements": []}
        )
    return teams


def count_relationships(relationships: Dict[int, Dict[str, str]]) -> Tuple[int, int]:
    """The highest number of friends and of enemies a single student named."""
    if not relationships:
        return 0, 0
    max_friends = max(
        list(relations.values()).count("friend") for relations in relationships.values()
    )
    max_enemies = max(
        list(relations.values()).count("enemy") for relations in relationships.values()
    )
    return max_friends, max_enemies


def count_effective_relationships(
    relationships: Dict[int, Dict[str, str]],
    friend_behaviour: str,
    enemy_behaviour: str,
) -> Tuple[int, int]:
    """
    Like count_relationships, but as the algorithm sees the relationships after applying
    the switches: with "invert", friends count as enemies and enemies as friends; with
    "ignore", they do not count.
    """
    max_friends = max_enemies = 0
    for relations in relationships.values():
        values = list(relations.values())
        friends, enemies = values.count("friend"), values.count("enemy")
        effective_friends = (
            friends if friend_behaviour == BEHAVIOUR_ENFORCE else 0
        ) + (enemies if enemy_behaviour == BEHAVIOUR_INVERT else 0)
        effective_enemies = (enemies if enemy_behaviour == BEHAVIOUR_ENFORCE else 0) + (
            friends if friend_behaviour == BEHAVIOUR_INVERT else 0
        )
        max_friends = max(max_friends, effective_friends)
        max_enemies = max(max_enemies, effective_enemies)
    return max_friends, max_enemies


def build_algorithm_options(
    parameters: TeamGenerationParameters,
    attribute_ids: List[int],
    relationships: Dict[int, Dict[str, str]],
    attribute_values: Optional[Dict[int, Dict[int, int]]] = None,
    project_preferences: Optional[ProjectPreferences] = None,
) -> Dict[str, Any]:
    if parameters.algorithm_type == "random":
        return {"algorithm_type": "random"}

    # every student has an entry in relationships, so check for actual relationships
    has_relationships = any(relationships.values())

    # weight, social and priority share these options. The priority algorithm uses them
    # for its starting team set, which it then improves according to its priorities.
    options: Dict[str, Any] = {
        "algorithm_type": parameters.algorithm_type,
        "max_project_preferences": MAX_PROJECT_PREFERENCES,
        "attributes_to_diversify": attribute_ids,
        "diversity_weight": 1 if attribute_ids else 0,
        "social_weight": 1 if has_relationships else 0,
    }
    if parameters.criteria:
        # only the attributes the teacher wants distributed are diversified,
        # clustered attributes are concentrated
        to_diversify = _criteria_attribute_ids(
            parameters.criteria, CRITERION_DISTRIBUTE
        )
        to_concentrate = _criteria_attribute_ids(parameters.criteria, CRITERION_CLUSTER)
        options["attributes_to_diversify"] = to_diversify
        options["attributes_to_concentrate"] = to_concentrate
        options["diversity_weight"] = 1 if to_diversify or to_concentrate else 0

        social = _get_criterion(parameters.criteria, CRITERION_SOCIAL)
        if social is not None:
            # the algorithms apply the switches to the relationships of all students,
            # so they also hold for the starting team set (social_weight)
            options["friend_behaviour"] = social.friend_behaviour
            options["enemy_behaviour"] = social.enemy_behaviour

        if project_preferences is not None:
            options["max_project_preferences"] = project_preferences.max_choices
            options["preference_weight"] = 1

    if parameters.algorithm_type == "priority":
        if parameters.priorities is not None:
            options["priorities"] = parameters.priorities
        elif parameters.criteria:
            options["priorities"] = build_criteria_priorities(
                parameters.criteria,
                attribute_values or {},
                relationships=relationships,
                project_preferences=project_preferences,
            )
        else:
            options["priorities"] = build_default_priorities(
                attribute_ids, relationships
            )
    return options


def _criteria_attribute_ids(
    criteria: List[TeamFormationCriterion], criterion_type: str
) -> List[int]:
    ids: List[int] = []
    for criterion in criteria:
        if (
            criterion.type == criterion_type
            and criterion.attribute is not None
            and criterion.attribute.pk not in ids
        ):
            ids.append(criterion.attribute.pk)
    return ids


def build_criteria_priorities(
    criteria: List[TeamFormationCriterion],
    attribute_values: Dict[int, Dict[int, int]],
    relationships: Optional[Dict[int, Dict[str, str]]] = None,
    project_preferences: Optional[ProjectPreferences] = None,
) -> List[Dict[str, Any]]:
    """
    Translates the criteria of the team formation settings into priorities of the
    priority algorithm. The order is kept: the first criterion is the most important.

    - distribute -> diversity priority with strategy "diversify"
    - cluster    -> diversity priority with strategy "concentrate"; max_num_choices is
                    the number of values a student can select for the attribute
    - tokenism   -> tokenization priority "min_of": a team has none or at least
                    min_count students with the value; the option is translated into
                    the integer value the algorithms get for it (see get_attribute_values)
    - project_preferences -> project preference priority "include": students get a
                    project that is high on their list
    - social     -> social preference priority: friends together, enemies apart, as the
                    algorithm sees them after applying friend_behaviour/enemy_behaviour.
                    If both are "ignore", there is nothing to optimise and no priority
                    is added.
    """
    priorities: List[Dict[str, Any]] = []
    for criterion in criteria:
        if criterion.type == CRITERION_PROJECT_PREFERENCES:
            if project_preferences is None:
                raise TeamGenerationError("This course has no projects.", 400)
            priorities.append(
                {
                    "priority_type": "project_preference",
                    "direction": "include",
                    "max_project_preferences": project_preferences.max_choices,
                }
            )
            continue
        if criterion.type == CRITERION_SOCIAL:
            if not any((relationships or {}).values()):
                raise TeamGenerationError(
                    "No student of this course has named friends or conflicts.", 400
                )
            if (
                criterion.friend_behaviour == BEHAVIOUR_IGNORE
                and criterion.enemy_behaviour == BEHAVIOUR_IGNORE
            ):
                continue
            max_num_friends, max_num_enemies = count_effective_relationships(
                relationships or {},
                criterion.friend_behaviour,
                criterion.enemy_behaviour,
            )
            priorities.append(
                {
                    "priority_type": "social_preference",
                    # at least 1, the satisfaction is normalized by these values
                    "max_num_friends": max(max_num_friends, 1),
                    "max_num_enemies": max(max_num_enemies, 1),
                }
            )
            continue

        if criterion.attribute is None:
            raise TeamGenerationError(
                f'The criterion "{criterion.type}" needs an attribute.', 400
            )
        attribute_id = criterion.attribute.pk
        if criterion.type == CRITERION_DISTRIBUTE:
            priorities.append(
                {
                    "priority_type": "diversity",
                    "attribute_id": attribute_id,
                    "strategy": "diversify",
                }
            )
        elif criterion.type == CRITERION_CLUSTER:
            priorities.append(
                {
                    "priority_type": "diversity",
                    "attribute_id": attribute_id,
                    "strategy": "concentrate",
                    "max_num_choices": max(criterion.attribute.max_selections, 1),
                }
            )
        elif criterion.type == CRITERION_TOKENISM:
            if criterion.option is None:
                raise TeamGenerationError(
                    "Tokenism protection needs the group (attribute value) to protect.",
                    400,
                )
            values = attribute_values.get(attribute_id) or get_attribute_values(
                criterion.attribute
            )
            priorities.append(
                {
                    "priority_type": "tokenization",
                    "attribute_id": attribute_id,
                    "strategy": "diversify",
                    "direction": "min_of",
                    "threshold": criterion.min_count,
                    "value": values[criterion.option.pk],
                }
            )
        else:
            raise TeamGenerationError(
                f"Unknown team formation criterion: {criterion.type}", 400
            )
    return priorities


def build_default_priorities(
    attribute_ids: List[int], relationships: Dict[int, Dict[str, str]]
) -> List[Dict[str, Any]]:
    """
    Default priorities of the priority algorithm, most important first:
    1. friends together, enemies apart (if there are relationships)
    2. diverse teams, one priority per attribute
    """
    priorities: List[Dict[str, Any]] = []
    if any(relationships.values()):
        max_num_friends, max_num_enemies = count_relationships(relationships)
        priorities.append(
            {
                "priority_type": "social_preference",
                # at least 1, the satisfaction is normalized by these values
                "max_num_friends": max(max_num_friends, 1),
                "max_num_enemies": max(max_num_enemies, 1),
            }
        )
    for attribute_id in attribute_ids:
        priorities.append(
            {
                "priority_type": "diversity",
                "attribute_id": attribute_id,
                "strategy": "diversify",
            }
        )
    return priorities


def request_teams(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Sends the payload to the algorithms API and returns the generated teams.
    """
    url = settings.TEAM_GENERATION_API_URL
    api_key = settings.TEAM_GENERATION_API_KEY
    if not url or not api_key:
        logger.error(
            "Set TEAM_GENERATION_API_URL and TEAM_GENERATION_API_KEY to generate teams."
        )
        raise TeamGenerationError(
            "Team generation is not configured.",
            code=TeamGenerationErrorCode.NOT_CONFIGURED,
            status_code=503,
        )

    timeout = settings.TEAM_GENERATION_API_TIMEOUT
    try:
        response = requests.post(
            url,
            json=payload,
            headers={"X-Api-Key": api_key},
            timeout=(TEAM_GENERATION_API_CONNECT_TIMEOUT, timeout),
        )
    except requests.Timeout:
        logger.error("%s did not answer within %s seconds.", url, timeout)
        raise TeamGenerationError(
            "Team generation took too long.",
            code=TeamGenerationErrorCode.TIMEOUT,
            status_code=504,
        )
    except requests.RequestException as e:
        logger.error("%s could not be reached: %s", url, e)
        raise TeamGenerationError(
            "Team generation is currently unavailable.",
            code=TeamGenerationErrorCode.UNAVAILABLE,
        )

    try:
        body = response.json()
    except ValueError:
        body = None

    if response.status_code == 400 and isinstance(body, dict):
        # the algorithms API rejected the students or options
        logger.warning("%s rejected the input.", url)
        raise TeamGenerationError(
            "Teams cannot be generated with these settings. "
            "Change the settings and try again.",
            code=TeamGenerationErrorCode.INVALID_INPUT,
            status_code=400,
        )
    if response.status_code != 200 or not isinstance(body, dict) or body.get("error"):
        # the body is not logged, it can contain student data
        if response.status_code in (400, 401):
            # the authentication of the algorithms API answers with plain text
            logger.error("%s rejected the TEAM_GENERATION_API_KEY.", url)
        else:
            logger.error("%s failed with status %s.", url, response.status_code)
        raise TeamGenerationError(
            "Team generation is currently unavailable.",
            code=TeamGenerationErrorCode.UNAVAILABLE,
        )

    try:
        teams = body["teams"]["teams"]
    except (KeyError, TypeError):
        teams = None
    if not is_list_of_teams(teams):
        logger.error("%s returned an unexpected response.", url)
        raise TeamGenerationError(
            "The generated teams are invalid.",
            code=TeamGenerationErrorCode.INVALID_RESULT,
        )
    return teams


def is_list_of_teams(teams: Any) -> TypeGuard[List[Dict[str, Any]]]:
    return isinstance(teams, list) and all(
        isinstance(team, dict)
        and isinstance(team.get("name") or "", str)
        and len(team.get("name") or "") <= MAX_TEAM_NAME_LENGTH
        and isinstance(team.get("students"), list)
        and all(
            isinstance(student, dict) and isinstance(student.get("id"), int)
            for student in team["students"]
        )
        for team in teams
    )


def validate_teams(
    teams: List[Dict[str, Any]],
    students: List[CourseMember],
    total_teams: int,
    min_team_size: int,
    max_team_size: int,
):
    """
    Checks that the result is a valid team set for the requested parameters:
    every student is in exactly one team, and the number and sizes of the teams match.
    """
    if len(teams) != total_teams:
        raise TeamGenerationError(
            f"Expected {total_teams} teams, but the API returned {len(teams)}.",
            code=TeamGenerationErrorCode.INVALID_RESULT,
        )

    assigned_ids = [student["id"] for team in teams for student in team["students"]]
    student_ids = {student.pk for student in students}
    duplicates = {i for i in assigned_ids if assigned_ids.count(i) > 1}
    unknown = set(assigned_ids) - student_ids
    missing = student_ids - set(assigned_ids)
    if duplicates or unknown or missing:
        raise TeamGenerationError(
            "The API returned an invalid team set "
            f"(duplicate: {sorted(duplicates)}, unknown: {sorted(unknown)}, unassigned: {sorted(missing)}).",
            code=TeamGenerationErrorCode.INVALID_RESULT,
        )

    for team in teams:
        size = len(team["students"])
        if not min_team_size <= size <= max_team_size:
            raise TeamGenerationError(
                f"Team {team.get('name') or team.get('id')} has {size} students, "
                f"expected {min_team_size} to {max_team_size}.",
                code=TeamGenerationErrorCode.INVALID_RESULT,
            )


@transaction.atomic
def save_team_set(
    course: Course,
    teams: List[Dict[str, Any]],
    students: List[CourseMember],
    parameters: TeamGenerationParameters,
) -> TeamSet:
    students_by_id = {student.pk: student for student in students}
    team_set = TeamSet.objects.create(
        course=course,
        name=f"Team Set {course.team_sets.count() + 1} ({parameters.algorithm_type})",
    )
    for index, team_data in enumerate(teams, start=1):
        team = Team.objects.create(
            slug=uuid.uuid4(),
            name=team_data.get("name") or f"Team {index}",
            max_people=parameters.max_team_size,
            min_people=parameters.min_team_size,
            team_set=team_set,
        )
        team.members.add(
            *[students_by_id[student["id"]] for student in team_data["students"]]
        )
    return team_set
