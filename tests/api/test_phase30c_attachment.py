"""Phase 30C (BUG-02) regression tests: prompt-bar chip DOM verification vs Library upload."""

from __future__ import annotations

from backend.workers import flow_image_worker as worker


def test_phase30c_library_has_images_but_zero_chips_is_not_accepted() -> None:
    before = {"chip_count": 0, "chip_srcs": [], "all_imgs": {"https://flow/lib_existing.jpg"}}
    after = {
        "chip_count": 0,
        "chip_srcs": [],
        "chip_labels": [],
        "all_imgs": {
            "https://flow/lib_existing.jpg",
            "https://flow/lib_new_1.jpg",
            "https://flow/lib_new_2.jpg",
        },
    }
    res = worker.compute_dom_attachment_verification(
        before, after, expected_count=2, expected_filenames=["hero.jpg", "villain.jpg"]
    )
    assert res["library_uploaded"] is True
    assert res["img_delta"] == 2
    assert res["chip_delta"] == 0
    assert res["accepted"] == 0
    assert res["prompt_attached"] is False
    assert res["fully_attached"] is False


def test_phase30c_partial_chips_reports_exact_count_and_not_fully_attached() -> None:
    before = {"chip_count": 0, "chip_srcs": [], "all_imgs": set()}
    after = {
        "chip_count": 2,
        "chip_srcs": ["blob:chip1", "blob:chip2"],
        "chip_labels": ["hero.jpg", "sidekick.jpg"],
        "all_imgs": {"blob:chip1", "blob:chip2", "https://flow/lib_3.jpg"},
    }
    res = worker.compute_dom_attachment_verification(
        before, after, expected_count=3, expected_filenames=["hero.jpg", "sidekick.jpg", "mentor.jpg"]
    )
    assert res["accepted"] == 2
    assert res["chip_delta"] == 2
    assert res["prompt_attached"] is True
    assert res["fully_attached"] is False
    assert res["missing_filenames"] == ["mentor.jpg"]


def test_phase30c_all_chips_attached_with_matching_identity_passes() -> None:
    before = {"chip_count": 1, "chip_srcs": ["blob:existing"], "all_imgs": {"blob:existing"}}
    after = {
        "chip_count": 3,
        "chip_srcs": ["blob:existing", "blob:new1", "blob:new2"],
        "chip_labels": ["bg.jpg", "aria.jpg", "bima.jpg"],
        "all_imgs": {"blob:existing", "blob:new1", "blob:new2"},
    }
    res = worker.compute_dom_attachment_verification(
        before, after, expected_count=2, expected_filenames=["aria.jpg", "bima.jpg"]
    )
    assert res["accepted"] == 2
    assert res["chip_delta"] == 2
    assert res["duplicate_detected"] is False
    assert res["missing_filenames"] == []
    assert res["fully_attached"] is True


def test_phase30c_duplicate_chip_is_not_double_counted() -> None:
    before = {"chip_count": 0, "chip_srcs": [], "all_imgs": set()}
    after = {
        "chip_count": 2,
        "chip_srcs": ["blob:same_src", "blob:same_src"],
        "chip_labels": ["aria.jpg", "aria.jpg"],
        "all_imgs": {"blob:same_src"},
    }
    res = worker.compute_dom_attachment_verification(
        before, after, expected_count=2, expected_filenames=["aria.jpg", "bima.jpg"]
    )
    assert res["duplicate_detected"] is True
    assert res["raw_chip_delta"] == 2
    assert res["chip_delta"] == 1
    assert res["accepted"] == 1
    assert res["fully_attached"] is False
    assert res["missing_filenames"] == ["bima.jpg"]


def test_phase30c_upload_finished_before_dom_update_returns_zero_until_chips_appear() -> None:
    before = {"chip_count": 0, "chip_srcs": [], "all_imgs": set()}
    # Upload finished in network/library, but prompt DOM not updated yet
    stale_dom = {"chip_count": 0, "chip_srcs": [], "chip_labels": [], "all_imgs": set()}
    res_stale = worker.compute_dom_attachment_verification(before, stale_dom, expected_count=1)
    assert res_stale["accepted"] == 0
    assert res_stale["fully_attached"] is False

    # Later poll sees the prompt chip appear
    updated_dom = {
        "chip_count": 1,
        "chip_srcs": ["blob:delayed_chip"],
        "chip_labels": ["hero.jpg"],
        "all_imgs": {"blob:delayed_chip"},
    }
    res_ok = worker.compute_dom_attachment_verification(
        before, updated_dom, expected_count=1, expected_filenames=["hero.jpg"]
    )
    assert res_ok["accepted"] == 1
    assert res_ok["fully_attached"] is True
