import asyncio
import inspect
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Type

from backend.app.core.config import get_settings
from backend.app.db.init_db import DB_PATH, init_db
from backend.app.domain.video_prompt_compiler import compile_scene_video_payload
from backend.app.domain.video_providers import (
    VIDEO_ENGINES,
    resolve_best_provider,
)
from backend.app.services.provider_vault import (
    get_provider_credential,
    list_configured_provider_keys,
)
from backend.app.services.video_adapters.base_adapter import BaseVideoAdapter
from backend.app.services.video_adapters.byteplus_modelark import BytePlusModelArkAdapter
from backend.app.services.video_adapters.fal_ai import FalAIAdapter
from backend.app.services.video_adapters.kie_ai import KieAIAdapter
from backend.app.services.video_adapters.sand_ai import SandAIAdapter
from backend.app.services.video_adapters.wavespeed import WaveSpeedAdapter

ADAPTERS: Dict[str, Type[BaseVideoAdapter]] = {
    "sand_ai": SandAIAdapter,
    "byteplus_modelark": BytePlusModelArkAdapter,
    "wavespeed": WaveSpeedAdapter,
    "kie_ai": KieAIAdapter,
    "fal_ai": FalAIAdapter,
}

# Worker-account labels that are NOT video adapter keys. The continuous
# worker pool seeds accounts with provider='google_flow' (a Flow browser
# session label) and also accepts engine labels whose name never appears as
# an adapter key. Mapping such a label straight into provider_key produced
# "Unknown provider: google_flow" before any credential check. A payload
# carrying one of these labels is resolved through auto_best instead.
CONTINUOUS_WORKER_ALIASES = frozenset({
    "google_flow",
    "google-flow",
    "flow",
    "magi_2",
    "magi-2",
    "seedance_2_5",
    "seedance-2-5",
    "seedance_2.5",
})

CONTINUOUS_WORKER_ALIAS_PREFIX = "__worker_label__:"

VIDEO_STORAGE_ROOT = "/home/ubuntu/storage/projects"
EXPORT_OUTPUT_ROOT = "/home/ubuntu/storage/projects"
AUDIO_STORAGE_ROOT = "/home/ubuntu/storage/projects"

TERMINAL_STATUSES = {"completed", "failed"}

init_db()


def _resolve_main_db_path() -> str:
    path = Path(get_settings().database_path)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[3] / path
    return str(path)


MAIN_DB_PATH = _resolve_main_db_path()


class VideoPipelineError(Exception):
    status_code = 400

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        details: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        self.details = details or {}


class ProviderNotConfigured(VideoPipelineError):
    status_code = 422


class JobNotFound(VideoPipelineError):
    status_code = 404


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _engine_for_provider(provider_key: Optional[str], engine_key: Optional[str]) -> Optional[str]:
    if engine_key:
        return engine_key if engine_key in VIDEO_ENGINES else None
    if provider_key:
        for key, engine in VIDEO_ENGINES.items():
            if provider_key in engine.providers:
                return key
    return None


def _resolve_provider_key(payload: Dict[str, Any]) -> str:
    provider_key = payload.get("provider_key")
    if provider_key != "auto_best":
        if isinstance(provider_key, str) and provider_key.strip().lower() in CONTINUOUS_WORKER_ALIASES:
            return CONTINUOUS_WORKER_ALIAS_PREFIX + provider_key.strip().lower()
        return provider_key

    engine_key = _engine_for_provider(None, payload.get("engine")) or next(iter(VIDEO_ENGINES))
    configured_keys = list_configured_provider_keys()
    resolution = resolve_best_provider(engine_key, configured_keys)
    if resolution.get("status") == "configured" and resolution.get("recommended"):
        return resolution["recommended"].key

    engine = VIDEO_ENGINES[engine_key]
    missing = [provider.key for provider in engine.providers.values() if provider.key not in configured_keys]
    portal_url = resolution.get("portal_url") or next(iter(engine.providers.values())).portal_url
    raise VideoPipelineError(
        "Belum ada API key provider video yang terisi. Isi kredensial di halaman Settings terlebih dahulu.",
        status_code=400,
        details={"missing_provider_keys": missing, "portal_url": portal_url},
    )


