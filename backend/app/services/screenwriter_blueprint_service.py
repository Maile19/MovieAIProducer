"""Async service for the dynamic screenwriter_blueprints registry.

Single place that knows how blueprint rows are listed, created, updated,
activated, and converted into the ``db_blueprint`` payload consumed by
``resolve_blueprint_contract``. Activation is atomic: the previous active
row is deactivated in the same transaction before the target is flagged
active, and the partial unique index
``uq_screenwriter_blueprints_one_active`` is the database-level backstop.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
import uuid
from typing import Any

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)

from backend.app.infrastructure.database.models.screenwriter_blueprint import (
    BLUEPRINT_READINESS_LABELS,
    BLUEPRINT_READINESS_VALUES,
    ScreenwriterBlueprintModel,
)


class BlueprintNotFoundError(ValueError):
    """Raised when a blueprint id/slug cannot be resolved."""


class BlueprintConflictError(ValueError):
    """Raised on (slug, version) uniqueness violations."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_readiness(value: str | None) -> str:
    """Normalize readiness input; accepts labels ("Siap Pakai"/"Sempurna") too."""
    raw = str(value or "draft").strip().lower().replace(" ", "_").replace("-", "_")
    aliases = {
        "siap_pakai": "siap_pakai",
        "siap": "siap_pakai",
        "sempurna": "sempurna",
        "perfect": "sempurna",
        "draft": "draft",
    }
    normalized = aliases.get(raw, raw)
    if normalized not in BLUEPRINT_READINESS_VALUES:
        allowed = ", ".join(BLUEPRINT_READINESS_VALUES)
        raise ValueError(f"Invalid readiness_status '{value}'. Allowed values: {allowed}")
    return normalized


def slug_aliases(value: str | None) -> list[str]:
    """Canonical underscore slug plus the raw form (legacy hyphen alias)."""
    raw = str(value or "").strip()
    normalized = normalize_slug(raw)
    return [normalized] if normalized == raw else [normalized, raw]


def normalize_slug(value: str | None, *, fallback_name: str = "") -> str:
    raw = str(value or "").strip().lower()
    if not raw and fallback_name:
        raw = str(fallback_name).strip().lower()
    raw = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    raw = re.sub(r"_+", "_", raw)
    return raw or "screenwriter_blueprint"


def normalize_srt_refs(raw_refs: Any) -> list[dict[str, Any]]:
    """Validate/normalize .srt reference entries (references only, no bytes)."""
    if raw_refs is None:
        return []
    if not isinstance(raw_refs, list):
        raise ValueError("evaluation_srt_refs must be a list of objects")
    normalized: list[dict[str, Any]] = []
    for idx, ref in enumerate(raw_refs):
        if not isinstance(ref, dict):
            raise ValueError(f"evaluation_srt_refs[{idx}] must be an object")
        path = str(ref.get("path") or "").strip()
        if not path:
            raise ValueError(f"evaluation_srt_refs[{idx}].path is required")
        if not path.lower().endswith(".srt"):
            raise ValueError(f"evaluation_srt_refs[{idx}].path must reference a .srt file")
        if ".." in path.replace("\\", "/").split("/"):
            raise ValueError(f"evaluation_srt_refs[{idx}].path must not contain '..' segments")
        normalized.append(
            {
                "path": path,
                "label": str(ref.get("label") or path),
                "project_id": str(ref["project_id"]) if ref.get("project_id") else None,
                "scene_range": str(ref["scene_range"]) if ref.get("scene_range") else None,
            }
        )
    return normalized


def _merge_srt_refs(previous_refs: Any, incoming_refs: Any) -> list[dict[str, Any]]:
    """Validate incoming refs while preserving evaluation metadata already stored.

    A plain PUT (e.g. from the UI textarea, which only carries path/label) must
    not erase ``evaluated_at``/``evaluated_by``/``note`` recorded by an
    evaluation run for the same ``(path, project_id)``.
    """
    incoming = normalize_srt_refs(incoming_refs)
    previous: dict[tuple[str, str], dict[str, Any]] = {}
    for ref in previous_refs or []:
        if isinstance(ref, dict):
            previous[(str(ref.get("path") or ""), str(ref.get("project_id") or ""))] = dict(ref)

    merged: list[dict[str, Any]] = []
    for ref in incoming:
        key = (ref["path"], str(ref.get("project_id") or ""))
        entry = dict(previous.get(key) or {})
        entry.update(ref)
        prior_label = previous.get(key, {}).get("label")
        if prior_label and ref.get("label") == ref["path"] and prior_label != ref["path"]:
            entry["label"] = prior_label
        merged.append(entry)
    return merged


