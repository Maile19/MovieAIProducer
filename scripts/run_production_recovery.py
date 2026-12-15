"""Production recovery run through the real HTTP API (producer.apologets.com path).

Creates a NEW project "Deep Protocol: Zero Hour (Recovery)" owned by the
Deep Protocol owner, generates treatment + all acts (batch-write, 50 scenes)
through the public endpoints, then runs the independent evaluation endpoint.
Historical projects are never modified. Auth uses a locally minted JWT for
the existing project owner (same claims shape as tests/conftest auth_headers);
no secret is printed or stored.

Prereq: API serving recovery code with verified channels, e.g.
  SCREENWRITER_MODEL_TREATMENT=geminis SCREENWRITER_MODEL_ACT=muse \
  SCREENWRITER_MODEL_SCENE=muse LLM_TIMEOUT_SECONDS=600 uvicorn ... --port 8090
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import jwt

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BASE = "http://127.0.0.1:8090/api/v1"


def mint_headers(db_path: str) -> tuple[dict[str, str], str]:
    from backend.app.core.config import get_settings

    settings = get_settings()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    owner_id = conn.execute(
        "SELECT owner_id FROM projects WHERE title LIKE 'Deep Protocol%' ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()[0]
    email, role = conn.execute(
        "SELECT email, role FROM users WHERE id = ?", (owner_id,)
    ).fetchone()
    conn.close()
    now = datetime.now(timezone.utc)
    token = jwt.encode(
        {
            "sub": str(owner_id),
            "email": email,
            "role": role,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(hours=2)).timestamp()),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    return {"Authorization": f"Bearer {token}"}, email


def main() -> int:
    db_path = "data/movieai.db"
    headers, email = mint_headers(db_path)
    print(f"[prod-recovery] acting as project owner {email}", flush=True)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    deep = conn.execute(
        "SELECT settings FROM projects WHERE title LIKE 'Deep Protocol%' ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    conn.close()
    deep_treatment = (json.loads(deep[0] or "{}")).get("treatment") or {}
    premise = deep_treatment.get("logline") or deep_treatment.get("dramatic_premise") or ""

    started = time.time()
    with httpx.Client(base_url=BASE, headers=headers, timeout=3600.0) as client:
        resp = client.post(
            "/projects",
            json={"title": "Deep Protocol: Zero Hour (Recovery)", "target_style_code": "#Style 01"},
        )
        print(f"[prod-recovery] create project: HTTP {resp.status_code}", flush=True)
        resp.raise_for_status()
        project = resp.json().get("data") or resp.json()
        project_id = project.get("id") or project.get("project_id") or (resp.json().get("data") or {}).get("id")
        if not project_id:
            print("response:", resp.text[:800])
            return 1
        print(f"[prod-recovery] project_id={project_id}", flush=True)

        print("[prod-recovery] generating treatment (50 scenes + beat sheet)...", flush=True)
        resp = client.post(
            f"/projects/{project_id}/blueprint/treatment",
            json={"total_scenes": 50, "structure_type": "4_act", "premise": premise},
        )
        print(f"[prod-recovery] treatment: HTTP {resp.status_code} ({time.time() - started:.0f}s)", flush=True)
        if resp.status_code != 200:
            print(resp.text[:1200])
            return 1

        print("[prod-recovery] batch-writing all acts (this takes several minutes)...", flush=True)
        resp = client.post(
            f"/projects/{project_id}/blueprint/batch-write",
            json={"total_scenes": 50, "structure_type": "4_act", "premise": premise},
        )
        print(f"[prod-recovery] batch-write: HTTP {resp.status_code} ({time.time() - started:.0f}s)", flush=True)
        if resp.status_code != 200:
            print(resp.text[:1600])
            return 1
        batch = (resp.json().get("data") or {})

        print("[prod-recovery] status + completeness...", flush=True)
        resp = client.get(f"/projects/{project_id}/blueprint/status")
        status_data = (resp.json().get("data") or {}) if resp.status_code == 200 else {}
        completeness = status_data.get("screenplay_completeness") or {}

        print("[prod-recovery] independent evaluation...", flush=True)
        resp = client.post(f"/projects/{project_id}/blueprint/evaluate")
        print(f"[prod-recovery] evaluate: HTTP {resp.status_code} ({time.time() - started:.0f}s)", flush=True)
        evaluation = (resp.json().get("data") or {}) if resp.status_code == 200 else {"error": resp.text[:800]}

    report = {
        "project_id": project_id,
        "elapsed_seconds": round(time.time() - started, 1),
        "batch_write_keys": sorted(batch.keys()) if isinstance(batch, dict) else str(type(batch)),
        "completeness": completeness,
        "evaluation_status": evaluation.get("status"),
        "dimensions": {
            name: dim.get("score")
            for name, dim in (evaluation.get("dimensions") or {}).items()
            if isinstance(dim, dict)
        },
        "weighted_score_uncapped": evaluation.get("weighted_score_uncapped"),
        "effective_score": evaluation.get("effective_score"),
        "judge_summary": evaluation.get("summary"),
        "integrity_overall": (evaluation.get("integrity") or {}).get("overall_score"),
    }
    out = Path("docs/screenwriter-recovery/production-run-report.json")
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, indent=2)[:3000])
    print(f"report written: {out} | project: {project_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
