from contextlib import nullcontext
from functools import partial
from types import SimpleNamespace
from unittest.mock import DEFAULT, AsyncMock, MagicMock

from skyvern.config import settings
from skyvern.forge import set_force_app_instance
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.forge_app import ForgeApp
from skyvern.forge.sdk.db.repositories.organizations import OrganizationsRepository
from skyvern.forge.sdk.ember.browser_ablation import EmberBrowserCodeMode
from skyvern.forge.sdk.services.request_principal import APIKeyAuthProfile
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus


def admit_block_dispatch(status: WorkflowRunStatus = WorkflowRunStatus.running) -> MagicMock:
    return MagicMock(
        side_effect=lambda workflow_run_id: nullcontext(SimpleNamespace(workflow_run_id=workflow_run_id, status=status))
    )


def released_session_stub() -> SimpleNamespace:
    """A ``Session`` stand-in whose ``released()`` and ``reading()`` scopes do nothing, as for mocked repositories."""
    return SimpleNamespace(
        released=MagicMock(side_effect=lambda: nullcontext()), reading=MagicMock(side_effect=lambda: nullcontext())
    )


def pending_stamp_session_stub(stamped_run_id: str | None = "wr_test") -> MagicMock:
    """A callable ``Session`` whose session answers create_workflow_run's forced-session pending stamp."""
    session = SimpleNamespace(scalar=AsyncMock(return_value=stamped_run_id), commit=AsyncMock())
    factory = MagicMock(side_effect=lambda: nullcontext(session))
    factory.released = MagicMock(side_effect=lambda: nullcontext())
    factory.reading = MagicMock(side_effect=lambda: nullcontext())
    factory.session = session
    return factory


def version_write_transaction_stub() -> MagicMock:
    """The save path's version/definition transaction, for workflow repositories faked without an engine."""
    return MagicMock(side_effect=lambda workflow_permanent_id=None: nullcontext())


