"""
Tests of the lock that lets only one task of a kind run per course at a time, e.g. one
team generation, no matter from which tab, device or lecturer the request comes.
"""

from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from app.models import Course, CourseLock
from app.services import course_lock as course_lock_module
from app.services.course_lock import CourseLocked, course_lock
from app.tests.data import create_test_data

EXPIRES_AFTER = timedelta(minutes=5)
TASK = "generate_teams"


class TestCourseLock(TestCase):
    def setUp(self):
        self.course = create_test_data().course
        self.other_course = Course.objects.create(
            name="Other course", organization=self.course.organization
        )

    def lock(self, course=None, task=TASK):
        return course_lock(course or self.course, task, EXPIRES_AFTER)

    def expire_all_locks(self):
        CourseLock.objects.update(
            acquired_at=timezone.now() - EXPIRES_AFTER - timedelta(seconds=1)
        )

    def test_a_second_task_of_the_same_kind_is_refused_while_the_first_runs(self):
        with self.lock():
            with self.assertRaises(CourseLocked):
                with self.lock():
                    self.fail("the second task must not run")

    def test_the_lock_is_released_at_the_end_also_after_an_error(self):
        with self.lock():
            pass
        with self.assertRaises(ValueError):
            with self.lock():
                raise ValueError("the task failed")

        with self.lock():
            pass
        self.assertFalse(CourseLock.objects.exists())

    def test_other_courses_and_other_tasks_are_not_locked(self):
        with self.lock():
            with self.lock(course=self.other_course):
                pass
            with self.lock(task="export_teams"):
                pass

    def test_an_expired_lock_is_taken_over(self):
        # e.g. the worker that held it was killed and could not release it
        CourseLock.objects.create(
            course=self.course, task=TASK, acquired_at=timezone.now()
        )
        self.expire_all_locks()

        with self.lock():
            self.assertEqual(CourseLock.objects.count(), 1)
        self.assertFalse(CourseLock.objects.exists())

    def test_a_holder_whose_lock_was_taken_over_does_not_release_the_new_lock(self):
        with ExitStack() as first:
            first.enter_context(self.lock())
            self.expire_all_locks()
            with self.lock():
                first.close()

                with self.assertRaises(CourseLocked):
                    with self.lock():
                        self.fail("the lock of the second holder must still hold")
        self.assertFalse(CourseLock.objects.exists())

    def test_a_lock_released_while_acquiring_it_is_acquired(self):
        # the holder releases its lock between the failed insert and the take-over
        take_over = course_lock_module._take_over_expired_lock

        def release_first(*args, **kwargs):
            CourseLock.objects.all().delete()
            return take_over(*args, **kwargs)

        CourseLock.objects.create(
            course=self.course, task=TASK, acquired_at=timezone.now()
        )
        with patch.object(
            course_lock_module, "_take_over_expired_lock", side_effect=release_first
        ):
            with self.lock():
                self.assertEqual(CourseLock.objects.count(), 1)

    def test_a_failed_release_does_not_hide_the_error_of_the_task(self):
        with patch.object(
            course_lock_module,
            "release_course_lock",
            side_effect=DatabaseError("connection lost"),
        ):
            with self.assertLogs("app.services.course_lock", "ERROR"):
                with self.assertRaises(ValueError):
                    with self.lock():
                        raise ValueError("the task failed")
