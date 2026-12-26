"""Phase 31 — Safe reproduction & regression tests for Google Flow multi-reference (4, 5, 6, 8) attachment."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from playwright.sync_api import sync_playwright

from backend.workers import flow_image_worker as worker


def _make_real_image(path: Path, color: tuple[int, int, int]) -> str:
    img = Image.new("RGB", (512, 512), color=color)
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="JPEG", quality=95)
    # Ensure > 2048 bytes so size_filtered does not skip it
    if path.stat().st_size < 2500:
        img = Image.new("RGB", (1024, 1024), color=color)
        img.save(path, format="JPEG", quality=95)
    return str(path)


def _build_mock_flow_html(*, simulate_panel_fail: bool = False, simulate_duplicate: bool = False) -> str:
    """Build an isolated HTML fixture reproducing Google Flow Home Page + Project Canvas DOM."""
    return f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Mock Google Flow</title></head>
<body>
  <div id="app" data-view="home">
    <!-- Home Page -->
    <div id="home-view">
      <h1>Halo, Aria! Anda ingin membuat apa?</h1>
      <button role="tab" id="tab-projects">grid_view Project</button>
      <div id="projects-panel" style="display:none;">
        <button id="btn-new-project">Project baru</button>
      </div>
      <flow-prompt-box id="home-prompt-box">
        <button aria-label="Upload" id="home-upload-btn">add</button>
        <div class="ProseMirror" contenteditable="true" aria-label="buat" style="min-height:40px;min-width:200px;">&nbsp;</div>
        <button class="generate-icon-button" aria-label="Mulai pembuatan">arrow_forward</button>
      </flow-prompt-box>
    </div>

    <!-- Project Canvas -->
    <div id="project-view" style="display:none;">
      <div id="toolbar">
        <button aria-label="Uploads">drive_folder_upload Uploads</button>
        <button aria-label="Add media menu" id="btn-add-media">add</button>
        <button aria-label="Pemicu setelan" id="btn-settings">settings_2</button>
      </div>
      <div id="library-grid" class="library-container"></div>
      <flow-prompt-box id="project-prompt-box">
        <div id="chips-container"></div>
        <button aria-label="Add ingredients to the prompt box" id="btn-add-ingredients" class="add-menu-trigger">add</button>
        <div class="ProseMirror" contenteditable="true" aria-label="buat" style="min-height:40px;min-width:200px;">&nbsp;</div>
        <button class="generate-icon-button" id="btn-generate" aria-label="Mulai pembuatan">arrow_forward</button>
      </flow-prompt-box>
    </div>
  </div>

  <input type="file" id="hidden-file-input" multiple accept="image/*" style="display:none" />
  <div id="overlay-root"></div>

  <script>
    window.__submitted = false;
    window.__library = [];
    window.__chips = [];
    const SIMULATE_PANEL_FAIL = {str(simulate_panel_fail).lower()};
    const SIMULATE_DUPLICATE = {str(simulate_duplicate).lower()};

    const overlayRoot = document.getElementById('overlay-root');
    const fileInput = document.getElementById('hidden-file-input');

    function clearOverlays() {{
      overlayRoot.innerHTML = '';
    }}

    function renderChips() {{
      const box = document.getElementById('chips-container');
      box.innerHTML = '';
      for (const c of window.__chips) {{
        const wrap = document.createElement('div');
        wrap.className = 'media-chip';
        wrap.setAttribute('aria-label', c.name);
        const img = document.createElement('img');
        img.className = 'chip-image';
        img.src = c.src;
        img.alt = c.name;
        wrap.appendChild(img);
        box.appendChild(wrap);
      }}
    }}

    function renderLibrary() {{
      const grid = document.getElementById('library-grid');
      grid.innerHTML = '';
      for (const item of window.__library) {{
        const tile = document.createElement('flow-image-tile');
        const img = document.createElement('img');
        img.src = item.src;
        img.alt = item.name;
        tile.appendChild(img);
        grid.appendChild(tile);
      }}
    }}

    function addFilesToLibrary(files) {{
      for (const f of files) {{
        const idx = window.__library.length + 1;
        const src = SIMULATE_DUPLICATE && idx >= 2
          ? window.__library[0].src
          : `https://flow.google.com/asb/mock_${{idx}}_${{encodeURIComponent(f.name)}}`;
        window.__library.push({{ name: f.name, src }});
      }}
      renderLibrary();
    }}

    function attachToPrompt(item) {{
      if (SIMULATE_PANEL_FAIL && window.__chips.length >= 4) {{
        clearOverlays();
        return;
      }}
      window.__chips.push(item);
      renderChips();
      clearOverlays();
    }}

    document.getElementById('tab-projects').addEventListener('click', () => {{
      document.getElementById('projects-panel').style.display = 'block';
    }});

    document.getElementById('btn-new-project').addEventListener('click', () => {{
      history.pushState({{}}, '', '/project/mock-project-31');
      document.getElementById('home-view').remove();
      document.getElementById('project-view').style.display = 'block';
    }});

    document.getElementById('btn-add-media').addEventListener('click', () => {{
      clearOverlays();
      const pane = document.createElement('div');
      pane.className = 'cdk-overlay-pane';
      const upBtn = document.createElement('button');
      upBtn.setAttribute('role', 'menuitem');
      upBtn.textContent = 'Upload';
      upBtn.addEventListener('click', () => {{
        clearOverlays();
        fileInput.onchange = (ev) => {{
          addFilesToLibrary(Array.from(ev.target.files || []));
        }};
        fileInput.click();
      }});
      pane.appendChild(upBtn);
      overlayRoot.appendChild(pane);
    }});

    function openIngredientPanel(filterText = '') {{
      clearOverlays();
      // Add a competing tooltip pane to verify tooltip immunity
      const tip = document.createElement('div');
      tip.className = 'cdk-overlay-pane mat-mdc-tooltip-panel';
      tip.innerHTML = '<div role="tooltip">Add ingredients</div>';
      overlayRoot.appendChild(tip);

      const pane = document.createElement('div');
      pane.className = 'cdk-overlay-pane';

      const search = document.createElement('input');
      search.placeholder = 'Search assets';
      search.value = filterText;
      search.addEventListener('input', (e) => {{
        renderPanelList(list, e.target.value);
      }});
      pane.appendChild(search);

      const upMedia = document.createElement('button');
      upMedia.textContent = 'Upload media';
      upMedia.addEventListener('click', () => {{
        fileInput.onchange = (ev) => {{
          addFilesToLibrary(Array.from(ev.target.files || []));
          renderPanelList(list, search.value);
        }};
        fileInput.click();
      }});
      pane.appendChild(upMedia);

      const list = document.createElement('div');
      list.setAttribute('role', 'listbox');
      pane.appendChild(list);

      const addToPrompt = document.createElement('button');
      addToPrompt.textContent = 'Add to prompt';
      pane.appendChild(addToPrompt);

      renderPanelList(list, filterText);
      overlayRoot.appendChild(pane);
    }}

    function renderPanelList(listEl, filterText) {{
      listEl.innerHTML = '';
      const q = (filterText || '').toLowerCase();
      // Simulate virtualized/truncated list: show only first 4 unless searched when > 5 items
      const items = q
        ? window.__library.filter(it => it.name.toLowerCase().includes(q))
        : (window.__library.length > 5 ? window.__library.slice(0, 4) : window.__library);
      for (const item of items) {{
        const opt = document.createElement('div');
        opt.setAttribute('role', 'option');
        opt.setAttribute('title', item.name);
        // Visually truncated label
        opt.textContent = item.name.length > 24 ? item.name.slice(0, 20) + '...' : item.name;
        const img = document.createElement('img');
        img.src = item.src;
        opt.appendChild(img);
        opt.addEventListener('click', () => attachToPrompt(item));
        listEl.appendChild(opt);
      }}
    }}

    document.getElementById('btn-add-ingredients').addEventListener('click', () => {{
      openIngredientPanel('');
    }});

    document.getElementById('btn-generate').addEventListener('click', () => {{
      window.__submitted = true;
    }});
  </script>
</body>
</html>"""


