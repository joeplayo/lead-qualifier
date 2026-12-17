from getpass import getpass

from sqlalchemy import delete, select, update

from app.db import SessionLocal
from app.models import AuthSession, PasswordResetToken, User, utcnow
from app.security import hash_password


def main():
    login = input("Account email or username: ").strip().lower()
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == login))
        if user is None:
            raise SystemExit("Account not found. No changes made.")
        if not user.is_active:
            raise SystemExit("This account is disabled. No changes made.")
        password = getpass("New password (10 or more characters): ")
        if len(password) < 10:
            raise SystemExit("Password is too short. No changes made.")
        if password != getpass("Confirm password: "):
            raise SystemExit("Passwords did not match. No changes made.")
        user.password_hash = hash_password(password)
        db.execute(delete(AuthSession).where(AuthSession.user_id == user.id))
        db.execute(update(PasswordResetToken).where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at.is_(None),
        ).values(used_at=utcnow()))
        db.commit()
        print(f"Password reset for {login}. Existing sessions have been signed out.")


if __name__ == "__main__":
    main()
