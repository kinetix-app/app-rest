"""Jams, their participants and the links that let the creator's friends join."""

import sqlalchemy as sa

from app.db.base import Base

USER_ID_REFERENCE = "users.id"
JAM_ID_REFERENCE = "jam.id"

jam = sa.Table(
    "jam",
    Base.metadata,
    sa.Column("id", sa.BigInteger(), primary_key=True),
    sa.Column("creator_id", sa.BigInteger(), sa.ForeignKey(USER_ID_REFERENCE), nullable=False),
    sa.Column(
        "routine_id",
        sa.BigInteger(),
        sa.ForeignKey("routine.id"),
        nullable=False,
        comment="Creator's routine every participant performs",
    ),
    sa.Column("title", sa.String(150), nullable=False, comment="Routine name when created"),
    sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    ),
    sa.Column(
        "expires_at",
        sa.DateTime(timezone=True),
        nullable=False,
        comment="Links and joining stop at this instant (24 hours after creation)",
    ),
    sa.Column(
        "ended_at",
        sa.DateTime(timezone=True),
        nullable=True,
        comment="Set when a participant ends the Jam for everyone before it expires",
    ),
    sa.Column(
        "ended_by",
        sa.BigInteger(),
        sa.ForeignKey(USER_ID_REFERENCE),
        nullable=True,
        comment="Participant who ended the Jam for everyone; null while open or if it expired",
    ),
)
sa.Index("ix_jam_creator_id", jam.c.creator_id)

jam_participant = sa.Table(
    "jam_participant",
    Base.metadata,
    sa.Column("jam_id", sa.BigInteger(), sa.ForeignKey(JAM_ID_REFERENCE), primary_key=True),
    sa.Column("user_id", sa.BigInteger(), sa.ForeignKey(USER_ID_REFERENCE), primary_key=True),
    sa.Column(
        "joined_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    ),
    sa.Column(
        "training_session_id",
        sa.BigInteger(),
        sa.ForeignKey("training_session.id"),
        nullable=True,
        unique=True,
        comment="The participant's own completed workout for this Jam",
    ),
)
sa.Index("ix_jam_participant_user_id", jam_participant.c.user_id)

jam_link = sa.Table(
    "jam_link",
    Base.metadata,
    sa.Column("token_hash", sa.String(64), primary_key=True, comment="SHA-256 of the link token"),
    sa.Column("jam_id", sa.BigInteger(), sa.ForeignKey(JAM_ID_REFERENCE), nullable=False),
    sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    ),
)
sa.Index("ix_jam_link_jam_id", jam_link.c.jam_id)

jam_direct_invitation = sa.Table(
    "jam_direct_invitation",
    Base.metadata,
    sa.Column("id", sa.BigInteger(), primary_key=True),
    sa.Column(
        "jam_id",
        sa.BigInteger(),
        sa.ForeignKey(JAM_ID_REFERENCE, ondelete="CASCADE"),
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
sa.Index("ix_jam_direct_invitation_recipient_id", jam_direct_invitation.c.recipient_id)
sa.Index(
    "uq_jam_direct_invitation_open",
    jam_direct_invitation.c.jam_id,
    jam_direct_invitation.c.recipient_id,
    unique=True,
    postgresql_where=jam_direct_invitation.c.responded_at.is_(None),
)
