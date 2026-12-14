from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Resolves to the project root (Xynect/) regardless of CWD.
# config.py lives at backend/app/core/config.py → 4 parents up = project root.
_ENV_FILE = Path(__file__).resolve().parent.parent.parent.parent / ".env"


class Settings(BaseSettings):
    database_url: str = "postgresql://xynect:xynect_password@localhost:5432/xynect_mvp"
    backend_port: int = 8000
    upload_dir: str = "./storage/uploads"
    session_ttl_hours: int = 24
    max_upload_mb: int = 75

    next_public_api_base_url: str = "http://localhost:8000"
    frontend_url: str = "http://localhost:3000"

    openai_api_key: str = ""
    anthropic_api_key: str = ""
    llm_provider: str = "stub"
    llm_model: str = "gpt-4.1"

    # ── Stage 5A: hybrid local + GCS archival ────────────────────────────
    # Local disk remains the working copy for upload + extraction. When
    # enabled, copies of the original upload and extraction debug artifacts
    # are pushed to GCS *after* extraction completes (durable archive only,
    # never the source of truth at this stage).
    gcs_enabled: bool = False
    gcs_bucket_name: str = ""
    gcs_upload_prefix: str = "uploads"
    gcs_debug_prefix: str = "extraction_debug"
    gcs_upload_after_extraction: bool = True

    # PDF extraction tuning (LangChain crop-planning algorithm)
    pdf_render_dpi: int = 150
    pdf_crop_dpi: int = 150
    pdf_overlay_dpi: int = 120
    pdf_crop_expand_ratio: float = 0.05
    pdf_max_crop_regions_per_page: int = 6  # one crop per schedule table; a sheet can carry 4+ tables
    pdf_min_crop_area_ratio: float = 0.01
    pdf_max_crop_area_ratio: float = 0.90
    pdf_strong_title_threshold: float = 85.0
    pdf_top_native_text_backup_pages: int = 5
    pdf_max_candidate_pages_sent_to_llm: int = 8
    pdf_debug_output_dir: str = "./storage/extraction_debug"
    pdf_save_debug_artifacts: bool = True

    # Fast deterministic page routing (pre-analyzer). When enabled and the
    # router is highly confident, the heavy page_analyzer + candidate_selector
    # path is skipped for schedule/elevation candidate selection.
    pdf_fast_router_enabled: bool = True

    # Per-stage reasoning effort for the PDF vision pipeline (all stages share
    # LLM_MODEL). Allowed: "none" | "low" | "medium" | "high". NOTE: a custom
    # temperature=0 is only compatible with effort="none"; the client omits
    # temperature for any higher effort (the API rejects it otherwise).
    pdf_project_info_reasoning_effort: str = "none"      # OCR-style field extraction
    pdf_crop_plan_reasoning_effort: str = "medium"       # spatial crop boundaries
    pdf_schedule_extract_reasoning_effort: str = "medium"  # dimension interpretation + cross-check (medium: same accuracy as high on the benchmark PDFs, 1.4-2x faster)
    pdf_elevation_crop_plan_reasoning_effort: str = "medium"  # full-elevation detection

    # M3 elevation extraction (floors -> openings -> classification -> counting)
    # on every M2 elevation crop. Off by default: it runs before review_ready and
    # adds roughly 3-5 min of sequential LLM time and ~$0.05-0.13 per elevation.
    pdf_elevation_m3_enabled: bool = False

    # Max concurrent LLM calls within one PDF extraction (crop planning,
    # schedule extraction and elevation crop planning run one call per page
    # in parallel, up to this many at once). 1 restores the sequential flow.
    pdf_llm_max_concurrency: int = 8

    # Per-call timeout (seconds) for the PDF vision pipeline's LLM calls; a call
    # that times out is retried up to pdf_llm_max_retries times. Short calls
    # (project info, crop planning, elevation crop planning) normally take
    # 2-10 s; schedule extraction writes every row of a page, so it gets longer.
    pdf_llm_short_timeout_s: float = 30.0
    pdf_llm_extract_timeout_s: float = 120.0
    pdf_llm_max_retries: int = 2

    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
