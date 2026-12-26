"""Phase 31: Isolated Playwright DOM reproduction & regression tests for 4-8 reference attachment.

Tests against a local, offline Playwright Chromium mock DOM of Google Flow (no network,
no Google Flow quota, no real generation). Verifies:
- 4, 5, 6, and 8 references attach as unique prompt-bar chips matching manifest order/identity.
- Library images, thumbnails, and .cdk-overlay-pane elements are never counted as chips.
- Both Project Canvas UI (Add media menu + Ingredient Panel) and Direct+Panel Hybrid UI work.
- Incomplete, duplicate, or library-only uploads abort via CB-BUG-01 before Generate/Submit.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from pathlib import Path

import pytest
from PIL import Image
from playwright.sync_api import sync_playwright

from backend.workers import flow_image_worker as fiw


def _make_img(path: Path, color: tuple[int, int, int]) -> Path:
    import random
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (256, 256), color)
    px = img.load()
    rng = random.Random(sum(color))
    for y in range(0, 256, 2):
        for x in range(0, 256, 2):
            px[x, y] = (
                (color[0] + rng.randint(0, 80)) % 256,
                (color[1] + rng.randint(0, 80)) % 256,
                (color[2] + rng.randint(0, 80)) % 256,
            )
    img.save(path, format="JPEG", quality=93)
    return path


def _load_selectors() -> dict:
    sel_path = Path("/opt/movieai-staging/app/backend/config/flow_selectors.json")
    with open(sel_path, "r", encoding="utf-8") as f:
        return json.load(f)


def _setup_mock_flow_page(
    page,
    *,
    mode: str = "project_canvas",
    direct_cap: int = 4,
    fail_attach_at_ref: int | None = None,
    duplicate_chip_at_ref: int | None = None,
    virtualized_panel: bool = False,
):
    """Build an isolated local HTML+JS mock of Google Flow's DOM."""
    html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Mock Google Flow</title></head>
