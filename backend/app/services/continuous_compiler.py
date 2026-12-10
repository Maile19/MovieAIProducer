from __future__ import annotations

import json
import sqlite3
import uuid
import httpx
import re
import structlog
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from backend.app.services.audio_timeline import AudioTimelinePlanner
from backend.app.services.seamless_template_loader import load_seamless_template, get_template_content
from backend.app.core.config import get_settings
from backend.app.core.sanitization import load_sanitization_rules

class ContinuousCompiler:
    """Compiles deterministic multi-segment continuous flow chains from DNA Freeze + Dual-RAG."""

    NEGATIVE_GUARDRAIL = (
        "hard cut, scene transition, fade to black, camera teleport, angle jump, "
        "plastic skin, smooth airbrushed skin, beauty filter, face morphing, "
        "identity drift, extra limbs, temporal flicker"
    )

    def __init__(
        self,
        db_engine: AsyncEngine,
        isolated_training_db_path: str | Path = "./data/isolated_training.db",
    ) -> None:
        self.db_engine = db_engine
        self.isolated_training_db_path = Path(isolated_training_db_path)
        self.audio_planner = AudioTimelinePlanner()
        self.settings = get_settings()

    async def _generate_prompt_with_llm(self, system_prompt: str, user_prompt: str) -> str:
        """Call LLM to generate pure visual prompt."""
        url = f"{self.settings.effective_llm_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.effective_llm_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.settings.llm_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            "temperature": 0.7,
            "stream": False,
        }
        
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    content = data["choices"][0]["message"]["content"].strip()
                    
                    # Enhanced Sanitization (Meta-Instruction Removal)
                    patterns = load_sanitization_rules()
                    for p in patterns:
                        content = re.sub(p, "", content, flags=re.IGNORECASE)
                    content = re.sub(r"\s+", " ", content).strip()
                    
                    return content
                else:
                    return f"Error generating prompt: {resp.text}"
        except Exception as e:
            return f"Error: {str(e)}"

    async def confirm_dna_freeze(self, project_id: str) -> Dict[str, Any]:
        async with self.db_engine.connect() as conn:
            proj = (
                await conn.execute(
                    text(
                        "SELECT id, title, target_style_code, special_genre_slug, visual_style_mode "
                        "FROM projects WHERE id = :pid"
                    ),
                    {"pid": project_id},
                )
            ).fetchone()
            if proj is None:
                raise ValueError(f"Project '{project_id}' not found.")

            chars = (
                await conn.execute(
                    text(
                        "SELECT id, name, role, base_prompt, closeup_image_url, front_image_url, "
                        "three_quarter_image_url, dna_seed "
                        "FROM characters WHERE project_id = :pid"
                    ),
                    {"pid": project_id},
                )
            ).fetchall()

        if not chars:
            raise ValueError(
                f"Master DNA Freeze not confirmed: project '{project_id}' has no characters."
            )

        dna_refs: List[str] = []
        char_descriptions: List[str] = []
        for c in chars:
            cid, name, role, base_prompt, closeup, front, three_q, dna_seed = c
            for ref in (closeup, front, three_q):
                if ref:
                    dna_refs.append(ref)
            if not (closeup or front or three_q or dna_seed is not None):
                raise ValueError(
                    f"Master DNA Freeze incomplete for character '{name}' ({cid})."
                )
            char_descriptions.append(
                f"{name} ({role}): {base_prompt} | raw medium-format biometric, visible skin pores, zero beauty-filter smoothing"
            )

        return {
            "project": {
                "id": proj[0],
                "title": proj[1],
                "target_style_code": proj[2],
                "special_genre_slug": proj[3],
                "visual_style_mode": proj[4],
            },
            "dna_anchor_refs": dna_refs,
            "character_descriptions": char_descriptions,
        }

    def _query_isolated_training_rag(self, style_keys: List[str]) -> List[str]:
        if not self.isolated_training_db_path.exists():
            return []
        conn = sqlite3.connect(f"file:{self.isolated_training_db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            placeholders = ",".join("?" for _ in style_keys)
            rows = conn.execute(
                f"SELECT style_key, title FROM isolated_training_chunks WHERE style_key IN ({placeholders}) ORDER BY created_at DESC LIMIT 12",
                tuple(style_keys),
            ).fetchall()
            return [f"[{r[0]}] {r[1]}" for r in rows if r[1]]
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def _query_pure_isolated_training(
        self, allowlist: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        keys = [str(k).strip().lower() for k in (allowlist or ["continuous_flow"]) if str(k).strip()]
        if not keys:
            keys = ["continuous_flow"]
        if not self.isolated_training_db_path.exists():
            return []
        conn = sqlite3.connect(f"file:{self.isolated_training_db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='isolated_training_chunks'")
            if not cursor.fetchone():
                return []
            # Same predicate shape as IsolatedTrainingStore.chunks_by_namespace,
            # parameterized per-namespace with case normalization. Read-only: the
            # store constructor is intentionally not used here (it creates the DB).
            placeholders = ",".join("?" for _ in keys)
            rows = conn.execute(
                "SELECT title, content_hash FROM isolated_training_chunks "
                f"WHERE LOWER(namespace) IN ({placeholders})",
                tuple(keys),
            ).fetchall()
            return [{"title": r[0], "content_hash": r[1]} for r in rows]
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    async def get_scene_beats(self, project_id: str) -> List[str]:
        async with self.db_engine.connect() as conn:
            try:
                rows = (
                    await conn.execute(
                        text("SELECT summary FROM scenes WHERE project_id = :pid ORDER BY scene_number ASC LIMIT 12"),
                        {"pid": project_id},
                    )
                ).fetchall()
                return [r[0] for r in rows if r[0]]
            except Exception:
                return []

    async def compile_manifest(
        self,
        project_id: str,
        placement: str = "PRE_SCENE_1",
        mode: str = "SEQUENTIAL",
        total_segments: int = 5,
        dialogue_script: str = "",
        custom_bg_path: Optional[str] = None,
        initial_keyframe_path: Optional[str] = None,
        parallel_keyframes: Optional[List[str]] = None,
        j_cut_offset_sec: float = 0.75,
        l_cut_offset_sec: float = 0.75,
        prompt_strategy: str = "SEAMLESS_TEMPLATE",
        technique_allowlist: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        chain_id = str(uuid.uuid4())
        structlog.contextvars.bind_contextvars(correlation_id=chain_id)
        log = structlog.get_logger("polia.continuous_compiler")
        log.info("Starting compilation", project_id=project_id, chain_id=chain_id)
        
        dna_ctx = await self.confirm_dna_freeze(project_id)
        proj = dna_ctx["project"]
        scene_beats = await self.get_scene_beats(project_id)

        # 1. Deterministic Invariance Lock
        invariance_spec = {
            "focal_length": "35mm",
            "lighting": "4800K cinematic key-fill",
            "outfit": dna_ctx["character_descriptions"][0].split("|")[0].strip(), # Simplified for demo
            "environment": custom_bg_path or "unspecified industrial space",
            "biometric_detail": "visible skin pores, zero beauty-filter smoothing",
        }
        invariance_str = ", ".join([f"{k}: {v}" for k, v in invariance_spec.items()])

        # Context setup for LLM & Metadata
        allowlist = [str(k).strip().lower() for k in (technique_allowlist or ["continuous_flow"]) if str(k).strip()]
        if not allowlist:
            allowlist = ["continuous_flow"]
        source_metadata = {}
        if prompt_strategy == "ISOLATED_TRAINING_DB":
            training_data = self._query_pure_isolated_training(allowlist)
            if training_data:
                context = " ; ".join([d['title'] for d in training_data])
                source_metadata = {
                    "trained_records_count": len(training_data),
                    "sources": [d['title'] for d in training_data],
                    "techniques_used": allowlist,
                    "training_warning": None
                }
            else:
                context = get_template_content()
                template = load_seamless_template()
                source_metadata = {
                    "template_name": template.get("template_name"),
                    "version": template.get("version"),
                    "source_repo": "https://github.com/Eric-Lautanen/seamless-ai-video-prompt-template",
                    "trained_records_count": 0,
                    "sources": [],
                    "techniques_used": allowlist,
                    "training_warning": (
                        "Isolated training kosong untuk "
                        f"{', '.join(allowlist)}; fallback eksplisit ke SEAMLESS_TEMPLATE."
                    ),
                }
        else:
            context = get_template_content()
            template = load_seamless_template()
            source_metadata = {
                "template_name": template.get("template_name"),
                "version": template.get("version"),
                "source_repo": "https://github.com/Eric-Lautanen/seamless-ai-video-prompt-template",
                "training_warning": None
            }

        # Build prompts
        audio_plan = self.audio_planner.plan_timeline(
            dialogue_script=dialogue_script,
            total_segments=total_segments,
            j_cut_offset_sec=j_cut_offset_sec,
            l_cut_offset_sec=l_cut_offset_sec,
        )

        segments_out: List[Dict[str, Any]] = []

        async with self.db_engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO continuous_chains (chain_id, project_id, placement, mode, total_segments, status, prompt_strategy) VALUES (:chain_id, :project_id, :placement, :mode, :total_segments, 'PENDING', :prompt_strategy)"),
                {"chain_id": chain_id, "project_id": project_id, "placement": placement, "mode": mode, "total_segments": total_segments, "prompt_strategy": prompt_strategy},
            )

            for idx in range(total_segments):
                seg_num = idx + 1
                
                # Instruction for self-contained, continuous, sanitized prompt
                user_prompt = (
                    f"Generate a 10s cinematic visual prompt (Segment {seg_num}).\n"
                    f"Invariance Lock: {invariance_str}.\n"
                    f"Subject: {' ; '.join(dna_ctx['character_descriptions'])}.\n"
                    f"Action: {scene_beats[idx] if idx < len(scene_beats) else 'continuous movement'}.\n"
                    "CRITICAL RULES:\n"
                    "- 100% SELF-CONTAINED: Describe concrete subject, outfit, lighting, lens, env in EVERY segment.\n"
                    "- CONTINUITY: Start from the pose/framing of a smooth movement continuation, do not mention Segments, do not mention 'previous scene'.\n"
                    "- OUTPUT: ONLY the cinematic visual prompt string."
                )

                compiled_prompt = await self._generate_prompt_with_llm(context, user_prompt)

                seg_id = str(uuid.uuid4())
                win = audio_plan["segment_windows"][idx]

                await conn.execute(
                    text(
                        "INSERT INTO chain_segments (segment_id, chain_id, segment_index, compiled_prompt, negative_prompt, status, audio_start_sec, audio_end_sec) "
                        "VALUES (:segment_id, :chain_id, :segment_index, :compiled_prompt, :negative_prompt, 'PENDING', :audio_start_sec, :audio_end_sec)"
                    ),
                    {
                        "segment_id": seg_id,
                        "chain_id": chain_id,
                        "segment_index": seg_num,
                        "compiled_prompt": compiled_prompt,
                        "negative_prompt": self.NEGATIVE_GUARDRAIL,
                        "audio_start_sec": win["audio_start_sec"],
                        "audio_end_sec": win["audio_end_sec"],
                    },
                )
                segments_out.append({
                    "segment_id": seg_id,
                    "segment_index": seg_num,
                    "compiled_prompt": compiled_prompt,
                    "dna_anchor_refs": dna_ctx["dna_anchor_refs"],
                    "audio_start_sec": win["audio_start_sec"],
                    "audio_end_sec": win["audio_end_sec"],
                    "status": "PENDING"
                })

        return {
            "chain_id": chain_id,
            "project_id": project_id,
            "placement": placement,
            "mode": mode,
            "total_segments": total_segments,
            "prompt_strategy": prompt_strategy,
            "source_metadata": source_metadata,
            "audio_timeline": audio_plan,
            "segments": segments_out,
        }