def get_adapter(engine_key: str, provider_key: str) -> BaseVideoAdapter:
    engine = VIDEO_ENGINES.get(engine_key)
    if not engine or provider_key not in engine.providers:
        raise VideoPipelineError(f"Unknown engine/provider: {engine_key}/{provider_key}")
    adapter_class = ADAPTERS.get(provider_key)
    if adapter_class is None:
        raise VideoPipelineError(f"No adapter registered for provider: {provider_key}")
    credential = get_provider_credential(provider_key)
    if not credential or not credential.get("api_key"):
        raise ProviderNotConfigured(f"Provider {provider_key} belum dikonfigurasi")
    return adapter_class(credential)


def _table_columns(connection: sqlite3.Connection, table: str) -> set:
    try:
        rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return set()
    return {row[1] for row in rows}


def _load_scene_context(project_id: str, scene_id: str) -> Dict[str, Any]:
    connection = sqlite3.connect(MAIN_DB_PATH)
    connection.row_factory = sqlite3.Row
    try:
        # Resilient column selection: older/minimal schemas may lack
        # duration_seconds or fg_bg_layers; fall back to derived defaults
        # instead of failing the whole context load.
        scene_cols = _table_columns(connection, "scenes")
        scene_select = "narrative_goal"
        if "duration_target" in scene_cols:
            scene_select += ", duration_target"
        scene = connection.execute(
            f"SELECT {scene_select} FROM scenes WHERE id = ? AND project_id = ?",
            (scene_id, project_id),
        ).fetchone()
        shot_cols = _table_columns(connection, "shots")
        wanted = [
            "id",
            "shot_number",
            "camera_code",
            "lens_code",
            "comp_code",
            "light_code",
            "act_code",
            "speed_code",
            "dialogue",
            "duration_seconds",
            "transition_type",
            "fg_bg_layers",
        ]
        shot_select = ", ".join(c for c in wanted if c in shot_cols) or "id, shot_number"
        shots = connection.execute(
            f"SELECT {shot_select} FROM shots WHERE scene_id = ? ORDER BY shot_number ASC",
            (scene_id,),
        ).fetchall()
        images = connection.execute(
            "SELECT shot_id, image_url FROM flow_image_jobs WHERE scene_id = ? "
            "AND shot_id IS NOT NULL AND image_url IS NOT NULL AND status = 'completed' "
            "ORDER BY created_at DESC",
            (scene_id,),
        ).fetchall()
    except sqlite3.Error:
        scene, shots, images = None, [], []
    finally:
        connection.close()

    image_by_shot: Dict[str, str] = {}
    for row in images:
        image_by_shot.setdefault(row["shot_id"], row["image_url"])

    def _col(row, name, default=None):
        try:
            value = row[name]
        except (IndexError, KeyError):
            return default
        return default if value is None else value

    def _layers(row) -> Dict[str, Any]:
        raw = _col(row, "fg_bg_layers", None)
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else {}
            except (TypeError, ValueError):
                return {}
        return {}

    # When duration_seconds is unavailable (minimal schemas), derive an
    # equal split of the scene target so cumulative ranges still sum right.
    scene_duration = _col(scene, "duration_target", None) if scene else None
    try:
        scene_duration = float(scene_duration) if scene_duration else 10.0
    except (TypeError, ValueError):
        scene_duration = 10.0
    derived_duration = round(scene_duration / len(shots), 4) if shots else 0.0

    actions: Dict[int, str] = {}
    frame_urls: Dict[int, str] = {}
    dialogues: list[str] = []
    shots_out: list[Dict[str, Any]] = []
    for position, shot in enumerate(shots):
        index = int(_col(shot, "shot_number", position + 1) or (position + 1))
        layers = _layers(shot)
        parts = [
            str(_col(shot, field, "")).strip()
            for field in ("camera_code", "lens_code", "comp_code", "light_code", "speed_code")
            if _col(shot, field, "")
        ]
        dialogue = str(_col(shot, "dialogue", "") or "").strip()
        if dialogue:
            parts.append(dialogue)
            dialogues.append(dialogue)
        action_text = str(layers.get("prompt_override") or "").strip() or " ".join(
            part for part in parts if part
        )
        actions[index] = action_text
        image_url = image_by_shot.get(_col(shot, "id"))
        if image_url:
            frame_urls[index] = image_url
        raw_duration = _col(shot, "duration_seconds", None)
        try:
            duration = float(raw_duration) if raw_duration is not None else derived_duration
        except (TypeError, ValueError):
            duration = derived_duration
        if duration <= 0:
            duration = derived_duration or 5.0
        # Last shot absorbs equal-split rounding when durations were derived.
        if position == len(shots) - 1 and _col(shot, "duration_seconds", None) is None and shots:
            duration = round(scene_duration - derived_duration * (len(shots) - 1), 4)
        shots_out.append(
            {
                "shot_number": index,
                "duration_seconds": duration,
                "action": action_text,
                "dialogue": dialogue or None,
                "transition_type": _col(shot, "transition_type", "NONE"),
                "camera_code": _col(shot, "camera_code"),
                "lens_code": _col(shot, "lens_code"),
                "comp_code": _col(shot, "comp_code"),
                "light_code": _col(shot, "light_code"),
                "act_code": _col(shot, "act_code"),
                "speed_code": _col(shot, "speed_code"),
                "image_url": image_url,
                "fg_bg_layers": layers,
                "prompt_override": layers.get("prompt_override"),
            }
        )

    return {
        "actions": actions,
        "frame_urls": frame_urls,
        "shots": shots_out,
        "duration_seconds": scene_duration,
        "dialogue": "\n".join(dialogues) or (scene["narrative_goal"] if scene else ""),
        "narrative_goal": scene["narrative_goal"] if scene else "",
    }


