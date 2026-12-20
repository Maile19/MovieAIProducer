"""Tests for Authoritative Scene Scope & Shot Scope Prompt Resolver."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
from backend.app.services.scoped_prompt_resolver import resolve_scoped_image_prompt


import uuid

@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()


def test_resolve_scoped_image_prompt_scene_mode(db_session):
    project_id = str(uuid.uuid4())
    scene = SceneModel(
        project_id=project_id,
        act_number=1,
        scene_number=1,
        slugline="INT. POLYA COMMAND CENTER - NIGHT",
        narrative_goal="Establish high-stakes command room atmosphere.",
        scene_metadata={"environment_tone": "Neon blue rim lights, cold steel panels, holographic displays."},
    )
    db_session.add(scene)
    db_session.commit()

    res = resolve_scoped_image_prompt(
        project_id=project_id,
        scene_id=str(scene.id),
        scope_mode="scene_scope",
        db_session=db_session,
    )

    assert res["scene_id"] == str(scene.id)
    assert "INT. POLYA COMMAND CENTER - NIGHT" in res["prompt"]
    assert "Establish high-stakes command room atmosphere." in res["prompt"]
    assert "Neon blue rim lights" in res["prompt"]
    assert "Completely unretouched raw human skin" in res["prompt"]  # LAYER_1_QUALITY_AND_SKIN_DNA
    assert "airbrushed skin" in res["negative_prompt"]  # FROZEN_NEGATIVE_PROMPT


def test_resolve_scoped_image_prompt_shot_mode(db_session):
    project_id = str(uuid.uuid4())
    scene = SceneModel(
        project_id=project_id,
        act_number=1,
        scene_number=2,
        slugline="EXT. WASTELAND - DAY",
        narrative_goal="Hero stands against toxic dust storms.",
    )
    db_session.add(scene)
    db_session.commit()

    shot = ShotModel(
        scene_id=scene.id,
        shot_number=1,
        camera_code="#Cam 01",
        lens_code="#Lens 50mm",
        comp_code="#Comp Wide",
        light_code="#Light Harsh",
        act_code="#Act 1",
        speed_code="#Speed 24fps",
    )
    setattr(shot, "action_description", "Hero adjusts respirator mask facing the horizon.")
    db_session.add(shot)
    db_session.commit()

    res = resolve_scoped_image_prompt(
        project_id=project_id,
        scene_id=str(scene.id),
        shot_id=str(shot.id),
        scope_mode="shot_scope",
        db_session=db_session,
    )

    assert res["shot_id"] == str(shot.id)
    assert "Shot #1" in res["prompt"]
    assert "#Cam 01" in res["prompt"]
    assert "Hero adjusts respirator mask" in res["prompt"]
    assert "EXT. WASTELAND - DAY" in res["prompt"]


def test_resolve_scoped_image_prompt_missing_scene_raises_422(db_session):
    with pytest.raises(HTTPException) as exc_info:
        resolve_scoped_image_prompt(
            project_id="proj-scope-001",
            scene_id="00000000-0000-0000-0000-000000000000",
            scope_mode="scene_scope",
            db_session=db_session,
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["error_code"] == "SCENE_SCOPE_MISSING"


def test_rejects_scene_from_another_project(db_session):
    scene = SceneModel(project_id=str(uuid.uuid4()), act_number=1, scene_number=3,
                       slugline="INT. ROOM - DAY", narrative_goal="Test.")
    db_session.add(scene)
    db_session.commit()
    with pytest.raises(HTTPException) as exc_info:
        resolve_scoped_image_prompt(project_id=str(uuid.uuid4()), scene_id=str(scene.id),
                                    db_session=db_session)
    assert exc_info.value.detail["error_code"] == "SCENE_PROJECT_MISMATCH"


def test_rejects_shot_belonging_to_another_scene(db_session):
    project_id = str(uuid.uuid4())
    scenes = [SceneModel(project_id=project_id, act_number=1, scene_number=n,
                         slugline="INT. ROOM - DAY", narrative_goal="Test.") for n in (4, 5)]
    db_session.add_all(scenes)
    db_session.flush()
    shot = ShotModel(scene_id=scenes[0].id, shot_number=1)
    db_session.add(shot)
    db_session.commit()
    with pytest.raises(HTTPException) as exc_info:
        resolve_scoped_image_prompt(project_id=project_id, scene_id=str(scenes[1].id),
                                    shot_id=str(shot.id), db_session=db_session)
    assert exc_info.value.detail["error_code"] == "SHOT_SCENE_MISMATCH"


def test_missing_shot_raises_422(db_session):
    scene = SceneModel(project_id=str(uuid.uuid4()), act_number=1, scene_number=6,
                       slugline="INT. ROOM - DAY", narrative_goal="Test.")
    db_session.add(scene)
    db_session.commit()
    with pytest.raises(HTTPException) as exc_info:
        resolve_scoped_image_prompt(project_id=str(scene.project_id), scene_id=str(scene.id),
                                    shot_id=str(uuid.uuid4()), db_session=db_session)
    assert exc_info.value.detail["error_code"] == "SHOT_SCOPE_MISSING"