<body>
  <div id="toolbar">
    {"" if mode == "hybrid_direct" else '<button aria-label="Add media menu" class="mdc-icon-button mat-mdc-menu-trigger">add</button>'}
    {"" if mode != "hybrid_direct" else '<button aria-label="Upload" class="direct-upload-btn">Upload</button>'}
    <button aria-label="Settings" class="settings-trigger-button">settings_2</button>
  </div>

  <!-- Hidden file inputs triggered by JS -->
  <input id="mock-menu-file" type="file" multiple style="display:none" />
  <input id="mock-direct-file" type="file" multiple style="display:none" />
  <input id="mock-panel-file" type="file" multiple style="display:none" />

  <!-- Library Grid (must NOT be counted as prompt chips!) -->
  <div id="library-grid">
    <flow-image-tile>
      <img class="library-thumb" src="data:image/gif;base64,R0lGODlhAQABAIAAAAUEBAAAACwAAAAAAQABAAACAkQBADs=" alt="existing_lib.jpg" />
    </flow-image-tile>
  </div>

  <!-- Prompt Box -->
  <flow-prompt-box data-testid="prompt-box">
    <div id="chips-row"></div>
    <div class="ProseMirror" contenteditable="true" role="textbox" aria-label="Describe your goal"></div>
    <button aria-label="Add ingredients to the prompt box" class="mdc-icon-button add-menu-trigger">add</button>
    <button class="generate-icon-button" aria-label="Start generating">arrow_forward</button>
  </flow-prompt-box>

  <!-- Overlay container (Angular CDK style) -->
  <div id="overlay-root"></div>

  <script>
    window.__mockState = {{
      mode: {json.dumps(mode)},
      directCap: {direct_cap},
      failAttachAtRef: {json.dumps(fail_attach_at_ref)},
      duplicateChipAtRef: {json.dumps(duplicate_chip_at_ref)},
      virtualizedPanel: {json.dumps(virtualized_panel)},
      libraryItems: [],
      attachedChips: [],
      panelOpen: false,
      menuOpen: false,
      searchQuery: '',
      generateClicked: false,
      uploadCallCount: 0,
    }};

    const overlayRoot = document.getElementById('overlay-root');
    const chipsRow = document.getElementById('chips-row');
    const libGrid = document.getElementById('library-grid');
    const addIngredientsBtn = document.querySelector('.add-menu-trigger');
    const directUploadBtn = document.querySelector('.direct-upload-btn');
    const addMediaMenuBtn = document.querySelector('button[aria-label="Add media menu"]');
    const generateBtn = document.querySelector('.generate-icon-button');

    generateBtn.addEventListener('click', () => {{
      window.__mockState.generateClicked = true;
    }});

    function makeBlobUrl(name, idx) {{
      return 'blob:https://flow.google.com/' + encodeURIComponent(name) + '_' + idx;
    }}

    function addChipToPrompt(item) {{
      window.__mockState.uploadCallCount += 1;
      const ord = window.__mockState.attachedChips.length + 1;
      if (window.__mockState.failAttachAtRef && ord === window.__mockState.failAttachAtRef) {{
        return false;
      }}
      let src = item.src;
      if (window.__mockState.duplicateChipAtRef && ord === window.__mockState.duplicateChipAtRef && window.__mockState.attachedChips.length > 0) {{
        src = window.__mockState.attachedChips[0].src;
      }}
      window.__mockState.attachedChips.push({{ name: item.name, src }});
      const wrap = document.createElement('div');
      wrap.className = 'media-chip';
      wrap.setAttribute('aria-label', item.name);
      const img = document.createElement('img');
      img.className = 'chip-image';
      img.src = src;
      img.alt = item.name;
      wrap.appendChild(img);
      chipsRow.appendChild(wrap);

      if (directUploadBtn && window.__mockState.attachedChips.length >= window.__mockState.directCap) {{
        directUploadBtn.disabled = true;
        directUploadBtn.setAttribute('aria-disabled', 'true');
      }}
      return true;
    }}

    function addToLibrary(files) {{
      const added = [];
      for (const f of files) {{
        const src = makeBlobUrl(f.name, window.__mockState.libraryItems.length + 1);
        const item = {{ name: f.name, src }};
        window.__mockState.libraryItems.push(item);
        added.push(item);
        const tile = document.createElement('flow-image-tile');
        const img = document.createElement('img');
        img.className = 'library-thumb';
        img.src = src;
        img.alt = f.name;
        tile.appendChild(img);
        libGrid.appendChild(tile);
      }}
      return added;
    }}

    function renderOverlay() {{
      overlayRoot.innerHTML = '';
      if (window.__mockState.menuOpen) {{
        const pane = document.createElement('div');
        pane.className = 'cdk-overlay-pane';
        const btn = document.createElement('button');
        btn.setAttribute('role', 'menuitem');
        btn.textContent = 'Upload media';
        btn.addEventListener('click', () => {{
          window.__mockState.menuOpen = false;
          renderOverlay();
          document.getElementById('mock-menu-file').click();
        }});
        pane.appendChild(btn);
        overlayRoot.appendChild(pane);
        return;
      }}
      if (window.__mockState.panelOpen) {{
        const pane = document.createElement('div');
        pane.className = 'cdk-overlay-pane';
        const search = document.createElement('input');
        search.placeholder = 'Search assets';
        search.value = window.__mockState.searchQuery;
        search.addEventListener('input', (e) => {{
          window.__mockState.searchQuery = e.target.value;
          renderOverlay();
        }});
        pane.appendChild(search);

        const list = document.createElement('div');
        list.setAttribute('role', 'listbox');
        const q = window.__mockState.searchQuery.trim().toLowerCase();
        let items = window.__mockState.libraryItems.slice().reverse();
        if (q) {{
          items = items.filter(it => it.name.toLowerCase().includes(q));
        }} else if (window.__mockState.virtualizedPanel && items.length > 4) {{
          // Simulate virtualized/truncated recent list: only top 3 visible unless searched
          items = items.slice(0, 3);
        }}
        for (const it of items) {{
          const opt = document.createElement('div');
          opt.setAttribute('role', 'option');
          opt.textContent = 'image ' + it.name + ' Image';
          const thumb = document.createElement('img');
          thumb.className = 'media-chip'; // inside .cdk-overlay-pane: must NOT count as prompt chip
          thumb.src = it.src;
          opt.appendChild(thumb);
          opt.addEventListener('click', () => {{
            addChipToPrompt(it);
            window.__mockState.panelOpen = false;
            window.__mockState.searchQuery = '';
            renderOverlay();
          }});
          list.appendChild(opt);
        }}
        pane.appendChild(list);

        const upBtn = document.createElement('button');
        upBtn.textContent = 'Upload media';
        upBtn.addEventListener('click', () => {{
          document.getElementById('mock-panel-file').click();
        }});
        pane.appendChild(upBtn);

        const atp = document.createElement('button');
        atp.textContent = 'Add to prompt';
        pane.appendChild(atp);

        overlayRoot.appendChild(pane);
        return;
      }}
      // When panel is toggled closed, Angular Material tooltip 'Add ingredients' appears in .cdk-overlay-pane
      if (window.__mockState.showClosedTooltip) {{
        const tip = document.createElement('div');
        tip.className = 'cdk-overlay-pane';
        tip.textContent = 'Add ingredients';
        overlayRoot.appendChild(tip);
      }}
    }}

    if (addMediaMenuBtn) {{
      addMediaMenuBtn.addEventListener('click', () => {{
        window.__mockState.panelOpen = false;
        window.__mockState.menuOpen = !window.__mockState.menuOpen;
        renderOverlay();
      }});
    }}

    addIngredientsBtn.addEventListener('click', () => {{
      window.__mockState.menuOpen = false;
      window.__mockState.panelOpen = !window.__mockState.panelOpen;
      window.__mockState.showClosedTooltip = !window.__mockState.panelOpen;
      renderOverlay();
    }});

    if (directUploadBtn) {{
      directUploadBtn.addEventListener('click', () => {{
        if (directUploadBtn.disabled) return;
        document.getElementById('mock-direct-file').click();
      }});
    }}

    document.getElementById('mock-menu-file').addEventListener('change', (e) => {{
      addToLibrary(e.target.files);
      e.target.value = '';
    }});

    document.getElementById('mock-panel-file').addEventListener('change', (e) => {{
      addToLibrary(e.target.files);
      e.target.value = '';
      if (window.__mockState.panelOpen) renderOverlay();
    }});

    document.getElementById('mock-direct-file').addEventListener('change', (e) => {{
      const added = addToLibrary(e.target.files);
      for (const it of added) {{
        addChipToPrompt(it);
      }}
      e.target.value = '';
    }});
  </script>
