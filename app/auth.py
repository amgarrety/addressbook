import os
import secrets
import time

import bcrypt

from .db import DATA_DIR, get_db


def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()


ROLES = ("admin", "user")


def has_password(u) -> bool:
    """Accounts can be created without a password; the person sets one when they first sign in."""
    return bool(u["password_hash"])


def check_password(pw: str, hashed: str) -> bool:
    if not hashed:
        return False
    try:
        return bcrypt.checkpw(pw.encode(), hashed.encode())
    except ValueError:
        return False


def get_secret(name: str, env_var: str) -> str:
    """Use the env var if set; otherwise generate once and persist in the data dir."""
    if os.environ.get(env_var):
        return os.environ[env_var]
    path = os.path.join(DATA_DIR, name)
    if os.path.exists(path):
        with open(path) as f:
            return f.read().strip()
    value = secrets.token_urlsafe(32)
    with open(path, "w") as f:
        f.write(value)
    os.chmod(path, 0o600)
    return value


def ensure_initial_user():
    user = os.environ.get("INITIAL_USERNAME")
    pw = os.environ.get("INITIAL_PASSWORD")
    with get_db() as db:
        if db.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            return
        if user and pw:
            db.execute("INSERT INTO users(username, password_hash, role) VALUES (?, ?, 'admin')",
                       (user.strip().lower(), hash_password(pw)))


class LoginThrottle:
    """In-memory lockout: MAX_FAILS failures within WINDOW seconds locks that IP for WINDOW."""
    MAX_FAILS = 5
    WINDOW = 15 * 60

    def __init__(self):
        self.fails: dict[str, list[float]] = {}

    def _recent(self, ip):
        now = time.time()
        self.fails[ip] = [t for t in self.fails.get(ip, []) if now - t < self.WINDOW]
        return self.fails[ip]

    def locked(self, ip) -> bool:
        return len(self._recent(ip)) >= self.MAX_FAILS

    def fail(self, ip):
        self._recent(ip).append(time.time())

    def clear(self, ip):
        self.fails.pop(ip, None)


throttle = LoginThrottle()
