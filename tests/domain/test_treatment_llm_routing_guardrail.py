"""Treatment LLM routing guardrail: complete generate-page cards are honoured.

Operator decision (2026-12-18): a COMPLETE browser LLM card (base_url +
api_key + model, e.g. https://api.meta.ai/v1 with muse-ember-1.1) is the
routing the generate page asked for, so treatment/scene/act/range/director
writers receive it as-is. Inside the engine, an off-router card still
rotates to the configured 9Router combos on failure. PARTIAL cards keep
the Agent-2 guardrails: scene writers drop overrides whose base_url is
outside the configured 9Router (or whose model is unknown) and fall back
to phase routing; treatment falls back to full default backend routing.

All handlers are called directly with mocked session/engine/director,
following test_generate_scene_range.py and
test_treatment_transaction_safety.py. No live LLM calls are made.
"""

import asyncio
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from backend.app.api.v1 import scenes as scenes_api
from backend.app.api.v1.scenes import (
    BlueprintActGenerateRequest,
    BlueprintGenerateRangeRequest,
    BlueprintTreatmentRequest,
    LlmConfigOverride,
    _engine_kwargs_from_llm_config,
    generate_blueprint_act,
    generate_blueprint_range,
    generate_blueprint_treatment,
    generate_blueprint_treatment_variants,
)
from backend.app.core.config import get_settings
from backend.app.domain.screenwriter import PolyaScreenwriterEngine

CARD_BASE_URL = "https://api.meta.ai/v1"
CARD_MODEL = "muse-ember-1.1"
CARD_KEY = "dummy"
CARD_KWARGS = {"base_url": CARD_BASE_URL, "api_key": CARD_KEY, "model": CARD_MODEL}


def _card_cfg():
    return LlmConfigOverride(base_url=CARD_BASE_URL, api_key=CARD_KEY, model=CARD_MODEL)


# --- helper / engine level -----------------------------------------------------


def test_default_engine_treatment_phase_uses_backend_routing_not_card_values():
    settings = get_settings()
    # The helper still maps overrides for scene/act/range phases...
    assert _engine_kwargs_from_llm_config(_card_cfg()) == CARD_KWARGS
    overridden = PolyaScreenwriterEngine(**_engine_kwargs_from_llm_config(_card_cfg()))
    assert overridden.base_url == CARD_BASE_URL
    assert overridden._phase_model("scene") == CARD_MODEL
    assert overridden._phase_model("treatment") == CARD_MODEL
    # ...while a default-built engine (what treatment now gets) routes the
    # treatment phase to the configured backend treatment model over the
    # effective backend base/key, with no card values involved.
    default_engine = PolyaScreenwriterEngine()
    assert default_engine.base_url == settings.effective_llm_base_url
    assert default_engine.base_url != CARD_BASE_URL
    assert default_engine.api_key != CARD_KEY
    assert default_engine._explicit_model_override is False
    assert default_engine._phase_model("treatment") == settings.screenwriter_model_treatment
    assert default_engine._phase_model("treatment") != CARD_MODEL


# --- fakes shared by handler tests ----------------------------------------------


class _FakeColdOpen:
    def model_dump(self, mode=None):
        return {"enabled": False}


class _FakeContract:
    class _Cfg:
        cold_open = _FakeColdOpen()
        structure_type = "4_act"

    class _Overrides:
        target_style_code = None

    class _QC:
        def model_dump(self, mode=None):
            return {}

    screenwriter_config = _Cfg()
    user_overrides = _Overrides()
    qc_thresholds = _QC()

    def model_dump(self, mode=None):
        return {"preset_id": "fake-contract"}


class _FakeResult:
    def scalar_one_or_none(self):
        return None

    def scalars(self):
        return self

    def all(self):
        return []

    def scalar(self):
        return 0


