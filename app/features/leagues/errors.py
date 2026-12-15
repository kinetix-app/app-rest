"""League use-case errors."""


class LeagueNotFound(Exception):
    pass


class LeagueForbidden(Exception):
    pass


class LeagueCreatorRequired(LeagueForbidden):
    """Only the league creator may change competition settings."""


class LegacyLeagueUnavailable(Exception):
    """Legacy rows require an explicit calendar migration."""


class LeagueRoleChangeForbidden(Exception):
    """A protected role cannot be changed."""


class InvitationNotFound(Exception):
    pass


class InvitationExpired(Exception):
    pass


class LastLeagueAdmin(Exception):
    """Leaving would leave the league without an administrator."""
