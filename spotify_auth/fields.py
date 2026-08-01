import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import models


def token_cipher():
    secret = getattr(settings, "TOKEN_ENCRYPTION_KEY", settings.SECRET_KEY)
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    return Fernet(key)


class EncryptedTextField(models.TextField):
    """Encrypt a token before storage and decrypt it when loaded."""

    def from_db_value(self, value, expression, connection):
        if not value:
            return value
        if not value.startswith("gAAAA"):
            return value
        try:
            return token_cipher().decrypt(value.encode()).decode()
        except InvalidToken as exc:
            raise ImproperlyConfigured("TOKEN_ENCRYPTION_KEY cannot decrypt stored Spotify tokens.") from exc

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        if not value or value.startswith("gAAAA"):
            return value
        return token_cipher().encrypt(value.encode()).decode()
