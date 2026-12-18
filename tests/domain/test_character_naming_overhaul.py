"""Dynamic character naming overhaul — provider phase, prompt order, dedup.

Covers the 2026-12-16 overhaul spec:
- character_cast phase (temp 0.85-0.9, never gemini-3.5-flash-lite, explicit
  50-Scene provider override respected),
- no static faction-cast names in the screenwriter system prompt or in
  audio_script (cast resolution is dynamic),
- characterization-before-naming schema order with name_rationale,
- cross-project name collision detection with at most one targeted retry.
"""

import asyncio
import inspect
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from backend.app.core.config import get_settings
from backend.app.domain import audio_script
from backend.app.domain.audio_script import AudioScriptCompiler
from backend.app.domain.screenwriter import (
    POLYA_SCREENWRITER_SYSTEM_PROMPT,
    PolyaScreenwriterEngine,
    ProjectNarrativeContext,
    character_name_key,
)

STATIC_CAST_NAMES = [
    "Jareth Thorne",
    "Orin Weaver-Born",
    "Maren Kross",
    "Kiran Brightshield",
    "Soren Ashwood",
    "Bram Hollowed",
    "Vespera Vane",
]


def _context() -> ProjectNarrativeContext:
    return ProjectNarrativeContext(
        project_id="test-project",
        title="Pasang Terakhir di Selat Sunda",
        synopsis=(
            "A lighthouse keeper's daughter charts the flood tide that will "
            "swallow her village before the eclipse festival."
        ),
        genre_tone="Lyrical Coastal Drama",
        master_style_code="#Style 01",
        style_name="Hollywood Cinematic",
        aesthetic_directives="Warm maritime light",
        color_grade_emulation="Teal and amber",
        world_setting="1950s Sunda Strait fishing villages",
    )


def _char_payload(name: str, role: str = "PROTAGONIST") -> dict:
    return {
        "role": role,
        "role_in_story": f"The {role.lower()} who drives the tide conflict",
        "personality_traits": "Patient, stubborn, quietly defiant; flaw: hides fear",
        "character_summary": "Keeper's daughter racing the flood tide.",
        "origin_or_setting": "Sunda Strait fishing village, hereditary lighthouse family",
        "cultural_context": "Coastal Sundanese naming: first name plus family trade name",
        "name_rationale": "A tide-word first name echoes her patience and the sea",
        "name": name,
        "base_visual_prompt": "Woman in her twenties, weathered lighthouse keeper attire",
        "voice_dna_profile": "Low measured coastal cadence",
    }


def _ensemble_payload(first_name: str = "Jane Doe") -> dict:
    roles = ["PROTAGONIST", "ANTAGONIST", "DEUTERAGONIST", "MENTOR", "ALLY"]
    chars = []
    for i, role in enumerate(roles):
        name = first_name if i == 0 else f"Ensemble Person{i}"
        chars.append(_char_payload(name, role))
    return {"cast_rationale": "Tension from tide and family", "characters": chars}


# ---------------------------------------------------------------------------
# Provider phase routing (spec §1)
# ---------------------------------------------------------------------------

def test_character_cast_phase_temperature_and_model():
    engine = PolyaScreenwriterEngine()
    temp = PolyaScreenwriterEngine.PHASE_TEMPERATURES.get("character_cast")
    assert temp is not None and 0.85 <= temp <= 0.9, temp
    routed = engine._phase_model("character_cast")
    assert "flash-lite" not in routed.lower(), routed
    settings = get_settings()
    assert routed == str(settings.screenwriter_model_character_cast)


def test_character_cast_respects_explicit_provider_model():
    # The 50-Scene card override (e.g. NineRouter combo "muse") must win.
    engine = PolyaScreenwriterEngine(model="muse")
    assert engine._phase_model("character_cast") == "muse"


def test_character_cast_never_uses_flash_lite_even_if_overridden():
    engine = PolyaScreenwriterEngine(model="gemini/gemini-3.5-flash-lite")
    routed = engine._phase_model("character_cast")
    assert "flash-lite" not in routed.lower(), routed


# ---------------------------------------------------------------------------
# Static name anchors removed (spec §2)
# ---------------------------------------------------------------------------

def test_system_prompt_has_no_static_cast_names():
    for full_name in STATIC_CAST_NAMES:
        assert full_name not in POLYA_SCREENWRITER_SYSTEM_PROMPT, full_name


def test_audio_script_has_no_static_cast_tables():
    assert not hasattr(audio_script, "_CAST_FIRST_NAME_TO_FULL")
    assert not hasattr(audio_script, "_NAME_ALIASES")
    source = inspect.getsource(audio_script)
    for full_name in STATIC_CAST_NAMES:
        assert full_name not in source, full_name


