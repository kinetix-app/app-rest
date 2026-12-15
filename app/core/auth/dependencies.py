from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBearer

from app.core.auth.basic import verify_basic
from app.core.auth.types import AuthenticationUnavailable, InvalidCredentials, VerifiedIdentity
from app.db.session import DatabaseSession
from app.features.accounts.models import User
from app.features.accounts.service import AccountDenied, resolve_user

bearer = HTTPBearer(
    auto_error=False, scheme_name="Authentication", description="Clerk session token"
)


async def get_verified_identity(request: Request) -> VerifiedIdentity:
    if request.app.state.settings.auth_mode == "basic":
        try:
            return verify_basic(
                request.headers.get("Authorization", ""), request.app.state.settings
            )
        except InvalidCredentials:
            raise HTTPException(
                401, "Invalid development credentials", headers={"WWW-Authenticate": "Basic"}
            ) from None
    credentials = await bearer(request)
    if credentials is None:
        raise HTTPException(
            401, "Bearer session token required", headers={"WWW-Authenticate": "Bearer"}
        )
    try:
        return await request.app.state.clerk_verifier.verify(credentials.credentials)
    except InvalidCredentials:
        raise HTTPException(
            401, "Invalid or expired session token", headers={"WWW-Authenticate": "Bearer"}
        ) from None
    except AuthenticationUnavailable:
        raise HTTPException(
            503, "Authentication temporarily unavailable", headers={"Retry-After": "30"}
        ) from None


VerifiedSession = Annotated[VerifiedIdentity, Depends(get_verified_identity)]


async def verify_authorization(state, authorization: str) -> VerifiedIdentity:
    """Verify an Authorization header value outside an HTTP request, such as the first
    message of a WebSocket. Raises InvalidCredentials or AuthenticationUnavailable."""
    if state.settings.auth_mode == "basic":
        return verify_basic(authorization, state.settings)
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise InvalidCredentials
    return await state.clerk_verifier.verify(token.strip())


async def get_current_user(identity: VerifiedSession, session: DatabaseSession) -> User:
    try:
        return await resolve_user(session, identity)
    except AccountDenied:
        raise HTTPException(403, "Account access denied") from None


CurrentUser = Annotated[User, Depends(get_current_user)]
