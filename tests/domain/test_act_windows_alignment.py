"""Act-count alignment: contract distribution, structure_type, and retention
anchors must agree (data-driven act count, no hardcoded 4/5 assumptions)."""

from __future__ import annotations

from backend.app.domain.blueprint_presets import resolve_blueprint_contract


def _specs(n: int):
    return [
        [i + 1, f"Act {i + 1}", 1.0 / n, 10.0, f"Mandate {i + 1}"]
        for i in range(n)
    ]


def _db_blueprint_with_specs(n: int):
    return {
        "id": "db-test-id",
        "slug": "test_blueprint",
        "version": "1.0.0",
        "name": "Test Blueprint",
        "tagline": "t",
        "content": {"contract_raw": {"act_specs": _specs(n)}},
        "evaluation_srt_refs": [],
        "readiness_status": "sempurna",
        "is_active": True,
    }


def test_default_contract_50_windows_match_canonical_story_arc():
    """Canonical production structure (PROMPTS.md Step 3 / UI_UX 4.2):
    Act I 1-12, II-A 13-25, II-B 26-38, III/IV 39-50 at the flagship total."""
    contract = resolve_blueprint_contract(total_scenes=50, db_blueprint=_db_blueprint_with_specs(4))
    dist = contract.screenwriter_config.freytag_act_distribution
    assert contract.screenwriter_config.structure_type == "4_act"
    assert [(a.start_scene, a.end_scene) for a in dist] == [
        (1, 12),
        (13, 25),
        (26, 38),
        (39, 50),
    ]


def test_default_contract_is_4_act_and_structure_matches_distribution():
    contract = resolve_blueprint_contract(total_scenes=100, db_blueprint=_db_blueprint_with_specs(4))
    dist = contract.screenwriter_config.freytag_act_distribution
    assert contract.screenwriter_config.structure_type == f"{len(dist)}_act" == "4_act"
    assert [(a.start_scene, a.end_scene) for a in dist] == [
        (1, 25),
        (26, 50),
        (51, 75),
        (76, 100),
    ]


def test_five_spec_contract_derives_5_act_and_windows():
    contract = resolve_blueprint_contract(
        total_scenes=100, db_blueprint=_db_blueprint_with_specs(5)
    )
    dist = contract.screenwriter_config.freytag_act_distribution
    assert contract.screenwriter_config.structure_type == "5_act"
    assert len(dist) == 5
    assert sum(a.scene_count for a in dist) == 100
    for prev, cur in zip(dist, dist[1:]):
        assert prev.end_scene + 1 == cur.start_scene


def test_three_spec_contract_derives_3_act():
    contract = resolve_blueprint_contract(
        total_scenes=90, db_blueprint=_db_blueprint_with_specs(3)
    )
    assert contract.screenwriter_config.structure_type == "3_act"
    assert len(contract.screenwriter_config.freytag_act_distribution) == 3


def test_retention_anchors_land_inside_their_act_windows():
    for n in (3, 4, 5):
        contract = resolve_blueprint_contract(
            total_scenes=100, db_blueprint=_db_blueprint_with_specs(n)
        )
        dist = contract.screenwriter_config.freytag_act_distribution
        for block in contract.retention_blocks:
            window = dist[block.act_number - 1]
            assert window.start_scene <= block.scene_anchor <= window.end_scene, (
                n,
                block,
            )
        anchors = [b.scene_anchor for b in contract.retention_blocks]
        assert anchors == sorted(anchors)