def test_audio_script_resolves_speakers_dynamically():
    script_data = {
        "project_title": "Pasang Terakhir",
        "cues": [
            {
                "cue_number": 1, "act_number": 1, "scene_number": 1,
                "slugline": "EXT. JETTY - DAWN", "shot_number": 1,
                "speaker": "Zoya Rahman", "active_state_code": "#State 01",
                "emotion_cue": "Calm", "voice_profile": "Low cadence",
                "start_seconds": 0.0, "end_seconds": 4.0,
                "transition_type": "NONE", "audio_lead_seconds": 0.0,
                "prosody_rate": "100%", "prosody_pitch": "0st",
                "word_count": 3, "estimated_duration_seconds": 2.0,
                "speaking_rate_wps": 2.8,
                "text": "Zoya, we must light the lamp before the tide turns tonight.",
                "is_sfx": False,
            },
            {
                "cue_number": 2, "act_number": 1, "scene_number": 1,
                "slugline": "EXT. JETTY - DAWN", "shot_number": 2,
                "speaker": "", "active_state_code": "#State 01",
                "emotion_cue": "Calm", "voice_profile": "Low cadence",
                "start_seconds": 5.0, "end_seconds": 9.0,
                "transition_type": "NONE", "audio_lead_seconds": 0.0,
                "prosody_rate": "100%", "prosody_pitch": "0st",
                "word_count": 5, "estimated_duration_seconds": 3.0,
                "speaking_rate_wps": 2.8,
                "text": "[ACTION: Zoya raises the storm lantern above the harbour steps]",
                "is_sfx": True,
            },
        ],
    }
    srt = AudioScriptCompiler.export_clean_srt(script_data, include_sfx=True)
    # Speaker resolved from the script's own cast, not any static table.
    assert "Zoya Rahman:" in srt
    # Self-address vocative stripped dynamically (", Zoya" removed).
    assert "Zoya Rahman: we must light the lamp" in srt


# ---------------------------------------------------------------------------
# Schema order + name key normalization (spec §3, §4)
# ---------------------------------------------------------------------------

def test_character_name_key_variants():
    assert character_name_key("Dr. Jane Doe") == character_name_key(" jane  doe ")
    assert character_name_key("Jane Doe") == character_name_key("Doe, Jane")
    assert character_name_key("JANE DOE") == character_name_key("jane-doe")
    assert character_name_key("Jane Doe") != character_name_key("Jane Smith")


def test_cast_schema_order_and_forbidden_injection():
    engine = PolyaScreenwriterEngine()
    captured = {}

    async def fake_call(messages, **kwargs):
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return _ensemble_payload()

    engine._call_llm = fake_call  # type: ignore[method-assign]
    result = asyncio.run(
        engine.generate_cast_ensemble(
            _context(), forbidden_names=["Jane Doe", "Existing Persona"]
        )
    )
    assert captured["kwargs"].get("phase") == "character_cast"
    user_prompt = captured["messages"][1]["content"]
    # Cross-project forbidden block injected.
    assert "Existing Persona" in user_prompt
    # Characterization precedes naming in the schema example.
    order = [
        user_prompt.index('"role_in_story"'),
        user_prompt.index('"personality_traits"'),
        user_prompt.index('"character_summary"'),
        user_prompt.index('"origin_or_setting"'),
        user_prompt.index('"cultural_context"'),
        user_prompt.index('"name_rationale"'),
        user_prompt.index('"name":'),
    ]
    assert order == sorted(order), order
    # Naming derivation fields survive normalization.
    first = result.characters[0]
    assert first.name_rationale
    assert first.origin_or_setting
    assert first.personality_traits


# ---------------------------------------------------------------------------
# Dedup + at most one targeted retry (spec §4)
# ---------------------------------------------------------------------------

def test_generate_one_retries_once_on_forbidden_name():
    engine = PolyaScreenwriterEngine()
    calls: list[dict] = []

    async def fake_call(messages, **kwargs):
        calls.append({"messages": messages, "kwargs": kwargs})
        if len(calls) == 1:
            return _char_payload("jane doe")  # variant of forbidden "Dr. Jane Doe"
        return _char_payload("Kirana Maheswari")

    engine._call_llm = fake_call  # type: ignore[method-assign]
    result = asyncio.run(
        engine.generate_one_character(
            _context(),
            sibling_characters=[{"name": "Sibling One", "role": "ALLY", "base_prompt": "x"}],
            forbidden_names=["Dr. Jane Doe"],
        )
    )
    assert result.name == "Kirana Maheswari"
    assert len(calls) == 2
    assert calls[0]["kwargs"].get("phase") == "character_cast"
    correction = calls[1]["messages"][-1]["content"]
    assert "jane doe" in correction.lower()


