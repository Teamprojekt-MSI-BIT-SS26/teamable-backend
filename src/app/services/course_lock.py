"""
Lets only one task of a kind run per course at a time, across all workers, tabs and
users. The lock is a row in the database (CourseLock), unique per course and task.

    with course_lock(course, "generate_teams", expires_after=timedelta(minutes=3)):
        ...  # raises CourseLocked if the task is already running for the course

expires_after must be longer than the task can take. If a holder never releases its
lock, e.g. because its worker was killed, the next caller takes it over after that time.
"""

import logging
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Iterator

from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone

from app.models.course import Course
from app.models.course_lock import CourseLock

logger = logging.getLogger(__name__)


class CourseLocked(Exception):
    """The task is already running for the course."""


@contextmanager
def course_lock(course: Course, task: str, expires_after: timedelta) -> Iterator[None]:
    holder = acquire_course_lock(course, task, expires_after)
    try:
        yield
    finally:
        try:
            release_course_lock(course, task, holder)
        except DatabaseError:
            # keeps the error of the task, if any. The lock expires after expires_after
            logger.exception(
                "Could not release the lock %s of course %s.", task, course.pk
            )


def acquire_course_lock(
    course: Course, task: str, expires_after: timedelta
) -> uuid.UUID:
    """
    Returns the id of the new holder, raises CourseLocked if the lock is held and not
    expired. Each step is atomic in the database: of two callers at the same time,
    only one gets the lock.
    """
    holder = uuid.uuid4()
    now = timezone.now()
    # a second time if the lock was released between the two steps
    for _ in range(2):
        if _insert_lock(course, task, holder, now) or _take_over_expired_lock(
            course, task, holder, now, expires_after
        ):
            return holder
        if CourseLock.objects.filter(course=course, task=task).exists():
            break
    raise CourseLocked(f"{task} is already running for course {course.pk}.")


def release_course_lock(course: Course, task: str, holder: uuid.UUID) -> None:
    # a lock that expired and was taken over belongs to the new holder
    CourseLock.objects.filter(course=course, task=task, holder=holder).delete()


def _insert_lock(course: Course, task: str, holder: uuid.UUID, now: datetime) -> bool:
    try:
        # savepoint, so that a failed insert does not break an outer transaction
        with transaction.atomic():
            CourseLock.objects.create(
                course=course, task=task, acquired_at=now, holder=holder
            )
        return True
    except IntegrityError:
        return False


def _take_over_expired_lock(
    course: Course,
    task: str,
    holder: uuid.UUID,
    now: datetime,
    expires_after: timedelta,
) -> bool:
    # the condition and the update are one statement, so only one caller takes it over
    return bool(
        CourseLock.objects.filter(
            course=course, task=task, acquired_at__lt=now - expires_after
        ).update(acquired_at=now, holder=holder)
    )
