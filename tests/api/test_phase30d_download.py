"""Phase 30D (BUG-03) regression tests: clone detection, output capture, and failure classification."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

from PIL import Image

from backend.workers import flow_image_worker as worker


def _make_png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (256, 256)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    # Draw subtle deterministic pattern so compressed PNG exceeds the 1024-byte guard
    px = img.load()
    for y in range(0, size[1], 4):
        for x in range(0, size[0], 4):
            px[x, y] = ((color[0] + x) % 256, (color[1] + y) % 256, color[2])
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_phase30d_new_post_submit_candidate_similar_to_ref_is_accepted(tmp_path: Path) -> None:
    ref_path = tmp_path / "ref.png"
    ref_bytes = _make_png_bytes((100, 100, 100))
    ref_path.write_bytes(ref_bytes)

    # Visually very similar (mean_diff = 1.0 < 4.5), but different bytes and new post-submit URL
    cand_bytes = _make_png_bytes((101, 101, 101))
    pre_submit_srcs = {"https://flow/pre_ref_1.jpg"}

    rejected = worker._is_perceptual_clone_of_refs(
        cand_bytes,
        [str(ref_path)],
        candidate_src="https://flow/new_gen_output.jpg",
        pre_submit_srcs=pre_submit_srcs,
        known_output_hashes=set(),
    )
    assert rejected is False


def test_phase30d_exact_clone_and_duplicate_output_are_still_rejected(tmp_path: Path) -> None:
    ref_path = tmp_path / "ref.png"
    ref_bytes = _make_png_bytes((80, 90, 100))
    ref_path.write_bytes(ref_bytes)

    # Exact byte match against reference must be rejected even with a new URL
    assert (
        worker._is_perceptual_clone_of_refs(
            ref_bytes,
            [str(ref_path)],
            candidate_src="https://flow/new_url_same_bytes.jpg",
            pre_submit_srcs={"https://flow/pre_ref_1.jpg"},
        )
        is True
    )

    # Duplicate output hash must be rejected
    out_bytes = _make_png_bytes((20, 40, 60))
    out_hash = hashlib.sha256(out_bytes).hexdigest()
    assert (
        worker._is_perceptual_clone_of_refs(
            out_bytes,
            [str(ref_path)],
            candidate_src="https://flow/new_url_2.jpg",
            pre_submit_srcs={"https://flow/pre_ref_1.jpg"},
            known_output_hashes={out_hash},
        )
        is True
    )


def test_phase30d_pre_submit_url_perceptual_match_is_rejected(tmp_path: Path) -> None:
    ref_path = tmp_path / "ref.png"
    ref_path.write_bytes(_make_png_bytes((100, 100, 100)))
    cand_bytes = _make_png_bytes((101, 101, 101))

    pre_url = "https://flow/pre_ref_1.jpg"
    assert (
        worker._is_perceptual_clone_of_refs(
            cand_bytes,
            [str(ref_path)],
            candidate_src=pre_url,
            pre_submit_srcs={pre_url},
        )
        is True
    )


def test_phase30d_error_classification_separates_provider_browser_download_and_502() -> None:
    # 1. Provider generation timeout -> 504 PROVIDER_TIMEOUT (never synthetic 502)
    code, status, _ = worker._classify_attempt_error(
        RuntimeError("PROVIDER_GENERATION_TIMEOUT: Google Flow masih loading dalam 90 detik."),
        "PROVIDER_GENERATION_TIMEOUT: Google Flow masih loading dalam 90 detik.",
    )
    assert code == "PROVIDER_TIMEOUT"
    assert status == 504

    # 2. Browser capture failure -> BROWSER_CAPTURE_FAILED, no synthetic 502
    code, status, _ = worker._classify_attempt_error(
        RuntimeError("BROWSER_CAPTURE_FAILED: Tidak ada kandidat gambar valid."),
        "BROWSER_CAPTURE_FAILED: Tidak ada kandidat gambar valid.",
    )
    assert code == "BROWSER_CAPTURE_FAILED"
    assert status is None

    # 3. Output download failed without HTTP 502 -> OUTPUT_DOWNLOAD_FAILED, no synthetic 502
    code, status, _ = worker._classify_attempt_error(
        RuntimeError("OUTPUT_DOWNLOAD_FAILED: download_empty_for_https://flow/out.jpg"),
        "OUTPUT_DOWNLOAD_FAILED: download_empty_for_https://flow/out.jpg",
    )
    assert code == "OUTPUT_DOWNLOAD_FAILED"
    assert status is None

    # 4. Real HTTP 502 from provider/CDN -> preserves 502
    code, status, _ = worker._classify_attempt_error(
        RuntimeError("OUTPUT_DOWNLOAD_FAILED: HTTP 502 Bad Gateway"),
        "OUTPUT_DOWNLOAD_FAILED: HTTP 502 Bad Gateway",
    )
    assert code == "OUTPUT_DOWNLOAD_FAILED"
    assert status == 502

    # 5. Asset persistence failure -> 500 ASSET_PERSISTENCE_FAILED
    code, status, _ = worker._classify_attempt_error(
        RuntimeError("asset persistence failed"),
        "asset persistence failed",
    )
    assert code == "ASSET_PERSISTENCE_FAILED"
    assert status == 500
