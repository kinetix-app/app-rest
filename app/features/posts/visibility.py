"""Shared post visibility queries."""

import sqlalchemy as sa

from app.features.accounts.models import User
from app.features.leagues.membership import active_membership
from app.features.leagues.models import league_member
from app.features.posts.models import PostVisibility, post
from app.features.social.service import friend_ids_query

users = User.__table__


def active_league_ids(user_id: int) -> sa.Select:
    return sa.select(league_member.c.league_id).where(
        league_member.c.user_id == user_id,
        active_membership(),
    )


def visible_posts(user_id: int) -> sa.Select:
    """Own posts of any visibility, plus active authors' PUBLIC posts, FRIENDS posts for
    accepted friends, and LEAGUE posts for active members of the target league."""
    return (
        sa.select(post)
        .select_from(post.join(users, users.c.id == post.c.user_id))
        .where(
            sa.or_(
                post.c.user_id == user_id,
                sa.and_(
                    users.c.status == "active",
                    sa.or_(
                        post.c.visibility == PostVisibility.PUBLIC,
                        sa.and_(
                            post.c.visibility == PostVisibility.FRIENDS,
                            post.c.user_id.in_(friend_ids_query(user_id)),
                        ),
                        sa.and_(
                            post.c.visibility == PostVisibility.LEAGUE,
                            post.c.league_id.is_not(None),
                            post.c.league_id.in_(active_league_ids(user_id)),
                        ),
                    ),
                ),
            )
        )
    )
