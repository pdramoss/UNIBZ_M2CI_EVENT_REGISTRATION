import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Depends, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from common.database import make_get_db
from common.messaging import Outbox, retry_lookup
from common.messages import APIMessageError
from common.security import hash_session_token
from common.models.Administrator import Administrator
from common.models.Client import Client

_bearer_auth = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class ServiceContext:
    """One service's injected configuration and route dependencies.

    Every ``Depends`` in a service's routes resolves through this object, so two
    services built in the same interpreter never share a connection factory or a
    session table.
    """

    database_path: str
    session_table: str
    outbox: Outbox
    get_db: Callable[[], Iterator[sqlite3.Connection]]
    require_authenticated_session: Callable[..., sqlite3.Row]
    require_administrator: Callable[..., Administrator]
    require_client: Callable[..., Client]


def make_service_context(
    database_path: str,
    session_table: str = "auth_sessions",
    outbox: Outbox | None = None,
) -> ServiceContext:
    get_db = make_get_db(database_path)

    # The table name is a literal chosen by build_service, never request data.
    # accounts reads the sessions it owns and can still join users; the other two
    # read a replica, where there is no users table to join and the personal
    # fields were deliberately never replicated.
    is_replica = session_table != "auth_sessions"

    if is_replica:
        session_query = f"""
            SELECT
                token_hash,
                user_id,
                role,
                username,
                '' AS name,
                '' AS email,
                0 AS age,
                username AS account_username,
                role AS account_role,
                expires_at,
                revoked
            FROM {session_table}
            WHERE token_hash = ?
        """
    else:
        session_query = """
            SELECT
                sessions.token_hash,
                sessions.user_id,
                sessions.role,
                sessions.username,
                users.name,
                users.email,
                users.age,
                users.username AS account_username,
                users.role AS account_role,
                sessions.expires_at,
                0 AS revoked
            FROM auth_sessions AS sessions
            LEFT JOIN users ON users.id = sessions.user_id
            WHERE sessions.token_hash = ?
        """

    def require_authenticated_session(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_auth),
        connection: sqlite3.Connection = Depends(get_db),
    ) -> sqlite3.Row:
        if credentials is None:
            raise APIMessageError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                key="bearer_token_required",
                headers={"WWW-Authenticate": "Bearer"},
            )

        now = datetime.now(timezone.utc).isoformat()
        token_hash = hash_session_token(credentials.credentials)

        def lookup() -> sqlite3.Row | None:
            return connection.execute(session_query, (token_hash,)).fetchone()

        session = lookup()
        if session is None and is_replica:
            # The session exists, but its message may still be in flight. Only an
            # absent row waits: a revoked or expired one is already an answer.
            session = retry_lookup(lookup)

        if (
            session is None
            or session["revoked"]
            or session["expires_at"] <= now
            or (
                session["user_id"] is not None
                and session["account_role"] != session["role"]
            )
        ):
            raise APIMessageError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                key="bearer_token_invalid",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return session

    def require_administrator(
        session: sqlite3.Row = Depends(require_authenticated_session),
    ) -> Administrator:
        if session["role"] != "administrator":
            raise APIMessageError(
                status_code=status.HTTP_403_FORBIDDEN,
                key="insufficient_permissions",
            )

        # The bootstrap administrator has no users row: its session carries a
        # NULL user_id and every reader must tolerate the synthetic id 0.
        if session["user_id"] is None:
            return Administrator(
                id=0,
                name=session["username"],
                password="",
                email="",
                age=0,
                username=session["username"],
            )

        return Administrator(
            id=session["user_id"],
            name=session["name"],
            password="",
            email=session["email"],
            age=session["age"],
            username=session["account_username"],
        )

    def require_client(
        session: sqlite3.Row = Depends(require_authenticated_session),
    ) -> Client:
        if session["role"] != "client":
            raise APIMessageError(
                status_code=status.HTTP_403_FORBIDDEN,
                key="insufficient_permissions",
            )

        return Client(
            id=session["user_id"],
            name=session["name"],
            password="",
            email=session["email"],
            age=session["age"],
            username=session["account_username"],
        )

    return ServiceContext(
        database_path=database_path,
        session_table=session_table,
        outbox=outbox if outbox is not None else Outbox(),
        get_db=get_db,
        require_authenticated_session=require_authenticated_session,
        require_administrator=require_administrator,
        require_client=require_client,
    )
