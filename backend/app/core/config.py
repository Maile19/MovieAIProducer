from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent

MUSE_IMAGE_PROVIDER_ALIASES = frozenset(
    {"muse_image", "meta_muse", "muse_image_1.0", "dev_meta", "meta_ai", "muse"}
)

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(_PROJECT_ROOT / ".env", ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "MovieAIProducer"
    app_env: str = "development"
    debug: bool = False

    public_base_url: str = "https://producer.apologets.com"

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)

    log_level: str = "INFO"
    service_name: str = "movieai-producer"

    database_path: Path = Path("./data/movieai.db")
    database_url: str | None = None
    asset_storage_path: Path = Path("./data/assets")

    allowed_hosts: str = (
        "localhost,127.0.0.1,testserver,producer.apologets.com"
    )

    # Google OAuth 2.0 Credentials
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "https://producer.apologets.com/api/v1/auth/google/callback"

    # Frontend & Session Security
    frontend_url: str = "https://producer.apologets.com"
    jwt_secret_key: str = "temporary-dev-jwt-secret-key-32-chars-long"
    jwt_algorithm: str = "HS256"
    jwt_expires_in_hours: int = 168
    cookie_domain: str | None = None
    cookie_secure: bool = False
    cookie_name: str = "movieai_session"
    cookie_samesite: str = "lax"

    # Access Control: "whitelist" or "open"
    auth_access_mode: str = "whitelist"
    allowed_gmail_users: str = "needgenius19@gmail.com"

    # Hugging Face Stable Diffusion 3.5 Large Configuration
    hf_token: str = ""
    sd35_default_steps: int = 28
    sd35_space_url: str = "https://stabilityai-stable-diffusion-3-5-large.hf.space"
    preview_storage_path: Path = Path("./data/assets/previews")

    # Image Provider Configuration (strict scope: google_flow | muse_image)
    # ``image_provider_default`` is the env-backed active image provider;
    # the per-project DB render-provider config overrides it in the UI flow.
    image_provider_default: str = "google_flow"
    image_fallback_chain: str = "muse_image,mock"
    muse_image_timeout_seconds: float = 60.0
    muse_image_max_retries: int = 1

    # Meta Model API (dev.meta.ai) — Muse Image generation & editing.
    # ``muse_image_*`` are the canonical names; ``meta_api_*`` remain as
    # legacy env aliases so existing .env files keep working.
    meta_api_base_url: str = "https://api.meta.ai/v1"
    meta_api_key: str = ""
    meta_default_model: str = "muse-image-1.0"
    muse_image_base_url: str = ""
    muse_image_api_key: str = ""

    # Muse Multimodal — video clip analysis for isolated training (all 23 cards)
    # Frame-sampled video understanding goes through 9router combo `muse`.
    muse_video_model: str = "muse"
    muse_video_base_url: str = ""  # empty -> effective_llm_base_url (9Router)
    muse_video_api_key: str = ""  # empty -> effective_llm_api_key
    muse_video_timeout_seconds: float = 300.0
    muse_video_max_frames: int = 8
    muse_video_frame_long_edge: int = 640
    video_upload_max_mb: int = 150
    video_max_duration_seconds: float = 360.0

    @property
    def effective_muse_video_base_url(self) -> str:
        return (self.muse_video_base_url or self.effective_llm_base_url).rstrip("/")

    @property
    def effective_muse_video_api_key(self) -> str:
        return self.muse_video_api_key or self.effective_llm_api_key

    @property
    def video_upload_max_bytes(self) -> int:
        return max(1, int(self.video_upload_max_mb)) * 1024 * 1024

    @property
    def effective_preview_storage_path(self) -> Path:
        if self.preview_storage_path.is_absolute():
            return self.preview_storage_path
        project_root = Path(__file__).resolve().parent.parent.parent.parent
        return project_root / self.preview_storage_path

    @property
    def effective_muse_image_base_url(self) -> str:
        return (self.muse_image_base_url or self.meta_api_base_url or "").strip().rstrip("/")

    @property
    def effective_muse_image_api_key(self) -> str:
        return (self.muse_image_api_key or self.meta_api_key or "").strip()

    @property
    def image_provider(self) -> str:
        """Canonical active image provider (``google_flow`` | ``muse_image``)."""
        norm = (self.image_provider_default or "").strip().lower().replace("-", "_")
        if norm in ("google_flow", "googleflow"):
            return "google_flow"
        if norm in MUSE_IMAGE_PROVIDER_ALIASES:
            return "muse_image"
        return "google_flow"

    @property
    def fallback_chain_list(self) -> list[str]:
        allowed = []
        for raw in self.image_fallback_chain.split(","):
            item = raw.strip().lower().replace("-", "_")
            if item in ("muse_image", "meta_muse", "muse"):
                item = "muse_image"
            if item in ("google_flow", "muse_image", "mock") and item not in allowed:
                allowed.append(item)
        return allowed or ["muse_image", "mock"]

    # LLM Screenplay Writer Configuration
    llm_base_url: str = "http://127.0.0.1:8080/v1"
    llm_api_key: str = ""  # set via env/.env (OPENAI_API_KEY or LLM_API_KEY); never hardcode
    llm_model: str = "geminis"
    screenwriter_llm_model: str = "gemini/gemini-3.5-flash-lite"
    # Phase-specific screenwriter routing (recovery Phase 5, 2026-12-16).
    # Defaults are channels VERIFIED working through 9Router on
    # 2026-12-20 live probes with the dedicated LLM_API_KEY: `geminis`
    # and `gemini/gemini-3.5-flash-lite` returned HTTP 200; the `muse`
    # combo currently 404s ("No active credentials for provider: codex",
    # all codex connections inactive) and MovieAI/open1 404 the same way
    # (no active openai credentials), while oc/deepseek free models hit
    # the OpenCode free-usage 429. Restore act/scene `muse` and continuity
    # via env once those credentials/quotas allow (SCREENWRITER_MODEL_*):
    # No silent downgrade for a caller-chosen model: failures raise with
    # the requested phase+model recorded in the error and provenance log.
    # Treatment runs on geminis: the single treatment+50-beats response
    # times out on muse even at 600s (measured twice); geminis completes
    # it. NOTE (P0-1): the 600s treatment cap is now effective — see
    # _PHASE_ATTEMPT_TIMEOUT_CAPS precedence in screenwriter.py. Act/scene
    # default to gemini-3.5-flash-lite until the muse combo credentials
    # are active again (explicit llm_config.model still wins per request).
    screenwriter_model_treatment: str = "geminis"
    # Per-act beat-sheet fill routing (2026-12-17 audit): empty means
    # inherit treatment routing (preserves pre-existing behavior);
    # set SCREENWRITER_MODEL_BEAT_SHEET=muse to route the structured
    # per-act fill calls to the stronger schema-following combo.
    screenwriter_model_beat_sheet: str = ""
    screenwriter_model_act: str = "gemini/gemini-3.5-flash-lite"
    screenwriter_model_scene: str = "gemini/gemini-3.5-flash-lite"
    screenwriter_model_dialogue: str = "gemini/gemini-3.5-flash-lite"
    # Client-side fallback chain across 9Router combos: when the routed
    # combo/API fails (429 exhausted, 401/403/404 dead member, transport
    # timeout), _call_llm rotates to the next combo here instead of
    # aborting the batch. Env: SCREENWRITER_MODEL_FALLBACKS (comma list).
    # P0-3 (2026-12-20 live probes): the previous "muse,MovieAI,open1"
    # chain is entirely dead right now (404 no active credentials), so
    # fallbacks point at verified-200 channels only. Keep `geminis` as
    # the universal backstop. Explicit-card routes rotate here ONLY on
    # transient errors (429/5xx/timeout/transport), never on 4xx client.
    screenwriter_model_fallbacks: str = "geminis,gemini/gemini-3.5-flash-lite"
    screenwriter_model_continuity: str = "gemini/gemini-3.5-flash-lite"
    screenwriter_model_judge: str = "gemini/gemini-3.5-flash-lite"
    # Director shot planning (PolyaDirectorBlueprintEngine) runs on the
    # verified Gemini combo (`geminis`, same channel as treatment) for
    # planning depth; retrieval speed comes from the trainer embedding path.
    # Env: SCREENWRITER_MODEL_DIRECTOR.
    screenwriter_model_director: str = "geminis"
    # Character/cast generation (Polya Bible endpoints) runs on the
    # verified `geminis` combo by default. The product rule forbids
    # flash-lite for character naming (see _phase_model guard), so the
    # 2026-12-20 live probe (flash-lite HTTP 200) does NOT make it the
    # cast channel; the previous `open1` default 404s with no active
    # openai credentials. A per-request llm_config.model from the
    # 50-Scene provider card still wins when set.
    # Env: SCREENWRITER_MODEL_CHARACTER_CAST.
    screenwriter_model_character_cast: str = "geminis"
    llm_timeout_seconds: float = 180.0
    # Measured batch deadline (Agent 2): bounds one whole scene generation
    # (generate-range / generate-act: every chunk, transport retry and
    # parse repair) so a slow call cannot double the per-attempt timeout
    # without limit. Env: LLM_BATCH_TIMEOUT_SECONDS; <= 0 disables only
    # this batch deadline (per-attempt llm_timeout_seconds still applies).
    # Tests may override with a small value via settings or env.
    llm_batch_timeout_seconds: float = 900.0
    # Scene-scaled treatment batch deadline: base + per_scene * total_scenes,
    # clamped to [min, max]. Env: LLM_TREATMENT_TIMEOUT_{BASE,PER_SCENE,MIN,MAX}_SECONDS.
    llm_treatment_timeout_base_seconds: float = 120.0
    llm_treatment_timeout_per_scene_seconds: float = 10.0
    llm_treatment_timeout_min_seconds: float = 180.0
    llm_treatment_timeout_max_seconds: float = 900.0
    # Shared scene generation chunk size across act and range generation.
    # Small chunks (default 3) prevent direct-reasoning truncation
    # (finish_reason=length) and keep directed retries bounded inside
    # batch deadlines. Env: SCREENWRITER_SCENE_CHUNK_SIZE.
    screenwriter_scene_chunk_size: int = Field(default=3, ge=1, le=18)
    openai_base_url: str | None = None
    openai_api_key: str | None = None

    @property
    def effective_llm_base_url(self) -> str:
        return self.openai_base_url or self.llm_base_url or "http://127.0.0.1:8080/v1"

    @property
    def effective_llm_api_key(self) -> str:
        # Recovery fix (2026-12-16): the dedicated LLM_API_KEY is the valid
        # 9Router credential; the generic OPENAI_API_KEY in .env had gone
        # stale and shadowed it, making every screenwriter call fail 401.
        # Prefer the dedicated key unless the base URL is real OpenAI.
        # (Local 9Router URLs also arrive via OPENAI_BASE_URL in .env and
        # must use the dedicated 9Router credential.)
        if self.openai_base_url and "openai.com" in self.openai_base_url:
            return self.openai_api_key or self.llm_api_key or ""
        return self.llm_api_key or self.openai_api_key or ""

    # Polia AI Director RAG Bridge (Local Port 8765)
    polia_rag_enabled: bool = True
    polia_rag_url: str = "http://127.0.0.1:8765"
    polia_rag_token: str = ""
    polia_rag_timeout_sec: float = 8.0

    # Screenwriter RAG bridge removed (2026-12-15): generation and isolated
    # training no longer use a screenwriter trainer (formerly port 8766).

    # Phase 1 Export Pipeline Certification Gate
    # True (default): never hardcode certified=true / effective_score=100 in
    # universal_blueprint_optimizer; derive export_status from _export_status
    # and validator findings. Set STRICT_PIPELINE_CERTIFICATION=false to
    # revert to legacy optimizer stamping in an emergency.
    strict_pipeline_certification: bool = True

    @property
    def allowed_users_list(self) -> list[str]:
        return [
            email.strip().lower()
            for email in self.allowed_gmail_users.split(",")
            if email.strip()
        ]

    @property
    def async_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite+aiosqlite:///{self.database_path}"

    @property
    def allowed_host_list(self) -> list[str]:
        return [
            host.strip()
            for host in self.allowed_hosts.split(",")
            if host.strip()
        ]

@lru_cache
def get_settings() -> Settings:
    return Settings()
