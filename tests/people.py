"""People who already have a password, for tests about something else."""

import uuid

from purser.admin import service
from purser.db import get_sessionmaker


def add_person(email: str, password: str, role: str = "member") -> uuid.UUID:
    """A user who has chosen ``password``, as if they had used their one-time
    code already (#1556: ``POST /users`` takes no password). Written straight
    to the test database, so it leaves no code, no sign-in and no audit row
    but ``user.create``. Returns the user's id."""
    with get_sessionmaker()() as session:
        user = service.create_user(
            session, email=email, password=password, role=role, actor_token_id=None
        )
        session.commit()
        return user.id
