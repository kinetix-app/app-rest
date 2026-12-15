"""Expected post use-case failures, independent of HTTP transport."""


class PostError(Exception):
    """Base class for expected post failures."""


class PostNotFound(PostError):
    """Missing post, or a post the account is not allowed to see."""


class CommentNotFound(PostError):
    """Missing comment on a visible post."""


class PostActionForbidden(PostError):
    """The account can see the resource but may not change it."""


class JamMismatch(PostError):
    """The shared workout was not done in the given Jam."""


class JamPostNotPublic(PostError):
    """Posts that show a workout was done together in a Jam are always public."""


class EmptyPost(PostError):
    """A post without a workout, caption or photo."""


class WorkoutUnavailable(PostError):
    """The workout is missing, unfinished or owned by another account."""


class WorkoutAlreadyShared(PostError):
    """The completed workout already has a post."""


class LeagueUnavailable(PostError):
    """The league is missing or the account is not an active member."""


class LeagueResultUnavailable(PostError):
    """The saved league result is missing or not eligible to be shared by this account."""


class LeagueResultAlreadyShared(PostError):
    """This account has already shared the selected league result."""


class InvalidPostTarget(PostError):
    """Incompatible post target, type or visibility combination."""


class MediaMissing(PostError):
    """The requested post image does not exist."""


class MediaStorageUnavailable(PostError):
    """Post image storage is not configured or failed."""
