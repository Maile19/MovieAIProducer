from datetime import datetime, timezone
import uuid

from sqlalchemy import Boolean, ForeignKey, Integer, JSON, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.types import GUID, UTCDateTime


class FlowAccountModel(Base):
    """Google Flow Automation Account Profile Registry (6-account pool)."""

    __tablename__ = "flow_accounts"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=False,
    )
    label: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="Akun Pro",
    )
    profile_dir: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="active",
    )  # active, busy, cooldown, need_relogin, disabled
    cooldown_until: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
    )
    daily_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    last_reset_date: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    )
    total_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    last_error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class FlowImageJobModel(Base):
    """Google Flow Image Generation Queue and Execution Log."""

    __tablename__ = "flow_image_jobs"

    id: Mapped[uuid.UUID] = mapped_column(
        GUID,
        primary_key=True,
        default=uuid.uuid4,
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        nullable=True,
    )
    scene_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        nullable=True,
    )
    shot_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        nullable=True,
        index=True,
    )
    character_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        nullable=True,
        index=True,
    )
    asset_slot: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
    )
    target_type: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
    )
    state_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        nullable=True,
    )
    prompt: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )
    prompt_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    prompt_snapshot_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_compiler_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    prompt_final_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_normalization_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    prompt_aspect_normalization: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    prompt_anchor_refs: Mapped[list | None] = mapped_column(JSON, nullable=True)
    prompt_trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    negative_prompt_snapshot: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_source_map: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    prompt_seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prompt_aspect_ratio: Mapped[str | None] = mapped_column(String(10), nullable=True)
    prompt_anchor_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    prompt_project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    prompt_scene_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    prompt_shot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    prompt_normalized_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_scope_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    prompt_trace: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    final_prompt_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_map_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    anchor_refs_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    anchor_status_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    runtime_anchor_status_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    negative_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    compiler_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    normalization: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    aspect_ratio: Mapped[str] = mapped_column(
        String(10),
        default="16:9",
        nullable=False,
    )  # 16:9, 9:16, 1:1
    reference_image_paths: Mapped[list | None] = mapped_column(
        JSON,
        nullable=True,
    )
    preferred_account_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    assigned_account_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        default="queued",
        nullable=False,
    )  # queued, processing, completed, failed
    output_filename: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )
    image_url: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )
    debug_screenshot_url: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )
    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    retry_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    max_retries: Mapped[int] = mapped_column(
        Integer,
        default=3,
        nullable=False,
    )
    failed_account_ids: Mapped[list] = mapped_column(
        JSON,
        default=list,
        server_default=text("'[]'"),
        nullable=False,
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
    )
    deadline_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
    )
    artifact_checksum: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        nullable=True,
        index=True,
    )
    depends_on_job_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        nullable=True,
        index=True,
    )
    ignore_existing_preview: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("0"),
        nullable=False,
    )
    delete_old_file: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("0"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    started_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
    )


class SceneRenderBatchModel(Base):
    """Persistent sequential batch render state for Render All Scenes (Google Flow)."""

    __tablename__ = "scene_render_batches"

    id: Mapped[uuid.UUID] = mapped_column(
        GUID,
        primary_key=True,
        default=uuid.uuid4,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        GUID,
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        default="running",
        nullable=False,
    )  # running, completed, failed, cancelled
    provider: Mapped[str] = mapped_column(
        String(32),
        default="google_flow",
        nullable=False,
    )
    overwrite: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        nullable=False,
    )
    delete_old_files: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        nullable=False,
    )
    total_scenes: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    completed_scenes: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    total_shots: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    completed_shots: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    failed_shots: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    current_scene_index: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    current_scene_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        nullable=True,
    )
    current_scene_number: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    current_shot_index: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    current_shot_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        nullable=True,
    )
    current_shot_number: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    active_flow_job_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(
        Text,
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
    completed_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
    )


class FlowSettingModel(Base):
    """Dynamic key-value settings for Google Flow worker."""

    __tablename__ = "flow_settings"

    key: Mapped[str] = mapped_column(
        String(64),
        primary_key=True,
    )
    value: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )
