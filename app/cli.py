"""Usage: python -m app.cli adduser <name> | passwd <name> | deluser <name> | streets <ST> [<ST> ...]"""
import getpass
import sys

from .auth import hash_password
from .db import get_db, init_db


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "streets":
        from .streets import load_state
        init_db()
        for st in sys.argv[2:]:
            print(load_state(st, progress=print))
        return
    if len(sys.argv) != 3 or sys.argv[1] not in ("adduser", "passwd", "deluser"):
        sys.exit(__doc__)
    cmd, name = sys.argv[1], sys.argv[2].strip().lower()
    init_db()
    with get_db() as db:
        if cmd == "deluser":
            db.execute("DELETE FROM users WHERE username = ?", (name,))
            print(f"Removed {name}")
            return
        pw = getpass.getpass("Password: ")
        if len(pw) < 10 or pw != getpass.getpass("Again: "):
            sys.exit("Passwords must match and be at least 10 characters.")
        db.execute("INSERT INTO users(username, password_hash) VALUES (?, ?) "
                   "ON CONFLICT(username) DO UPDATE SET password_hash = excluded.password_hash",
                   (name, hash_password(pw)))
        print(f"Saved {name}")


if __name__ == "__main__":
    main()
