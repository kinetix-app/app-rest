"""Membership filters for access, round participation and credit."""

import sqlalchemy as sa

from app.features.leagues.models import league_member, league_membership_absence

absence = league_membership_absence


def _absence_for(league_id, user_id):
    return (
        sa.select(1)
        .where(absence.c.league_id == league_id, absence.c.user_id == user_id)
        .correlate_except(absence)
    )


def active_membership():
    return (
        ~_absence_for(league_member.c.league_id, league_member.c.user_id)
        .where(absence.c.rejoined_at.is_(None))
        .exists()
    )


def participated_in_round(start, end):
    return sa.and_(
        league_member.c.joined_at < end,
        ~_absence_for(league_member.c.league_id, league_member.c.user_id)
        .where(
            absence.c.left_at <= start,
            sa.or_(absence.c.rejoined_at.is_(None), absence.c.rejoined_at >= end),
        )
        .exists(),
    )


def eligible_at_close(league_id, user_id, end):
    return (
        ~_absence_for(league_id, user_id)
        .where(
            absence.c.left_at < end,
            sa.or_(absence.c.rejoined_at.is_(None), absence.c.rejoined_at >= end),
        )
        .exists()
    )


def absent_during_workout(league_id, user_id, start, end):
    return (
        _absence_for(league_id, user_id)
        .where(
            sa.or_(absence.c.rejoined_at.is_(None), absence.c.rejoined_at > start),
            absence.c.left_at <= end,
        )
        .exists()
    )
