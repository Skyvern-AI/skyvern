import base64
import logging
import os
import platform
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from skyvern import constants
from skyvern.constants import REPO_ROOT_DIR, SKYVERN_DIR
from skyvern.utils.env_paths import (
    BACKEND_ENV_BASENAMES,
    BACKEND_ENV_INTENT_ENV_VAR,
    EnvIntent,
    backend_env_path_candidates,
)


def _default_database_string() -> str:
    """Return the default DATABASE_STRING.

    Uses a SQLite file at ~/.skyvern/data.db so that ``skyvern run server``
    works out of the box without Docker or Postgres.  Users who set
    DATABASE_STRING in .env or the environment get Postgres automatically
    (pydantic-settings reads env before the default_factory runs).

    This is a pure string computation — no filesystem side effects.
    The parent directory is created by _ensure_sqlite_dir() at engine
    build time (agent_db.py) or server bootstrap time (api_app.py).
    """
    db_path = Path.home() / ".skyvern" / "data.db"
    return f"sqlite+aiosqlite:///{db_path}"


def _ensure_sqlite_dir(database_string: str) -> None:
    """Create the parent directory for a file-backed SQLite database URL.

    No-op for in-memory SQLite (`:memory:`) or non-SQLite URLs.
    """
    if not database_string.startswith("sqlite") or ":memory:" in database_string:
        return
    db_file = database_string.split("///", 1)[-1]
    Path(db_file).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


# NOTE: _DEFAULT_ENV_FILES resolves .env paths at import time and assumes
# the process has changed dir to the desired project root by this time.
# Even if we were to resolve paths at instantiation time, the global `settings`
# singleton instantiation at the bottom of this file also runs at import time
# and relies on the same assumption.
#
# pydantic-settings applies later dotenv files with higher precedence, so the
# resolver's read-priority order is reversed here. With no explicit CLI intent,
# AUTO preserves legacy self-hosted imports by only considering ./.env.
def _settings_env_intent() -> EnvIntent:
    try:
        return EnvIntent(os.getenv(BACKEND_ENV_INTENT_ENV_VAR, EnvIntent.AUTO.value))
    except ValueError:
        return EnvIntent.AUTO


def _settings_env_file_candidates(basename: str) -> tuple[Path, ...]:
    return tuple(reversed(backend_env_path_candidates(basename, intent=_settings_env_intent())))


_DEFAULT_ENV_FILES = tuple(
    candidate for basename in BACKEND_ENV_BASENAMES for candidate in _settings_env_file_candidates(basename)
)


LOG = logging.getLogger(__name__)


