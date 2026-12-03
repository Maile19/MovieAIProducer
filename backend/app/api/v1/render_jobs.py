import os
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from backend.app.services.video_orchestrator import (
    VideoPipelineError,
    get_audio_path,
    get_job_status,
    get_video_path,
    start_render_job,
)

router = APIRouter(prefix="/projects", tags=["Video Rendering"])


class RenderVideoRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    engine: Optional[str] = None
    provider_key: str
    prompt: Optional[str] = None
    dialogue: Optional[str] = None
    shot1_action: Optional[str] = None
    shot2_action: Optional[str] = None
    shot3_action: Optional[str] = None
    flow_images: Dict[str, Any] = {}
    audio_url: Optional[str] = None
    audio_path: Optional[str] = None
    use_elevenlabs_audio: bool = True
    duration: int = 10
    resolution: str = "1080p"
    fps: int = 30


def _http_error(error: VideoPipelineError) -> HTTPException:
    detail: Any = str(error)
    if error.details:
        detail = {"message": str(error), **error.details}
    return HTTPException(status_code=error.status_code, detail=detail)


@router.post(
    "/{project_id}/scenes/{scene_id}/render-video",
    status_code=status.HTTP_202_ACCEPTED,
)
async def render_video(
    project_id: str,
    scene_id: str,
    payload: RenderVideoRequest,
) -> Dict[str, Any]:
    try:
        return await run_in_threadpool(
            start_render_job,
            project_id,
            scene_id,
            payload.model_dump(),
        )
    except VideoPipelineError as error:
        raise _http_error(error) from error


@router.get(
    "/{project_id}/scenes/{scene_id}/video-status",
    status_code=status.HTTP_200_OK,
)
async def get_video_status(
    project_id: str,
    scene_id: str,
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    try:
        return await run_in_threadpool(get_job_status, project_id, scene_id, job_id)
    except VideoPipelineError as error:
        raise _http_error(error) from error


@router.get(
    "/{project_id}/scenes/{scene_id}/audio/stream",
    status_code=status.HTTP_200_OK,
)
async def get_scene_audio_stream(project_id: str, scene_id: str):
    try:
        audio_path = await run_in_threadpool(get_audio_path, project_id, scene_id)
    except VideoPipelineError as error:
        raise _http_error(error) from error
    return FileResponse(audio_path, media_type="audio/mpeg")


@router.get(
    "/{project_id}/scenes/{scene_id}/video/stream",
    status_code=status.HTTP_200_OK,
)
async def get_video_stream(
    project_id: str,
    scene_id: str,
    job_id: Optional[str] = None,
    download: bool = False,
):
    try:
        video_path = await run_in_threadpool(get_video_path, project_id, scene_id, job_id)
    except VideoPipelineError as error:
        raise _http_error(error) from error
    if download:
        return FileResponse(video_path, media_type="video/mp4", filename=os.path.basename(video_path))
    return FileResponse(video_path, media_type="video/mp4")