def test_generate_cast_fallback_rename_never_recycles_forbidden():
    engine = PolyaScreenwriterEngine()
    call_count = {"n": 0}

    async def always_colliding(messages, **kwargs):
        call_count["n"] += 1
        return _ensemble_payload(first_name="Jane Doe")

    engine._call_llm = always_colliding  # type: ignore[method-assign]
    result = asyncio.run(
        engine.generate_cast_ensemble(_context(), forbidden_names=["Jane Doe"])
    )
    # First attempt + at most one targeted retry, then fallback rename.
    assert call_count["n"] == 2
    names = [c.name for c in result.characters]
    keys = [character_name_key(n) for n in names]
    assert character_name_key("Jane Doe") not in keys
    assert len(set(keys)) == len(keys), names


def test_cast_intra_ensemble_duplicates_are_made_unique():
    engine = PolyaScreenwriterEngine()

    async def fake_call(messages, **kwargs):
        payload = _ensemble_payload(first_name="Repeat Name")
        payload["characters"][1]["name"] = "Repeat Name"
        return payload

    engine._call_llm = fake_call  # type: ignore[method-assign]
    result = asyncio.run(engine.generate_cast_ensemble(_context()))
    keys = [character_name_key(c.name) for c in result.characters]
    assert len(set(keys)) == len(keys)


# ---------------------------------------------------------------------------
# Bible: cross-project capture before replace + procedural avoidance (spec §4)
# ---------------------------------------------------------------------------

def test_procedural_generator_avoids_used_names():
    from backend.app.api.v1.bible import (
        CharacterAutoGenerateDraft,
        _procedural_character_generator,
    )

    draft = CharacterAutoGenerateDraft()
    collected = set()
    for _ in range(12):
        out = _procedural_character_generator(
            "Some Film", "A coastal drama", "Drama", "Hollywood Cinematic",
            draft, "all",
        )
        collected.add(character_name_key(out["name"]))
    out = _procedural_character_generator(
        "Some Film", "A coastal drama", "Drama", "Hollywood Cinematic",
        draft, "all", avoid_names=list(collected),
    )
    assert character_name_key(out["name"]) not in collected


def test_generate_cast_captures_names_before_replace_and_uses_card_config(
    client, auth_headers
):
    from backend.app.domain.screenwriter import CastEnsembleData
    from backend.app.infrastructure.database.models.character import CharacterModel
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    create_res = client.post(
        "/api/v1/projects",
        headers=auth_headers,
        json={
            "title": f"Dedup Probe {uuid.uuid4().hex[:6]}",
            "settings": {
                "synopsis": "A ferry captain races a storm to evacuate an island.",
                "genre": "Drama",
            },
        },
    )
    assert create_res.status_code == 201, create_res.text
    project_id = create_res.json()["data"]["id"]

    settings = get_settings()
    engine_db = create_engine(f"sqlite:///{settings.database_path}")
    with Session(engine_db) as session:
        session.add(
            CharacterModel(
                id=uuid.uuid4(),
                project_id=uuid.UUID(project_id),
                name="Existing Persona",
                role="PROTAGONIST",
                base_prompt="Ferry captain portrait",
                dna_seed=123456,
                created_at=datetime.now(timezone.utc),
            )
        )
        session.commit()
    engine_db.dispose()

    fresh = CastEnsembleData.model_validate(
        {
            "cast_rationale": "Storm tension",
            "characters": [
                {
                    **_char_payload(f"Fresh Cast {i}", role),
                    "states": [
                        {
                            "state_number": n,
                            "state_label": f"Stage {n}",
                            "wardrobe": "w",
                            "physical_damage": "d",
                            "emotional_anchor": "e",
                        }
                        for n in range(1, 6)
                    ],
                }
                for i, role in enumerate(
                    ["PROTAGONIST", "ANTAGONIST", "DEUTERAGONIST", "MENTOR", "ALLY"]
                )
            ],
        }
    )

    with patch(
        "backend.app.domain.screenwriter.PolyaScreenwriterEngine.generate_cast_ensemble",
        new=AsyncMock(return_value=fresh),
    ) as mock_gen:
        res = client.post(
            f"/api/v1/projects/{project_id}/characters/generate-cast",
            headers=auth_headers,
            json={
                "replace_existing": True,
                "llm_config": {
                    "provider_name": "NineRouter",
                    "base_url": "http://127.0.0.1:8080/v1",
                    "api_key": "",
                    "model": "muse",
                },
            },
        )
    assert res.status_code == 201, res.text
    call = mock_gen.call_args
    # Names captured BEFORE replace_existing deletion are forbidden.
    forbidden = call.kwargs.get("forbidden_names") or []
    assert any(character_name_key(n) == character_name_key("Existing Persona") for n in forbidden)
    # Naming derivation fields + 50-Scene card routing persisted in metadata.
    meta = res.json()["data"][0]["sheet_metadata"]
    assert meta.get("name_rationale")
    assert meta.get("llm_provenance", {}).get("model") == "muse"
    assert meta.get("llm_provenance", {}).get("phase") == "character_cast"
