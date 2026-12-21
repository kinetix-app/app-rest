"""Leagues, membership, calendar rounds and per-user round scores."""

import sqlalchemy as sa

from app.db.base import Base

USER_ID_REFERENCE = "users.id"
LEAGUE_ID_REFERENCE = "league.id"
ROUND_FREQUENCY_COMMENT = "Values: weekly, biweekly, monthly"
SCORING_FORMULA_COMMENT = "Values: gym_volume, workout_count, training_minutes"


def _scoring_rule_columns():
    return (
        sa.Column(
            "scoring_formula",
            sa.String(32),
            nullable=False,
            server_default="gym_volume",
            comment=SCORING_FORMULA_COMMENT,
        ),
        sa.Column(
            "minimum_workout_minutes",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("0"),
            comment="Values: 0, 10, 20, 30; 0 means no minimum",
        ),
        sa.Column(
            "daily_workout_limit",
            sa.SmallInteger(),
            nullable=True,
            server_default=sa.text("1"),
            comment="Values: 1, 2, 3, NULL; NULL means unlimited",
        ),
    )


league = sa.Table(
    "league",
    Base.metadata,
    sa.Column("id", sa.BigInteger(), primary_key=True),
    sa.Column("name", sa.Text(), nullable=False),
    sa.Column("description", sa.Text(), nullable=True),
    sa.Column("timezone", sa.String(100), nullable=True),
    sa.Column(
        "round_frequency",
        sa.String(16),
        nullable=False,
        server_default="weekly",
        comment=ROUND_FREQUENCY_COMMENT,
    ),
    sa.Column("picture_blob_name", sa.Text(), nullable=True),
    sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    ),
    sa.Column("created_by", sa.BigInteger(), sa.ForeignKey(USER_ID_REFERENCE), nullable=False),
    *_scoring_rule_columns(),
)

league_member = sa.Table(
    "league_member",
    Base.metadata,
    sa.Column("user_id", sa.BigInteger(), sa.ForeignKey(USER_ID_REFERENCE), primary_key=True),
    sa.Column("league_id", sa.BigInteger(), sa.ForeignKey(LEAGUE_ID_REFERENCE), primary_key=True),
    sa.Column("joined_date", sa.Date(), nullable=False, server_default=sa.text("CURRENT_DATE")),
    sa.Column("joined_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("role", sa.String(16), nullable=True, comment="Values: admin, member"),
)

league_membership_absence = sa.Table(
    "league_membership_absence",
    Base.metadata,
    sa.Column("league_id", sa.BigInteger, primary_key=True),
    sa.Column("user_id", sa.BigInteger, primary_key=True),
    sa.Column("left_at", sa.DateTime(timezone=True), primary_key=True),
    sa.Column("rejoined_at", sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(
        ["user_id", "league_id"], ["league_member.user_id", "league_member.league_id"]
    ),
    sa.CheckConstraint("rejoined_at >= left_at", name="chronological"),
)
sa.Index(
    "uq_league_membership_absence_open",
    league_membership_absence.c.league_id,
    league_membership_absence.c.user_id,
    unique=True,
    postgresql_where=league_membership_absence.c.rejoined_at.is_(None),
)


league_round = sa.Table(
    "league_round",
    Base.metadata,
    sa.Column("id", sa.BigInteger, primary_key=True),
    sa.Column("league_id", sa.BigInteger, sa.ForeignKey(LEAGUE_ID_REFERENCE), nullable=False),
    sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column(
        "round_frequency",
        sa.String(16),
        nullable=False,
        server_default="weekly",
        comment=ROUND_FREQUENCY_COMMENT,
    ),
    sa.UniqueConstraint("league_id", "start_at"),
    sa.UniqueConstraint("league_id", "id", name="uq_league_round_league_id_id"),
    *_scoring_rule_columns(),
)

league_score = sa.Table(
    "league_score",
    Base.metadata,
    sa.Column("league_id", sa.BigInteger, primary_key=True),
    sa.Column("user_id", sa.BigInteger, nullable=False),
    sa.Column("local_day", sa.Date, nullable=False),
    sa.Column("round_id", sa.BigInteger, nullable=False),
    sa.Column("session_id", sa.BigInteger, primary_key=True),
    sa.Column("score", sa.Numeric(40, 0), nullable=False),
    sa.Column("volume_kg_reps", sa.Numeric(40, 6), nullable=True),
    sa.Column("duration_us", sa.BigInteger, nullable=False),
    sa.Column("body_weight_kg", sa.Numeric(10, 6), nullable=True),
    sa.Column("ended_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("formula_version", sa.String(100), nullable=False),
    sa.ForeignKeyConstraint(
        ["user_id", "league_id"], ["league_member.user_id", "league_member.league_id"]
    ),
    sa.ForeignKeyConstraint(
        ["league_id", "round_id"], ["league_round.league_id", "league_round.id"]
    ),
    sa.ForeignKeyConstraint(
        ["session_id", "user_id"], ["training_session.id", "training_session.user_id"]
    ),
    sa.Index("ix_league_score_member_day", "league_id", "user_id", "local_day", "session_id"),
)

league_invitation = sa.Table(
    "league_invitation",
    Base.metadata,
    sa.Column("token_hash", sa.String(64), primary_key=True),
    sa.Column("league_id", sa.BigInteger(), sa.ForeignKey(LEAGUE_ID_REFERENCE), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
)

league_direct_invitation = sa.Table(
    "league_direct_invitation",
    Base.metadata,
    sa.Column("id", sa.BigInteger(), primary_key=True),
    sa.Column(
        "league_id",
        sa.BigInteger(),
        sa.ForeignKey(LEAGUE_ID_REFERENCE, ondelete="CASCADE"),
        nullable=False,
    ),
    sa.Column(
        "inviter_id",
        sa.BigInteger(),
        sa.ForeignKey(USER_ID_REFERENCE, ondelete="CASCADE"),
        nullable=False,
    ),
    sa.Column(
        "recipient_id",
        sa.BigInteger(),
        sa.ForeignKey(USER_ID_REFERENCE, ondelete="CASCADE"),
        nullable=False,
    ),
    sa.Column(
        "status",
        sa.String(16),
        nullable=False,
        comment="Values: pending, accepted, declined",
    ),
    sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    ),
    sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
)
sa.Index(
    "ix_league_direct_invitation_recipient_id",
    league_direct_invitation.c.recipient_id,
)
sa.Index(
    "uq_league_direct_invitation_open",
    league_direct_invitation.c.league_id,
    league_direct_invitation.c.recipient_id,
    unique=True,
    postgresql_where=league_direct_invitation.c.responded_at.is_(None),
)


league_penalty_pool = sa.Table(
    "league_penalty_pool",
    Base.metadata,
    sa.Column("league_id", sa.BigInteger, sa.ForeignKey(LEAGUE_ID_REFERENCE), primary_key=True),
    sa.Column("effective_at", sa.DateTime(timezone=True), primary_key=True),
    sa.Column("penalties", sa.ARRAY(sa.Text), nullable=False),
)
