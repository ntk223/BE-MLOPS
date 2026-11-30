"""Explicit development principals for existing endpoint tests."""

from uuid import uuid4

from sqlalchemy import text

from learnguard_backend.db.session import create_session_factory
from learnguard_backend.settings import BackendSettings


def dev_settings(**kwargs):
    return BackendSettings(
        auth_required=False, dev_user_id=1, dev_user_email="dev@example.test",
        dev_user_role="admin", **kwargs,
    )


def demo_settings(test_class, database_url, **kwargs):
    """Provision an isolated principal for a demo PostgreSQL test class."""
    factory = create_session_factory(database_url)
    email = f"test-{uuid4().hex}@example.test"
    with factory.begin() as session:
        user_id = session.execute(
            text(
                "INSERT INTO users (email, full_name, role, password_hash) "
                "VALUES (:email, 'Demo Test', 'admin', '!') RETURNING user_id"
            ),
            {"email": email},
        ).scalar_one()

    def clean_up():
        with factory.begin() as session:
            session.execute(text("DELETE FROM audit_logs WHERE user_id = :id"), {"id": user_id})
            session.execute(text("DELETE FROM users WHERE user_id = :id"), {"id": user_id})
        factory.kw["bind"].dispose()

    test_class.addClassCleanup(clean_up)
    return BackendSettings(
        database_url=database_url, auth_required=False, dev_user_id=user_id,
        dev_user_email=email, dev_user_role="admin", **kwargs,
    )
