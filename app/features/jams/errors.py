"""Expected Jam use-case failures, independent of HTTP transport."""


class JamError(Exception):
    """Base class for expected Jam failures."""


class JamNotFound(JamError):
    """Missing Jam, or one the account does not participate in."""


class JamLinkNotFound(JamError):
    """The link token does not belong to any Jam."""


class JamClosed(JamError):
    """The Jam was ended or has expired, so its links no longer work."""


class JamNotFriends(JamError):
    """Only the creator's friends may join a Jam."""


class JamActionForbidden(JamError):
    """Only the creator may share links to or end a Jam."""


class JamRoutineUnavailable(JamError):
    """The routine is not one of the caller's routines with at least one exercise."""


class JamWorkoutUnavailable(JamError):
    """The creator deleted the routine the Jam was based on."""