def _run_mock_worker_attach(
    tmp_path: Path,
    ref_count: int,
    *,
    simulate_panel_fail: bool = False,
    simulate_duplicate: bool = False,
) -> tuple[bool, int, dict[str, Any]]:
    colors = [
        (200, 30, 30),
        (30, 200, 30),
        (30, 30, 200),
        (200, 200, 30),
        (200, 30, 200),
        (30, 200, 200),
        (120, 80, 200),
        (220, 120, 40),
    ]
    ref_paths = [
        _make_real_image(tmp_path / "refs" / f"char_{i+1:02d}_long_hash_identity_{i+1:04d}.jpg", colors[i % len(colors)])
        for i in range(ref_count)
    ]

    db_path = tmp_path / "mock_staging.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE flow_image_jobs (id TEXT PRIMARY KEY, status TEXT, runtime_anchor_status_json TEXT, anchor_status_json TEXT, prompt_snapshot TEXT)"
    )
    conn.execute(
        "INSERT INTO flow_image_jobs (id, status, anchor_status_json, prompt_snapshot) VALUES (?, 'processing', '\"present\"', '{\"final_prompt\":\"test\"}')",
        ("job-p31",),
    )
    conn.commit()
    conn.close()

    orig_get_db = worker.get_db_connection
    orig_opt = worker.get_optimized_anchor_path
    orig_find = worker.find_matching_locator
    worker.get_db_connection = lambda: sqlite3.connect(db_path)
    worker.get_optimized_anchor_path = lambda p: p

    selectors = json.loads(
        Path("/opt/movieai-staging/app/backend/config/flow_selectors.json").read_text(encoding="utf-8")
    )
    reached_submit = {"value": False}
    gen_sels = set(selectors.get("generate_button", []))

    def _wrapped_find(page_obj, sels, timeout_ms=3000):
        if sels and set(sels) == gen_sels:
            reached_submit["value"] = True
            raise RuntimeError("MOCK_STOP_AT_SUBMIT")
        return orig_find(page_obj, sels, timeout_ms=timeout_ms)

    worker.find_matching_locator = _wrapped_find

    html = _build_mock_flow_html(
        simulate_panel_fail=simulate_panel_fail,
        simulate_duplicate=simulate_duplicate,
    )

    job = {
        "id": "job-p31",
        "prompt": "A dramatic scene with all characters.",
        "aspect_ratio": "16:9",
        "reference_image_paths": json.dumps(ref_paths),
        "target_type": "scene",
        "shot_id": "shot-1",
    }
    account = {"id": 1, "label": "Mock Akun 1"}

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()
            page.route("https://flow.google.com/**", lambda route: route.fulfill(status=200, content_type="text/html", body=html))

            # Stop right at the generate_button gate (after CB-BUG-01 verification)
            chip_srcs: list[str] = []
            chip_labels: list[str] = []
            try:
                worker.execute_flow_generation(
                    page,
                    selectors,
                    job,
                    account,
                    is_warm=False,
                    live_ref_paths=ref_paths,
                )
            except RuntimeError as exc:
                if "MOCK_STOP_AT_SUBMIT" not in str(exc):
                    raise
            finally:
                dom_snap = page.evaluate(
                    """() => {
                        const imgs = Array.from(document.querySelectorAll('#project-prompt-box img.chip-image'));
                        return {
                            count: imgs.length,
                            srcs: imgs.map(i => i.currentSrc || i.src || ''),
                            labels: imgs.map(i => i.getAttribute('alt') || ''),
                        };
                    }"""
                )
                chip_count = int(dom_snap["count"])
                chip_srcs = list(dom_snap["srcs"])
                chip_labels = list(dom_snap["labels"])
                browser.close()
    finally:
        worker.get_db_connection = orig_get_db
        worker.get_optimized_anchor_path = orig_opt
        worker.find_matching_locator = orig_find

    conn = sqlite3.connect(db_path)
    row = conn.execute("SELECT runtime_anchor_status_json FROM flow_image_jobs WHERE id = 'job-p31'").fetchone()
    conn.close()
    telemetry = json.loads(row[0]) if row and row[0] else {}
    return reached_submit["value"], chip_count, chip_srcs, chip_labels, telemetry


