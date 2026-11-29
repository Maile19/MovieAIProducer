from datetime import datetime, timezone
import uuid

from sqlalchemy import ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.types import GUID, UTCDateTime


class CharacterBankModel(Base):
    """Global cross-project Character Bank template with isolated visual snapshot assets."""

    __tablename__ = "character_bank"

    id: Mapped[uuid.UUID] = mapped_column(
        GUID,
        primary_key=True,
        default=uuid.uuid4,
    )
    source_project_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        ForeignKey("projects.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    source_character_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        ForeignKey("characters.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
        index=True,
    )
    source_project_title: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Classification & Filtering
    style_code: Mapped[str] = mapped_column(
        String(16),
        default="#Style 01",
        nullable=False,
        index=True,
    )
    genre: Mapped[str] = mapped_column(
        String(64),
        default="Uncategorized",
        nullable=False,
        index=True,
    )
    role: Mapped[str] = mapped_column(
        String(64),
        default="PROTAGONIST",
        nullable=False,
        index=True,
    )
    tags: Mapped[list] = mapped_column(
        JSON,
        default=list,
        nullable=False,
    )

    # Core Character DNA
    name: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        index=True,
    )
    base_prompt: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )
    narrative_summary: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    voice_dna_profile: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    dna_seed: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    # Cards 1-8 Visual Assets (Isolated Bank Snapshots)
    primary_preview_url: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )
    closeup_image_url: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )
    front_image_url: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )
    side_image_url: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )
    three_quarter_image_url: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )
    back_image_url: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )
    tpose_image_url: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )
    action_image_url: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )
    expression_image_url: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )

    sheet_metadata: Mapped[dict] = mapped_column(
        JSON,
        default=dict,
        nullable=False,
    )
    sheet_overrides: Mapped[dict] = mapped_column(
        JSON,
        default=dict,
        nullable=False,
    )
    states_snapshot: Mapped[list] = mapped_column(
        JSON,
        default=list,
        nullable=False,
    )

    visual_card_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    state_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    state_visual_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
