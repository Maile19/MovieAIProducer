import hashlib
import json

import pytest

from backend.workers.flow_image_worker import _execution_prompt_from_job


class Job(dict):
    pass


def _envelope(prompt: str) -> dict:
    snapshot = {
        "final_prompt": prompt,
        "final_prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "negative_prompt": "avoid artifacts",
        "seed": 12,
        "aspect_ratio": "16:9",
        "anchor_refs": ["/refs/hero.png"],
        "anchor_status": "present",
        "compiler_version": "flow-image-v2",
    }
    digest = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    snapshot["snapshot_hash"] = digest
    return snapshot


def _job(prompt: str) -> Job:
    snap = _envelope(prompt)
    return Job(
        prompt=prompt, prompt_snapshot=snap,
        prompt_snapshot_hash=snap["snapshot_hash"],
        final_prompt_sha256=snap["final_prompt_sha256"],
        negative_prompt_snapshot=snap["negative_prompt"],
        seed=snap["seed"], aspect_ratio=snap["aspect_ratio"],
        anchor_refs_json=snap["anchor_refs"],
        anchor_status_json=snap["anchor_status"],
        compiler_version=snap["compiler_version"],
    )


def test_snapshot_job_verifies_full_envelope_and_returns_exact_prompt():
    prompt = "Canonical compiled prompt\nwith lines"
    assert _execution_prompt_from_job(_job(prompt)) == prompt


def test_prompt_or_snapshot_hash_mismatch_fails_closed():
    job = _job("Canonical")
    job["prompt"] = "tampered"
    with pytest.raises(ValueError, match="Prompt hash"):
        _execution_prompt_from_job(job)

    job = _job("Canonical")
    job["prompt_snapshot_hash"] = "bad"
    with pytest.raises(ValueError, match="snapshot"):
        _execution_prompt_from_job(job)


@pytest.mark.parametrize(("row_key", "snapshot_key", "bad_value"), [
    ("negative_prompt_snapshot", "negative_prompt", "changed negative"),
    ("seed", "seed", 99),
    ("aspect_ratio", "aspect_ratio", "9:16"),
    ("anchor_refs_json", "anchor_refs", ["/refs/other.png"]),
    ("anchor_status_json", "anchor_status", {"status": "anchor_degraded"}),
    ("compiler_version", "compiler_version", "other-version"),
])
def test_execution_field_mismatch_fails_closed(row_key, snapshot_key, bad_value):
    job = _job("Canonical")
    job[row_key] = bad_value
    with pytest.raises(ValueError, match="differs|snapshot"):
        _execution_prompt_from_job(job)


def test_snapshot_hash_is_verified_even_when_prompt_matches():
    job = _job("Canonical")
    job["prompt_snapshot"]["seed"] = 13
    with pytest.raises(ValueError, match="snapshot"):
        _execution_prompt_from_job(job)


def test_legacy_job_uses_stored_prompt():
    assert _execution_prompt_from_job(Job(prompt="legacy unchanged")) == "legacy unchanged"


def test_malformed_snapshot_json_and_none_prompt_fail_closed_as_deterministic():
    from backend.workers import flow_image_worker as fiw

    bad_json_job = _job("Canonical")
    bad_json_job["prompt_snapshot"] = "{invalid-json"
    with pytest.raises(ValueError, match="Prompt snapshot is invalid JSON") as exc_info:
        _execution_prompt_from_job(bad_json_job)
    code, status_code, flags = fiw._classify_attempt_error(exc_info.value, str(exc_info.value))
    assert code == "SNAPSHOT_MISMATCH"
    assert status_code == 400
    assert flags.get("is_prompt_rejected") is True

    none_prompt_job = _job("Canonical")
    none_prompt_job["prompt"] = None
    with pytest.raises(ValueError, match="Stored prompt differs from snapshot final_prompt") as exc_info2:
        _execution_prompt_from_job(none_prompt_job)
    code2, status_code2, flags2 = fiw._classify_attempt_error(exc_info2.value, str(exc_info2.value))
    assert code2 == "SNAPSHOT_MISMATCH"
    assert status_code2 == 400
    assert flags2.get("is_prompt_rejected") is True