_CONTENT_TOP_KEYS = {
    "prompt_block",
    "pillars",
    "quality_aspects",
    "quality_rubric",
    "act_mandates",
    "contract_raw",
}

_CONTRACT_RAW_KEYS = {
    "cold_open",
    "dialogue_calibration",
    "transition_rules",
    "director_matrix_defaults",
    "qc_thresholds",
    "act_specs",
    "emotional_arc_thesis",
    "tagline",
    "name",
    "target_archetype",
    "avoid_when",
    "blueprint_manifest",
}

_CONTRACT_RAW_SECTION_MODELS = (
    "cold_open",
    "dialogue_calibration",
    "transition_rules",
    "director_matrix_defaults",
    "qc_thresholds",
)


def _validate_contract_raw(contract_raw: Any) -> dict[str, Any]:
    """Validate structured DB overrides against the consumed whitelist.

    Dict sections are validated merged over the static defaults (partial
    overrides are legal); anything else malformed is a clean ``ValueError``
    at write time instead of a 500 at resolve time.
    """
    if contract_raw is None:
        return {}
    if not isinstance(contract_raw, dict):
        raise ValueError("content.contract_raw must be an object")
    unknown = sorted(set(contract_raw) - _CONTRACT_RAW_KEYS)
    if unknown:
        raise ValueError(f"content.contract_raw has unsupported keys: {unknown}")
    from backend.app.domain.blueprint_presets import (
        ColdOpenConfig,
        DialogueCalibrationConfig,
        DirectorMatrixDefaults,
        QCThresholdsConfig,
        TransitionRulesConfig,
        _master_blueprint_raw,
    )

    defaults = _master_blueprint_raw(50)
    section_models = {
        "cold_open": ColdOpenConfig,
        "dialogue_calibration": DialogueCalibrationConfig,
        "transition_rules": TransitionRulesConfig,
        "director_matrix_defaults": DirectorMatrixDefaults,
        "qc_thresholds": QCThresholdsConfig,
    }
    for section in _CONTRACT_RAW_SECTION_MODELS:
        value = contract_raw.get(section)
        if value is None:
            continue
        if not isinstance(value, dict):
            raise ValueError(f"content.contract_raw.{section} must be an object")
        merged = dict(defaults.get(section) or {})
        if section == "director_matrix_defaults" and isinstance(value.get("shot_split_policy"), dict):
            nested = dict(merged.get("shot_split_policy") or {})
            nested.update(value["shot_split_policy"])
            merged.update(value)
            merged["shot_split_policy"] = nested
        else:
            merged.update(value)
        try:
            section_models[section](**merged)
        except Exception as exc:
            raise ValueError(f"content.contract_raw.{section} is invalid: {exc}") from exc
    act_specs = contract_raw.get("act_specs")
    if act_specs is not None:
        if not isinstance(act_specs, list) or not 3 <= len(act_specs) <= 5:
            raise ValueError("content.contract_raw.act_specs must be a list of 3-5 act specs")
        seen: set[int] = set()
        for idx, spec in enumerate(act_specs):
            if not isinstance(spec, (list, tuple)) or len(spec) != 5:
                raise ValueError(f"content.contract_raw.act_specs[{idx}] must be [act_number, title, ratio, duration, mandate]")
            act_num, title, ratio, duration, mandate = spec
            if isinstance(act_num, bool) or not isinstance(act_num, int) or not 1 <= act_num <= 5 or act_num in seen:
                raise ValueError(f"content.contract_raw.act_specs[{idx}].act_number must be a unique int 1-5")
            seen.add(act_num)
            if not isinstance(title, str) or not str(title).strip():
                raise ValueError(f"content.contract_raw.act_specs[{idx}].title is required")
            if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 < float(ratio) < 1:
                raise ValueError(f"content.contract_raw.act_specs[{idx}].ratio must be between 0 and 1")
            if isinstance(duration, bool) or not isinstance(duration, (int, float)) or float(duration) <= 0:
                raise ValueError(f"content.contract_raw.act_specs[{idx}].duration must be positive")
            if not isinstance(mandate, str):
                raise ValueError(f"content.contract_raw.act_specs[{idx}].mandate must be a string")
        if seen != set(range(1, len(act_specs) + 1)):
            raise ValueError("content.contract_raw.act_specs act_number values must be sequential 1..N")
    for scalar_key in ("emotional_arc_thesis", "tagline", "name", "target_archetype", "avoid_when"):
        scalar = contract_raw.get(scalar_key)
        if scalar is not None and not isinstance(scalar, str):
            raise ValueError(f"content.contract_raw.{scalar_key} must be a string")
    manifest_override = contract_raw.get("blueprint_manifest")
    if manifest_override is not None and not isinstance(manifest_override, dict):
        raise ValueError("content.contract_raw.blueprint_manifest must be an object")
    return dict(contract_raw)