def create_forge_stub_app() -> ForgeApp:
    class _LazyNamespace:
        def __getattr__(self, name):
            value = AsyncMock()
            setattr(self, name, value)
            return value

    fake_app_module = ForgeApp()
    fake_app_module.DATABASE = _LazyNamespace()
    # Auto-mocked, Session.released() and Session.reading() would hand `async with` a coroutine.
    fake_app_module.DATABASE.workflow_runs.Session.released = released_session_stub().released
    fake_app_module.DATABASE.workflow_runs.has_marked_input_above = AsyncMock(return_value=False)
    fake_app_module.DATABASE.Session = released_session_stub()
    # Same trap on the save path's version/definition transaction: no stub DB has an engine to
    # open one against, and the writes inside the block are mocked anyway.
    fake_app_module.DATABASE.workflows.version_write_transaction = version_write_transaction_stub()
    # Retry-policy-aware production paths query the attempt repository even for legacy runs.
    # Keep the shared stub's no-policy behavior explicit instead of letting _LazyNamespace
    # manufacture truthy AsyncMocks for these reads.
    fake_app_module.DATABASE.workflow_run_attempts = make_workflow_run_attempts_fake()
    fake_app_module.DATABASE.debug = SimpleNamespace(
        has_block_run_for_workflow_run=AsyncMock(return_value=False),
        mark_debug_session_user_controlled=AsyncMock(return_value=None),
    )
    fake_app_module.WORKFLOW_CONTEXT_MANAGER = _LazyNamespace()
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts = {}
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.mask_secrets_enabled_for_run = MagicMock(return_value=False)
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.redaction_inputs_for_run = lambda workflow_run_id: (
        fake_app_module.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts.get(workflow_run_id) if workflow_run_id else None
    )
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.secret_redaction_enabled_for_run = MagicMock(return_value=False)
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.artifact_redaction_enabled = MagicMock(return_value=False)
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run = MagicMock(return_value=set())
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.saved_credential_values_for_run = MagicMock(return_value=set())
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.readable_usernames_for_run = MagicMock(return_value=set())
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.runtime_secret_values_for_artifacts = MagicMock(return_value=set())
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.get_one_time_codes_for_run = MagicMock(return_value=set())
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.secret_values_for_drop_check = MagicMock(return_value=set())
    # Sync lookup feeding the redactor's placeholder exemption — _LazyNamespace would auto-mock it as
    # a non-iterable AsyncMock and make every redacting call site raise.
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.registered_placeholder_ids_for_run = MagicMock(return_value=frozenset())
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.redacted_values_for_run = MagicMock(return_value=frozenset())
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.redacted_values_for_run_browsers = MagicMock(return_value=set())
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.get_attempt_number = MagicMock(return_value=1)
    # Sync liveness predicate — _LazyNamespace would auto-mock it as a truthy (never-awaited) AsyncMock,
    # making every wr_ alias read as a live sharer. Default to "no run is live" so tests must opt a run
    # into liveness explicitly (non-PBS ownership signal).
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context = MagicMock(return_value=False)
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.note_browser_use = MagicMock(return_value=None)
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.shared_browser_secret_values = MagicMock(return_value=set())
    # Sync card-provenance predicate — an auto-mocked AsyncMock is truthy and would read every typed
    # secret as card data.
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.is_card_secret_text = MagicMock(return_value=False)
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.code_for_model = lambda _workflow_run_id, code: code
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.is_typed_code = MagicMock(return_value=False)
    fake_app_module.WORKFLOW_CONTEXT_MANAGER.typed_codes_hidden_from_model = MagicMock(return_value=set())
    fake_app_module.WORKFLOW_SERVICE = _LazyNamespace()
    fake_app_module.BROWSER_MANAGER = _LazyNamespace()
    # get_for_task is a sync lookup returning None when no browser state is registered; _LazyNamespace
    # would otherwise auto-mock it as an (awaitable) AsyncMock, breaking sync callers.
    fake_app_module.BROWSER_MANAGER.get_for_task = MagicMock(return_value=None)
    fake_app_module.BROWSER_MANAGER.get_for_workflow_run = MagicMock(return_value=None)
    fake_app_module.PERSISTENT_SESSIONS_MANAGER = _LazyNamespace()
    # A synchronous capability check; auto-mocked, its un-awaited coroutine leaks into later tests.
    fake_app_module.PERSISTENT_SESSIONS_MANAGER.supports_evict_and_reconnect = MagicMock(return_value=False)
    fake_app_module.PERSISTENT_SESSIONS_MANAGER.seconds_until_fixed_deadline = AsyncMock(return_value=None)
    fake_app_module.ARTIFACT_MANAGER = _LazyNamespace()
    fake_app_module.AGENT_FUNCTION = _LazyNamespace()
    fake_app_module.AGENT_FUNCTION.get_workflow_run_retry_refusal = AsyncMock(return_value=None)
    fake_app_module.AGENT_FUNCTION.is_block_scoped_workflow_run = AsyncMock(return_value=False)
    fake_app_module.AGENT_FUNCTION.validate_block_execution = AsyncMock()
    fake_app_module.AGENT_FUNCTION.validate_code_block = AsyncMock()
    # Secure CodeBlock runner gating — _LazyNamespace would auto-mock these as
    # truthy AsyncMocks and hijack CodeBlock.execute into the runner path. Match
    # the real OSS base no-op so unit tests exercise the legacy in-process path.
    fake_app_module.AGENT_FUNCTION.should_use_codeblock_runner = AsyncMock(return_value=False)
    # Same footgun on the copilot browser-code gate: an auto-mocked mode would offer run_browser_code
    # instead of the OSS default.
    fake_app_module.AGENT_FUNCTION.ember_browser_code_mode = AsyncMock(return_value=EmberBrowserCodeMode.OFF)
    fake_app_module.AGENT_FUNCTION.execute_code_block_override = AsyncMock(return_value=None)
    base_agent_function = AgentFunction()
    # These synchronous hooks return a cache, lock, or turn ID, not an awaitable.
    for hook in (
        "is_sign_in_provider_host",
        "new_ember_turn_id",
        "ember_credential_pause_cache",
        "ember_cancel_signals",
        "ember_steer_signal_cache",
        "google_oauth_cache",
        "google_oauth_lock",
    ):
        setattr(fake_app_module.AGENT_FUNCTION, hook, getattr(base_agent_function, hook))
    fake_app_module.AGENT_FUNCTION.relay_http_request_hop = base_agent_function.relay_http_request_hop
    # Auto-mocked, this reads as the proxy provider failing to reach every host a tunnel failure names.
    fake_app_module.AGENT_FUNCTION.proxy_unreachable_target_status = base_agent_function.proxy_unreachable_target_status
    fake_app_module.AGENT_FUNCTION.relay_http_download_hop = base_agent_function.relay_http_download_hop
    fake_app_module.AGENT_FUNCTION.classify_failure = base_agent_function.classify_failure
    fake_app_module.AGENT_FUNCTION.get_computer_surface = base_agent_function.get_computer_surface
    fake_app_module.AGENT_FUNCTION.before_run_target_dispatch = base_agent_function.before_run_target_dispatch
    fake_app_module.AGENT_FUNCTION.get_run_target_browser = base_agent_function.get_run_target_browser
    fake_app_module.AGENT_FUNCTION.scheduled_run_skip_reason = base_agent_function.scheduled_run_skip_reason
    fake_app_module.AGENT_FUNCTION.note_page_action = base_agent_function.note_page_action
    fake_app_module.AGENT_FUNCTION.should_retire_debug_prewarm = base_agent_function.should_retire_debug_prewarm
    fake_app_module.AGENT_FUNCTION.page_submission_evidence = base_agent_function.page_submission_evidence
    fake_app_module.AGENT_FUNCTION.may_record_runs = base_agent_function.may_record_runs
    fake_app_module.AGENT_FUNCTION.settle_page_reload_signal = base_agent_function.settle_page_reload_signal
    fake_app_module.AGENT_FUNCTION.agent_skills = base_agent_function.agent_skills
    fake_app_module.AGENT_FUNCTION.queued_workflow_run_reason = base_agent_function.queued_workflow_run_reason
    fake_app_module.AGENT_FUNCTION.get_cloud_oauth_providers = base_agent_function.get_cloud_oauth_providers
    fake_app_module.AGENT_FUNCTION.build_recovery_capture_publisher = (
        base_agent_function.build_recovery_capture_publisher
    )
    fake_app_module.AGENT_FUNCTION.get_injected_platform_smtp_secret = (
        base_agent_function.get_injected_platform_smtp_secret
    )
    fake_app_module.AGENT_FUNCTION.enforce_platform_aws_secret_ownership = (
        base_agent_function.enforce_platform_aws_secret_ownership
    )
    fake_app_module.AGENT_FUNCTION.should_check_browser_session_artifacts = (
        base_agent_function.should_check_browser_session_artifacts
    )
    fake_app_module.AGENT_FUNCTION.can_access_browser_session_artifacts = (
        base_agent_function.can_access_browser_session_artifacts
    )
    fake_app_module.AGENT_FUNCTION.browser_session_ids_authorized_for_connect = (
        base_agent_function.browser_session_ids_authorized_for_connect
    )
    fake_app_module.AGENT_FUNCTION.should_redact_unresolved_browser_session_address = (
        base_agent_function.should_redact_unresolved_browser_session_address
    )
    fake_app_module.AGENT_FUNCTION.accessible_workflow_folder_ids = base_agent_function.accessible_workflow_folder_ids
    fake_app_module.AGENT_FUNCTION.hidden_workflow_permanent_ids = base_agent_function.hidden_workflow_permanent_ids
    fake_app_module.AGENT_FUNCTION.enforce_folder_access = base_agent_function.enforce_folder_access
    fake_app_module.AGENT_FUNCTION.enforce_folder_access_for_runs = base_agent_function.enforce_folder_access_for_runs
    fake_app_module.AGENT_FUNCTION.on_folder_created = base_agent_function.on_folder_created
    fake_app_module.AGENT_FUNCTION.ember_browser_pattern_accepting_calls = (
        base_agent_function.ember_browser_pattern_accepting_calls
    )
    fake_app_module.AGENT_FUNCTION.ember_trigger_sources = base_agent_function.ember_trigger_sources
    fake_app_module.AGENT_FUNCTION.platform_email_sender = base_agent_function.platform_email_sender
    # Class constant, not a method — _LazyNamespace would auto-mock it into a non-iterable AsyncMock
    # and break every caller that scans it for close-page phrases.
    fake_app_module.AGENT_FUNCTION.MAGIC_LINK_CLOSE_SIGNALS = base_agent_function.MAGIC_LINK_CLOSE_SIGNALS
    fake_app_module.AGENT_FUNCTION.task_v3_age_default = base_agent_function.task_v3_age_default
    fake_app_module.AGENT_FUNCTION.task_v3_application_defaults = base_agent_function.task_v3_application_defaults
    fake_app_module.AGENT_FUNCTION.task_v3_application_context_texts = (
        base_agent_function.task_v3_application_context_texts
    )
    fake_app_module.AGENT_FUNCTION.task_v3_answer_basis_audit = base_agent_function.task_v3_answer_basis_audit
    fake_app_module.AGENT_FUNCTION.task_v3_justify_hold_enabled = base_agent_function.task_v3_justify_hold_enabled
    fake_app_module.AGENT_FUNCTION.task_v3_error_code_required = base_agent_function.task_v3_error_code_required
    fake_app_module.AGENT_FUNCTION.serialize_codeblock_parameters = base_agent_function.serialize_codeblock_parameters
    fake_app_module.AGENT_FUNCTION.codeblock_credential_redaction_parameters = (
        base_agent_function.codeblock_credential_redaction_parameters
    )
    fake_app_module.AGENT_FUNCTION.redact_codeblock_parameter_values = (
        base_agent_function.redact_codeblock_parameter_values
    )
    fake_app_module.AGENT_FUNCTION.can_redact_codeblock_parameter_values = (
        base_agent_function.can_redact_codeblock_parameter_values
    )
    fake_app_module.AGENT_FUNCTION.prepare_codeblock_control_flow_exception = (
        base_agent_function.prepare_codeblock_control_flow_exception
    )
    # Copilot worker-dispatch gate — _LazyNamespace would auto-mock this as a truthy AsyncMock
    # and route copilot block runs down the worker-dispatch path. Match the real OSS base
    # default (False) so unit tests exercise the unavailable-worker path.
    fake_app_module.AGENT_FUNCTION.should_dispatch_ember_block_run_to_worker = AsyncMock(return_value=False)
    # Advisory scanner hook — _LazyNamespace would auto-mock this as an AsyncMock returning a
    # non-iterable MagicMock, silently exercising the fail-open path instead of the OSS no-op.
    fake_app_module.AGENT_FUNCTION.scan_code_block_source = AsyncMock(return_value=[])
    # An AsyncMock would hand the create route's `async with` a coroutine. Match the OSS no-op.
    fake_app_module.AGENT_FUNCTION.browser_session_create_admission = MagicMock(return_value=nullcontext())
    # Sync methods — _LazyNamespace would auto-mock these as AsyncMock and break callers that use
    # the return value directly. Match the real OSS defaults.
    fake_app_module.AGENT_FUNCTION.browser_session_creation_disallows_fallback = (
        base_agent_function.browser_session_creation_disallows_fallback
    )
    fake_app_module.AGENT_FUNCTION.unavailable_browser_session_requirement = (
        base_agent_function.unavailable_browser_session_requirement
    )
    fake_app_module.AGENT_FUNCTION.resolve_ember_dispatch_trigger_type = MagicMock(return_value=None)
    fake_app_module.AGENT_FUNCTION.allow_ember_inline_code_execution = MagicMock(return_value=False)
    fake_app_module.AGENT_FUNCTION.is_backup_queue_organization = base_agent_function.is_backup_queue_organization
    fake_app_module.AGENT_FUNCTION.resolve_mcp_oauth_org_lookups = MagicMock(return_value=None)
    fake_app_module.AGENT_FUNCTION.resolve_mcp_oauth_member_api_key = AsyncMock(return_value=None)
    fake_app_module.AGENT_FUNCTION.resolve_ember_loopback_api_key = base_agent_function.resolve_ember_loopback_api_key
    fake_app_module.AGENT_FUNCTION.ember_turn_control_allowed = base_agent_function.ember_turn_control_allowed
    fake_app_module.AGENT_FUNCTION.resolve_api_key_profile = AsyncMock(
        return_value=APIKeyAuthProfile("full_org", None, True)
    )
    fake_app_module.AGENT_FUNCTION.get_mcp_request_organization_id = MagicMock(return_value=None)
    fake_app_module.AGENT_FUNCTION.schedule_workflow_run_group_advance = MagicMock(return_value=None)
    fake_app_module.AGENT_FUNCTION.generate_root_workflow_run_id = base_agent_function.generate_root_workflow_run_id
    # Sync method returning a key or None — _LazyNamespace would auto-mock it as a truthy
    # AsyncMock and hijack the TextPromptBlock llm_key. Match the OSS no-op.
    fake_app_module.AGENT_FUNCTION.get_fallback_llm_key = MagicMock(return_value=None)
    fake_app_module.AGENT_FUNCTION.get_task_v3_llm_route_treatment_key = (
        base_agent_function.get_task_v3_llm_route_treatment_key
    )
    fake_app_module.AGENT_FUNCTION.supports_image_captcha_ocr = base_agent_function.supports_image_captcha_ocr
    fake_app_module.AGENT_FUNCTION.running_captcha_token_requests = base_agent_function.running_captcha_token_requests
    # Auto-mocked, the read-through would hand the Sheets routes a mock instead of the minted token.
    fake_app_module.AGENT_FUNCTION.get_or_mint_google_access_token = base_agent_function.get_or_mint_google_access_token
    fake_app_module.AGENT_FUNCTION.google_credential_access = base_agent_function.google_credential_access
    fake_app_module.AGENT_FUNCTION.can_share_google_credentials = base_agent_function.can_share_google_credentials
    fake_app_module.AGENT_FUNCTION.refresh_google_credential = base_agent_function.refresh_google_credential
    fake_app_module.AGENT_FUNCTION.google_client_config_requires_shared_lock = (
        base_agent_function.google_client_config_requires_shared_lock
    )
    fake_app_module.AGENT_FUNCTION.challenge_solve_recording = base_agent_function.challenge_solve_recording
    # Credential write-lock gating — _LazyNamespace would auto-mock these as truthy AsyncMocks,
    # forcing the update/delete credential routes down the lock path and handing `async with` a
    # coroutine instead of a context manager. Match the real OSS base no-ops (unlocked path).
    fake_app_module.AGENT_FUNCTION.should_lock_credential_write = AsyncMock(return_value=False)
    fake_app_module.AGENT_FUNCTION.credential_write_lock = MagicMock(return_value=nullcontext())
    fake_app_module.AGENT_FUNCTION.validate_credential_write = AsyncMock(return_value=None)
    fake_app_module.AGENT_FUNCTION.prepare_credential_update = AsyncMock(side_effect=lambda **kwargs: kwargs["data"])
    # Grid-collection seam — _LazyNamespace would auto-mock this as a truthy AsyncMock whose
    # awaited value is a non-None MagicMock, poisoning the extract-information prompt/cache key.
    # Match the real OSS base no-op (None → no grid rows injected).
    fake_app_module.AGENT_FUNCTION.collect_virtualized_grid_rows = AsyncMock(return_value=None)
    fake_app_module.agent = _LazyNamespace()
    fake_app_module.DATABASE.observer.update_workflow_run_block = AsyncMock()
    fake_app_module.DATABASE.observer.create_workflow_run_block = AsyncMock()
    fake_app_module.DATABASE.workflow_runs.create_or_update_workflow_run_output_parameter = AsyncMock()
    fake_app_module.DATABASE.tasks.get_last_task_for_workflow_run = AsyncMock()
    fake_app_module.DATABASE.workflow_runs.get_workflow_run = AsyncMock()
    fake_app_module.DATABASE.workflow_runs.admit_workflow_run_block_dispatch = admit_block_dispatch()
    fake_app_module.DATABASE.workflow_runs.get_secure_runner_pin = AsyncMock(return_value=None)
    fake_app_module.DATABASE.observer.get_workflow_run_block = AsyncMock()
    fake_app_module.DATABASE.tasks.get_task = AsyncMock()
    fake_app_module.DATABASE.tasks.update_task = AsyncMock()
    fake_app_module.DATABASE.observer.update_task_v2 = AsyncMock()
    fake_app_module.DATABASE.organizations.get_organization = AsyncMock()
    # An auto-mocked row is truthy, so every webhook delivery would read it as saved headers.
    fake_app_module.DATABASE.organizations.get_valid_org_auth_token = AsyncMock(
        side_effect=lambda organization_id, token_type: None if token_type == "webhook_headers" else DEFAULT
    )
    # The real rule over the mocked rows; an auto-mock would hand the signature a coroutine instead of a key.
    fake_app_module.DATABASE.organizations.resolve_webhook_signing_secret = partial(
        OrganizationsRepository.resolve_webhook_signing_secret, fake_app_module.DATABASE.organizations
    )
    fake_app_module.DATABASE.workflows.get_workflow = AsyncMock()
    fake_app_module.DATABASE.observer.create_workflow_run_block = AsyncMock()
    fake_app_module.DATABASE.workflow_runs.update_workflow_run = AsyncMock()
    fake_app_module.DATABASE.workflow_runs.create_or_update_workflow_run_output_parameter = AsyncMock()
    fake_app_module.DATABASE.observer.update_workflow_run_block = AsyncMock()
    fake_app_module.LLM_API_HANDLER = AsyncMock()
    fake_app_module.SECONDARY_LLM_API_HANDLER = AsyncMock()
    fake_app_module.AUTO_COMPLETION_LLM_API_HANDLER = AsyncMock()
    fake_app_module.CUSTOM_SELECT_AGENT_LLM_API_HANDLER = AsyncMock()
    fake_app_module.NORMAL_SELECT_AGENT_LLM_API_HANDLER = AsyncMock()
    fake_app_module.SELECT_AGENT_LLM_API_HANDLER = AsyncMock()
    fake_app_module.SINGLE_CLICK_AGENT_LLM_API_HANDLER = AsyncMock()
    fake_app_module.SINGLE_INPUT_AGENT_LLM_API_HANDLER = AsyncMock()
    fake_app_module.EXTRACTION_LLM_API_HANDLER = AsyncMock()
    fake_app_module.CHECK_USER_GOAL_LLM_API_HANDLER = AsyncMock()
    fake_app_module.AUTO_COMPLETION_LLM_API_HANDLER = AsyncMock()
    fake_app_module.OPENAI_CLIENT = AsyncMock()
    fake_app_module.OPENAI_CUA_MODEL = settings.OPENAI_CUA_MODEL
    fake_app_module.EXPERIMENTATION_PROVIDER = _LazyNamespace()
    # An auto-mocked cached flag read returns a truthy MagicMock, switching on every flag read through it.
    fake_app_module.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached = AsyncMock(return_value=False)
    fake_app_module.STORAGE = _LazyNamespace()
    fake_app_module.CACHE = _LazyNamespace()
    fake_app_module.CACHE.get_lock = None
    # The real app starts with no bearer authentication; without the attributes a bearer raises AttributeError.
    fake_app_module.authentication_function = None
    fake_app_module.authenticate_user_function = None

    return fake_app_module


