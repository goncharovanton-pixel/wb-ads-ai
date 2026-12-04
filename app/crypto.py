"""Шифрование токенов WB перед записью в БД."""
from cryptography.fernet import Fernet

from .config import settings


def _fernet() -> Fernet:
    if not settings.secret_key:
        raise RuntimeError("Не задан SECRET_KEY: без него токены WB хранить нельзя")
    return Fernet(settings.secret_key.encode())


def encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode()


def decrypt(token: str) -> str:
    return _fernet().decrypt(token.encode()).decode()