def normalize_content(raw_content: Any) -> dict[str, Any]:
    """Validate blueprint content against the documented top-level schema."""
    if raw_content is None:
        return {}
    if not isinstance(raw_content, dict):
        raise ValueError("content must be an object")
    unknown = sorted(set(raw_content) - _CONTENT_TOP_KEYS)
    if unknown:
        raise ValueError(f"content has unsupported keys: {unknown}")
    normalized: dict[str, Any] = {}
    prompt_block = raw_content.get("prompt_block")
    if prompt_block is not None:
        if not isinstance(prompt_block, str):
            raise ValueError("content.prompt_block must be a string")
        if len(prompt_block) > 60000:
            raise ValueError("content.prompt_block exceeds 60000 characters")
        normalized["prompt_block"] = prompt_block
    pillars = raw_content.get("pillars")
    if pillars is not None:
        if not isinstance(pillars, dict):
            raise ValueError("content.pillars must be an object")
        for key, pillar in pillars.items():
            if not isinstance(pillar, dict):
                raise ValueError(f"content.pillars.{key} must be an object")
            unknown_pillar = sorted(set(pillar) - {"directives", "separation_rule", "aspects"})
            if unknown_pillar:
                raise ValueError(f"content.pillars.{key} has unsupported keys: {unknown_pillar}")
            directives = pillar.get("directives")
            if directives is not None and (
                not isinstance(directives, list)
                or len(directives) > 50
                or any(not isinstance(item, str) for item in directives)
            ):
                raise ValueError(f"content.pillars.{key}.directives must be a list of strings (max 50)")
        normalized["pillars"] = pillars
    quality_aspects = raw_content.get("quality_aspects")
    if quality_aspects is not None:
        if (
            not isinstance(quality_aspects, list)
            or len(quality_aspects) > 32
            or any(not isinstance(item, str) or not item.strip() for item in quality_aspects)
        ):
            raise ValueError("content.quality_aspects must be a list of non-empty strings (max 32)")
        normalized["quality_aspects"] = quality_aspects
    quality_rubric = raw_content.get("quality_rubric")
    if quality_rubric is not None:
        if not isinstance(quality_rubric, dict) or any(
            not isinstance(v, str) for v in quality_rubric.values()
        ):
            raise ValueError("content.quality_rubric must map aspect names to strings")
        normalized["quality_rubric"] = quality_rubric
    act_mandates = raw_content.get("act_mandates")
    if act_mandates is not None:
        if not isinstance(act_mandates, dict) or any(
            str(k) not in {"1", "2", "3", "4", "5"} or not isinstance(v, str)
            for k, v in act_mandates.items()
        ):
            raise ValueError("content.act_mandates must map act numbers 1-5 to strings")
        normalized["act_mandates"] = act_mandates
    if "contract_raw" in raw_content:
        normalized["contract_raw"] = _validate_contract_raw(raw_content.get("contract_raw"))
    return normalized


