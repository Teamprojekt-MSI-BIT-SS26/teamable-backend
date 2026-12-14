from cryptography.fernet import Fernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import models

from accounts.models import MyUser
from app.models.base_models import BaseModel
from app.models.organization import Organization


def _fernet() -> Fernet:
    if not settings.MOODLE_TOKEN_KEY:
        raise ImproperlyConfigured(
            "MOODLE_TOKEN_KEY must be set to store Moodle tokens."
        )
    return Fernet(settings.MOODLE_TOKEN_KEY)


class MoodleToken(BaseModel):
    """
    Web service token a lecturer created in Moodle (Preferences > Security keys).
    Stored encrypted, the key (MOODLE_TOKEN_KEY) is not in the database.
    """

    user = models.ForeignKey(
        MyUser, on_delete=models.CASCADE, related_name="moodle_tokens"
    )
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="moodle_tokens"
    )
    encrypted_token = models.TextField()
    # Moodle user the token belongs to, checked against the LTI launch
    moodle_user_id = models.CharField(max_length=50)

    class Meta(BaseModel.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["user", "organization"], name="unique_moodle_token_per_user"
            ),
        ]

    @property
    def token(self) -> str:
        return _fernet().decrypt(self.encrypted_token.encode()).decode()

    @token.setter
    def token(self, value: str) -> None:
        self.encrypted_token = _fernet().encrypt(value.encode()).decode()
