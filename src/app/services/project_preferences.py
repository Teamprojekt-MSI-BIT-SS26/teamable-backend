"""
Projects and project preferences of a course, for the team formation criterion
"project_preferences".

The backend has no project model of its own yet; how the data will be collected is decided
in Spike 5. Until then, the models of the original Teamable design are used:

- A TeamSetTemplate is a set of projects, each of its TeamTemplates is a project.
  number_of_teams says how many teams can work on the project.
- The project preferences are an attribute of the course with value_type TeamTemplateSlug
  that points to the TeamSetTemplate (team_set_template). Each option is a project:
  value = slug of the TeamTemplate, label = name of the project.
  max_selections is the number of projects a student can choose.
- The order of a student's responses is their ranking: the first response (lowest id)
  is the first choice.
"""

from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, List, Optional

from app.models.attribute import Attribute, AttributeResponse, AttributeValueType
from app.models.course import Course
from app.models.course_member import CourseMember


@dataclass
class Project:
    # id of the TeamTemplate, sent to the algorithms as project_id
    id: int
    name: str
    # how many teams can work on the project
    number_of_teams: int


@dataclass
class ProjectPreferences:
    attribute: Attribute
    projects: List[Project]
    # course member id -> project ids, first choice first
    preferences: Dict[int, List[int]]

    @property
    def max_choices(self) -> int:
        return max(self.attribute.max_selections, 1)

    @property
    def num_team_slots(self) -> int:
        """How many teams can get a project in total."""
        return sum(project.number_of_teams for project in self.projects)

    def demand(self) -> Dict[int, int]:
        """
        How much the students want each project, scored like the algorithm does:
        a first choice counts max_choices points, a second choice one point less, ...
        """
        points = {project.id: 0 for project in self.projects}
        for project_ids in self.preferences.values():
            for rank, project_id in enumerate(project_ids):
                points[project_id] += self.max_choices - rank
        return points


def get_project_preference_attribute(course: Course) -> Optional[Attribute]:
    return (
        course.attributes.filter(
            value_type=AttributeValueType.TEAM_TEMPLATE_SLUG,
            team_set_template__isnull=False,
        )
        .order_by("id")
        .first()
    )


def get_project_preferences(
    course: Course, students: List[CourseMember]
) -> Optional[ProjectPreferences]:
    """
    The projects of the course and the preferences of the students,
    or None if the course has no projects.
    """
    attribute = get_project_preference_attribute(course)
    if attribute is None or attribute.team_set_template is None:
        return None

    options_by_value = {option.value: option for option in attribute.options.all()}
    projects: List[Project] = []
    project_ids_by_value: Dict[str, int] = {}
    for team_template in attribute.team_set_template.teams.order_by("id"):
        value = str(team_template.slug)
        option = options_by_value.get(value)
        name = (option.label if option else "") or team_template.description
        projects.append(
            Project(
                id=team_template.pk,
                name=name or f"Project {team_template.pk}",
                number_of_teams=max(team_template.number_of_teams, 0),
            )
        )
        project_ids_by_value[value] = team_template.pk
    if not projects:
        return None

    max_choices = max(attribute.max_selections, 1)
    preferences: Dict[int, List[int]] = defaultdict(list)
    responses = (
        AttributeResponse.objects.filter(
            course_member__in=students, attribute_option__attribute=attribute
        )
        .select_related("attribute_option")
        .order_by("id")
    )
    for response in responses:
        project_id = project_ids_by_value.get(response.attribute_option.value)
        choices = preferences[response.course_member_id]  # type: ignore
        if (
            project_id is not None
            and project_id not in choices
            and len(choices) < max_choices
        ):
            choices.append(project_id)

    return ProjectPreferences(
        attribute=attribute, projects=projects, preferences=dict(preferences)
    )


def select_project_teams(
    project_preferences: ProjectPreferences, total_teams: int
) -> List[Project]:
    """
    Decides which project each team works on; returns one project per team.

    If the projects offer more team slots than there are teams, the slots go to the
    projects the students want most: each further team of a project counts only half,
    a third, ... of the project's demand (as in the D'Hondt method), so a popular
    project can get several teams. The caller makes sure there are enough slots.
    """
    if total_teams > project_preferences.num_team_slots:
        raise ValueError("There are more teams than project slots.")

    demand = project_preferences.demand()
    order = {
        project.id: index for index, project in enumerate(project_preferences.projects)
    }
    slots = [
        (demand[project.id] / (slot + 1), order[project.id], slot, project)
        for project in project_preferences.projects
        for slot in range(project.number_of_teams)
    ]
    slots.sort(key=lambda s: (-s[0], s[1], s[2]))
    selected = [project for _, _, _, project in slots[:total_teams]]
    # list the teams in the order of the projects, so teams of a project are together
    return sorted(selected, key=lambda project: order[project.id])