def blueprint_to_dict(row: ScreenwriterBlueprintModel, *, include_content: bool = True) -> dict[str, Any]:
    """Serialize a blueprint row for API responses / resolver payloads."""
    payload: dict[str, Any] = {
        "id": str(row.id),
        "slug": row.slug,
        "name": row.name,
        "version": row.version,
        "tagline": row.tagline or "",
        "description": row.description or "",
        "evaluation_srt_refs": [dict(r) for r in (row.evaluation_srt_refs or []) if isinstance(r, dict)],
        "readiness_status": row.readiness_status,
        "readiness_label": BLUEPRINT_READINESS_LABELS.get(row.readiness_status, row.readiness_status),
        "quality_evaluation": dict(row.quality_evaluation or {}) if isinstance(row.quality_evaluation, dict) else row.quality_evaluation,
        "is_active": bool(row.is_active),
        "is_system": bool(row.is_system),
        "supersedes_id": str(row.supersedes_id) if row.supersedes_id else None,
        "sequence": int(row.sequence or 1),
        "created_by_user_id": str(row.created_by_user_id) if row.created_by_user_id else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    if include_content:
        payload["content"] = dict(row.content or {}) if isinstance(row.content, dict) else row.content
    return payload


def blueprint_to_db_payload(row: ScreenwriterBlueprintModel) -> dict[str, Any]:
    """Payload shape expected by resolve_blueprint_contract(db_blueprint=...)."""
    return {
        "id": str(row.id),
        "slug": row.slug,
        "name": row.name,
        "version": row.version,
        "tagline": row.tagline or "",
        "description": row.description or "",
        "content": dict(row.content or {}) if isinstance(row.content, dict) else {},
        "evaluation_srt_refs": [dict(r) for r in (row.evaluation_srt_refs or []) if isinstance(r, dict)],
        "readiness_status": row.readiness_status,
        "quality_evaluation": dict(row.quality_evaluation or {}) if isinstance(row.quality_evaluation, dict) else {},
        "is_active": bool(row.is_active),
        "is_system": bool(row.is_system),
    }


async def resolve_blueprint_row(
    session: AsyncSession,
    blueprint_id: str,
    *,
    version: str | None = None,
) -> ScreenwriterBlueprintModel:
    """Resolve by UUID, else by slug (optionally pinned to a version)."""
    stmt = None
    try:
        bp_uuid = uuid.UUID(str(blueprint_id))
        stmt = select(ScreenwriterBlueprintModel).where(ScreenwriterBlueprintModel.id == bp_uuid)
    except (TypeError, ValueError):
        stmt = select(ScreenwriterBlueprintModel).where(
            ScreenwriterBlueprintModel.slug.in_(slug_aliases(str(blueprint_id)))
        )
        if version:
            stmt = stmt.where(ScreenwriterBlueprintModel.version == version)
        stmt = stmt.order_by(ScreenwriterBlueprintModel.sequence.desc(), ScreenwriterBlueprintModel.created_at.desc())
    row = (await session.execute(stmt)).scalars().first()
    if not row:
        raise BlueprintNotFoundError(f"Screenwriter blueprint '{blueprint_id}' not found")
    return row


async def find_blueprint_by_slug_version(
    session: AsyncSession,
    slug: str,
    version: str,
) -> ScreenwriterBlueprintModel | None:
    stmt = select(ScreenwriterBlueprintModel).where(
        ScreenwriterBlueprintModel.slug.in_(slug_aliases(slug)),
        ScreenwriterBlueprintModel.version == version,
    )
    return (await session.execute(stmt)).scalars().first()


async def get_active_blueprint_row(session: AsyncSession) -> ScreenwriterBlueprintModel | None:
    stmt = (
        select(ScreenwriterBlueprintModel)
        .where(ScreenwriterBlueprintModel.is_active.is_(True))
        .order_by(ScreenwriterBlueprintModel.updated_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_active_db_blueprint(session: AsyncSession) -> dict[str, Any] | None:
    """Active blueprint payload for the resolver, or None for static fallback.

    Readiness policy (Phase 0): a ``draft`` row is never resolved for
    production, even if flagged active in the DB (legacy/manual state);
    fall back to the static blueprint and log the degradation.
    """
    info = getattr(session, "info", None)
    if isinstance(info, dict) and "_active_blueprint" in info:
        return info["_active_blueprint"]
    result: dict[str, Any] | None
    try:
        row = await get_active_blueprint_row(session)
    except Exception as exc:
        logger.warning("blueprint_active_resolve_failed", error=str(exc))
        return None
    if row is None:
        result = None
    elif str(row.readiness_status or "draft").lower() == "draft":
        logger.warning(
            "blueprint_active_draft_ignored",
            blueprint_id=str(row.id),
            slug=row.slug,
            version=row.version,
        )
        result = None
    else:
        result = blueprint_to_db_payload(row)
    if isinstance(info, dict):
        info["_active_blueprint"] = result
    return result


def _invalidate_active_cache(session: AsyncSession) -> None:
    info = getattr(session, "info", None)
    if isinstance(info, dict):
        info.pop("_active_blueprint", None)


async def list_blueprints(
    session: AsyncSession,
    *,
    slug: str | None = None,
    readiness_status: str | None = None,
    is_active: bool | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
    include_content: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    stmt = select(ScreenwriterBlueprintModel)
    count_stmt = select(func.count()).select_from(ScreenwriterBlueprintModel)
    if slug:
        stmt = stmt.where(ScreenwriterBlueprintModel.slug.in_(slug_aliases(slug)))
        count_stmt = count_stmt.where(ScreenwriterBlueprintModel.slug.in_(slug_aliases(slug)))
    if readiness_status:
        normalized = normalize_readiness(readiness_status)
        stmt = stmt.where(ScreenwriterBlueprintModel.readiness_status == normalized)
        count_stmt = count_stmt.where(ScreenwriterBlueprintModel.readiness_status == normalized)
    if is_active is not None:
        stmt = stmt.where(ScreenwriterBlueprintModel.is_active.is_(is_active))
        count_stmt = count_stmt.where(ScreenwriterBlueprintModel.is_active.is_(is_active))
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where(
            ScreenwriterBlueprintModel.name.ilike(like) | ScreenwriterBlueprintModel.description.ilike(like)
        )
        count_stmt = count_stmt.where(
            ScreenwriterBlueprintModel.name.ilike(like) | ScreenwriterBlueprintModel.description.ilike(like)
        )

    total = int((await session.execute(count_stmt)).scalar_one() or 0)
    stmt = (
        stmt.order_by(
            ScreenwriterBlueprintModel.is_active.desc(),
            ScreenwriterBlueprintModel.slug.asc(),
            ScreenwriterBlueprintModel.sequence.desc(),
            ScreenwriterBlueprintModel.created_at.desc(),
        )
        .limit(limit)
        .offset(offset)
    )
    rows = list((await session.execute(stmt)).scalars().all())
    return [blueprint_to_dict(r, include_content=include_content) for r in rows], total


async def _next_sequence(session: AsyncSession, slug: str) -> int:
    stmt = select(func.max(ScreenwriterBlueprintModel.sequence)).where(ScreenwriterBlueprintModel.slug == slug)
    current = (await session.execute(stmt)).scalar_one()
    return int(current or 0) + 1


async def create_blueprint(
    session: AsyncSession,
    *,
    name: str,
    slug: str | None = None,
    version: str = "1.0.0",
    tagline: str = "",
    description: str = "",
    content: dict[str, Any] | None = None,
    evaluation_srt_refs: list[dict[str, Any]] | None = None,
    readiness_status: str | None = None,
    quality_evaluation: dict[str, Any] | None = None,
    supersedes_id: str | None = None,
    created_by_user_id: uuid.UUID | None = None,
    is_system: bool = False,
) -> ScreenwriterBlueprintModel:
    """Create a blueprint version. Never auto-activates; uniqueness is enforced."""
    resolved_slug = normalize_slug(slug, fallback_name=name)
    resolved_version = str(version or "1.0.0").strip() or "1.0.0"
    if not re.fullmatch(r"v?\d+(\.\d+){0,2}([-.+][0-9A-Za-z.-]+)?", resolved_version):
        raise ValueError(f"Invalid version '{resolved_version}': expected semver-like e.g. 1.0.0")
    if quality_evaluation is not None and not isinstance(quality_evaluation, dict):
        raise ValueError("quality_evaluation must be an object")
    if await find_blueprint_by_slug_version(session, resolved_slug, resolved_version):
        raise BlueprintConflictError(
            f"Blueprint '{resolved_slug}' version '{resolved_version}' already exists"
        )

    supersedes_uuid: uuid.UUID | None = None
    if supersedes_id:
        try:
            supersedes_uuid = uuid.UUID(str(supersedes_id))
        except ValueError:
            predecessor = await resolve_blueprint_row(session, str(supersedes_id))
            supersedes_uuid = predecessor.id

    now = _now()
    row = ScreenwriterBlueprintModel(
        id=uuid.uuid4(),
        slug=resolved_slug,
        name=str(name).strip(),
        version=resolved_version,
        tagline=tagline or "",
        description=description or "",
        content=normalize_content(content),
        evaluation_srt_refs=normalize_srt_refs(evaluation_srt_refs),
        readiness_status=normalize_readiness(readiness_status or "draft"),
        quality_evaluation=dict(quality_evaluation or {}),
        is_active=False,
        is_system=bool(is_system),
        supersedes_id=supersedes_uuid,
        sequence=await _next_sequence(session, resolved_slug),
        created_by_user_id=created_by_user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    await session.flush()
    _invalidate_active_cache(session)
    return row


def _parse_expected_updated_at(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


async def update_blueprint(
    session: AsyncSession,
    blueprint_id: str,
    *,
    name: str | None = None,
    tagline: str | None = None,
    description: str | None = None,
    content: dict[str, Any] | None = None,
    evaluation_srt_refs: list[dict[str, Any]] | None = None,
    readiness_status: str | None = None,
    quality_evaluation: dict[str, Any] | None = None,
    expected_updated_at: str | datetime | None = None,
) -> ScreenwriterBlueprintModel:
    """Update editable fields.

    ``content`` REPLACES the stored content when provided (``None`` leaves it
    untouched) so deletions persist on reload. When ``expected_updated_at``
    is supplied it must match the stored ``updated_at`` or a
    ``BlueprintConflictError`` (HTTP 409) is raised — optimistic locking
    against concurrent editors of the globally-active blueprint.
    """
    row = await resolve_blueprint_row(session, blueprint_id)
    if expected_updated_at is not None:
        stored = row.updated_at
        if stored is None:
            raise BlueprintConflictError(
                "Blueprint was modified by another writer; reload before saving."
            )
        stored_aware = stored if stored.tzinfo is not None else stored.replace(tzinfo=timezone.utc)
        try:
            expected = _parse_expected_updated_at(expected_updated_at)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid expected_updated_at: {expected_updated_at!r}") from exc
        if stored_aware != expected:
            raise BlueprintConflictError(
                "Blueprint was modified by another writer; reload before saving."
            )
    if name is not None:
        row.name = str(name).strip()
    if tagline is not None:
        row.tagline = tagline
    if description is not None:
        row.description = description
    if content is not None:
        row.content = normalize_content(content)
    if evaluation_srt_refs is not None:
        row.evaluation_srt_refs = _merge_srt_refs(row.evaluation_srt_refs, evaluation_srt_refs)
    if readiness_status is not None:
        row.readiness_status = normalize_readiness(readiness_status)
    if quality_evaluation is not None:
        if not isinstance(quality_evaluation, dict):
            raise ValueError("quality_evaluation must be an object")
        row.quality_evaluation = dict(quality_evaluation)
    row.updated_at = _now()
    await session.flush()
    _invalidate_active_cache(session)
    return row


async def activate_blueprint(
    session: AsyncSession,
    blueprint_id: str,
) -> ScreenwriterBlueprintModel:
    """Atomically make one blueprint active and all others inactive.

    Deactivation runs first so the partial unique index never sees two
    active rows mid-transaction. Caller owns commit/rollback.

    Recovery gate (2026-12-16): the canonical SYSTEM preset may not carry
    PERFECT (sempurna) status while its configuration is incomplete —
    existence in the database is not evidence of quality. User-created
    blueprints keep the previous readiness-only rule.
    """
    row = await resolve_blueprint_row(session, blueprint_id)
    if str(row.readiness_status or "draft").lower() == "draft":
        raise BlueprintConflictError(
            f"Blueprint '{row.slug}' v{row.version} is still draft; "
            "set readiness to siap_pakai or sempurna before activating for production."
        )
    if bool(row.is_system) and str(row.readiness_status or "").lower() == "sempurna":
        from backend.app.domain.screenwriter_v61_content import validate_blueprint_completeness

        defects = validate_blueprint_completeness(row.content or {})
        if defects:
            raise BlueprintConflictError(
                f"System blueprint '{row.slug}' v{row.version} cannot hold PERFECT "
                f"status while incomplete: {'; '.join(defects)}"
            )
    now = _now()
    await session.execute(
        update(ScreenwriterBlueprintModel)
        .where(ScreenwriterBlueprintModel.is_active.is_(True), ScreenwriterBlueprintModel.id != row.id)
        .values(is_active=False, updated_at=now)
    )
    row.is_active = True
    row.updated_at = now
    await session.flush()
    _invalidate_active_cache(session)
    logger.info(
        "blueprint_activated",
        blueprint_id=str(row.id),
        slug=row.slug,
        version=row.version,
        readiness_status=row.readiness_status,
    )
    return row


async def delete_blueprint(session: AsyncSession, blueprint_id: str) -> ScreenwriterBlueprintModel:
    """Delete a blueprint row; system and active rows are protected here."""
    row = await resolve_blueprint_row(session, blueprint_id)
    if row.is_system:
        raise ValueError("System blueprints cannot be deleted.")
    if row.is_active:
        raise ValueError("The active blueprint cannot be deleted; activate another blueprint first.")
    await session.delete(row)
    await session.flush()
    _invalidate_active_cache(session)
    return row


async def record_srt_evaluation(
    session: AsyncSession,
    blueprint_id: str,
    *,
    srt_refs: Any,
    readiness_status: str | None = None,
    quality_evaluation: dict[str, Any] | None = None,
    evaluated_by: str | None = None,
    note: str | None = None,
) -> tuple[ScreenwriterBlueprintModel, dict[str, Any]]:
    """Record a completed .srt evaluation against one blueprint version.

    Merges references by ``(path, project_id)`` so re-evaluating the same
    subtitle file updates its entry instead of duplicating it, stamps the
    evaluation time, and optionally advances readiness. Returns the row plus a
    compact summary (including a readiness suggestion) for the API/UI.
    """
    row = await resolve_blueprint_row(session, blueprint_id)
    incoming = normalize_srt_refs(srt_refs)
    if not incoming:
        raise ValueError("At least one .srt reference is required to record an evaluation")

    stamp = _now().isoformat()
    existing = [dict(r) for r in (row.evaluation_srt_refs or []) if isinstance(r, dict)]
    merged: list[dict[str, Any]] = []
    positions: dict[tuple[str, str], int] = {}
    for ref in existing:
        key = (str(ref.get("path") or ""), str(ref.get("project_id") or ""))
        positions[key] = len(merged)
        merged.append(ref)

    appended = 0
    replaced = 0
    for ref in incoming:
        key = (ref["path"], str(ref.get("project_id") or ""))
        entry = dict(ref)
        entry["evaluated_at"] = stamp
        if evaluated_by:
            entry["evaluated_by"] = str(evaluated_by)
        if note:
            entry["note"] = str(note)
        if key in positions:
            merged[positions[key]] = entry
            replaced += 1
        else:
            positions[key] = len(merged)
            merged.append(entry)
            appended += 1

    row.evaluation_srt_refs = merged
    previous_readiness = row.readiness_status

    evaluation_log = (
        dict(row.quality_evaluation) if isinstance(row.quality_evaluation, dict) else {}
    )
    if quality_evaluation is not None:
        if not isinstance(quality_evaluation, dict):
            raise ValueError("quality_evaluation must be an object")
        evaluation_log.update(quality_evaluation)
    evaluation_log["last_srt_evaluated_at"] = stamp
    evaluation_log["srt_evaluation_count"] = len(merged)
    row.quality_evaluation = evaluation_log

    if readiness_status is not None:
        row.readiness_status = normalize_readiness(readiness_status)

    row.updated_at = _now()
    await session.flush()

    suggestion = None
    if row.readiness_status == "draft" and merged:
        suggestion = "siap_pakai"

    return row, {
        "previous_readiness_status": previous_readiness,
        "readiness_status": row.readiness_status,
        "refs_total": len(merged),
        "refs_appended": appended,
        "refs_replaced": replaced,
        "evaluated_at": stamp,
        "readiness_suggestion": suggestion,
    }
