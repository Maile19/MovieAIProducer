"""Dynamic Screenwriter Blueprint registry (multi-blueprint / versioned).

Stores the editable master blueprint text + structured contract payload so
blueprints can be managed at runtime instead of only living as hardcoded
Python constants. The static constants in
``backend.app.domain.master_screenwriter_blueprint`` remain the seed source
and the resolver fallback when no database row is supplied.

Readiness/quality status values:
- ``draft``        : belum diuji, belum boleh dipakai produksi
- ``siap_pakai``   : "Siap Pakai" — lulus evaluasi dasar, boleh dipilih
- ``sempurna``     : "Sempurna" — lulus evaluasi penuh (incl. rujukan .srt)
"""

from __future__ import annotations

from datetime import datetime, timezone
import uuid

from sqlalchemy import Boolean, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.types import GUID, UTCDateTime


BLUEPRINT_READINESS_DRAFT = "draft"
BLUEPRINT_READINESS_SIAP_PAKAI = "siap_pakai"
BLUEPRINT_READINESS_SEMPURNA = "sempurna"
BLUEPRINT_READINESS_VALUES = (
    BLUEPRINT_READINESS_DRAFT,
    BLUEPRINT_READINESS_SIAP_PAKAI,
    BLUEPRINT_READINESS_SEMPURNA,
)

# Display labels (ID) for readiness/quality status.
BLUEPRINT_READINESS_LABELS = {
    BLUEPRINT_READINESS_DRAFT: "Draft",
    BLUEPRINT_READINESS_SIAP_PAKAI: "Siap Pakai",
    BLUEPRINT_READINESS_SEMPURNA: "Sempurna",
}


class ScreenwriterBlueprintModel(Base):
    """One versioned screenwriter blueprint definition.

    Uniqueness: (slug, version) is unique, so the same blueprint slug can
    carry many versions. Exactly one row may be active at a time — enforced
    at the application layer (activation clears the previous active row in
    the same transaction) plus, on SQLite/PostgreSQL, a partial unique
    index ``uq_screenwriter_blueprints_one_active`` created by migration
    0019 (``WHERE is_active = 1``).
    """

    __tablename__ = "screenwriter_blueprints"
    __table_args__ = (
        UniqueConstraint("slug", "version", name="uq_screenwriter_blueprints_slug_version"),
        Index(
            "uq_screenwriter_blueprints_one_active",
            "is_active",
            unique=True,
            sqlite_where=text("is_active = 1"),
            postgresql_where=text("is_active = true"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        GUID,
        primary_key=True,
        default=uuid.uuid4,
    )
    # Canonical blueprint key, e.g. "master_screenwriter_blueprint".
    slug: Mapped[str] = mapped_column(
        String(128),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default="",
    )
    # Semver-ish label of this definition, e.g. "2.0.0".
    version: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="1.0.0",
    )
    tagline: Mapped[str] = mapped_column(
        Text,
        default="",
        nullable=False,
    )
    description: Mapped[str] = mapped_column(
        Text,
        default="",
        nullable=False,
    )
    # Editable blueprint text payload (JSON):
    # {
    #   "prompt_block": str,                 # selected blueprint prompt block (dynamic SSOT)
    #   "pillars": {pillar_key: {"directives": [str, ...], "separation_rule"?: str, "aspects"?: [str]}},
    #   "quality_aspects": [str, ...],       # 6-aspect evaluation keys
    #   "quality_rubric": {aspect: str},     # rubric text per aspect
    #   "act_mandates": {"1": str, ...},     # per-act dramatic mandates
    #   "contract_raw": {...}                # optional _master_blueprint_raw() overrides
    # }
    content: Mapped[dict] = mapped_column(
        JSON,
        default=dict,
        nullable=False,
    )
    # References to .srt evaluation sources (JSON list). Each entry:
    # {"path": str, "label": str, "project_id": str|null, "scene_range": str|null}
    # The DB stores references only — never subtitle file bytes.
    evaluation_srt_refs: Mapped[list] = mapped_column(
        JSON,
        default=list,
        nullable=False,
    )
    # Readiness/quality gate: draft | siap_pakai ("Siap Pakai") | sempurna ("Sempurna")
    readiness_status: Mapped[str] = mapped_column(
        String(32),
        default=BLUEPRINT_READINESS_DRAFT,
        nullable=False,
        index=True,
    )
    # Quality evaluation snapshot (JSON): {score, aspects, evaluated_at, source}
    quality_evaluation: Mapped[dict] = mapped_column(
        JSON,
        default=dict,
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        index=True,
    )
    is_system: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
    )
    # Lineage: previous version this row supersedes (same slug), if any.
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        ForeignKey("screenwriter_blueprints.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Monotonic per-slug sequence for stable ordering across versions.
    sequence: Mapped[int] = mapped_column(
        Integer,
        default=1,
        nullable=False,
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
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