@pytest.mark.parametrize("ref_count", [4, 5, 6, 8])
def test_phase31_multi_reference_attachment_4_to_8(tmp_path: Path, ref_count: int) -> None:
    """Verify 4, 5, 6, and 8 references all attach as unique prompt chips with exact manifest identity."""
    submitted, chip_count, chip_srcs, chip_labels, telemetry = _run_mock_worker_attach(tmp_path, ref_count)
    assert submitted is True
    assert chip_count == ref_count
    assert len(set(chip_srcs)) == ref_count
    expected_names = [f"char_{i+1:02d}_long_hash_identity_{i+1:04d}.jpg" for i in range(ref_count)]
    assert chip_labels == expected_names
    assert telemetry["expected_count"] == ref_count
    assert telemetry["uploaded_count"] == ref_count
    assert telemetry["failed_count"] == 0


def test_phase31_incomplete_5th_ref_aborts_before_submit(tmp_path: Path) -> None:
    """CB-BUG-01: if 5th ref fails to attach as chip, abort BEFORE submit."""
    with pytest.raises(RuntimeError, match="CB-BUG-01 attach incomplete: chips=4/5"):
        _run_mock_worker_attach(tmp_path, 5, simulate_panel_fail=True)


def test_phase31_duplicate_chip_aborts_before_submit(tmp_path: Path) -> None:
    """Duplicate chip src must never pass CB-BUG-01 guard."""
    with pytest.raises(RuntimeError, match="CB-BUG-01 attach incomplete"):
        _run_mock_worker_attach(tmp_path, 5, simulate_duplicate=True)