def make_workflow_run_attempts_fake() -> SimpleNamespace:
    """Return the no-policy attempt repository used by isolated database fakes."""
    session = AsyncMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=0))
    session.commit = AsyncMock()
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    return SimpleNamespace(
        Session=MagicMock(return_value=session_context),
        create_attempt=AsyncMock(return_value=SimpleNamespace(attempt_number=1)),
        get_attempts=AsyncMock(return_value=[]),
        get_interim_payload_snapshot=AsyncMock(return_value={}),
        get_latest_attempts_for_runs=AsyncMock(return_value={}),
        get_latest_attempt_summaries_for_runs=AsyncMock(return_value={}),
        list_stale_pending_retries=AsyncMock(return_value=[]),
        list_attempts_needing_recovery=AsyncMock(return_value=[]),
        list_stale_dispatch_claims=AsyncMock(return_value=[]),
        release_stale_dispatch_claim=AsyncMock(return_value=False),
        mark_attempt_inputs_unrecoverable=AsyncMock(),
        refresh_attempt_finished_at=AsyncMock(return_value=None),
        fail_prepared_workflow_run=AsyncMock(return_value=False),
        claim_prepared_attempt_execution=AsyncMock(return_value=None),
        finalize_attempt=AsyncMock(return_value=SimpleNamespace(attempt_number=1)),
        revoke_or_abandon_attempt=AsyncMock(return_value=False),
        reserve_attempt_webhook_delivery=AsyncMock(return_value=None),
        claim_attempt_webhook=AsyncMock(return_value=False),
        claim_attempt_side_effects=AsyncMock(return_value=False),
        save_side_effect_progress=AsyncMock(return_value=False),
        clear_failed_interim_side_effect_lease=AsyncMock(return_value=False),
        delete_attempts_for_run=AsyncMock(),
    )


def start_forge_stub_app() -> ForgeApp:
    force_app_instance = create_forge_stub_app()
    set_force_app_instance(force_app_instance)
    return force_app_instance