def test_snapshot_mismatch_never_penalizes_or_fails_over_five_accounts(tmp_path):
    import sqlite3
    from datetime import datetime, timezone
    from backend.workers import flow_image_worker as fiw

    db_path = tmp_path / "five_acc_snapshot.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE flow_accounts (
            id INTEGER PRIMARY KEY,
            label TEXT,
            status TEXT,
            cooldown_until TEXT,
            consecutive_failures INTEGER DEFAULT 0,
            last_error TEXT,
            last_used_at TEXT,
            updated_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE flow_image_jobs (
            id TEXT PRIMARY KEY,
            status TEXT,
            retry_count INTEGER DEFAULT 0,
            max_retries INTEGER DEFAULT 4,
            preferred_account_id INTEGER,
            error_message TEXT,
            debug_screenshot_url TEXT,
            completed_at TEXT,
            failed_account_ids TEXT DEFAULT '[]'
        )
        """
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    for acc_id in range(1, 6):
        conn.execute(
            "INSERT INTO flow_accounts (id, label, status, consecutive_failures, updated_at) VALUES (?, ?, 'active', 0, ?)",
            (acc_id, f"Akun Pro {acc_id}", now_iso),
        )
    conn.execute(
        "INSERT INTO flow_image_jobs (id, status, retry_count, max_retries, failed_account_ids) VALUES ('j-snap-1', 'processing', 0, 4, '[]')"
    )
    conn.commit()

    err_msg = "Stored prompt differs from snapshot final_prompt"
    code, http_status, flags = fiw._classify_attempt_error(ValueError(err_msg), err_msg)
    assert code == "SNAPSHOT_MISMATCH"
    assert http_status == 400
    assert flags == {"is_prompt_rejected": True}

    outcome = fiw.handle_job_failure_and_failover(conn, "j-snap-1", 1, err_msg, **flags)
    assert outcome == "failed"

    job = conn.execute("SELECT status, retry_count, error_message, failed_account_ids FROM flow_image_jobs WHERE id = 'j-snap-1'").fetchone()
    assert job["status"] == "failed"
    assert job["retry_count"] == 0
    assert "PROMPT_REJECTED" in job["error_message"]
    assert "Stored prompt differs from snapshot final_prompt" in job["error_message"]
    assert job["failed_account_ids"] in ("[]", None)

    accounts = conn.execute("SELECT id, status, consecutive_failures, cooldown_until, last_error FROM flow_accounts ORDER BY id").fetchall()
    assert len(accounts) == 5
    for acc in accounts:
        assert acc["status"] == "active"
        assert acc["consecutive_failures"] == 0
        assert acc["cooldown_until"] is None
        assert acc["last_error"] is None
    conn.close()


def test_google_flow_transpile_and_snapshot_fold_negative_and_narrative_cues():
    from backend.app.domain.flow_image_prompt_compiler import (
        MAX_PROMPT_CHARS,
        compile_flow_image_prompt,
        flow_job_provenance_fields,
    )
    from backend.app.domain.transpiler import LivePromptTranspiler

    res = LivePromptTranspiler.transpile(
        provider_target="google_flow",
        style_code="#Style 01",
        camera_code="#Cam 01",
        lens_code="#Lens 01",
        comp_code="#Comp 01",
        light_code="#Light 01",
        act_code="#Act 01",
        speed_code="#Speed 01",
        character_name="Aria",
        character_dna="tall detective in trench coat",
        slugline="INT. SUBWAY PLATFORM - NIGHT",
        narrative_goal="Aria confronts the informant",
        env_dna="rain-slicked tiled station",
        fg_description="steam rising from grate",
        bg_description="flickering neon exit sign",
        dialogue="You knew he was on that train.",
        transition_type="J_CUT",
        audio_lead_seconds=1.5,
        duration_seconds=8.0,
        genre="noir thriller",
        act_number=1,
        cold_open=True,
        dramatic_beat="Inciting confrontation",
        subtext="Masking panic with calm authority",
    )
    pos = res["positive_prompt"]
    assert "[COLD OPEN]" in pos
    assert "Act 1" in pos
    assert "Genre: noir thriller" in pos
    assert "Beat: Inciting confrontation" in pos
    assert "Subtext: Masking panic with calm authority" in pos
    assert 'Dialogue cue: "You knew he was on that train."' in pos
    assert "Pacing: 8.0s (J_CUT, lead 1.5s)" in pos
    assert "rain-slicked tiled station" in pos
    assert "Foreground: steam rising from grate" in pos
    assert "Background: flickering neon exit sign" in pos

    compiled = compile_flow_image_prompt(
        raw_prompt=pos,
        negative_prompt=res["negative_prompt"],
        scope_mode="single_block",
        seed=42,
        aspect_ratio="16:9",
        anchors=["/tmp/ref_a.jpg"],
        project={"project_id": "proj-1"},
        scene_id="sc-1",
        shot_id="sh-1",
        source_map={
            "scene_scope": "INT. SUBWAY PLATFORM - NIGHT Aria confronts the informant",
            "camera": "#Cam 01 #Lens 01 #Comp 01 #Light 01",
            "dialogue": "You knew he was on that train.",
            "character_dna": "tall detective in trench coat",
            "state": "#State 01",
            "style": "#Style 01",
            "rag": "Dutch angle noir",
        },
        dialogue="You knew he was on that train.",
        camera="#Cam 01 #Lens 01 #Comp 01 #Light 01",
        character_dna="tall detective in trench coat",
        state="#State 01",
        style="#Style 01",
        rag="Dutch angle noir",
        fold_negative=True,
    )
    assert len(compiled["final_prompt"]) <= MAX_PROMPT_CHARS
    assert "Strictly avoid:" in compiled["final_prompt"]
    assert compiled["source_map"]["dialogue"] == "You knew he was on that train."
    assert compiled["source_map"]["camera"] == "#Cam 01 #Lens 01 #Comp 01 #Light 01"
    assert compiled["source_map"]["style"] == "#Style 01"
    assert compiled["source_map"]["rag"] == "Dutch angle noir"

    prov = flow_job_provenance_fields(compiled, project_id="proj-1", scene_id="sc-1", shot_id="sh-1")
    job = Job(prompt=compiled["final_prompt"], **prov)
    assert _execution_prompt_from_job(job) == compiled["final_prompt"]


def test_backfill_prompt_snapshot_alignment_skips_terminal_rows(tmp_path):
    import sqlite3
    from backend.workers import flow_image_worker as fiw

    conn = sqlite3.connect(str(tmp_path / "backfill.db"))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE flow_image_jobs (id TEXT PRIMARY KEY, status TEXT, prompt TEXT, prompt_snapshot TEXT)"
    )
    snap = json.dumps({"final_prompt": "canonical"})
    conn.execute(
        "INSERT INTO flow_image_jobs (id, status, prompt, prompt_snapshot) VALUES ('j-queued', 'queued', 'raw', ?)",
        (snap,),
    )
    conn.execute(
        "INSERT INTO flow_image_jobs (id, status, prompt, prompt_snapshot) VALUES ('j-done', 'completed', 'raw', ?)",
        (snap,),
    )
    conn.commit()

    updated = fiw.backfill_prompt_snapshot_alignment(conn)
    assert updated == 1
    assert conn.execute("SELECT prompt FROM flow_image_jobs WHERE id = 'j-queued'").fetchone()["prompt"] == "canonical"
    assert conn.execute("SELECT prompt FROM flow_image_jobs WHERE id = 'j-done'").fetchone()["prompt"] == "raw"
    conn.close()


@pytest.mark.asyncio
async def test_enqueue_full_batch_populates_source_map_and_routes_srt_with_fallback(
    tmp_path, monkeypatch
):
    import uuid
    from datetime import datetime, timezone
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from backend.app.infrastructure.database.base import Base
    from backend.app.infrastructure.database.models.flow import FlowAccountModel
    from backend.app.infrastructure.database.models.project import ProjectModel
    from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
    from backend.app.services import scene_batch_orchestrator as sbo

    db_file = tmp_path / "batch_srt_routing.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async def _fast_rag(**kwargs):
        res = sbo.LivePromptTranspiler.transpile(**{
            k: v for k, v in kwargs.items()
            if k not in ("rag_style_code", "genre", "top_k", "act_number", "technique_slugs")
        }, genre=kwargs.get("genre"), act_number=kwargs.get("act_number"))
        res["rag_references"] = [{"title": "Noir Framing"}]
        return res

    monkeypatch.setattr(sbo.LivePromptTranspiler, "transpile_with_rag", staticmethod(_fast_rag))

    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as session:
        now = datetime.now(timezone.utc)
        proj_id = uuid.uuid4()
        sc_id = uuid.uuid4()
        sh_id = uuid.uuid4()
        batch_id = uuid.uuid4()

        session.add(FlowAccountModel(id=1, label="Akun Pro 1", profile_dir=str(tmp_path / "p1"), status="active"))
        session.add(ProjectModel(
            id=proj_id,
            title="Test Noir",
            slug=f"test-noir-{proj_id.hex[:6]}",
            aspect_ratio="16:9",
            target_style_code="#Style 01",
            settings={"genre": "noir", "treatment": {"cold_open_30s": {"enabled": True, "scene_range": [1, 2]}}},
            created_at=now,
            updated_at=now,
        ))
        sc = SceneModel(
            id=sc_id,
            project_id=proj_id,
            act_number=1,
            scene_number=1,
            slugline="INT. DOCK - NIGHT",
            narrative_goal="Detective checks the crate",
            scene_metadata={"dramatic_beat": "Discovery", "env_dna": "foggy wooden pier"},
            duration_target=8.0,
            status="PLANNED",
            created_at=now,
        )
        sh = ShotModel(
            id=sh_id,
            scene_id=sc_id,
            shot_number=1,
            duration_seconds=6.0,
            camera_code="#Cam 01",
            lens_code="#Lens 01",
            comp_code="#Comp 01",
            light_code="#Light 01",
            act_code="#Act 01",
            speed_code="#Speed 01",
            fg_bg_layers={"subtext": "Hidden dread"},
            dialogue="Nothing here.",
            transition_type="J_CUT",
            status="PLANNED",
            created_at=now,
        )
        session.add_all([sc, sh])
        await session.flush()

        jobs_srt = await sbo.enqueue_full_batch_async(
            session,
            batch_id=batch_id,
            project_id=proj_id,
            scenes=[sc],
            shots_by_scene={sc_id: [sh]},
            ignore_existing_preview=True,
            delete_old_file=False,
        )
        assert len(jobs_srt) == 1
        j1 = jobs_srt[0]
        assert "Strictly avoid:" in j1.prompt
        assert "[COLD OPEN]" in j1.prompt
        assert j1.prompt_snapshot["source_map"]["scene_scope"]
        assert j1.prompt_snapshot["source_map"]["camera"]
        assert j1.prompt_snapshot["source_map"]["dialogue"]
        assert j1.prompt_snapshot["source_map"]["style"] == "#Style 01"
        assert j1.prompt_snapshot["source_map"]["rag"] == "Noir Framing"

        # Verify worker _execution_prompt_from_job accepts the compiled job row
        row_dict = {
            "prompt": j1.prompt,
            "prompt_snapshot": j1.prompt_snapshot,
            "prompt_snapshot_hash": j1.prompt_snapshot_hash,
            "final_prompt_sha256": j1.final_prompt_sha256,
            "negative_prompt_snapshot": j1.negative_prompt_snapshot,
            "seed": j1.seed,
            "aspect_ratio": j1.aspect_ratio,
            "anchor_refs_json": j1.anchor_refs_json,
            "anchor_status_json": j1.anchor_status_json,
            "compiler_version": j1.compiler_version,
        }
        assert _execution_prompt_from_job(Job(row_dict)) == j1.prompt

        # Fallback path: dialogue=None -> no SRT cues -> falls back cleanly to ORM fields
        sh.dialogue = None
        await session.flush()
        jobs_orm = await sbo.enqueue_full_batch_async(
            session,
            batch_id=uuid.uuid4(),
            project_id=proj_id,
            scenes=[sc],
            shots_by_scene={sc_id: [sh]},
            ignore_existing_preview=True,
            delete_old_file=False,
        )
        assert len(jobs_orm) == 1
        assert jobs_orm[0].prompt_snapshot["source_map"]["scene_scope"]

    await engine.dispose()