class _RecordingEngine:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.calls = []
        _RecordingEngine.instances.append(self)

    async def generate_master_treatment(self, **_kwargs):
        self.calls.append("treatment")
        return {"title": "Auto Treatment", "acts": [{"act_number": 1}], "rag_telemetry": []}

    async def generate_treatment_variants(self, **_kwargs):
        self.calls.append("variants")
        return [{"title": "Variant 1", "rag_telemetry": []}]

    async def generate_scene_range(self, *_args, **_kwargs):
        self.calls.append("range")
        return {
            "scenes": [
                {
                    "scene_number": n,
                    "slugline": f"INT. PLACE {n} - DAY",
                    "narrative_goal": f"Hero acts in scene {n}",
                    "dialogue": f"Line for scene {n}.",
                    "is_fallback": False,
                    "scene_metadata": {},
                }
                for n in (1, 2)
            ],
            "act_summary": "Range summary.",
            "rag_telemetry": [],
            "scene_beat_sheet": [],
            "model_provenance": {"phase": "scene"},
        }

    async def generate_act_scenes(self, **_kwargs):
        self.calls.append("act")
        return {
            "scenes": [
                {
                    "scene_number": 1,
                    "slugline": "INT. PLACE 1 - DAY",
                    "narrative_goal": "Hero acts in scene 1",
                    "dialogue": "Line for scene 1.",
                    "is_fallback": False,
                    "scene_metadata": {},
                }
            ],
            "act_summary": "Act summary.",
            "rag_telemetry": [],
            "scene_beat_sheet": [],
        }


class _FakeDirector:
    def __init__(self, *_args, **_kwargs):
        pass

    async def plan_act_shots(self, **_kwargs):
        return {
            "shots_by_scene": {},
            "rag_telemetry": [],
            "batches_executed": 0,
            "repaired_scenes": [],
        }


def _project(settings=None):
    project = MagicMock()
    project.id = uuid.uuid4()
    project.title = "Fake Film"
    project.settings = {} if settings is None else settings
    project.target_style_code = "#Style 01"
    return project


def _session():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_FakeResult())
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.add = MagicMock()
    session.add_all = MagicMock()
    return session


def _patched(project, engine_cls=_RecordingEngine, contract="fake"):
    """ExitStack with the handler dependencies mocked; caller uses `with stack:`."""
    stack = ExitStack()
    stack.enter_context(
        patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=project))
    )
    stack.enter_context(
        patch.object(scenes_api, "_load_cast_with_states", new=AsyncMock(return_value=([], [], {})))
    )
    stack.enter_context(
        patch.object(
            scenes_api,
            "_resolve_project_context_resilient",
            return_value=(SimpleNamespace(master_style_code="#Style 01"), None),
        )
    )
    contract_value = _FakeContract() if contract == "fake" else None
    stack.enter_context(
        patch.object(
            scenes_api,
            "_resolve_active_blueprint_contract",
            new=AsyncMock(return_value=contract_value),
        )
    )
    stack.enter_context(patch.object(scenes_api, "PolyaScreenwriterEngine", engine_cls))
    stack.enter_context(patch.object(scenes_api, "PolyaDirectorBlueprintEngine", _FakeDirector))
    stack.enter_context(patch.object(scenes_api, "flag_modified", lambda *a, **k: None))
    stack.enter_context(patch.object(scenes_api, "get_style_family", lambda *a, **k: "test_family"))
    stack.enter_context(
        patch.object(scenes_api, "effective_project_rag_techniques", lambda *a, **k: [])
    )
    stack.enter_context(
        patch.object(scenes_api, "stamp_shot_cast_bindings_async", new=AsyncMock())
    )
    stack.enter_context(
        patch.object(scenes_api, "stamp_scenes_cast_bindings_async", new=AsyncMock(return_value=0))
    )
    return stack


def _instances_by_call(call):
    return [e for e in _RecordingEngine.instances if call in e.calls]


# --- treatment handler ------------------------------------------------------------


def test_treatment_handler_honors_complete_meta_card():
    _RecordingEngine.instances = []
    project = _project()
    session = _session()
    payload = BlueprintTreatmentRequest(total_scenes=12, llm_config=_card_cfg(), allow_cast_generation=True)
    with _patched(project):
        result = asyncio.run(
            generate_blueprint_treatment(
                "project-1", payload, current_user=MagicMock(), session=session
            )
        )
    assert len(_RecordingEngine.instances) == 1
    treatment_engine = _instances_by_call("treatment")[0]
    # Complete card (base+key+model) is honoured as the operator set it.
    assert treatment_engine.kwargs == CARD_KWARGS
    assert result["data"]["title"] == "Auto Treatment"
    assert CARD_KEY not in str(result)