def _prepare_audio(
    payload: Dict[str, Any],
    project_id: str,
    scene_id: str,
    context: Dict[str, Any],
) -> Dict[str, Any]:
    # ElevenLabs runs ONLY when use_elevenlabs_audio is explicitly True.
    # Missing/False flag (continuous chains always pass False) skips audio
    # generation entirely. Pre-attached audio_url/audio_path pass through.
    if payload.get("use_elevenlabs_audio") is not True:
        return payload
    if payload.get("audio_url") or payload.get("audio_path"):
        return payload
    if not get_provider_credential("elevenlabs"):
        return payload

    text = payload.get("dialogue") or context["dialogue"] or payload.get("prompt")
    if not text:
        return payload

    try:
        from backend.app.services.elevenlabs_service import generate_elevenlabs_audio

        # generate_elevenlabs_audio is async and returns (path, duration);
        # this sync path runs in a threadpool thread, so drive it explicitly.
        result = generate_elevenlabs_audio(text, project_id, scene_id)
        if inspect.isawaitable(result):
            result = asyncio.run(result)
        local_path = result[0] if isinstance(result, tuple) else result
    except Exception:
        return payload

    base_url = get_settings().public_base_url.rstrip("/")
    prepared = dict(payload)
    prepared["audio_path"] = local_path
    prepared["audio_url"] = (
        f"{base_url}/api/v1/projects/{project_id}/scenes/{scene_id}/audio/stream"
    )
    return prepared


def _insert_job(
    project_id: str,
    scene_id: str,
    engine_key: str,
    provider_key: str,
    payload: Dict[str, Any],
    compiled: Dict[str, Any],
) -> int:
    connection = _connect()
    try:
        cursor = connection.execute(
            "INSERT INTO scene_video_jobs "
            "(project_id, scene_id, engine, provider_key, status, progress, config_json, "
            "compiled_prompt, audio_path, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id,
                scene_id,
                engine_key,
                provider_key,
                "queued",
                0.0,
                json.dumps(payload),
                compiled.get("prompt"),
                payload.get("audio_path"),
                _now(),
                _now(),
            ),
        )
        job_id = cursor.lastrowid
        connection.commit()
        return job_id
    finally:
        connection.close()


def _set_job_status(job_id: int, status: str) -> None:
    connection = _connect()
    try:
        connection.execute(
            "UPDATE scene_video_jobs SET status = ?, updated_at = ? WHERE id = ?",
            (status, _now(), job_id),
        )
        connection.commit()
    finally:
        connection.close()