class CodeBlockMode(StrEnum):
    enabled = "enabled"
    entitlement = "entitlement"
    disabled = "disabled"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=_DEFAULT_ENV_FILES, extra="ignore", hide_input_in_errors=True)

    # settings for experimentation
    ENABLE_EXP_ALL_TEXTUAL_ELEMENTS_INTERACTABLE: bool = False
    FEATURE_FLAGS_YAML_PATH: Path | None = None

    # Script reviewer settings
    SCRIPT_REVIEW_DAILY_CAP: int = 5  # Max script reviews per wpid per day (all review types)

    ADDITIONAL_MODULES: list[str] = []

    # Whole-display recording is opt-in and intended for packaged Linux workers only. Default OFF keeps
    # ordinary local/OSS users on the existing Playwright per-page recording path. Enabling replaces
    # per-page recording with one change-driven whole-display MP4 for an explicitly selected cohort.
    EXCLUSIVE_DISPLAY_RECORDING: bool = False
    # Narrow, validated whole-display recording profile (safe defaults; invalid values fall back explicitly).
    DISPLAY_RECORDING_OUTPUT_WIDTH: int = 1280
    DISPLAY_RECORDING_OUTPUT_HEIGHT: int = 720
    DISPLAY_RECORDING_MAX_FPS: int = 15
    DISPLAY_RECORDING_CRF: int = 28
    DISPLAY_RECORDING_KEYFRAME_SECONDS: int = 5
    # How many browser runs one worker drives at once (mirrors the worker env of the same name; default 1 =
    # historical pod-per-run). Whole-display recording captures the ENTIRE display, and the per-display flock
    # only blocks a second recorder, not a second browser sharing the display — so it is display-ownership-safe
    # only at concurrency == 1. The recorder reads this to fail closed above 1.
    BROWSER_WORKER_MAX_CONCURRENT_ACTIVITIES: int = 1

    BROWSER_TYPE: str = "chromium-headful"
    BROWSER_SESSION_STARTUP_TIMEOUT_SECONDS: float = 55.0
    BROWSER_REMOTE_DEBUGGING_URL: str = "http://127.0.0.1:9222"
    BROWSER_REMOTE_DEBUGGING_HOST_HEADER: str | None = None
    BROWSER_REMOTE_DEBUGGING_CONNECT_HEADERS: str | None = None
    BROWSER_CDP_CONNECT_TIMEOUT_MS: int = 120000
    # Uncalibrated rollout defaults: the byte limits bound worker disk and memory per run, and the file limit bounds
    # per-file save cost within the 180 s save timeout.
    BROWSER_DOWNLOAD_MAX_FILE_SIZE_BYTES: int = Field(default=100 * 1024 * 1024, gt=0)
    BROWSER_DOWNLOAD_MAX_RUN_SIZE_BYTES: int = Field(default=512 * 1024 * 1024, gt=0)
    BROWSER_DOWNLOAD_MAX_FILES_PER_RUN: int = Field(default=300, gt=0)
    # connect_over_cdp_with_retry budget. The defaults give ~15s of total backoff
    # (1+2+3+4+5) across attempts so a browser that is slow to bind its local CDP
    # port (e.g. a cold-starting stealth Chromium on 127.0.0.1:9222) is reconnected
    # instead of surfacing an opaque ECONNREFUSED.
    CDP_CONNECT_RETRY_ATTEMPTS: int = 6
    CDP_CONNECT_RETRY_BACKOFF_SECONDS: list[float] = [1, 2, 3, 4, 5]
    CHROME_EXECUTABLE_PATH: str | None = None
    MAX_SCRAPING_RETRIES: int = 0
    VIDEO_PATH: str | None = "./video"
    VIDEO_COMPRESSION_ENABLED: bool = True
    # SKY-15288: when enabled, in-progress recording snapshots copy the already-uploaded prefix
    # server-side (UploadPartCopy against the prior ETag) and upload only the new tail; any unsupported
    # condition or failure falls back to the Phase 1 full-prefix stream. Off by default.
    RECORDING_INCREMENTAL_COMPOSE_ENABLED: bool = False
    VIDEO_COMPRESSION_CRF: int = 28
    VIDEO_COMPRESSION_PRESET: str = "veryfast"
    VIDEO_COMPRESSION_TIMEOUT_SECONDS: float = 300.0
    VIDEO_FINAL_SYNC_TIMEOUT_SECONDS: float = 750.0
    HAR_PATH: str | None = "./har"
    BROWSER_HAR_RECORDING_ENABLED: bool = True
    # Ids of the organizations whose runs are recorded while the switch above is off.
    BROWSER_HAR_RECORDING_FOR: list[str] = []
    LOG_PATH: str = "./log"
    TEMP_PATH: str = "./temp"
    DOWNLOAD_PATH: str = f"{REPO_ROOT_DIR}/downloads"
    BROWSER_ACTION_TIMEOUT_MS: int = 5000
    # Playwright's `Locator.count()` and the iframe-chain `query_selector`/`content_frame` probes take
    # no timeout argument, so a renderer that stopped answering leaves each one waiting on a protocol
    # reply forever. The action deadline adds its headroom to this budget; expiry means the page stopped
    # answering, not that a healthy lookup was merely slow.
    BROWSER_ELEMENT_LOOKUP_TIMEOUT_MS: int = 5000
    BROWSER_ACTION_MAX_EXECUTION_SECONDS: int = 1200
    WORKER_STALL_DUMP_SECONDS: int = 0
    # "enforce" is deliberately absent: the policy core can only observe until every sink consumes
    # an exact approval, so an enforcing value must be unrepresentable rather than merely unused.
    BROWSER_ACTION_POLICY_MODE: Literal["disabled", "observe"] = "disabled"
    POPUP_VIDEO_PATH_TIMEOUT_SECONDS: float = 3.0
    CACHED_ACTION_DELAY_SECONDS: float = 1.0
    # Page readiness settings for cached action execution
    # These help prevent cached actions from executing before the page is fully loaded
    PAGE_READY_NETWORK_IDLE_TIMEOUT_MS: float = 3000  # Wait for network idle (short timeout)
    PAGE_READY_LOADING_INDICATOR_TIMEOUT_MS: float = 5000  # Wait for loading indicators to disappear
    PAGE_READY_DOM_STABLE_MS: float = 300  # Time with no DOM mutations to consider stable
    PAGE_READY_DOM_STABILITY_TIMEOUT_MS: float = 3000  # Max time to wait for DOM stability
    BROWSER_SCREENSHOT_TIMEOUT_MS: int = 20000
    # Minimum seconds between the full gc.collect() runs after multi-viewport screenshot stitches, per
    # process. Each run pauses every browser session on the event loop; 0 collects after every stitch.
    SCREENSHOT_STITCH_GC_MIN_INTERVAL_SECONDS: float = 60.0
    # Consecutive unanswered browser-protocol operations (spanning more than one kind) after which
    # a run stops starting new steps against that browser. Sized so a healthy run — which lands
    # hundreds of successful operations per step, any one of which resets the count — cannot reach
    # it, while a browser answering nothing does within a single step. 0 disables the check.
    BROWSER_DEGRADED_TIMEOUT_STRIKES: int = 8
    # Best-effort per-action capture inside a code block. Awaited in the user's own call chain,
    # so its cost lands on CODE_BLOCK_EXECUTION_TIMEOUT_SECONDS; kept far under the browser
    # default because a page that cannot answer in this budget is already dying.
    CODE_BLOCK_RECORDING_SCREENSHOT_TIMEOUT_MS: int = 3000
    BROWSER_LOADING_TIMEOUT_MS: int = 60000
    # Pre-screenshot readiness guard; kept short so a page that never settles
    # degrades fast instead of burning the full loading-timeout budget.
    BROWSER_SCREENSHOT_LOAD_STATE_TIMEOUT_MS: int = 5000
    BROWSER_SCRAPING_BUILDING_ELEMENT_TREE_TIMEOUT_MS: int = 60 * 1000  # 1 minute
    CODE_BLOCK_EXECUTION_TIMEOUT_SECONDS: int = 300
    # In-block OTP email/SMS poll budget; bounded under CODE_BLOCK_EXECUTION_TIMEOUT_SECONDS
    # so one fetch can't consume the whole block. TOTP re-mint is instant and unaffected.
    CODE_BLOCK_OTP_POLL_TIMEOUT_SECONDS: int = 120
    # Backstop for the dropdown option-loading scroll loop, which now ends on its own once the menu
    # is scrolled to the bottom and has stopped growing. Exceeding it is non-fatal — the LLM still
    # picks from whatever loaded — so this is kept short enough that a never-settling menu costs
    # seconds rather than the minutes a run's elapsed budget cannot absorb.
    OPTION_LOADING_TIMEOUT_MS: int = 60000
    # Wall-clock budget for the autocomplete guessed-value fanout, measured from the ladder's first
    # probe. The probe for the requested value always runs; this only gates the LLM-guessed retries,
    # each of which costs a full clear-and-retype plus a DOM scrape. Without it a control whose
    # options never match spent minutes per field before the discovery fallback was reached. The budget
    # stops new guesses from starting; a guess already in progress may overrun it. 0 disables this limit.
    AUTO_COMPLETION_LADDER_BUDGET_SECONDS: float = 60.0
    MAX_STEPS_PER_RUN: int = 10
    MAX_STEPS_PER_TASK_V2: int = 25
    MAX_ITERATIONS_PER_TASK_V2: int = 50
    # Eval-fleet levers below: each one changes task_v2 planner behavior, so they default off and
    # the benchmark values file turns them on. Do not flip a default to True without an org gate.
    TASK_V2_SKIP_COMPLETION_CHECK_AFTER_NAVIGATE: bool = False
    # Carry the planner's required_subgoals leg-checklist forward into the next planner
    # prompt so it refines rather than re-derives it each iteration.
    TASK_V2_CARRY_SUBGOALS: bool = False
    # Final N% of planner iterations: inject a wrap-up directive telling the planner to converge on
    # open required_subgoals instead of starting new legs (prevents budget exhaustion). 0 disables.
    TASK_V2_CONVERGE_PCT: int = 0
    # litellm num_retries for direct (non-router) LLM calls; 0 keeps current behavior.
    # Raise for low-QPM keys (e.g. local Vertex smoke) so 429s back off and retry instead of failing the run.
    LLM_DIRECT_NUM_RETRIES: int = 0
    # Umbrella for specific self-contained mini goals, per-block complete_criterion, and inline loop_values.
    # Default-off; the eval fleet forces it on and prod opts in per-org via the experimentation flag.
    PLANNER_MINI_GOAL_IMPROVEMENTS: bool = False
    # Upper bound on the number of open tabs screenshotted at task_v2 completion so the
    # trajectory judge can verify "keep N tabs open" rubrics without unbounded artifact spend.
    MAX_COMPLETION_TAB_SCREENSHOTS_PER_TASK_V2: int = 20
    # Overall wall-clock budget for the completion screenshot loop.
    COMPLETION_TAB_SCREENSHOTS_TOTAL_TIMEOUT_SECONDS: float = 60.0
    MAX_NUM_SCREENSHOTS: int = 10
    # Emit per-call image_tokens/image_cost/image_count on the LLM duration log so
    # screenshot spend can be monitored independently of the provider's blended tokens.
    LLM_IMAGE_COST_TRACKING_ENABLED: bool = True
    # Ratio should be between 0 and 1.
    # If the task has been running for more steps than this ratio of the max steps per run, then we'll log a warning.
    LONG_RUNNING_TASK_WARNING_RATIO: float = 0.95
    MAX_RETRIES_PER_STEP: int = 5
    # Static kill-switch for fail-fast shadow observability. Per-org rollout is the
    # PostHog flag FAIL_FAST_SHADOW; this only force-enables it everywhere (local/testing).
    FAIL_FAST_SHADOW: bool = False
    # Default-off telemetry for deterministic submission signals; enabling it only schedules
    # fire-and-forget shadow evaluation and does not change run behavior.
    SKYVERN_SUBMISSION_SIGNAL_SHADOW: bool = False
    # Global kill-switch for select/autocomplete shadow-match observability (LLM-vs-deterministic
    # agreement logging). Not per-org; set false to silence the logs everywhere.
    SKYVERN_SELECT_SHADOW_MATCH: bool = True
    FILE_DOWNLOAD_FALSE_CLICK_POPUP_GRACE_SECONDS: float = Field(default=0, ge=0, le=60)
    DEBUG_MODE: bool = False
    DATABASE_STRING: str = Field(default_factory=_default_database_string)
    DATABASE_REPLICA_STRING: str | None = None
    DATABASE_STATEMENT_TIMEOUT_MS: int = 60000
    DISABLE_CONNECTION_POOL: bool = False
    DATABASE_POOL_SIZE: int = 5
    DATABASE_POOL_MAX_OVERFLOW: int = 10
    # Timeout/recycle defaults mirror SQLAlchemy's QueuePool. Size pools per service
    # via env vars: raising defaults here multiplies across every engine and replica
    # and can exhaust pgbouncer client connections.
    DATABASE_POOL_TIMEOUT: int = 30
    DATABASE_POOL_RECYCLE: int = -1
    PROMPT_ACTION_HISTORY_WINDOW: int = 1
    TASK_RESPONSE_ACTION_SCREENSHOT_COUNT: int = 3

    ENV: str = "local"
    # Serves Swagger UI (/docs), ReDoc (/redoc) and a public /openapi.json. When off, /openapi.json needs authentication.
    API_DOCS_ENABLED: bool = True
    # Off by default because the self-hosted UI reads /config/runtime before anyone signs in.
    RUNTIME_CONFIG_AUTH_REQUIRED: bool = False
    # Synthetic browser fixture: never installed outside staging, disabled by default.
    EMBER_EVAL_AUTH_FIXTURE_ENABLED: bool = Field(
        default=False,
        validation_alias=AliasChoices("EMBER_EVAL_AUTH_FIXTURE_ENABLED", "COPILOT_EVAL_AUTH_FIXTURE_ENABLED"),
    )
    # "cdp": this process launches and drives browsers itself, so live views screencast them in-process.
    # Anything else: browsers run elsewhere and live views watch them remotely. Every live view is a CDP screencast.
    BROWSER_STREAMING_MODE: str = "vnc"
    # Access recheck interval for message sockets and screenshot streams; CDP input keeps a fixed interval.
    MESSAGE_SCREENSHOT_STREAM_RECHECK_SECONDS: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    EXECUTE_ALL_STEPS: bool = True
    JSON_LOGGING: bool = False
    MAX_API_REQUEST_BODY_SIZE: int = Field(default=32 * 1024 * 1024, gt=0)
    LOG_RAW_API_REQUESTS: bool = True
    # Successful (<400) GET/HEAD/OPTIONS are skipped by default: they dominate
    # log volume (health checks, polling) while carrying no mutation to audit.
    LOG_RAW_API_REQUESTS_SUCCESSFUL_READS: bool = False
    LOG_LEVEL: str = "INFO"
    # Opt-in INFO-log sampling for high-volume orgs. A log call marked
    # sampling=True is dropped from stdout/Datadog with probability
    # (1 - LOG_SAMPLING_RATE) when its org is in LOG_SAMPLING_ORG_IDS. The full
    # line is still captured in the per-run S3 log artifact. Both defaults make
    # this a no-op: an empty org list samples nothing and rate 1.0 keeps all.
    LOG_SAMPLING_RATE: float = 1.0
    LOG_SAMPLING_ORG_IDS: list[str] = []
    EMBER_RAW_SECRET_SAFETY_TIMEOUT_SECONDS: float = Field(
        default=12.0,
        validation_alias=AliasChoices(
            "EMBER_RAW_SECRET_SAFETY_TIMEOUT_SECONDS", "COPILOT_RAW_SECRET_SAFETY_TIMEOUT_SECONDS"
        ),
    )
    EMBER_RAW_SECRET_SAFETY_HEDGE_ENABLED: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "EMBER_RAW_SECRET_SAFETY_HEDGE_ENABLED", "COPILOT_RAW_SECRET_SAFETY_HEDGE_ENABLED"
        ),
    )
    EMBER_RAW_SECRET_SAFETY_HEDGE_DELAY_SECONDS: float = Field(
        default=3.0,
        validation_alias=AliasChoices(
            "EMBER_RAW_SECRET_SAFETY_HEDGE_DELAY_SECONDS", "COPILOT_RAW_SECRET_SAFETY_HEDGE_DELAY_SECONDS"
        ),
    )
    EMBER_COMPLETION_JUDGE_TIMEOUT_SECONDS: float = Field(
        default=12.0,
        validation_alias=AliasChoices(
            "EMBER_COMPLETION_JUDGE_TIMEOUT_SECONDS", "COPILOT_COMPLETION_JUDGE_TIMEOUT_SECONDS"
        ),
    )
    # A capture that runs out of time yields no page evidence at all, so the scout falls back to
    # dumping the page. Measured attaches on a live dashboard reach 8.6s; the former 4s bound cut the
    # tail off and a third of captures returned nothing.
    EMBER_SCOUT_ACT_OBSERVE_TIMEOUT_SECONDS: float = Field(
        default=12.0,
        validation_alias=AliasChoices(
            "EMBER_SCOUT_ACT_OBSERVE_TIMEOUT_SECONDS", "COPILOT_SCOUT_ACT_OBSERVE_TIMEOUT_SECONDS"
        ),
    )
    # Let an asynchronously rendered page settle before the scout's one factual evidence recapture.
    EMBER_SCOUT_ACT_OBSERVE_RECAPTURE_DELAY_SECONDS: float = Field(
        default=0.6,
        validation_alias=AliasChoices(
            "EMBER_SCOUT_ACT_OBSERVE_RECAPTURE_DELAY_SECONDS", "COPILOT_SCOUT_ACT_OBSERVE_RECAPTURE_DELAY_SECONDS"
        ),
    )
    # Kill switch for the factual clickable-controls evidence channel.
    EMBER_CLICKABLE_CONTROLS_EVIDENCE_ENABLED: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "EMBER_CLICKABLE_CONTROLS_EVIDENCE_ENABLED", "COPILOT_CLICKABLE_CONTROLS_EVIDENCE_ENABLED"
        ),
    )
    # Staged rollout for treating omitted runtime workflow proxy values as direct/no-proxy.
    # Off preserves the historical implicit residential default for anti-bot-sensitive traffic.
    RUNTIME_PROXY_DEFAULT_NONE_ENABLED: bool = False
    # Internal eval-only selector for the least-privileged direct-browser Copilot surface.
    EMBER_BROWSER_ABLATION_ENABLED: bool = Field(
        default=False,
        validation_alias=AliasChoices("EMBER_BROWSER_ABLATION_ENABLED", "WORKFLOW_COPILOT_BROWSER_ABLATION_ENABLED"),
    )
    # Enabling the process-level kill switch is insufficient on a shared deployment: only API
    # credentials belonging to these explicitly configured eval organizations may select the mode.
    EMBER_BROWSER_ABLATION_ORGANIZATION_IDS: list[str] = Field(
        default=[],
        validation_alias=AliasChoices(
            "EMBER_BROWSER_ABLATION_ORGANIZATION_IDS", "WORKFLOW_COPILOT_BROWSER_ABLATION_ORGANIZATION_IDS"
        ),
    )
    # Experimental Workflow Copilot code-first authoring mode.
    # Off = standard block authoring. On = prefer code blocks for browser work.
    EMBER_CODE_BLOCK_MODE: bool = Field(
        default=False, validation_alias=AliasChoices("EMBER_CODE_BLOCK_MODE", "WORKFLOW_COPILOT_CODE_BLOCK_MODE")
    )
    # Offer a Copilot test run's agent steps only the accounts the chat approved. Turn off for every API before any
    # worker fleet (and on in the reverse order): a worker that is off offers every account when a record is lost.
    # Workers need the API's shared cache (ENABLE_REDIS_CACHE), or Copilot test runs get no account.
    EMBER_NARROW_AGENT_STEP_ACCOUNTS: bool = Field(
        default=True,
        validation_alias=AliasChoices("EMBER_NARROW_AGENT_STEP_ACCOUNTS", "COPILOT_NARROW_AGENT_STEP_ACCOUNTS"),
    )
    EMBER_QA_TOKEN_BUDGET: int | None = Field(
        default=None, gt=0, validation_alias=AliasChoices("EMBER_QA_TOKEN_BUDGET", "WORKFLOW_COPILOT_QA_TOKEN_BUDGET")
    )
    # Process-global override of the per-turn copilot deadline, read once at import;
    # changing it needs a hard restart. QA/debug only -- unset keeps the 900s default.
    EMBER_TOTAL_TIMEOUT_SECONDS: int | None = Field(
        default=None,
        gt=0,
        validation_alias=AliasChoices("EMBER_TOTAL_TIMEOUT_SECONDS", "WORKFLOW_COPILOT_TOTAL_TIMEOUT_SECONDS"),
    )
    # Pause a BUILD turn in place on a typed mid-loop credential ask instead of ending it;
    # the FE resumes the same turn via a credential-connect card. Off = today's turn-terminal behavior.
    # Requires app.CACHE to be a shared cache (Redis) -- a same-process-only cache can't
    # coordinate the poller with a /credential-response POST that may land on another worker,
    # so this is a guaranteed no-op behind app.CACHE.is_shared regardless of this flag.
    EMBER_CREDENTIAL_PAUSE_ENABLED: bool = Field(
        default=True,
        validation_alias=AliasChoices("EMBER_CREDENTIAL_PAUSE_ENABLED", "WORKFLOW_COPILOT_CREDENTIAL_PAUSE_ENABLED"),
    )
    EMBER_CREDENTIAL_PAUSE_TIMEOUT_SECONDS: int = Field(
        default=300,
        validation_alias=AliasChoices(
            "EMBER_CREDENTIAL_PAUSE_TIMEOUT_SECONDS", "WORKFLOW_COPILOT_CREDENTIAL_PAUSE_TIMEOUT_SECONDS"
        ),
    )
    # Replaces the pause countdown once when the user chooses to sign in themselves in the live browser.
    EMBER_MANUAL_SIGN_IN_TIMEOUT_SECONDS: int = Field(
        default=900,
        validation_alias=AliasChoices(
            "EMBER_MANUAL_SIGN_IN_TIMEOUT_SECONDS", "WORKFLOW_COPILOT_MANUAL_SIGN_IN_TIMEOUT_SECONDS"
        ),
    )
    # Kill switch for the live codegen-progress SSE frame (drafted block labels while an authoring
    # tool call streams). Off restores exact pre-change behavior; old frontends drop the frame either way.
    EMBER_CODEGEN_PROGRESS_ENABLED: bool = Field(
        default=True,
        validation_alias=AliasChoices("EMBER_CODEGEN_PROGRESS_ENABLED", "WORKFLOW_COPILOT_CODEGEN_PROGRESS_ENABLED"),
    )
    # Admits the Odysseys benchmark's typed entry-point input on the copilot chat route, and only
    # together with the X-Copilot-Eval header. Never enabled outside the dedicated eval lane.
    EMBER_ODYSSEYS_EVAL_INPUTS_ENABLED: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "EMBER_ODYSSEYS_EVAL_INPUTS_ENABLED", "WORKFLOW_COPILOT_ODYSSEYS_EVAL_INPUTS_ENABLED"
        ),
    )
    # The caller-supplied header is not an authorization: on a shared deployment only API
    # credentials belonging to these explicitly configured eval organizations may seed an entry point.
    EMBER_ODYSSEYS_EVAL_ORGANIZATION_IDS: list[str] = Field(
        default=[],
        validation_alias=AliasChoices(
            "EMBER_ODYSSEYS_EVAL_ORGANIZATION_IDS", "WORKFLOW_COPILOT_ODYSSEYS_EVAL_ORGANIZATION_IDS"
        ),
    )
    # Request-scoped model overrides require an authenticated organization in this allowlist.
    EMBER_EVAL_LLM_OVERRIDES_ORGANIZATION_IDS: list[str] = Field(
        default=[],
        validation_alias=AliasChoices(
            "EMBER_EVAL_LLM_OVERRIDES_ORGANIZATION_IDS", "WORKFLOW_COPILOT_EVAL_LLM_OVERRIDES_ORGANIZATION_IDS"
        ),
    )
    EMBER_EVAL_COST_ENABLED: bool = Field(
        default=False, validation_alias=AliasChoices("EMBER_EVAL_COST_ENABLED", "WORKFLOW_COPILOT_EVAL_COST_ENABLED")
    )
    EMBER_EVAL_COST_ORGANIZATION_IDS: list[str] = Field(
        default=[],
        validation_alias=AliasChoices(
            "EMBER_EVAL_COST_ORGANIZATION_IDS", "WORKFLOW_COPILOT_EVAL_COST_ORGANIZATION_IDS"
        ),
    )
    # Cloud-image local-development escape hatch: run a copilot block test run in the API process when
    # sandbox dispatch is unavailable, instead of failing closed. Grants nothing on its own -- see
    # developer_checkout_opted_into_inline_copilot_code for the conditions it is ANDed with.
    EMBER_ALLOW_INLINE_CODE_EXECUTION: bool = Field(
        default=False,
        validation_alias=AliasChoices("EMBER_ALLOW_INLINE_CODE_EXECUTION", "COPILOT_ALLOW_INLINE_CODE_EXECUTION"),
    )
    RUN_HEARTBEAT_TIMEOUT_MINUTES: int = 30
    PORT: int = 8000
    # uvicorn answers 503 without dispatching to ASGI once *either* open connections or in-flight
    # requests reach this. Open connections is the binding term -- idle keep-alives and long-lived
    # /stream sockets all count -- so size it against connections per task, not request concurrency.
    # Set it empty or 0 to disable shedding.
    API_LIMIT_CONCURRENCY: int | None = Field(default=512, gt=0)
    # Run submissions one API process dispatches at once; later ones wait without holding a pooled connection, and
    # get a retryable 503 before anything is written if no slot frees. 0 (the default) leaves them unbounded and 32
    # is the suggested first value, checked against the skyvern.run_submission.in_flight gauge, which records either
    # way; the DISABLE_RUN_SUBMISSION_GATE feature flag switches an enabled gate off without a restart.
    RUN_SUBMISSION_MAX_CONCURRENCY: int = Field(default=0, ge=0)
    # Below the SDK's 60 s client timeout, so a waiting caller is answered before it gives up.
    RUN_SUBMISSION_SLOT_WAIT_SECONDS: float = Field(default=20.0, gt=0)
    # Must exceed the load balancer's idle timeout (infra/terraform/production/alb.tf); otherwise
    # the ALB reuses a connection the server already closed and answers the client with a 502.
    UVICORN_TIMEOUT_KEEP_ALIVE: int = 125
    ALLOWED_ORIGINS: list[str] = ["*"]
    ALLOWED_ORIGIN_REGEX: str | None = None
    BLOCKED_HOSTS: list[str] = ["localhost"]
    ALLOWED_HOSTS: list[str] = []
    # Off by default on purpose, so self-hosted and open-source installs reach internal hosts without setup; set true to refuse
    # loopback, private-network and metadata addresses. Skyvern's staging and production deployments set it to true.
    ENABLE_URL_VALIDATION: bool = False
    # SFTP uploads connect directly from the worker, so private/internal hosts are
    # blocked by default; self-hosted deployments with internal SFTP targets can enable.
    ALLOW_SFTP_INTERNAL_HOSTS: bool = False
    # Custom SMTP sends connect directly from the worker, so private/internal hosts are
    # blocked by default; self-hosted deployments with internal SMTP relays can enable.
    ALLOW_SMTP_INTERNAL_HOSTS: bool = False
    # A customer-supplied S3-compatible endpoint_url is dialed directly from the worker on the
    # non-proxied upload path, so private/internal hosts are blocked by default. Enabling this
    # also permits plaintext http:// endpoints, for self-hosted deployments pointing at an
    # object store on their own network (e.g. MinIO).
    ALLOW_S3_ENDPOINT_INTERNAL_HOSTS: bool = False
    # Let SSRF-checked requests (webhooks, TOTP, downloads) use HTTP(S)_PROXY. A forward proxy resolves the host
    # itself, so this gives up DNS-rebinding protection; enable only where egress must go through a proxy.
    OUTBOUND_TRUST_ENV_PROXY: bool = False
    # Refuse AWS STS endpoints (sts.amazonaws.com and its regional, FIPS and dual-stack forms) as the destination or
    # Host header of server-side requests: HTTP request blocks, webhooks, TOTP fetches and file downloads.
    BLOCK_AWS_STS_HOSTS: bool = False

    # Secret key for JWT. Please generate your own secret key in production
    SECRET_KEY: str = "PLACEHOLDER"
    # Algorithm used to sign the JWT
    SIGNATURE_ALGORITHM: str = "HS256"
    # Second secret for API keys, used for nothing else. API keys whose JWT header says HS512 are checked with it;
    # while it is unset they are refused.
    API_KEY_SIGNING_SECRET: SecretStr | None = None
    # How an HS256 API key that has a jti is checked. "signature": by its signature. "compare": by its signature, and a
    # warning is logged when "exact_match" would decide otherwise. "exact_match": only by a stored key that equals it.
    # The last two need an AgentFunction that implements resolve_api_key_by_lookup_digest.
    API_KEY_JTI_CHECK: Literal["signature", "compare", "exact_match"] = "signature"
    # Secrets for everything else that SECRET_KEY signs: one for what only the API signs, one for what the API and the
    # workers sign for each other. While one is unset, SECRET_KEY does its work.
    API_ONLY_SIGNING_SECRET: SecretStr | None = None
    SHARED_SIGNING_SECRET: SecretStr | None = None
    # Off: the two secrets above only check values, and SECRET_KEY still signs. Turn it on once every process has them.
    SIGN_WITH_SCOPED_SECRETS: bool = False
    # An earlier SECRET_KEY, used only to compare with digests stored before it was replaced. It never accepts a login,
    # a token or a signature that a client sends. Our own deployment keeps it until May 1, 2027 at the earliest.
    PREVIOUS_DIGEST_SECRET: SecretStr | None = None
    # Strict-Transport-Security value for API responses. Off by default: HSTS binds every port on the host,
    # so a self-hosted install serving anything else there over plain HTTP would be forced onto HTTPS.
    STRICT_TRANSPORT_SECURITY: str | None = None
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # one week
    UI_SESSION_TOKEN_TTL_MINUTES: int = Field(default=60, gt=0)

    # Artifact storage settings
    ARTIFACT_STORAGE_PATH: str = f"{SKYVERN_DIR}/artifacts"

    # Supported storage types: local, s3cloud, azureblob
    SKYVERN_STORAGE_TYPE: str = "local"

    # Shared Redis URL (used by any service that needs Redis)
    REDIS_URL: str = "redis://localhost:6379/0"

    # S3/AWS settings
    AWS_REGION: str = "us-east-1"
    USE_STAGING_PLATFORM_SECRETS: bool = False
    MAX_UPLOAD_FILE_SIZE: int = 30 * 1024 * 1024  # 30 MB
    # Extensions added to the /v1/upload_file allowlist. Set it as a JSON list, e.g. '["gz","epub"]';
    # a bare comma list fails at startup. The executable and markup denylist still applies.
    UPLOAD_EXTRA_ALLOWED_EXTENSIONS: list[str] = []
    MAX_HTTP_DOWNLOAD_FILE_SIZE: int = 500 * 1024 * 1024  # 500 MB
    # Cluster-local gRPC endpoint for credential-free FileParserBlock decoding. Empty keeps the OSS/local parser;
    # managed worker charts always set it and therefore fail closed rather than parsing beside worker credentials.
    FILE_PARSER_SERVICE_TARGET: str = ""
    # Cluster-local gRPC endpoint for the no-secret file-transfer connector. Empty keeps SFTP direct during the
    # staged rollout; once configured, connector outages fail closed with no direct fallback.
    FILE_TRANSFER_SERVICE_TARGET: str = ""
    # CSV and Excel parse limits for the local FileParserBlock; the isolated parser service uses the constants.
    FILE_PARSER_MAX_ROWS: int = Field(default=constants.FILE_PARSER_MAX_ROWS, gt=0)
    FILE_PARSER_MAX_CELLS: int = Field(default=constants.FILE_PARSER_MAX_CELLS, gt=0)
    FILE_PARSER_MAX_DECODED_BYTES: int = Field(default=constants.FILE_PARSER_MAX_DECODED_BYTES, gt=0)
    # Most memory a pdfplumber child may add (RLIMIT_AS on Linux, an RSS watchdog everywhere); rendering a 300 dpi A0
    # or A1 scan for OCR can need more than 512 MiB. A pod with less free memory than this, after a 256 MiB margin and
    # the result reserve, gets what is left, and under 128 MiB the call fails, because memory.oom.group kills the whole
    # worker at its limit.
    PDFPLUMBER_MAX_MEMORY_BYTES: int = Field(default=1536 * 1024 * 1024, gt=0)
    # Most page PNG data a pdfplumber child may hand back for OCR; text, word and page-count results have smaller caps
    # in pdf_parser. The parent holds a result outside the child's memory cap, so it reserves the decoded size.
    PDFPLUMBER_MAX_RESULT_BYTES: int = Field(default=256 * 1024 * 1024, gt=0)
    # Server kill switch for notes in PDF imports; Copilot keeps reading saved notes because they still guide runs.
    WORKFLOW_PDF_IMPORT_NOTES_ENABLED: bool = True
    PRESIGNED_URL_EXPIRATION: int = 60 * 60 * 24  # 24 hours
    # Ceiling on the retention_days a caller may request at upload time. A cap exists so a
    # retention period cannot be used to pin storage indefinitely; omitting retention_days
    # still means "no expiry of its own", governed by the org's data-retention policy.
    MAX_UPLOADED_FILE_RETENTION_DAYS: int = Field(default=365, gt=0)
    # Backstop expiry given to a file attached to a run, so a run that never reaches its
    # terminal handler (cancelled worker, lost node) still cannot strand the bytes. Must stay
    # comfortably above WORKFLOW_RUN_MAX_ELAPSED_TIME_MINUTES plus queue time, since deleting
    # a file mid-run would fail the run that is using it.
    RUN_ATTACHED_FILE_BACKSTOP_HOURS: int = Field(default=24, gt=0)
    AWS_S3_BUCKET_ARTIFACTS: str = "skyvern-artifacts"
    AWS_S3_BUCKET_SCREENSHOTS: str = "skyvern-screenshots"
    AWS_S3_BUCKET_BROWSER_SESSIONS: str = "skyvern-browser-sessions"
    AWS_S3_BUCKET_UPLOADS: str = "skyvern-uploads"
    AWS_S3_SSE_KMS_KEY_ID: str | None = None
    AWS_S3_PRESIGN_SIGV4: bool = False

    # Azure Blob Storage settings
    AZURE_STORAGE_ACCOUNT_NAME: str | None = None
    AZURE_STORAGE_ACCOUNT_KEY: str | None = None
    AZURE_STORAGE_CONTAINER_ARTIFACTS: str = "skyvern-artifacts"
    AZURE_STORAGE_CONTAINER_SCREENSHOTS: str = "skyvern-screenshots"
    AZURE_STORAGE_CONTAINER_BROWSER_SESSIONS: str = "skyvern-browser-sessions"
    AZURE_STORAGE_CONTAINER_UPLOADS: str = "skyvern-uploads"

    # Google Cloud Storage settings (bucket names are globally unique, so there is no default)
    GCS_PROJECT_ID: str | None = None
    GCS_BUCKET_ARTIFACTS: str = ""
    GCS_BUCKET_SCREENSHOTS: str = ""
    GCS_BUCKET_BROWSER_SESSIONS: str = ""
    GCS_BUCKET_UPLOADS: str = ""
    # GSA email used to sign V4 URLs when running under Workload Identity (no local private key).
    GCS_SIGNER_SA_EMAIL: str | None = None

    SKYVERN_TELEMETRY: bool = True
    SKYVERN_DEVELOPER_TELEMETRY: bool = False
    ANALYTICS_ID: str = "anonymous"
    ANALYTICS_TEST_ID: str | None = None
    ANALYTICS_DISTRIBUTION: Literal["oss", "cloud"] = "oss"
    POSTHOG_PROJECT_API_KEY: str = "phc_m4epBbGS1Hf4NPRFNpR4WQ9Ob6yGy6SLbQckBxp3n0P"
    POSTHOG_PROJECT_HOST: str = "https://app.posthog.com"
    MCP_POSTHOG_PROJECT_API_KEY: str | None = "phc_m4epBbGS1Hf4NPRFNpR4WQ9Ob6yGy6SLbQckBxp3n0P"
    MCP_POSTHOG_PROJECT_HOST: str = "https://app.posthog.com"
    AGENT_FEEDBACK_HOURLY_LIMIT: int = 20

    # email settings
    SMTP_HOST: str = "localhost"
    SMTP_PORT: int = 25
    SMTP_USERNAME: str = "username"
    SMTP_PASSWORD: str = "password"

    PLATFORM_WORKFLOW_SECRETS_DIR: Path | None = None
    REQUIRE_INJECTED_PLATFORM_SECRETS: bool = False

    # browser settings
    BROWSER_LOCALE: str | None = None  # "en-US"
    BROWSER_TIMEZONE: str = "America/New_York"
    # Directory containing pre-built default browser profiles ({dir}/chrome/ and {dir}/chromium/).
    # When set, used as the default profile source for new browser sessions.
    # Cloud workers download S3 profiles here at startup; self-hosted users can point this at a
    # local profile directory. Leave empty to use versioned temp caches and clean empty fallbacks.
    DEFAULT_BROWSER_PROFILE_DIR: str = ""
    BROWSER_WIDTH: int = 1920
    BROWSER_HEIGHT: int = 1080
    # Playwright's ffmpeg encoder runs continuously while the browser is open and its CPU cost
    # scales with pixel count. Unset means Playwright's default (viewport scaled to fit 800x800);
    # set both to record at an explicit resolution.
    BROWSER_RECORDING_WIDTH: int | None = None
    BROWSER_RECORDING_HEIGHT: int | None = None
    BROWSER_POLICY_FILE: str = "/etc/chromium/policies/managed/policies.json"
    BROWSER_LOGS_ENABLED: bool = True
    BROWSER_CURSOR_VISUALIZATION: bool = False
    BROWSER_MAX_PAGES_NUMBER: int = 10
    # When set, a ForLoopBlock snapshots the open tabs before the loop and, between iterations,
    # closes only tabs opened during an iteration — preserving the pre-loop baseline (e.g. a
    # deliverable tab) and the working page. Bounds tab growth in long loops so per-iteration
    # research tabs don't bloat the open-tabs planner context. Default-off; on for the eval fleet.
    RESET_BROWSER_TABS_BETWEEN_LOOP_ITERATIONS: bool = False
    BROWSER_ADDITIONAL_ARGS: list[str] = []

    # Add extension folders name here to load extension in your browser
    EXTENSIONS_BASE_PATH: str = "./extensions"
    EXTENSIONS: list[str] = []

    # Workflow constant parameters
    WORKFLOW_DOWNLOAD_DIRECTORY_PARAMETER_KEY: str = "SKYVERN_DOWNLOAD_DIRECTORY"
    WORKFLOW_TEMPLATING_STRICTNESS: str = "lax"  # options: "strict", "lax"
    WORKFLOW_WAIT_BLOCK_MAX_SEC: int = 30 * 60

    # Saved browser session settings
    BROWSER_SESSION_BASE_PATH: str = f"{constants.REPO_ROOT_DIR}/browser_sessions"

    #####################
    # Bitwarden Configs #
    #####################
    BITWARDEN_TIMEOUT_SECONDS: int = 60
    # A cold `bw login` downloads and decrypts the whole vault, so it is categorically slower than the
    # reads behind it and needs its own budget. Runs arriving as a batch each start on their own pod and
    # pay that login concurrently, which pushes it well past a budget sized for a read. The unlock that
    # follows an API-key login gets the same budget.
    BITWARDEN_LOGIN_TIMEOUT_SECONDS: int = 180
    BITWARDEN_MAX_RETRIES: int = 3
    BITWARDEN_MAX_JITTER_SECONDS: float = 2.0
    # A logged-in CLI session is kept per vault identity and reused across runs, so a batch of
    # runs for one organization pays a single login/unlock instead of one per run. Each cached
    # identity holds its own on-disk vault copy, so the cache is bounded.
    BITWARDEN_SESSION_CACHE_SIZE: int = 8
    # How long a cached vault may go without a `bw sync`. A miss forces a sync and one retry,
    # so this is the staleness ceiling for an *edit*, not for a newly created item.
    BITWARDEN_SESSION_SYNC_INTERVAL_SECONDS: float = 60.0
    # How long an unused session may keep an unlocked vault in memory and on disk before it is logged
    # out (0 disables): long enough to keep a batch warm, short enough that an idle pod holds no open vault.
    BITWARDEN_SESSION_MAX_IDLE_SECONDS: float = 900.0
    # Retires even a busy session after this long, ±15% per session (0 disables); each retirement costs a
    # cold login. The periodic sync catches a revoked login sooner, so this only bounds an open vault's age.
    BITWARDEN_SESSION_MAX_LIFETIME_SECONDS: float = 14400.0
    # Each `bw` invocation is a Node process costing real CPU and ~hundreds of MB. Bound how many
    # run at once so a burst of runs cannot starve the browsers sharing the pod.
    BITWARDEN_MAX_CONCURRENT_CLI_COMMANDS: int = 4

    # task generation settings
    PROMPT_CACHE_WINDOW_HOURS: int = 24

    #####################
    # LLM Configuration #
    #####################
    # ACTIVE LLM PROVIDER
    LLM_KEY: str = "OPENAI_GPT5_5"  # This is the model name
    LLM_API_KEY: str | None = None  # API key for the model
    SECONDARY_LLM_KEY: str | None = None
    SELECT_AGENT_LLM_KEY: str | None = None
    NORMAL_SELECT_AGENT_LLM_KEY: str | None = None
    CUSTOM_SELECT_AGENT_LLM_KEY: str | None = None
    SINGLE_CLICK_AGENT_LLM_KEY: str | None = None
    SINGLE_INPUT_AGENT_LLM_KEY: str | None = None
    PROMPT_BLOCK_LLM_KEY: str | None = None
    PARSE_SELECT_LLM_KEY: str | None = None
    EXTRACTION_LLM_KEY: str | None = None
    CHECK_USER_GOAL_LLM_KEY: str | None = None
    AUTO_COMPLETION_LLM_KEY: str | None = None
    SCRIPT_GENERATION_LLM_KEY: str | None = None
    SCRIPT_REVIEWER_LLM_KEY: str | None = None
    ADAPTIVE_SCRIPT_GEN_LLM_KEY: str | None = None
    EMBER_LLM_KEY: str | None = Field(
        default=None, validation_alias=AliasChoices("EMBER_LLM_KEY", "WORKFLOW_COPILOT_LLM_KEY")
    )
    EMBER_AGENT_LLM_KEY: str | None = Field(
        default=None, validation_alias=AliasChoices("EMBER_AGENT_LLM_KEY", "WORKFLOW_COPILOT_AGENT_LLM_KEY")
    )
    EMBER_FAST_LLM_KEY: str | None = Field(
        default=None, validation_alias=AliasChoices("EMBER_FAST_LLM_KEY", "WORKFLOW_COPILOT_FAST_LLM_KEY")
    )
    EMBER_LITE_LLM_KEY: str | None = Field(
        default=None, validation_alias=AliasChoices("EMBER_LITE_LLM_KEY", "WORKFLOW_COPILOT_LITE_LLM_KEY")
    )
    # COMMON
    LLM_CONFIG_TIMEOUT: int = 300
    # The client-side timeout is a per-read gap applied per SDK attempt, so a provider that drips
    # keep-alive bytes can hold a call open forever; the hard deadline bounds it in wall-clock time.
    # Only the direct AsyncOpenAI client path (api_handler_factory.LLMCaller) applies this today.
    ENFORCE_LLM_HARD_DEADLINE: bool = True
    LLM_HARD_DEADLINE_GRACE_SECONDS: float = Field(default=10.0, ge=0)
    LLM_CONFIG_MAX_TOKENS: int = 4096
    LLM_CONFIG_TEMPERATURE: float = 0
    LLM_CONFIG_SUPPORT_VISION: bool = True  # Whether the model supports vision
    LLM_CONFIG_ADD_ASSISTANT_PREFIX: bool = False  # Whether to add assistant prefix
    # Self-hosted users commonly run Ollama on localhost/private networks. Cloud
    # overrides this to False so user-defined LLM API bases use SSRF protections.
    ALLOW_CUSTOM_LLM_LOCAL_API_BASES: bool = True
    # LLM PROVIDER SPECIFIC
    ENABLE_OPENAI: bool = False
    ENABLE_ANTHROPIC: bool = False
    ENABLE_BEDROCK_ANTHROPIC: bool = False
    ENABLE_AZURE: bool = False
    ENABLE_AZURE_GPT4O_MINI: bool = False
    ENABLE_AZURE_O3_MINI: bool = False
    ENABLE_BEDROCK: bool = False
    ENABLE_GEMINI: bool = False
    ENABLE_VERTEX_AI: bool = False
    ENABLE_AZURE_CUA: bool = False
    ENABLE_OPENAI_COMPATIBLE: bool = False
    ENABLE_XAI: bool = False
    # OPENAI
    OPENAI_API_KEY: str | None = None
    GPT5_REASONING_EFFORT: str | None = "medium"
    # Pinned on every GPT-6 Luna key; high matches the gpt-5.6-luna key Task V3 serves (OPENAI_GPT5_6_LUNA_HIGH).
    GPT6_LUNA_REASONING_EFFORT: str = "high"
    OPENAI_CUA_MODEL: str = "computer-use-preview"
    # xAI
    XAI_API_KEY: str | None = None
    XAI_API_BASE: str = "https://api.x.ai/v1"
    XAI_REASONING_EFFORT: str | None = "medium"
    # ANTHROPIC
    ANTHROPIC_API_KEY: str | None = None
    ANTHROPIC_CUA_LLM_KEY: str = "ANTHROPIC_CLAUDE4.6_SONNET"
    # True runs every computer_use block on the browser task's step loop instead of the computer use agent.
    COMPUTER_USE_STEP_LOOP: bool = False
    # The computer use agent's model: a registered direct key (not a router) whose route is the server's Anthropic
    # client, Bedrock or the Claude API. Empty means Haiku 5.5 on that client's route.
    COMPUTER_USE_AGENT_LLM_KEY: str = ""
    # The effort that model runs at, sent as output_config.effort on every request.
    COMPUTER_USE_AGENT_EFFORT: Literal["low", "medium", "high", "xhigh", "max"] | None = "high"
    # Task V3 native engine (skyvern-3.0) model; empty falls back to LLM_KEY. Cloud pins the validated model.
    TASK_V3_LLM_KEY: str = ""
    # Fraction of Task V3 runs (keyed by workflow run, else task) that persist their last pre-submit
    # page frames as artifacts. Instrumentation sampling, not a traffic knob; 0 disables.
    TASK_V3_PRE_SUBMIT_CAPTURE_SAMPLE_RATE: float = 0.25
    # Kill switch: one page DOM per Task V3 block, saved after the loop as html_action (v1 saves html_scrape).
    TASK_V3_BLOCK_END_DOM: bool = True
    # Fallback only: runs are randomized per run by the flag of the same name (TURN_DOM_FLAG). This is the fraction
    # of the runs it leaves unrandomized (keyed like the pre-submit sample) that store the page DOM every turn.
    TASK_V3_TURN_DOM_SAMPLE_RATE: float = 0.05
    # Kill switch for the tier-1 semantic commit read (SKY-15322): decisive-accept-only ARIA/value
    # probe consulted before the shape heuristics, which remain the fallback either way.
    TASK_V3_SEMANTIC_COMMIT_VERIFY: bool = True
    # Kill switch for committing a list row that names the value without being it exactly (its main label, a
    # singular/plural, a unique word prefix on a click-opened list) (SKY-18017). Off: typeaheads commit exact rows only.
    TASK_V3_CHOICE_NONEXACT_COMMIT: bool = True
    # Kill switch: hold a Task V3 typing call whose field is still refused by the same live layer that refused an earlier
    # one, instead of re-running the full typing path for it (SKY-19408). Off: every call runs its full path as before.
    TASK_V3_SAME_LAYER_TYPE_HOLD: bool = True
    # Press a sub-pixel date segment through the layer painted over it, and route month/year and
    # year-only segment groups to the segment path (SKY-17013). Force-on term only: runs are randomized per
    # run by the flag of the same name, read through run_arm_enabled(DATE_SEGMENT_AIM_FLAG, ...).
    TASK_V3_DATE_SEGMENT_AIM: bool = False
    # Hold the first click or Enter after a password fill until 45 s after Task V3 started the block. Force-on term
    # only: runs are randomized per run by the flag of the same name, read through run_arm_enabled(LOGIN_PACE_FLAG, ...).
    TASK_V3_LOGIN_PACE: bool = False
    # The acting model declares whether a run is a job application, and only a yes delivers the application defaults.
    # Force-on term only: runs are randomized per run by the flag of the same name (APPLICATION_CONTEXT_FLAG).
    TASK_V3_APPLICATION_CONTEXT: bool = False
    # A solve_captcha result line aimed at runs that stop when they could continue. Force-on term only:
    # runs are randomized per run by the flag of the same name (GPT6_MIGRATION_FLAG).
    TASK_V3_GPT6_MIGRATION: bool = False
    # A check_incomplete solve_captcha result also says when every measured captcha-vendor frame is off screen.
    # Force-on term only: runs are randomized per run by the flag of the same name (INVISIBLE_CAPTCHA_ABSENT_FLAG).
    TASK_V3_INVISIBLE_CAPTCHA_ABSENT: bool = False
    # solve_captcha's per-task counts of failed solves and image reads stop refusing calls. Force-on term only:
    # runs are randomized per run by the flag of the same name (CAPTCHA_LIMITS_OFF_FLAG).
    TASK_V3_CAPTCHA_LIMITS_OFF: bool = False
    # file_upload reports a definite result when the input's change handler navigates the page, and names an accept
    # attribute that excludes the file's type. Force-on term only: runs are randomized per run by the flag of the same
    # name (UPLOAD_READBACK_FLAG).
    TASK_V3_UPLOAD_READBACK: bool = False
    # A click on a checkbox, radio or switch also reads back every option of its group. Force-on term only: runs are
    # randomized per run by the flag of the same name (CHOICE_GROUP_READBACK_FLAG).
    TASK_V3_CHOICE_GROUP_READBACK: bool = False
    # Store the error code v3's model chose on finish instead of the post-run page guess. Off: the guess is stored
    # as before. Force-on term only: where it is off, organizations are gated by the flag of the same name.
    # Retry policies match on stored codes, so turning this on can change which runs retry.
    TASK_V3_ERROR_CODE_ON_FINISH: bool = False
    # Maximum width in px of the viewport picture each Task V3 observe result carries; 0 is off, valid 256-1024.
    # A non-zero value wins over the organization's flag of the same name; set it only in local and self-hosted runs.
    TASK_V3_OBSERVE_SCREENSHOT_WIDTH: int = 0
    # Kill switch for the hold on a Task V3 run's first terminated verdict that asks for what prevents the task.
    # On: every terminated verdict stands as the model gave it.
    DISABLE_TASK_V3_JUSTIFY_HOLD: bool = False
    # Kill switch for the hand-back of a Task V3 download block's failed or terminated verdict when a file landed,
    # and of its completed verdict when no file landed and the browser recorded an unsaved download.
    # On: such verdicts stand, the failed or terminated ones without settling the block's downloads.
    DISABLE_TASK_V3_FILE_LANDED_HOLD: bool = False
    # Kill switch for the hand-back of a failed or terminated Task V3 verdict made before the model was shown a
    # request's answer, and of any verdict made before it was shown a browser dialog. On: such verdicts stand.
    DISABLE_TASK_V3_UNSEEN_ANSWERS_HOLD: bool = False
    # Which browser surface the v3 loop offers: today's action tools ("off"), those plus a code
    # tool ("add"), or the code tool instead of them ("replace"). Three states rather than a boolean
    # because the benchmark separated add from replace on speed alone, not on success. The code tool
    # executes only in the sandboxed runner and is withheld whenever that runner is unavailable --
    # there is no in-process execution path to fall back to.
    TASK_V3_CODE_TOOL_SURFACE: Literal["off", "add", "replace"] = "off"
    # How long the Task V3 navigate tool waits for the committed document's domcontentloaded and then
    # load events. Carved OUT OF BROWSER_LOADING_TIMEOUT_MS, never added to it -- the commit attempt
    # gets the remainder, so one navigate call's worst case stays at that total.
    TASK_V3_NAVIGATE_READINESS_TIMEOUT_MS: int = 20000
    # Workflows whose permanent id was born at or after this instant run their task blocks on Task V3
    # when the organization resolves to the self-serve billing tier (an unknown tier is not enrolled),
    # bypassing WORKFLOW_TASK_V3_AB. None disables the rule (the OSS default), as does having no flag
    # provider; DISABLE_TASK_V3 still wins over it. A naive value is read as UTC. Per-call platform
    # workflows are excluded twice over -- by an auto_generated executing version, which covers the
    # login, download_files, credential test-login, SDK and job recipe endpoints, and by a per-call trigger
    # kind, which also covers older job recipe workflows created as published. Enrolled runs
    # are not randomized, so every per-arm read must exclude them by route_reason.
    TASK_V3_DEFAULT_ENGINE_WORKFLOW_CUTOFF: datetime | None = None
    # Workflows whose permanent id was born at or after this instant, in every billing tier, honor each
    # task block's chosen engine and run a block with no engine on Task V3 (or on the per-run split of
    # WORKFLOW_TASK_V3_AB_NEW_WORKFLOWS for a listed org or workflow), outside WORKFLOW_TASK_V3_AB.
    # Excludes the same per-call platform workflows as the cutoff above. None disables the rule (the OSS
    # default); DISABLE_TASK_V3 still wins. A naive value is read as UTC. The rule also applies with no flag
    # provider; DISABLE_TASK_V3 is a flag, so there unsetting this is the only way back to skyvern-1.0.
    TASK_V3_CHOSEN_ENGINE_CUTOFF: datetime | None = None

    # VOLCENGINE (Doubao)
    ENABLE_VOLCENGINE: bool = False
    VOLCENGINE_API_KEY: str | None = None
    VOLCENGINE_API_BASE: str = "https://ark.cn-beijing.volces.com/api/v3"
    VOLCENGINE_CUA_LLM_KEY: str = "VOLCENGINE_DOUBAO_1_5_THINKING_VISION_PRO"

    SERPAPI_API_KEY: str | None = Field(default=None, repr=False)
    EXA_API_KEY: str | None = Field(default=None, repr=False)
    # Lets the search_web helper and Copilot tool spend the Search block's keys above. Off by default so
    # keys set only for the Search block are not spent by code blocks and the Copilot.
    ENABLE_SEARCH_WEB: bool = False

    # OPENAI COMPATIBLE
    OPENAI_COMPATIBLE_MODEL_NAME: str | None = None
    OPENAI_COMPATIBLE_API_KEY: str | None = None
    OPENAI_COMPATIBLE_API_BASE: str | None = None
    OPENAI_COMPATIBLE_API_VERSION: str | None = None
    OPENAI_COMPATIBLE_MAX_TOKENS: int | None = None
    OPENAI_COMPATIBLE_TEMPERATURE: float | None = None
    OPENAI_COMPATIBLE_SUPPORTS_VISION: bool = False
    OPENAI_COMPATIBLE_ADD_ASSISTANT_PREFIX: bool = False
    OPENAI_COMPATIBLE_MODEL_KEY: str = "OPENAI_COMPATIBLE"
    OPENAI_COMPATIBLE_REASONING_EFFORT: str | None = None
    OPENAI_COMPATIBLE_GITHUB_COPILOT_DOMAIN: str = "githubcopilot.com"

    # AZURE
    AZURE_DEPLOYMENT: str | None = None
    AZURE_API_KEY: str | None = None
    AZURE_API_BASE: str | None = None
    AZURE_API_VERSION: str | None = None
    AZURE_CUA_API_KEY: str | None = None
    AZURE_CUA_ENDPOINT: str | None = None
    AZURE_CUA_DEPLOYMENT: str | None = "computer-use-preview"
    AZURE_CUA_API_VERSION: str | None = "2025-03-01-preview"

    # AZURE GPT-4o mini
    AZURE_GPT4O_MINI_DEPLOYMENT: str | None = None
    AZURE_GPT4O_MINI_API_KEY: str | None = None
    AZURE_GPT4O_MINI_API_BASE: str | None = None
    AZURE_GPT4O_MINI_API_VERSION: str | None = None

    # AZURE o3 mini
    AZURE_O3_MINI_DEPLOYMENT: str | None = None
    AZURE_O3_MINI_API_KEY: str | None = None
    AZURE_O3_MINI_API_BASE: str | None = None
    AZURE_O3_MINI_API_VERSION: str | None = None

    # AZURE gpt-4.1
    ENABLE_AZURE_GPT4_1: bool = False
    AZURE_GPT4_1_DEPLOYMENT: str = "gpt-4.1"
    AZURE_GPT4_1_API_KEY: str | None = None
    AZURE_GPT4_1_API_BASE: str | None = None
    AZURE_GPT4_1_API_VERSION: str = "2025-01-01-preview"

    # AZURE gpt-4.1 mini
    ENABLE_AZURE_GPT4_1_MINI: bool = False
    AZURE_GPT4_1_MINI_DEPLOYMENT: str = "gpt-4.1-mini"
    AZURE_GPT4_1_MINI_API_KEY: str | None = None
    AZURE_GPT4_1_MINI_API_BASE: str | None = None
    AZURE_GPT4_1_MINI_API_VERSION: str = "2025-01-01-preview"

    # AZURE gpt-4.1 nano
    ENABLE_AZURE_GPT4_1_NANO: bool = False
    AZURE_GPT4_1_NANO_DEPLOYMENT: str = "gpt-4.1-nano"
    AZURE_GPT4_1_NANO_API_KEY: str | None = None
    AZURE_GPT4_1_NANO_API_BASE: str | None = None
    AZURE_GPT4_1_NANO_API_VERSION: str = "2025-01-01-preview"

    # AZURE o4-mini
    ENABLE_AZURE_O4_MINI: bool = False
    AZURE_O4_MINI_DEPLOYMENT: str = "o4-mini"
    AZURE_O4_MINI_API_KEY: str | None = None
    AZURE_O4_MINI_API_BASE: str | None = None
    AZURE_O4_MINI_API_VERSION: str = "2025-01-01-preview"

    # AZURE o3
    ENABLE_AZURE_O3: bool = False
    AZURE_O3_DEPLOYMENT: str = "o3"
    AZURE_O3_API_KEY: str | None = None
    AZURE_O3_API_BASE: str | None = None
    AZURE_O3_API_VERSION: str = "2025-01-01-preview"

    # AZURE gpt-5
    ENABLE_AZURE_GPT5: bool = False
    AZURE_GPT5_DEPLOYMENT: str = "gpt-5"
    AZURE_GPT5_API_KEY: str | None = None
    AZURE_GPT5_API_BASE: str | None = None
    AZURE_GPT5_API_VERSION: str = "2025-04-01-preview"

    # AZURE gpt-5 mini
    ENABLE_AZURE_GPT5_MINI: bool = False
    AZURE_GPT5_MINI_DEPLOYMENT: str = "gpt-5-mini"
    AZURE_GPT5_MINI_API_KEY: str | None = None
    AZURE_GPT5_MINI_API_BASE: str | None = None
    AZURE_GPT5_MINI_API_VERSION: str = "2025-04-01-preview"

    # AZURE gpt-5 nano
    ENABLE_AZURE_GPT5_NANO: bool = False
    AZURE_GPT5_NANO_DEPLOYMENT: str = "gpt-5-nano"
    AZURE_GPT5_NANO_API_KEY: str | None = None
    AZURE_GPT5_NANO_API_BASE: str | None = None
    AZURE_GPT5_NANO_API_VERSION: str = "2025-04-01-preview"

    # AZURE gpt-5.1
    ENABLE_AZURE_GPT5_1: bool = False
    AZURE_GPT5_1_DEPLOYMENT: str = "gpt-5.1"
    AZURE_GPT5_1_API_KEY: str | None = None
    AZURE_GPT5_1_API_BASE: str | None = None
    AZURE_GPT5_1_API_VERSION: str = "2025-04-01-preview"
    # AZURE gpt-5.2
    ENABLE_AZURE_GPT5_2: bool = False
    AZURE_GPT5_2_DEPLOYMENT: str = "gpt-5.2"
    AZURE_GPT5_2_API_KEY: str | None = None
    AZURE_GPT5_2_API_BASE: str | None = None
    AZURE_GPT5_2_API_VERSION: str = "2025-04-01-preview"

    # AZURE gpt-5.4
    ENABLE_AZURE_GPT5_4: bool = False
    AZURE_GPT5_4_DEPLOYMENT: str = "gpt-5.4"
    AZURE_GPT5_4_API_KEY: str | None = None
    AZURE_GPT5_4_API_BASE: str | None = None
    AZURE_GPT5_4_API_VERSION: str = "2025-04-01-preview"

    ENABLE_AZURE_GPT6_ASTRA: bool = False
    AZURE_GPT6_ASTRA_DEPLOYMENT: str = "gpt-6-astra"
    AZURE_GPT6_ASTRA_API_KEY: str | None = None
    AZURE_GPT6_ASTRA_API_BASE: str | None = None
    AZURE_GPT6_ASTRA_API_VERSION: str = "2025-04-01-preview"

    ENABLE_AZURE_GPT6_SOL: bool = False
    AZURE_GPT6_SOL_DEPLOYMENT: str = "gpt-6-sol"
    AZURE_GPT6_SOL_API_KEY: str | None = None
    AZURE_GPT6_SOL_API_BASE: str | None = None
    AZURE_GPT6_SOL_API_VERSION: str = "2025-04-01-preview"

    ENABLE_AZURE_GPT6_1_SOL: bool = False
    AZURE_GPT6_1_SOL_DEPLOYMENT: str = "gpt-6.1-sol"
    AZURE_GPT6_1_SOL_API_KEY: str | None = None
    AZURE_GPT6_1_SOL_API_BASE: str | None = None
    AZURE_GPT6_1_SOL_API_VERSION: str = "2025-04-01-preview"

    ENABLE_AZURE_GPT6_1_TERRA: bool = False
    AZURE_GPT6_1_TERRA_DEPLOYMENT: str = "gpt-6.1-terra"
    AZURE_GPT6_1_TERRA_API_KEY: str | None = None
    AZURE_GPT6_1_TERRA_API_BASE: str | None = None
    AZURE_GPT6_1_TERRA_API_VERSION: str = "2025-04-01-preview"

    ENABLE_AZURE_GPT6_2_SOL: bool = False
    AZURE_GPT6_2_SOL_DEPLOYMENT: str = "gpt-6.2-sol"
    AZURE_GPT6_2_SOL_API_KEY: str | None = None
    AZURE_GPT6_2_SOL_API_BASE: str | None = None
    AZURE_GPT6_2_SOL_API_VERSION: str = "2025-04-01-preview"

    ENABLE_AZURE_GPT6_3_ASTRA: bool = False
    AZURE_GPT6_3_ASTRA_DEPLOYMENT: str = "gpt-6.3-astra"
    AZURE_GPT6_3_ASTRA_API_KEY: str | None = None
    AZURE_GPT6_3_ASTRA_API_BASE: str | None = None
    AZURE_GPT6_3_ASTRA_API_VERSION: str = "2025-04-01-preview"

    ENABLE_AZURE_GPT6_LUNA: bool = False
    AZURE_GPT6_LUNA_DEPLOYMENT: str = "gpt-6-luna"
    AZURE_GPT6_LUNA_API_KEY: str | None = None
    AZURE_GPT6_LUNA_API_BASE: str | None = None
    AZURE_GPT6_LUNA_API_VERSION: str = "2025-04-01-preview"

    # AZURE gpt-5.6 sol
    ENABLE_AZURE_GPT5_6_SOL: bool = False
    AZURE_GPT5_6_SOL_DEPLOYMENT: str = "gpt-5.6-sol"
    AZURE_GPT5_6_SOL_API_KEY: str | None = None
    AZURE_GPT5_6_SOL_API_BASE: str | None = None
    AZURE_GPT5_6_SOL_API_VERSION: str = "2025-04-01-preview"

    # AZURE gpt-5.6 terra
    ENABLE_AZURE_GPT5_6_TERRA: bool = False
    AZURE_GPT5_6_TERRA_DEPLOYMENT: str = "gpt-5.6-terra"
    AZURE_GPT5_6_TERRA_API_KEY: str | None = None
    AZURE_GPT5_6_TERRA_API_BASE: str | None = None
    AZURE_GPT5_6_TERRA_API_VERSION: str = "2025-04-01-preview"

    # AZURE gpt-5.6 luna
    ENABLE_AZURE_GPT5_6_LUNA: bool = False
    AZURE_GPT5_6_LUNA_DEPLOYMENT: str = "gpt-5.6-luna"
    AZURE_GPT5_6_LUNA_API_KEY: str | None = None
    AZURE_GPT5_6_LUNA_API_BASE: str | None = None
    AZURE_GPT5_6_LUNA_API_VERSION: str = "2025-04-01-preview"

    # GEMINI
    GEMINI_API_KEY: str | None = None
    GEMINI_INCLUDE_THOUGHT: bool = False
    GEMINI_THINKING_BUDGET: int | None = None
    DEFAULT_THINKING_BUDGET: int = 1024
    EXTRACT_ACTION_THINKING_BUDGET: int = 512

    # VERTEX_AI
    VERTEX_CREDENTIALS: str | None = None
    VERTEX_PROJECT_ID: str | None = None
    VERTEX_LOCATION: str | None = None

    # NOVITA AI
    ENABLE_NOVITA: bool = False
    NOVITA_API_KEY: str | None = None
    NOVITA_API_VERSION: str = "v3"

    # OLLAMA
    ENABLE_OLLAMA: bool = False
    OLLAMA_SERVER_URL: str | None = None
    OLLAMA_MODEL: str | None = None
    OLLAMA_SUPPORTS_VISION: bool = False

    # OPENROUTER
    ENABLE_OPENROUTER: bool = False
    OPENROUTER_API_KEY: str | None = None
    OPENROUTER_MODEL: str | None = None
    OPENROUTER_API_BASE: str = "https://openrouter.ai/api/v1"

    # TRUSTEDROUTER
    ENABLE_TRUSTEDROUTER: bool = False
    TRUSTEDROUTER_API_KEY: str | None = None
    TRUSTEDROUTER_MODEL: str | None = None
    TRUSTEDROUTER_API_BASE: str = "https://api.trustedrouter.com/v1"

    # GROQ
    ENABLE_GROQ: bool = False
    GROQ_API_KEY: str | None = None
    GROQ_MODEL: str | None = None
    GROQ_API_BASE: str = "https://api.groq.com/openai/v1"

    # MOONSHOT AI
    ENABLE_MOONSHOT: bool = False
    MOONSHOT_API_KEY: str | None = None
    MOONSHOT_API_BASE: str = "https://api.moonshot.cn/v1"

    # INCEPTION AI
    ENABLE_INCEPTION: bool = False
    INCEPTION_API_KEY: str | None = None
    INCEPTION_API_BASE: str = "https://api.inceptionlabs.ai/v1"

    # TOTP Settings
    TOTP_LIFESPAN_MINUTES: int = 10
    TOTP_RAW_CONTENT_MAX_LENGTH: int = 65536
    TOTP_MULTI_FIELD_MIN_REMAINING_SECONDS: int = 20
    TWILIO_SMS_2FA_ENABLED: bool = False
    WORKFLOW_INTEGRATION_UPDATES_ENABLED: bool = False
    VERIFICATION_CODE_INITIAL_WAIT_TIME_SECS: int = 40
    VERIFICATION_CODE_POLLING_TIMEOUT_MINS: int = 15

    # Bitwarden Settings
    BITWARDEN_CLIENT_ID: str | None = None
    BITWARDEN_CLIENT_SECRET: str | None = None
    BITWARDEN_MASTER_PASSWORD: str | None = None
    BITWARDEN_EMAIL: str | None = None
    OP_SERVICE_ACCOUNT_TOKEN: str | None = None

    # Where credentials are stored: skyvern, bitwarden, azure_vault, gcp, or custom
    CREDENTIAL_VAULT_TYPE: str = "skyvern"
    ENABLE_LOCAL_CREDENTIAL_VAULT: bool | None = None
    LOCAL_CREDENTIAL_VAULT_PATH: str = str(Path.home() / ".skyvern" / "credential_vault")
    LOCAL_CREDENTIAL_VAULT_KEY: str | None = None

    # GCP Secret Manager credential vault settings
    GCP_CREDENTIAL_VAULT_PROJECT_ID: str | None = None  # project hosting the Secret Manager secrets
    GCP_CREDENTIAL_VAULT_PREFIX: str = "skyvern-cred-"  # secret-id prefix; must be unique per deployment

    # AWS Secrets Manager credential vault settings
    AWS_CREDENTIAL_VAULT_REGION: str | None = None  # region holding the secrets; setting it enables the vault
    AWS_CREDENTIAL_VAULT_PREFIX: str = "skyvern-credentials/"  # secret-name prefix; must be unique per deployment
    AWS_CREDENTIAL_VAULT_KMS_KEY_ID: str | None = None  # KMS key for new secrets; unset uses aws/secretsmanager

    # Azure Setting
    AZURE_TENANT_ID: str | None = None
    AZURE_CLIENT_ID: str | None = None
    AZURE_CLIENT_SECRET: str | None = None
    # The Azure Key Vault name to store credentials
    AZURE_CREDENTIAL_VAULT: str | None = None

    # Custom Credential Service Settings
    CUSTOM_CREDENTIAL_API_BASE_URL: str | None = None
    CUSTOM_CREDENTIAL_API_TOKEN: str | None = None

    # Skyvern Auth Bitwarden Settings
    SKYVERN_AUTH_BITWARDEN_CLIENT_ID: str | None = None
    SKYVERN_AUTH_BITWARDEN_CLIENT_SECRET: str | None = None
    SKYVERN_AUTH_BITWARDEN_MASTER_PASSWORD: str | None = None
    SKYVERN_AUTH_BITWARDEN_ORGANIZATION_ID: str | None = None

    BITWARDEN_SERVER: str = "http://localhost"
    BITWARDEN_SERVER_PORT: int = 8002

    SVG_MAX_LENGTH: int = 100000
    SVG_MAX_PARSING_ELEMENT_CNT: int = 3000
    ENABLE_CSS_SVG_PARSING: bool = True

    ENABLE_LOG_ARTIFACTS: bool = False
    ENABLE_SECRET_ARTIFACT_REDACTION: bool = True
    # Runs without Mask Secrets have known secret values of 8+ characters, and shorter ones of saved credentials,
    # scrubbed from stored text artifacts. Mask Secrets runs are not affected.
    ENABLE_ARTIFACT_VALUE_SCRUB_ALL_RUNS: bool = True
    # Every run's stored text artifacts have credential-shaped strings (JWTs, keyword-assigned and prefixed keys,
    # private keys) replaced, under ENABLE_SECRET_ARTIFACT_REDACTION. The model's input is not changed.
    ENABLE_ARTIFACT_CREDENTIAL_SHAPE_SCRUB: bool = True
    ENABLE_SECRET_VISUAL_MASKING: bool = True
    CODE_BLOCK_MODE: CodeBlockMode = CodeBlockMode.enabled
    DISABLE_CODE_BLOCK_EXECUTION: bool | None = None
    ENABLE_CODE_BLOCK: bool | None = None

    TASK_BLOCKED_SITE_FALLBACK_URL: str = "https://www.google.com"

    # When a receiver answers a workflow run webhook with 413, resend it with the largest block outputs replaced by a
    # marker. Set false to fail such a delivery without the resend.
    WEBHOOK_REDUCE_PAYLOAD_ON_413: bool = True

    SKYVERN_APP_URL: str = "http://localhost:8080"
    # SkyvernClient Settings
    SKYVERN_BASE_URL: str = "https://api.skyvern.com"
    SKYVERN_API_KEY: str = "PLACEHOLDER"

    PYLON_IDENTITY_VERIFICATION_SECRET: str | None = None
    """
    The secret used to sign the email/identity of the user.
    """

    ARTIFACT_REFERENCE_READ_CHECK: bool = True
    """
    Withhold the artifacts a workflow run's outputs and file inputs name when that run cannot read them, and the
    file inputs of a task that runs outside a workflow run. False only logs each decision.
    """

    ARTIFACT_CONTENT_HMAC_KEYRING: str | None = None
    """
    JSON keyring for HMAC-SHA256 signing of bundled-artifact content URLs.

    When set, /artifacts/{id}/content URLs generated for bundled artifacts carry
    expiry/kid/sig query parameters and the endpoint validates them without requiring
    an org-level API key.

    Format::

        {
          "current_kid": "2026-03-12-v1",
          "keys": {
            "2026-03-12-v1": {
              "secret": "my-hmac-secret",
              "created_at": "2026-03-12"
            }
          }
        }

    current_kid must be present in keys.

    Key rotation: add the new key to keys and point current_kid at it; keep the
    old key in keys until all URLs it signed have expired (12 h), then remove it.
    """

    # Debug Session Settings
    DEBUG_SESSION_TIMEOUT_MINUTES: int = 20
    """
    The timeout for a persistent browser session backing a debug session,
    in minutes.
    """

    DEBUG_SESSION_TIMEOUT_THRESHOLD_MINUTES: int = 10
    """
    Threshold for browser session timeout extension.
    - V1 (OSS): extends when remaining >= threshold, raises if below (expired).
    - V2 (cloud): extends when remaining <= threshold, no-ops if above (plenty of time).
    Set to 10 minutes so that a 5-minute renewal loop gets 2+ attempts before expiry.
    """

    PERSISTENT_SESSIONS_REAPER_INTERVAL_SECONDS: int = 60
    """
    How often the OSS in-process reaper scans for persistent browser sessions past their
    timeout and closes them, freeing the leaked Chromium + record_video ffmpeg encoder.
    Set to 0 to disable the reaper.
    """

    ENCRYPTOR_AES_SECRET_KEY: str = "fillmein"
    ENCRYPTOR_AES_SCOPED_SECRET_KEY: str | None = None
    ENCRYPTOR_AES_WRITE_SCOPED: bool = False
    ENCRYPTOR_AES_SALT: str | None = None
    ENCRYPTOR_AES_IV: str | None = None
    ENCRYPTOR_AES_SECRET_KEY_V2: str | None = None
    ENCRYPTOR_AES_SALT_V2: str | None = None
    ENCRYPTOR_AES_WRITE_VERSION: Literal["v1"] = "v1"
    ENABLE_ENCRYPTION: bool = False
    SKYVERN_ENCRYPT_BROWSER_PROFILES: bool = False
    SKYVERN_ENCRYPT_HAR_FILES: bool = False
    SKYVERN_ARTIFACT_ENCRYPTION_KEYS: tuple[SecretStr, ...] = ()

    # Google OAuth settings (used by the Google Sheets connector)
    GOOGLE_OAUTH_CLIENT_ID: str | None = None
    GOOGLE_OAUTH_CLIENT_SECRET: str | None = None
    # Full redirect URIs accepted as the OAuth ``redirect_uri`` sent to Google, e.g.
    # ``https://app.example.com/integrations/google/callback``. A request must equal an
    # entry character for character (https unless loopback; no query or fragment).
    # Mirror the list registered on the Google client. Empty list means no
    # redirect_uri may be supplied at all (the route layer rejects with 400) when
    # CLIENT_ID is set.
    GOOGLE_OAUTH_REDIRECT_URIS: list[str] = Field(default_factory=list)
    # Origins allowed as the bounce-back destination after OAuth callback.
    # Never sent to Google. Two entry shapes — port handling differs:
    #   - Exact-match: ``https://host:port`` matches that exact origin (port included).
    #     ``https://app.example.com`` does NOT match ``https://app.example.com:8443``.
    #   - Suffix wildcard: ``*.foo.com`` matches any HTTPS hostname ending in ``.foo.com``
    #     regardless of port (so preview deploys on non-default ports work). Rejects
    #     bare-suffix spoofs like ``attacker-foo.com``.
    # Fails closed: an empty list rejects every app_origin, so self-hosted operators
    # who want to use the bounce-back flow must populate this with at least one entry.
    GOOGLE_OAUTH_APP_ORIGINS: list[str] = Field(default_factory=list)
    # OSS/self-hosted instances can store the Google OAuth client config per org
    # through Settings. Skyvern Cloud keeps the centrally managed OAuth client.
    ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG: bool = True

    MICROSOFT_OAUTH_CLIENT_ID: str | None = None
    MICROSOFT_OAUTH_CLIENT_SECRET: str | None = None
    MICROSOFT_OAUTH_TENANT: str = "common"
    # Same contract as GOOGLE_OAUTH_REDIRECT_URIS.
    MICROSOFT_OAUTH_REDIRECT_URIS: list[str] = Field(default_factory=list)
    MICROSOFT_OAUTH_APP_ORIGINS: list[str] = Field(default_factory=list)

    # Google Sheets API runtime tuning
    GOOGLE_SHEETS_API_TIMEOUT_SECONDS: float = 30.0
    GOOGLE_SHEETS_API_MAX_RETRIES: int = 3
    # Google Drive API runtime tuning
    GOOGLE_DRIVE_API_TIMEOUT_SECONDS: float = 30.0
    GOOGLE_DRIVE_API_MAX_RETRIES: int = 3

    # Cleanup Cron Settings
    ENABLE_CLEANUP_CRON: bool = False
    """Enable periodic cleanup of temporary data (temp files and stale processes)."""
    CLEANUP_CRON_INTERVAL_MINUTES: int = 10
    """Interval in minutes for the cleanup cron job."""
    CLEANUP_STALE_TASK_THRESHOLD_HOURS: int = 24
    """Tasks/workflows not updated for this many hours are considered stale (stuck)."""
    HOSTED_MCP_DRIVER_IDLE_SECONDS: float = 600.0
    """Stop a hosted MCP API key's shared Playwright driver after no tool call has used it this long; <=0 disables."""
    HOSTED_MCP_DRIVER_SWEEP_INTERVAL_SECONDS: float = 300.0
    """How often the API checks hosted MCP drivers for idleness; <=0 disables the sweep."""

    TEMP_ARTIFACT_SWEEP_MAX_AGE_HOURS: float = 48.0
    """Age gate (hours) for the always-on sweep of per-run LOG_PATH/DOWNLOAD_PATH dirs left behind on
    crash paths. Non-positive disables the sweep."""

    # Workflow Schedule Settings
    ENABLE_WORKFLOW_SCHEDULES: bool = True
    """Enable recurring workflow schedules in the OSS/local server."""
    WORKFLOW_SCHEDULE_POLL_INTERVAL_SECONDS: float = 60.0
    """How often the OSS/local scheduler scans for due workflow schedules."""
    WORKFLOW_SCHEDULE_MAX_CONCURRENT_RUNS: int = 1
    """Maximum number of scheduled workflow runs dispatched concurrently by one OSS server process."""
    RETRY_DISPATCH_GRACE_SECONDS: int = Field(default=600, ge=600)
    """OSS dispatch claim grace; the executor also enforces the retry lease takeover minimum."""
    WORKFLOW_RUN_GROUPS_SUBMIT_ENABLED: bool = True
    """Accept new serial workflow run groups. Turning it off stops submission only; reads, cancels and
    dispatch of already-submitted groups continue."""
    EMBER_ACCOUNT_GROUP_SUBMIT_ENABLED: bool = Field(
        default=True,
        validation_alias=AliasChoices("EMBER_ACCOUNT_GROUP_SUBMIT_ENABLED", "COPILOT_ACCOUNT_GROUP_SUBMIT_ENABLED"),
    )
    """Offer Copilot's run_workflow_for_accounts, run_workflow_for_inputs and run_saved_workflow tools. Turning it off
    keeps status, cancel and receipts."""
    EMBER_RUN_GROUP_CHECK_BACKS_ENABLED: bool = True
    """Offer Ember's check_back_on_run_group and hold_account_group tools and open due check-backs' turns. Turning
    it off leaves resume and cancel for groups already held, and armed check-backs wait until it is on again."""
    EMBER_CREDENTIAL_DELETE_ENABLED: bool = Field(
        default=True,
        validation_alias=AliasChoices("EMBER_CREDENTIAL_DELETE_ENABLED", "COPILOT_CREDENTIAL_DELETE_ENABLED"),
    )
    """Offer Copilot's delete_saved_credentials card. Turning it off hides the tool and refuses confirmations."""

    # OpenTelemetry Settings
    OTEL_ENABLED: bool = False
    OTEL_SERVICE_NAME: str = "skyvern"
    # Which infrastructure this process runs on ("aws", or "local" in
    # self-hosted and dev); stamped on run-telemetry metrics so run time and
    # cost can be split by infra. Cloud deploy configs set it explicitly.
    INFRA_PROVIDER: str = "local"
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""
    OTEL_METRICS_ENABLED: bool = True
    # Comma-separated instrument-name globs allowed to export; everything else is
    # dropped at the SDK so accidental instrumentation cannot inflate metrics cost.
    # Empty disables the allowlist (export everything).
    OTEL_METRICS_ALLOWLIST: str = "skyvern.*,persistent_browsers.*,redis.connection_pool.*,db.connection_pool.*,api.event_loop.*,webeye.browser_factory.*,analytics.*"
    OTEL_LOGS_ENABLED: bool = True
    OTEL_EXPORTER_INSECURE: bool = True
    # Log level for the OTLP gRPC exporter's own logger. Raise above WARNING (e.g.
    # "CRITICAL") to drop its retry/failure records where the OTLP endpoint is
    # intentionally unavailable; the default keeps export failures visible.
    OTEL_EXPORTER_LOG_LEVEL: str = "WARNING"
    # Per-export deadline (seconds) for the OTLP span exporter. Must exceed the exporter's
    # ~31s retry-backoff window (2**n over _MAX_RETRYS) so a brief node-local collector blip
    # is retried to success instead of logged as a failure; the library default (10s) cuts
    # the retry sequence short and turns each blip into an error burst.
    OTEL_EXPORTER_TIMEOUT_SECONDS: float = Field(
        default=45.0,
        gt=0,
        validation_alias=AliasChoices(
            "OTEL_EXPORTER_TIMEOUT_SECONDS",
            "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT",
            "OTEL_EXPORTER_OTLP_TIMEOUT",
        ),
    )
    # BatchSpanProcessor queue depth (library default 2048); enlarged to buffer more spans
    # while an export is retrying against a briefly unavailable collector.
    OTEL_BSP_MAX_QUEUE_SIZE: int = 8192

    # script generation settings
    WORKFLOW_START_BLOCK_LABEL: str = "__start_block__"

    def artifact_encryption_roots(self) -> tuple[bytes, ...]:
        try:
            roots = tuple(
                base64.b64decode(key.get_secret_value(), validate=True) for key in self.SKYVERN_ARTIFACT_ENCRYPTION_KEYS
            )
        except ValueError:
            raise RuntimeError("SKYVERN_ARTIFACT_ENCRYPTION_KEYS must contain base64-encoded 32-byte roots") from None
        if not roots or any(len(root) != 32 for root in roots):
            raise RuntimeError("SKYVERN_ARTIFACT_ENCRYPTION_KEYS must contain base64-encoded 32-byte roots")
        return roots

    @model_validator(mode="after")
    def _validate_sse_kms_presign(self) -> "Settings":
        # Presigned SigV2 GETs of SSE-KMS objects are refused, and KMS objects outlive the key setting.
        if self.AWS_S3_SSE_KMS_KEY_ID and not self.AWS_S3_PRESIGN_SIGV4:
            raise RuntimeError("AWS_S3_SSE_KMS_KEY_ID requires AWS_S3_PRESIGN_SIGV4=true")
        if self.AWS_S3_PRESIGN_SIGV4 and self.PRESIGNED_URL_EXPIRATION > 7 * 24 * 60 * 60:
            raise RuntimeError("SigV4 presigned URLs last at most 7 days; lower PRESIGNED_URL_EXPIRATION")
        return self

    @model_validator(mode="after")
    def _validate_gcs_buckets(self) -> "Settings":
        buckets = {
            "GCS_BUCKET_ARTIFACTS": self.GCS_BUCKET_ARTIFACTS,
            "GCS_BUCKET_SCREENSHOTS": self.GCS_BUCKET_SCREENSHOTS,
            "GCS_BUCKET_BROWSER_SESSIONS": self.GCS_BUCKET_BROWSER_SESSIONS,
            "GCS_BUCKET_UPLOADS": self.GCS_BUCKET_UPLOADS,
        }
        missing = [name for name, bucket in buckets.items() if not bucket]
        if self.SKYVERN_STORAGE_TYPE == "gcs" and missing:
            raise RuntimeError(f"SKYVERN_STORAGE_TYPE=gcs requires {', '.join(missing)}")
        return self

    @model_validator(mode="after")
    def _validate_artifact_writer(self) -> "Settings":
        if self.SKYVERN_ENCRYPT_BROWSER_PROFILES or self.SKYVERN_ENCRYPT_HAR_FILES:
            self.artifact_encryption_roots()
        # Sealed HARs live only in task archives, which are bundled only when the keyring is set; bundled
        # archives are served through the API, which decrypts, never as raw presigned storage URLs.
        if self.SKYVERN_ENCRYPT_HAR_FILES and not self.ARTIFACT_CONTENT_HMAC_KEYRING:
            raise RuntimeError("SKYVERN_ENCRYPT_HAR_FILES requires ARTIFACT_CONTENT_HMAC_KEYRING (bundled artifacts)")
        return self

    @model_validator(mode="after")
    def _resolve_legacy_code_block_settings(self) -> "Settings":
        # Must be captured before CODE_BLOCK_MODE is assigned below: pydantic adds an assigned
        # field to model_fields_set immediately, so reading it after would mark every mode explicit.
        explicit_code_block_mode = "CODE_BLOCK_MODE" in self.model_fields_set
        if not explicit_code_block_mode:
            if self.DISABLE_CODE_BLOCK_EXECUTION is True:
                self.CODE_BLOCK_MODE = CodeBlockMode.disabled
            elif self.ENABLE_CODE_BLOCK is False:
                self.CODE_BLOCK_MODE = CodeBlockMode.entitlement
            elif self.ENABLE_CODE_BLOCK is True:
                self.CODE_BLOCK_MODE = CodeBlockMode.enabled

        for legacy_name in ("DISABLE_CODE_BLOCK_EXECUTION", "ENABLE_CODE_BLOCK"):
            if legacy_name not in self.model_fields_set:
                continue
            if explicit_code_block_mode:
                LOG.warning(
                    "%s=%r is deprecated and ignored; using CODE_BLOCK_MODE=%s",
                    legacy_name,
                    getattr(self, legacy_name),
                    self.CODE_BLOCK_MODE.value,
                )
            else:
                LOG.warning(
                    "%s=%r is deprecated; using CODE_BLOCK_MODE=%s",
                    legacy_name,
                    getattr(self, legacy_name),
                    self.CODE_BLOCK_MODE.value,
                )

        return self

    @field_validator("RUN_HEARTBEAT_TIMEOUT_MINUTES")
    @classmethod
    def _run_heartbeat_timeout_minutes_bounds(cls, value: int) -> int:
        if value != 0 and not 2 <= value <= 1440:
            raise ValueError("RUN_HEARTBEAT_TIMEOUT_MINUTES must be 0 (off) or between 2 and 1440 minutes")
        return value

    @field_validator("API_LIMIT_CONCURRENCY", mode="before")
    @classmethod
    def _api_limit_concurrency_unlimited_sentinels(cls, value: Any) -> Any:
        # gt=0 otherwise leaves the unlimited setting unreachable from the environment.
        if value is None or str(value).strip().lower() in ("", "0", "none", "null"):
            return None
        return value

    @field_validator("TASK_V3_DEFAULT_ENGINE_WORKFLOW_CUTOFF", "TASK_V3_CHOSEN_ENGINE_CUTOFF", mode="before")
    @classmethod
    def _task_v3_default_engine_workflow_cutoff_off_sentinels(cls, value: Any) -> Any:
        # This setting is the rule's settings-side kill path, and blanking an already-set env var is
        # how it gets turned off mid-incident. Without this, every off-spelling fails datetime
        # validation and crashes the process at import instead of disabling the rule.
        if value is None or str(value).strip().lower() in ("", "0", "none", "null", "off", "disabled"):
            return None
        return value

    @field_validator("PLATFORM_WORKFLOW_SECRETS_DIR", mode="before")
    @classmethod
    def _empty_workflow_secrets_directory_to_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value else value

    @field_validator(
        "API_KEY_SIGNING_SECRET",
        "API_ONLY_SIGNING_SECRET",
        "SHARED_SIGNING_SECRET",
        "PREVIOUS_DIGEST_SECRET",
        mode="before",
    )
    @classmethod
    def _blank_signing_secret_to_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("WORKER_STALL_DUMP_SECONDS", mode="before")
    @classmethod
    def _worker_stall_dump_seconds_or_default(cls, value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            LOG.warning("Invalid WORKER_STALL_DUMP_SECONDS=%r; using default 0", value)
            return 0

    @property
    def is_skyvern_base_url_explicitly_configured(self) -> bool:
        return "SKYVERN_BASE_URL" in self.model_fields_set

    def platform_secret_name(self, name: str) -> str:
        """Resolve an approved platform secret name immediately before a Secrets Manager read."""
        if self.USE_STAGING_PLATFORM_SECRETS and self.ENV == "staging" and self.AWS_REGION == "us-east-1":
            return f"{name}_staging"
        return name

    def get_model_name_to_llm_key(self, organization_id: str | None = None) -> dict[str, dict[str, str]]:
        """
        Keys are model names available to blocks in the frontend. These map to key names
        in LLMConfigRegistry._configs.
        """
        mapping: dict[str, dict[str, str]] = {}

        # Gemini models: prefer Vertex when enabled, fall back to direct Gemini API
        gemini_models = [
            ("gemini-3-pro-preview", "VERTEX_GEMINI_3_PRO", "GEMINI_3_PRO", "Gemini 3 Pro (Latest)"),
            ("gemini-3.0-flash", "VERTEX_GEMINI_3.0_FLASH", "GEMINI_3.0_FLASH", "Gemini 3 Flash"),
            ("gemini-3.5-flash", "VERTEX_GEMINI_3.5_FLASH", "GEMINI_3.5_FLASH", "Gemini 3.5 Flash"),
            ("gemini-3.5-flash-lite", "VERTEX_GEMINI_3.5_FLASH_LITE", "GEMINI_3.5_FLASH_LITE", "Gemini 3.5 Flash Lite"),
            ("gemini-3.6-flash", "VERTEX_GEMINI_3.6_FLASH", "GEMINI_3.6_FLASH", "Gemini 3.6 Flash"),
            ("gemini-4-hydrogen", "VERTEX_GEMINI_4_HYDROGEN", "GEMINI_4_HYDROGEN", "Gemini 4 Hydrogen"),
            ("gemini-4-neon", "VERTEX_GEMINI_4_NEON", "GEMINI_4_NEON", "Gemini 4 Neon"),
            ("gemini-4-carbon", "VERTEX_GEMINI_4_CARBON", "GEMINI_4_CARBON", "Gemini 4 Carbon"),
        ]
        for model_name, vertex_key, gemini_key, label in gemini_models:
            mapping[model_name] = {
                "llm_key": vertex_key if self.ENABLE_VERTEX_AI else gemini_key,
                "label": label,
            }

        mapping["mercury-2"] = {"llm_key": "INCEPTION_MERCURY_2", "label": "Inception Mercury 2"}

        if self.ENABLE_XAI:
            mapping["grok-4.5"] = {"llm_key": "XAI_GROK_4_5", "label": "Grok 4.5"}

        # The block model selector no longer offers these two; saved blocks that name them still resolve here.
        # Their configs are registered only under ENABLE_OPENROUTER.
        if self.ENABLE_OPENROUTER:
            mapping["deepseek-v4-flash"] = {"llm_key": "OPENROUTER_DEEPSEEK_V4_FLASH", "label": "DeepSeek V4 Flash"}
            mapping["mimo-v2.5"] = {"llm_key": "OPENROUTER_XIAOMI_MIMO_V2_5", "label": "Xiaomi MiMo V2.5"}

        # GPT models: prefer Azure when enabled, fall back to OpenAI
        gpt_models = [
            ("azure/gpt-4.1", self.ENABLE_AZURE_GPT4_1, "AZURE_OPENAI_GPT4_1", "OPENAI_GPT4_1", "GPT 4.1"),
            ("azure/gpt-5", self.ENABLE_AZURE_GPT5, "AZURE_OPENAI_GPT5", "OPENAI_GPT5", "GPT 5"),
            (
                "azure/gpt-5-mini",
                self.ENABLE_AZURE_GPT5_MINI,
                "AZURE_OPENAI_GPT5_MINI",
                "OPENAI_GPT5_MINI",
                "GPT 5 Mini",
            ),
            ("azure/gpt-5.2", self.ENABLE_AZURE_GPT5_2, "AZURE_OPENAI_GPT5_2", "OPENAI_GPT5_2", "GPT 5.2"),
            ("azure/gpt-5.4", self.ENABLE_AZURE_GPT5_4, "AZURE_OPENAI_GPT5_4", "OPENAI_GPT5_4", "GPT 5.4"),
            (
                "azure/gpt-6-astra",
                self.ENABLE_AZURE_GPT6_ASTRA,
                "AZURE_OPENAI_GPT6_ASTRA",
                "OPENAI_GPT6_ASTRA",
                "GPT 6 Astra",
            ),
            (
                "azure/gpt-6-sol",
                self.ENABLE_AZURE_GPT6_SOL,
                "AZURE_OPENAI_GPT6_SOL",
                "OPENAI_GPT6_SOL",
                "GPT 6 Sol",
            ),
            (
                "azure/gpt-6.1-sol",
                self.ENABLE_AZURE_GPT6_1_SOL,
                "AZURE_OPENAI_GPT6_1_SOL",
                "OPENAI_GPT6_1_SOL",
                "GPT 6.1 Sol",
            ),
            (
                "azure/gpt-6.2-sol",
                self.ENABLE_AZURE_GPT6_2_SOL,
                "AZURE_OPENAI_GPT6_2_SOL",
                "OPENAI_GPT6_2_SOL",
                "GPT 6.2 Sol",
            ),
            (
                "azure/gpt-6.3-astra",
                self.ENABLE_AZURE_GPT6_3_ASTRA,
                "AZURE_OPENAI_GPT6_3_ASTRA",
                "OPENAI_GPT6_3_ASTRA",
                "GPT 6.3 Astra",
            ),
            (
                "azure/gpt-6.1-terra",
                self.ENABLE_AZURE_GPT6_1_TERRA,
                "AZURE_OPENAI_GPT6_1_TERRA",
                "OPENAI_GPT6_1_TERRA",
                "GPT 6.1 Terra",
            ),
            (
                "azure/gpt-6-luna",
                self.ENABLE_AZURE_GPT6_LUNA,
                "AZURE_OPENAI_GPT6_LUNA",
                "OPENAI_GPT6_LUNA",
                "GPT 6 Luna",
            ),
            (
                "azure/gpt-5.6-sol",
                self.ENABLE_AZURE_GPT5_6_SOL,
                "AZURE_OPENAI_GPT5_6_SOL",
                "OPENAI_GPT5_6_SOL",
                "GPT 5.6 Sol",
            ),
            (
                "azure/gpt-5.6-terra",
                self.ENABLE_AZURE_GPT5_6_TERRA,
                "AZURE_OPENAI_GPT5_6_TERRA",
                "OPENAI_GPT5_6_TERRA",
                "GPT 5.6 Terra",
            ),
            (
                "azure/gpt-5.6-luna",
                self.ENABLE_AZURE_GPT5_6_LUNA,
                "AZURE_OPENAI_GPT5_6_LUNA",
                "OPENAI_GPT5_6_LUNA",
                "GPT 5.6 Luna",
            ),
            ("azure/o3", self.ENABLE_AZURE_O3, "AZURE_OPENAI_O3", "OPENAI_O3", "GPT O3"),
        ]
        for model_name, azure_enabled, azure_key, openai_key, label in gpt_models:
            mapping[model_name] = {"llm_key": azure_key if azure_enabled else openai_key, "label": label}

        # Anthropic models: prefer Bedrock when enabled, fall back to direct API
        if self.ENABLE_BEDROCK_ANTHROPIC:
            mapping["us.anthropic.claude-opus-4-20250514-v1:0"] = {
                "llm_key": "BEDROCK_ANTHROPIC_CLAUDE4_OPUS_INFERENCE_PROFILE",
                "label": "Anthropic Claude 4 Opus",
            }
            mapping["us.anthropic.claude-sonnet-4-20250514-v1:0"] = {
                "llm_key": "BEDROCK_ANTHROPIC_CLAUDE4_SONNET_INFERENCE_PROFILE",
                "label": "Anthropic Claude 4 Sonnet",
            }
        else:
            mapping["us.anthropic.claude-opus-4-20250514-v1:0"] = {
                "llm_key": "ANTHROPIC_CLAUDE4_OPUS",
                "label": "Anthropic Claude 4 Opus",
            }
            mapping["us.anthropic.claude-sonnet-4-20250514-v1:0"] = {
                "llm_key": "ANTHROPIC_CLAUDE4_SONNET",
                "label": "Anthropic Claude 4 Sonnet",
            }

        mapping["claude-haiku-4-5-20251001"] = {
            "llm_key": "ANTHROPIC_CLAUDE4.5_HAIKU",
            "label": "Anthropic Claude 4.5 Haiku",
        }

        # Anthropic Claude 4.5 Sonnet & Opus
        if self.ENABLE_BEDROCK_ANTHROPIC:
            mapping["claude-sonnet-4-5-20250929"] = {
                "llm_key": "BEDROCK_ANTHROPIC_CLAUDE4.5_SONNET_INFERENCE_PROFILE",
                "label": "Anthropic Claude 4.5 Sonnet",
            }
            mapping["claude-opus-4-5-20251101"] = {
                "llm_key": "BEDROCK_ANTHROPIC_CLAUDE4.5_OPUS_INFERENCE_PROFILE",
                "label": "Anthropic Claude 4.5 Opus",
            }
        else:
            mapping["claude-sonnet-4-5-20250929"] = {
                "llm_key": "ANTHROPIC_CLAUDE4.5_SONNET",
                "label": "Anthropic Claude 4.5 Sonnet",
            }
            mapping["claude-opus-4-5-20251101"] = {
                "llm_key": "ANTHROPIC_CLAUDE4.5_OPUS",
                "label": "Anthropic Claude 4.5 Opus",
            }

        # Anthropic Claude 4.6 Opus: prefer Bedrock when enabled, fall back to direct API
        if self.ENABLE_BEDROCK_ANTHROPIC:
            mapping["claude-opus-4-6"] = {
                "llm_key": "BEDROCK_ANTHROPIC_CLAUDE4.6_OPUS_INFERENCE_PROFILE",
                "label": "Anthropic Claude 4.6 Opus",
            }
        else:
            mapping["claude-opus-4-6"] = {
                "llm_key": "ANTHROPIC_CLAUDE4.6_OPUS",
                "label": "Anthropic Claude 4.6 Opus",
            }

        # Anthropic Claude Fable 5: prefer Bedrock when enabled, fall back to direct API
        if self.ENABLE_BEDROCK_ANTHROPIC:
            mapping["claude-fable-5"] = {
                "llm_key": "BEDROCK_ANTHROPIC_CLAUDE5_FABLE_INFERENCE_PROFILE",
                "label": "Anthropic Claude Fable 5",
            }
        else:
            mapping["claude-fable-5"] = {
                "llm_key": "ANTHROPIC_CLAUDE5_FABLE",
                "label": "Anthropic Claude Fable 5",
            }

        # Anthropic Claude Fable 5.1: prefer Bedrock when enabled, fall back to direct API
        if self.ENABLE_BEDROCK_ANTHROPIC:
            mapping["claude-fable-5-1"] = {
                "llm_key": "BEDROCK_ANTHROPIC_CLAUDE5.1_FABLE_INFERENCE_PROFILE",
                "label": "Anthropic Claude Fable 5.1",
            }
        else:
            mapping["claude-fable-5-1"] = {
                "llm_key": "ANTHROPIC_CLAUDE5.1_FABLE",
                "label": "Anthropic Claude Fable 5.1",
            }

        # Anthropic Claude Opus 5: prefer Bedrock when enabled, fall back to direct API
        if self.ENABLE_BEDROCK_ANTHROPIC:
            mapping["claude-opus-5"] = {
                "llm_key": "BEDROCK_ANTHROPIC_CLAUDE5_OPUS_INFERENCE_PROFILE",
                "label": "Anthropic Claude Opus 5",
            }
        else:
            mapping["claude-opus-5"] = {
                "llm_key": "ANTHROPIC_CLAUDE5_OPUS",
                "label": "Anthropic Claude Opus 5",
            }
        mapping["claude-opus-5-5"] = {
            "llm_key": (
                "BEDROCK_ANTHROPIC_CLAUDE5.5_OPUS_INFERENCE_PROFILE"
                if self.ENABLE_BEDROCK_ANTHROPIC
                else "ANTHROPIC_CLAUDE5.5_OPUS"
            ),
            "label": "Anthropic Claude Opus 5.5",
        }
        mapping["claude-haiku-5-5"] = {
            "llm_key": (
                "BEDROCK_ANTHROPIC_CLAUDE5_5_HAIKU_INFERENCE_PROFILE"
                if self.ENABLE_BEDROCK_ANTHROPIC
                else "ANTHROPIC_CLAUDE5_5_HAIKU"
            ),
            "label": "Anthropic Claude Haiku 5.5",
        }

        try:
            from skyvern.forge.sdk.api.llm.custom_llm_registry import (  # noqa: PLC0415
                get_custom_llm_model_mappings,
            )

            mapping.update(get_custom_llm_model_mappings(organization_id=organization_id))
        except Exception:
            # Settings is used by scripts and import-time paths before the API app is fully initialized.
            pass

        return mapping

    def model_post_init(self, __context: Any) -> None:  # type: ignore[override]
        super().model_post_init(__context)
        if platform.system() != "Windows":
            return

        scheme, sep, remainder = self.DATABASE_STRING.partition("://")
        if not sep:
            return

        dialect, driver_sep, driver = scheme.partition("+")
        if not driver_sep or driver not in {"psycopg", "psycopg2"}:
            return

        updated_string = f"{dialect}+asyncpg://{remainder}"
        if updated_string == self.DATABASE_STRING:
            return

        LOG.warning(
            "Detected Windows environment: switching DATABASE_STRING driver from psycopg to asyncpg "
            "for compatibility with the Proactor event loop policy."
        )
        object.__setattr__(self, "DATABASE_STRING", updated_string)

    def is_sqlite(self) -> bool:
        return self.DATABASE_STRING.startswith("sqlite")

    def is_cloud_environment(self) -> bool:
        """
        :return: True if env is not local, else False
        """
        return self.ENV != "local"

    def is_local_credential_vault_enabled(self) -> bool:
        if self.ENABLE_LOCAL_CREDENTIAL_VAULT is not None:
            return self.ENABLE_LOCAL_CREDENTIAL_VAULT
        return not self.is_cloud_environment()

    def execute_all_steps(self) -> bool:
        """
        This provides the functionality to execute steps one by one through the local UI.
        ***Value is always True if ENV is not local.***

        :return: True if env is not local, else the value of EXECUTE_ALL_STEPS
        """
        if self.is_cloud_environment():
            return True
        else:
            return self.EXECUTE_ALL_STEPS


settings = Settings()