def test_treatment_variants_handler_honors_complete_meta_card():
    _RecordingEngine.instances = []
    project = _project()
    session = _session()
    payload = BlueprintTreatmentRequest(total_scenes=12, llm_config=_card_cfg(), allow_cast_generation=True)
    with _patched(project):
        result = asyncio.run(
            generate_blueprint_treatment_variants(
                "project-1", payload, current_user=MagicMock(), session=session
            )
        )
    assert len(_RecordingEngine.instances) == 1
    assert _RecordingEngine.instances[0].kwargs == CARD_KWARGS
    assert _instances_by_call("variants")
    assert result["data"]["variants"][0]["title"] == "Variant 1"


# --- generate-range: auto-treatment split, range override preserved ----------------


def test_generate_range_auto_treatment_honors_complete_card():
    _RecordingEngine.instances = []
    project = _project(settings={})  # no treatment stored -> auto-treatment branch
    session = _session()
    payload = BlueprintGenerateRangeRequest(
        start_scene=1, end_scene=2, total_scenes=50, llm_config=_card_cfg(), allow_cast_generation=True
    )
    with _patched(project, contract=None):
        result = asyncio.run(
            generate_blueprint_range(
                "project-1", payload, current_user=MagicMock(), session=session
            )
        )
    treatment_engines = _instances_by_call("treatment")
    range_engines = _instances_by_call("range")
    assert treatment_engines and range_engines
    # Treatment engine: complete card honoured as the operator set it.
    assert treatment_engines[0].kwargs == CARD_KWARGS
    # Range writer: complete card honoured as-is (off-router fallback to
    # 9Router combos happens inside the engine on failure).
    assert range_engines[0].kwargs == CARD_KWARGS
    assert treatment_engines[0] is not range_engines[0]
    assert result["data"]["scenes_generated"] == 2


def test_generate_range_existing_treatment_keeps_override_single_writer():
    _RecordingEngine.instances = []
    project = _project(
        settings={
            "treatment": {
                "title": "Existing",
                "total_scenes": 50,
                "acts": [{"act_number": 1}],
                "structure_type": "4_act",
                "act_summaries": {},
            }
        }
    )
    session = _session()
    payload = BlueprintGenerateRangeRequest(
        start_scene=1, end_scene=2, total_scenes=50, llm_config=_card_cfg(), allow_cast_generation=True
    )
    with _patched(project, contract=None):
        result = asyncio.run(
            generate_blueprint_range(
                "project-1", payload, current_user=MagicMock(), session=session
            )
        )
    # Existing treatment carries its total_scenes, so it is not stale for
    # the same total: only the range writer is built, and a complete
    # generate-page card is honoured as-is (off-router fallback to the
    # configured 9Router combos happens inside the engine on failure).
    assert len(_RecordingEngine.instances) == 1
    assert _RecordingEngine.instances[0].kwargs == CARD_KWARGS
    assert _instances_by_call("range")
    assert not _instances_by_call("treatment")
    assert result["data"]["scenes_generated"] == 2


# --- generate-act: auto-treatment split, act override preserved ---------------------


def test_generate_act_auto_treatment_honors_complete_card():
    _RecordingEngine.instances = []
    project = _project(settings={})  # no treatment stored -> auto-treatment branch
    session = _session()
    payload = BlueprintActGenerateRequest(
        act_number=1, total_scenes=50, llm_config=_card_cfg(), allow_cast_generation=True
    )
    with _patched(project, contract=None):
        result = asyncio.run(
            generate_blueprint_act(
                "project-1", payload, current_user=MagicMock(), session=session
            )
        )
    treatment_engines = _instances_by_call("treatment")
    act_engines = _instances_by_call("act")
    assert treatment_engines and act_engines
    assert treatment_engines[0].kwargs == CARD_KWARGS
    assert act_engines[0].kwargs == CARD_KWARGS
    assert treatment_engines[0] is not act_engines[0]
    assert result["data"]["scenes_generated"] == 1