</body>
</html>"""
    page.set_content(html, wait_until="domcontentloaded")


def _run_worker_against_mock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ref_paths: list[str],
    *,
    mode: str = "project_canvas",
    fail_attach_at_ref: int | None = None,
    duplicate_chip_at_ref: int | None = None,
    virtualized_panel: bool = False,
):
    db_path = tmp_path / "mock_phase31.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """CREATE TABLE flow_image_jobs (
            id TEXT PRIMARY KEY,
            status TEXT,
            runtime_anchor_status_json TEXT
        )"""
    )
    conn.execute("INSERT INTO flow_image_jobs (id, status) VALUES (?, 'processing')", ("job-p31",))
    conn.commit()
    conn.close()

    monkeypatch.setenv("FLOW_ANCHOR_CACHE_DIR", str(tmp_path / "anchor_cache"))
    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "dismiss_onboarding_dialogs", lambda page: None)
    monkeypatch.setattr(fiw, "_dismiss_cookie_bars", lambda page: None)
    selectors = _load_selectors()

    class _StopBeforeSubmit(RuntimeError):
        pass

    orig_find = fiw.find_matching_locator

    def _guarded_find(pg, sels, timeout_ms=3000):
        if sels == selectors.get("generate_button"):
            raise _StopBeforeSubmit("mock_stop_before_generate")
        return orig_find(pg, sels, timeout_ms=timeout_ms)

    monkeypatch.setattr(fiw, "find_matching_locator", _guarded_find)

    job = {
        "id": "job-p31",
        "prompt": "Test prompt for multi-reference verification",
        "aspect_ratio": "16:9",
        "target_resolution": "1K",
        "reference_image_paths": json.dumps(ref_paths),
    }

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        _setup_mock_flow_page(
            page,
            mode=mode,
            fail_attach_at_ref=fail_attach_at_ref,
            duplicate_chip_at_ref=duplicate_chip_at_ref,
            virtualized_panel=virtualized_panel,
        )

        # Avoid real navigation away from mock DOM
        monkeypatch.setattr(page, "goto", lambda *a, **kw: None)

        error_raised = None
        try:
            fiw.execute_flow_generation(
                page,
                selectors,
                job,
                {"id": 99, "label": "MockStaging"},
                live_ref_paths=ref_paths,
            )
        except _StopBeforeSubmit:
            error_raised = None
        except Exception as exc:
            error_raised = exc

        state = page.evaluate("""() => ({
            chipCount: document.querySelectorAll('flow-prompt-box img.chip-image').length,
            attachedChips: window.__mockState.attachedChips,
            libraryCount: window.__mockState.libraryItems.length,
            generateClicked: window.__mockState.generateClicked,
        })""")
        browser.close()

    ro = sqlite3.connect(db_path)
    ro.row_factory = sqlite3.Row
    row = ro.execute("SELECT runtime_anchor_status_json FROM flow_image_jobs WHERE id='job-p31'").fetchone()
    ro.close()
    rt = json.loads(row["runtime_anchor_status_json"]) if row and row["runtime_anchor_status_json"] else {}
    return state, rt, error_raised


@pytest.mark.parametrize("ref_count", [4, 5, 6, 8])
@pytest.mark.parametrize("mode", ["project_canvas", "hybrid_direct"])
def test_phase31_attach_4_to_8_references_in_mock_dom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref_count: int, mode: str
) -> None:
    refs = [str(_make_img(tmp_path / f"char_{i}.jpg", (30 * i % 255, 80, 160))) for i in range(ref_count)]
    state, rt, _ = _run_worker_against_mock(monkeypatch, tmp_path, refs, mode=mode)

    assert state["chipCount"] == ref_count
    assert len(state["attachedChips"]) == ref_count
    assert len({c["src"] for c in state["attachedChips"]}) == ref_count
    assert rt["uploaded_count"] == ref_count
    assert rt["failed_count"] == 0
    assert rt["upload_status"] == "all_uploaded"


def test_phase31_incomplete_5th_ref_aborts_before_submit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refs = [str(_make_img(tmp_path / f"char_{i}.jpg", (30 * i, 90, 120))) for i in range(5)]
    state, rt, err = _run_worker_against_mock(
        monkeypatch, tmp_path, refs, mode="hybrid_direct", fail_attach_at_ref=5
    )

    assert err is not None
    assert "CB-BUG-01 attach incomplete" in str(err)
    assert state["chipCount"] == 4
    assert state["generateClicked"] is False


def test_phase31_duplicate_chip_aborts_before_submit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refs = [str(_make_img(tmp_path / f"char_{i}.jpg", (30 * i, 90, 120))) for i in range(5)]
    state, rt, err = _run_worker_against_mock(
        monkeypatch, tmp_path, refs, mode="hybrid_direct", duplicate_chip_at_ref=5
    )

    assert err is not None
    assert "CB-BUG-01" in str(err)
    assert state["generateClicked"] is False


def test_phase31_virtualized_panel_uses_search_and_attaches_6_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refs = [str(_make_img(tmp_path / f"char_{i}.jpg", (35 * i % 255, 70, 140))) for i in range(6)]
    state, rt, err = _run_worker_against_mock(
        monkeypatch, tmp_path, refs, mode="project_canvas", virtualized_panel=True
    )

    assert err is None
    assert state["chipCount"] == 6
    assert len({c["src"] for c in state["attachedChips"]}) == 6
    assert rt["uploaded_count"] == 6
    assert rt["upload_status"] == "all_uploaded"
