import uuid

from django.db import models

from app.models.base_models import BaseModel
from app.models.course import Course


class CourseLock(BaseModel):
    """
    Marks a task that is running for a course, e.g. a team generation, so that it does
    not run twice at the same time. Use app.services.course_lock, not this model.

    task names the kind of task. One course can hold locks for different tasks at once.
    """

    course = models.ForeignKey(
        Course, on_delete=models.CASCADE, related_name="course_locks"
    )
    task = models.CharField(max_length=100)
    acquired_at = models.DateTimeField()
    # set anew by each holder, so that only the current holder can release the lock
    holder = models.UUIDField(default=uuid.uuid4)

    class Meta(BaseModel.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["course", "task"], name="unique_course_lock_per_task"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.task} ({self.course})"
