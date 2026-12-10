"""Пользователи и роли.

Роли: owner — руководитель (видит всё: себестоимость, прибыль, финансовые отчёты, настройки);
manager — менеджер (реклама, продажи, остатки, лента, чат; без денег компании и без настроек).
Вход: логин и пароль, сервер выдаёт подписанный токен на 7 дней. Пароль ADMIN_TOKEN с логином
admin — аварийный вход руководителя, чтобы завести первых пользователей.
"""
import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from typing import Optional

from .config import settings

ROLES = {"owner": "Руководитель", "manager": "Менеджер"}
TOKEN_TTL = 7 * 24 * 3600


@dataclass
class Principal:
    user_id: Optional[int]  # None — аварийный вход admin
    login: str
    role: str
    account_id: int = 1
    version: int = 0  # версия сессий пользователя: при «выйти везде» растёт, старые токены не принимаются

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return "pbkdf2$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def check_password(password: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), 200_000)
        return hmac.compare_digest(got, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


def _sign(data: bytes) -> str:
    # отдельный ключ подписи, выведенный из SECRET_KEY: тот же ключ не используется и для шифрования токенов WB
    key = hashlib.sha256(b"wbads-session-v1:" + settings.secret_key.encode()).digest()
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def make_token(p: Principal, now: Optional[float] = None) -> str:
    body = json.dumps({"u": p.user_id, "l": p.login, "r": p.role, "a": p.account_id, "v": p.version,
                       "e": int((now or time.time()) + TOKEN_TTL)}).encode()
    data = base64.urlsafe_b64encode(body).decode()
    return data + "." + _sign(data.encode())


def read_token(token: str, now: Optional[float] = None) -> Optional[Principal]:
    try:
        data, sig = token.split(".")
        if not hmac.compare_digest(sig, _sign(data.encode())):
            return None
        body = json.loads(base64.urlsafe_b64decode(data.encode()))
        if body["e"] < (now or time.time()) or body["r"] not in ROLES:
            return None
        return Principal(body["u"], body["l"], body["r"], body.get("a", 1), body.get("v", 0))
    except (ValueError, KeyError, TypeError):
        return None


# защита от подбора пароля: после FAIL_LIMIT неудач за FAIL_WINDOW с по адресу или логину — пауза FAIL_WINDOW
FAIL_LIMIT, FAIL_WINDOW = 5, 15 * 60
_fails: dict[str, list[float]] = {}


def login_blocked(*keys: str) -> int:
    t = time.time()
    left = 0
    for k in keys:
        recent = [x for x in _fails.get(k, []) if x > t - FAIL_WINDOW]
        _fails[k] = recent
        if len(recent) >= FAIL_LIMIT:
            left = max(left, int(recent[0] + FAIL_WINDOW - t))
    return left


def login_failed(*keys: str):
    t = time.time()
    for k in keys:
        _fails.setdefault(k, []).append(t)


def login_ok(*keys: str):
    for k in keys:
        _fails.pop(k, None)