def start_render_job(project_id: str, scene_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    provider_key = _resolve_provider_key(payload)
    if not provider_key:
        raise VideoPipelineError("provider_key is required")

    engine_key = _engine_for_provider(provider_key, payload.get("engine"))
    if not engine_key:
        # A worker-account label (google_flow) is not an adapter key. Continuous
        # orchestration resolves engine/worker labels before this point; if a
        # labeled payload reaches the adapter layer, fall back to auto_best for
        # the selected engine, or to the first registered engine. The resolved
        # key then passes the credential check in get_adapter instead of the
        # misleading Unknown provider error.
        if isinstance(provider_key, str) and provider_key.startswith(CONTINUOUS_WORKER_ALIAS_PREFIX):
            # Worker label (e.g. google_flow): route via auto_best for the
            # label's engine. With no credential configured anywhere this
            # still surfaces the honest ProviderNotConfigured-style error
            # (with portal details) instead of Unknown provider.
            label = provider_key[len(CONTINUOUS_WORKER_ALIAS_PREFIX):]
            engine_hint = payload.get("engine") or label
            provider_key = _resolve_provider_key({"provider_key": "auto_best", "engine": engine_hint})
        else:
            raise VideoPipelineError(f"Unknown provider: {provider_key}")
        engine_key = _engine_for_provider(provider_key, payload.get("engine"))
    if not engine_key:
        raise VideoPipelineError(f"Unknown provider: {provider_key}")

    context = _load_scene_context(project_id, scene_id)
    prepared = dict(payload)
    prepared["engine"] = engine_key
    prepared["provider_key"] = provider_key
    # Full shot list (any count) drives cumulative ranges in the compiler;
    # legacy shot{N}_action keys are still filled for older consumers.
    if not prepared.get("shots"):
        prepared["shots"] = context.get("shots") or []
    if not prepared.get("duration_seconds"):
        prepared["duration_seconds"] = context.get("duration_seconds")
    for shot in prepared.get("shots") or []:
        index = shot.get("shot_number")
        if index and not prepared.get(f"shot{index}_action"):
            prepared[f"shot{index}_action"] = shot.get("action") or context["actions"].get(index, "")
    for index in (1, 2, 3):
        if not prepared.get(f"shot{index}_action"):
            prepared[f"shot{index}_action"] = context["actions"].get(index, "")

    flow_images = dict(prepared.get("flow_images") or {})
    for index, url in (context.get("frame_urls") or {}).items():
        key = f"shot{index}_image_url"
        if not flow_images.get(key):
            flow_images[key] = url
    prepared["flow_images"] = flow_images

    if not prepared.get("prompt") and context["dialogue"]:
        prepared["prompt"] = context["dialogue"]

    prepared = _prepare_audio(prepared, project_id, scene_id, context)
    compiled = compile_scene_video_payload(prepared, flow_images, prepared.get("audio_url"))
    adapter = get_adapter(engine_key, provider_key)

    job_id = _insert_job(project_id, scene_id, engine_key, provider_key, prepared, compiled)
    try:
        if prepared.get("audio_url") or prepared.get("audio_path"):
            _set_job_status(job_id, "generating_audio")
        _set_job_status(job_id, "submitting_cloud")
        cloud_job_id = adapter.trigger_job(compiled)
        _update_job_cloud(job_id, cloud_job_id, "cloud_rendering")
    except Exception as error:
        _update_job(job_id, "failed", 0.0, str(error))
        raise

    return {
        "id": job_id,
        "project_id": project_id,
        "scene_id": scene_id,
        "engine": engine_key,
        "provider_key": provider_key,
        "status": "cloud_rendering",
        "cloud_job_id": cloud_job_id,
        "stream_url": f"/api/v1/projects/{project_id}/scenes/{scene_id}/video/stream",
    }


def _update_job_cloud(job_id: int, cloud_job_id: str, status: str) -> None:
    connection = _connect()
    try:
        connection.execute(
            "UPDATE scene_video_jobs SET cloud_job_id = ?, status = ?, updated_at = ? WHERE id = ?",
            (cloud_job_id, status, _now(), job_id),
        )
        connection.commit()
    finally:
        connection.close()


def _get_job_row(project_id: str, scene_id: str, job_id: Optional[Any] = None) -> sqlite3.Row:
    connection = _connect()
    try:
        if job_id:
            row = connection.execute(
                "SELECT * FROM scene_video_jobs WHERE id = ? AND project_id = ? AND scene_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (job_id, project_id, scene_id),
            ).fetchone()
        else:
            row = connection.execute(
                "SELECT * FROM scene_video_jobs WHERE project_id = ? AND scene_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (project_id, scene_id),
            ).fetchone()
    finally:
        connection.close()
    if not row:
        raise JobNotFound("Video job tidak ditemukan")
    return row


def _result_url(row: sqlite3.Row) -> Optional[str]:
    config = json.loads(row["config_json"] or "{}")
    return config.get("result_url")


def _store_result_url(job_id: int, result_url: str) -> None:
    connection = _connect()
    try:
        connection.execute(
            "UPDATE scene_video_jobs SET config_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps({"result_url": result_url}), _now(), job_id),
        )
        connection.commit()
    finally:
        connection.close()


def _update_job(job_id: int, status: str, progress: float, error_message: Optional[str]) -> None:
    connection = _connect()
    try:
        connection.execute(
            "UPDATE scene_video_jobs SET status = ?, progress = ?, error_message = ?, updated_at = ? "
            "WHERE id = ?",
            (status, progress, error_message, _now(), job_id),
        )
        connection.commit()
    finally:
        connection.close()


def _store_video_path(job_id: int, video_path: str) -> None:
    connection = _connect()
    try:
        connection.execute(
            "UPDATE scene_video_jobs SET video_path = ?, updated_at = ? WHERE id = ?",
            (video_path, _now(), job_id),
        )
        connection.commit()
    finally:
        connection.close()


def _poll_job(row: sqlite3.Row) -> sqlite3.Row:
    cloud_job_id = row["cloud_job_id"]
    if not cloud_job_id or row["status"] in TERMINAL_STATUSES:
        return row

    credential = get_provider_credential(row["provider_key"])
    if not credential:
        return row

    adapter = ADAPTERS[row["provider_key"]](credential)
    result = adapter.get_job_status(cloud_job_id)
    status = result["status"]
    if status == "completed" and result.get("result_url"):
        status = "downloading"
    _update_job(row["id"], status, result["progress"], result.get("error_message"))
    if result.get("result_url"):
        _store_result_url(row["id"], result["result_url"])
    return _get_job_row(row["project_id"], row["scene_id"], row["id"])


def _download_video(row: sqlite3.Row) -> str:
    video_path = row["video_path"]
    if video_path and os.path.exists(video_path):
        return video_path

    result_url = _result_url(row)
    credential = get_provider_credential(row["provider_key"])
    if not result_url or not credential:
        raise VideoPipelineError("Video belum tersedia dari provider cloud", status_code=409)

    adapter = ADAPTERS[row["provider_key"]](credential)
    video_path = os.path.join(
        VIDEO_STORAGE_ROOT,
        row["project_id"],
        "scenes",
        row["scene_id"],
        f"{row['id']}.mp4",
    )
    os.makedirs(os.path.dirname(video_path), exist_ok=True)
    adapter.download_result(result_url, video_path)
    _store_video_path(row["id"], video_path)
    return video_path


def get_job_status(
    project_id: str,
    scene_id: str,
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    row = _get_job_row(project_id, scene_id, job_id)
    row = _poll_job(row)
    if row["status"] in {"completed", "downloading"}:
        try:
            _download_video(row)
            if row["status"] == "downloading":
                _set_job_status(row["id"], "completed")
        except VideoPipelineError:
            pass
        row = _get_job_row(project_id, scene_id, row["id"])
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "scene_id": row["scene_id"],
        "engine": row["engine"],
        "provider_key": row["provider_key"],
        "status": row["status"],
        "progress": row["progress"],
        "cloud_job_id": row["cloud_job_id"],
        "error_message": row["error_message"],
        "video_path": row["video_path"],
        "stream_url": f"/api/v1/projects/{project_id}/scenes/{scene_id}/video/stream",
    }


def get_video_path(project_id: str, scene_id: str, job_id: Optional[str] = None) -> str:
    row = _get_job_row(project_id, scene_id, job_id)
    if row["status"] != "completed":
        raise VideoPipelineError("Video masih diproses", status_code=409)
    return _download_video(row)


def get_audio_path(project_id: str, scene_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", project_id) or not re.fullmatch(r"[A-Za-z0-9_-]+", scene_id):
        raise JobNotFound("Audio tidak ditemukan")
    path = os.path.join(AUDIO_STORAGE_ROOT, project_id, "audio", f"scene_{scene_id}.mp3")
    if not os.path.exists(path):
        raise JobNotFound("Audio belum dihasilkan")
    return path


def get_export_readiness(project_id: str) -> Dict[str, int]:
    connection = _connect()
    try:
        ready = connection.execute(
            "SELECT COUNT(DISTINCT scene_id) FROM scene_video_jobs "
            "WHERE project_id = ? AND status = 'completed' AND video_path IS NOT NULL",
            (project_id,),
        ).fetchone()[0]
    finally:
        connection.close()

    main_connection = sqlite3.connect(MAIN_DB_PATH)
    try:
        total = main_connection.execute(
            "SELECT COUNT(*) FROM scenes WHERE project_id = ?", (project_id,)
        ).fetchone()[0]
    except sqlite3.Error:
        total = 0
    finally:
        main_connection.close()

    return {"ready": int(ready or 0), "total": int(total or 0)}


def start_full_movie_export(project_id: str) -> Dict[str, Any]:
    connection = _connect()
    try:
        rows = connection.execute(
            "SELECT * FROM scene_video_jobs "
            "WHERE project_id = ? AND status = 'completed' AND video_path IS NOT NULL "
            "ORDER BY id ASC",
            (project_id,),
        ).fetchall()
    finally:
        connection.close()

    if not rows:
        raise VideoPipelineError("Belum ada scene video selesai untuk diekspor", status_code=409)

    export_id = uuid.uuid4().hex
    output_dir = os.path.join(EXPORT_OUTPUT_ROOT, project_id, "exports")
    os.makedirs(output_dir, exist_ok=True)
    output_path = os.path.join(output_dir, f"{export_id}.mp4")

    with tempfile.TemporaryDirectory() as temp_dir:
        list_path = os.path.join(temp_dir, "concat.txt")
        with open(list_path, "w", encoding="utf-8") as handle:
            for row in rows:
                safe = row["video_path"].replace("'", "'\\''")
                handle.write(f"file '{safe}'\n")
        try:
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-loglevel",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    list_path,
                    "-c",
                    "copy",
                    output_path,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            export_mode = "stream_copy"
        except (subprocess.CalledProcessError, FileNotFoundError):
            export_mode = "manifest_fallback"
            output_path = os.path.join(output_dir, f"{export_id}.m3u8")
            with open(output_path, "w", encoding="utf-8") as handle:
                handle.write("#EXTM3U\n")
                for row in rows:
                    handle.write(
                        f"#EXTINF:10,{row['scene_id']}\n"
                        f"/api/v1/projects/{project_id}/scenes/{row['scene_id']}/video/stream\n"
                    )

    connection = _connect()
    try:
        connection.execute(
            "INSERT INTO full_movie_exports "
            "(export_id, project_id, status, progress, scene_count, video_path, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (export_id, project_id, "completed", 100.0, len(rows), output_path, _now(), _now()),
        )
        connection.commit()
    finally:
        connection.close()

    return {
        "status": "started",
        "export_id": export_id,
        "project_id": project_id,
        "scene_count": len(rows),
        "export_mode": export_mode,
    }


def _get_export_row(project_id: str, export_id: Optional[str] = None) -> sqlite3.Row:
    connection = _connect()
    try:
        if export_id:
            row = connection.execute(
                "SELECT * FROM full_movie_exports WHERE export_id = ? AND project_id = ?",
                (export_id, project_id),
            ).fetchone()
        else:
            row = connection.execute(
                "SELECT * FROM full_movie_exports WHERE project_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (project_id,),
            ).fetchone()
    finally:
        connection.close()
    if not row:
        raise JobNotFound("Export tidak ditemukan")
    return row


def get_export_download_path(project_id: str, export_id: Optional[str] = None) -> str:
    row = _get_export_row(project_id, export_id)
    video_path = row["video_path"]
    if not video_path or not os.path.exists(video_path):
        raise JobNotFound("File export tidak ditemukan")
    return video_path


def get_export_status(project_id: str, export_id: Optional[str] = None) -> Dict[str, Any]:
    row = _get_export_row(project_id, export_id)

    return {
        "export_id": row["export_id"],
        "project_id": row["project_id"],
        "status": row["status"],
        "progress": row["progress"],
        "scene_count": row["scene_count"],
        "video_path": row["video_path"],
        "error_message": row["error_message"],
        "export_mode": (
            "manifest_fallback"
            if (row["video_path"] or "").endswith(".m3u8")
            else "stream_copy"
        ),
        "download_url": (
            f"/api/v1/projects/{project_id}/export-full-movie/download?export_id={row['export_id']}"
        ),
    }
