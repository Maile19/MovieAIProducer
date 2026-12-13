from fastapi import APIRouter

from backend.app.api.flow import router as flow_router
from backend.app.api.v1.audio import router as audio_router
from backend.app.api.v1.auth import router as auth_router
from backend.app.api.v1.bible import router as bible_router
from backend.app.api.v1.catalog import router as catalog_router
from backend.app.api.v1.character_bank import router as character_bank_router
from backend.app.api.v1.export import router as export_router
from backend.app.api.v1.presets import router as presets_router
from backend.app.api.v1.previews import router as previews_router
from backend.app.api.v1.projects import router as projects_router
from backend.app.api.v1.qc import router as qc_router
from backend.app.api.v1.render_batches import router as render_batches_router
from backend.app.api.v1.scenes import router as scenes_router
from backend.app.api.v1.screenwriter_blueprints import router as screenwriter_blueprints_router
from backend.app.api.v1.shots import router as shots_router
from backend.app.api.v1.transpile import router as transpile_router
from backend.app.api.v1.hermes_nova import router as hermes_nova_router
from backend.app.api.v1.isolated_training import router as isolated_training_router
from backend.app.api.v1.look_dev import router as look_dev_router
from backend.app.api.v1.render_settings import router as render_settings_router
from backend.app.api.v1.render_jobs import router as render_jobs_router
from backend.app.api.v1.providers import router as providers_router
from backend.app.api.v1.training import router as training_router
from backend.app.api.v1.video_portals import router as video_portals_router
from backend.app.api.v1.continuous_chains import router as continuous_chains_router

v1_router = APIRouter(prefix="/api/v1")

v1_router.include_router(auth_router)
v1_router.include_router(projects_router)
v1_router.include_router(render_settings_router)
v1_router.include_router(video_portals_router)
v1_router.include_router(render_jobs_router)
v1_router.include_router(providers_router)
v1_router.include_router(training_router)
v1_router.include_router(isolated_training_router)
v1_router.include_router(presets_router)
v1_router.include_router(bible_router)
v1_router.include_router(character_bank_router)
v1_router.include_router(look_dev_router)
v1_router.include_router(screenwriter_blueprints_router)
v1_router.include_router(scenes_router)
v1_router.include_router(shots_router)
v1_router.include_router(catalog_router)
v1_router.include_router(transpile_router)
v1_router.include_router(qc_router)
v1_router.include_router(export_router)
v1_router.include_router(audio_router)
v1_router.include_router(previews_router)
v1_router.include_router(render_batches_router)
v1_router.include_router(flow_router)
v1_router.include_router(hermes_nova_router)
v1_router.include_router(continuous_chains_router)

__all__ = ["v1_router"]
