import datetime

import sqlalchemy
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UnicodeText,
    UniqueConstraint,
    desc,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase, deferred
from sqlalchemy.sql.functions import FunctionElement

from skyvern.forge.sdk.db._soft_delete import SoftDeleteMixin
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.enums import TaskType
from skyvern.forge.sdk.db.id import (
    generate_action_id,
    generate_agent_feedback_id,
    generate_ai_suggestion_id,
    generate_artifact_id,
    generate_aws_secret_parameter_id,
    generate_azure_vault_credential_parameter_id,
    generate_bitwarden_credit_card_data_parameter_id,
    generate_bitwarden_login_credential_parameter_id,
    generate_bitwarden_sensitive_information_parameter_id,
    generate_browser_embed_id,
    generate_browser_profile_id,
    generate_browser_recording_id,
    generate_credential_folder_id,
    generate_credential_id,
    generate_credential_parameter_id,
    generate_debug_session_id,
    generate_email_config_id,
    generate_ember_chat_id,
    generate_ember_chat_message_id,
    generate_ember_completion_criteria_set_id,
    generate_employee_case_id,
    generate_employee_entry_id,
    generate_employee_id,
    generate_folder_id,
    generate_forwarding_address_id,
    generate_gmail_send_dispatch_id,
    generate_google_oauth_credential_id,
    generate_heal_episode_id,
    generate_heal_proposal_id,
    generate_inbound_email_id,
    generate_microsoft_oauth_credential_id,
    generate_onepassword_credential_parameter_id,
    generate_org_id,
    generate_organization_auth_token_id,
    generate_organization_bitwarden_collection_id,
    generate_outlook_send_dispatch_id,
    generate_output_parameter_id,
    generate_persistent_browser_session_id,
    generate_phone_number_id,
    generate_run_feedback_id,
    generate_run_tag_event_id,
    generate_script_block_id,
    generate_script_fallback_episode_id,
    generate_script_file_id,
    generate_script_id,
    generate_script_revision_id,
    generate_sms_config_id,
    generate_step_id,
    generate_tag_event_id,
    generate_tag_key_id,
    generate_tag_value_id,
    generate_task_generation_id,
    generate_task_id,
    generate_task_run_id,
    generate_task_v2_id,
    generate_thought_id,
    generate_totp_code_id,
    generate_uploaded_file_id,
    generate_workflow_id,
    generate_workflow_parameter_id,
    generate_workflow_permanent_id,
    generate_workflow_run_block_id,
    generate_workflow_run_credential_selection_id,
    generate_workflow_run_group_id,
    generate_workflow_run_id,
    generate_workflow_schedule_id,
    generate_workflow_script_id,
    generate_workflow_template_id,
)
from skyvern.forge.sdk.schemas.runs import TERMINAL_STATUSES
from skyvern.forge.sdk.schemas.task_v2 import ThoughtType


class Base(AsyncAttrs, DeclarativeBase):
    pass


class RunExecutionLeaseModel(Base):
    __tablename__ = "run_execution_leases"

    run_id = Column(String, primary_key=True)
    run_type = Column(String, nullable=False)
    owner_id = Column(String, nullable=False)
    attempt_number = Column(Integer, nullable=True)
    heartbeat_at = Column(DateTime, nullable=False)


class TaskModel(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        Index("idx_tasks_org_created", "organization_id", "created_at"),
        Index(
            "ix_tasks_nonterminal_status",
            "status",
            "modified_at",
            "created_at",
            postgresql_where=text("status IN ('created', 'queued', 'running')"),
        ),
        Index(
            "ix_tasks_org_standalone_status_created",
            "organization_id",
            "status",
            "created_at",
            postgresql_where=text("workflow_run_id IS NULL"),
            sqlite_where=text("workflow_run_id IS NULL"),
        ),
    )

    task_id = Column(String, primary_key=True, default=generate_task_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"))
    browser_session_id = Column(String, nullable=True, index=True)
    requested_by = Column(String, nullable=True)
    status = Column(String, index=True)
    webhook_callback_url = Column(String)
    webhook_failure_reason = Column(String, nullable=True)
    totp_verification_url = Column(String)
    totp_identifier = Column(String)
    otp_request_id = Column(String, nullable=True)
    title = Column(String)
    task_type = Column(String, default=TaskType.general)
    url = Column(String)
    navigation_goal = Column(String)
    data_extraction_goal = Column(String)
    complete_criterion = Column(String)
    terminate_criterion = Column(String)
    navigation_payload = Column(JSON)
    extracted_information = Column(JSON)
    failure_reason = Column(String)
    proxy_location = Column(String)
    extracted_information_schema = Column(JSON)
    extra_http_headers = Column(JSON, nullable=True)
    cdp_connect_headers = Column(JSON, nullable=True)
    workflow_run_id = Column(String, ForeignKey("workflow_runs.workflow_run_id"), index=True)
    order = Column(Integer, nullable=True)
    retry = Column(Integer, nullable=True)
    error_code_mapping = Column(JSON, nullable=True)
    workflow_system_prompt = Column(UnicodeText, nullable=True)
    errors = Column(JSON, default=[], nullable=False)
    max_steps_per_run = Column(Integer, nullable=True)
    application = Column(String, nullable=True)
    include_action_history_in_verification = Column(Boolean, default=False, nullable=True)
    include_extracted_text = Column(Boolean, default=True, nullable=False, server_default=sqlalchemy.true())
    queued_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    max_screenshot_scrolling_times = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False, index=True)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
        index=True,
    )
    model = Column(JSON, nullable=True)
    browser_address = Column(String, nullable=True)
    download_timeout = Column(Numeric, nullable=True)
    waiting_for_verification_code = Column(Boolean, nullable=False, default=False, server_default=sqlalchemy.false())
    verification_code_identifier = Column(String, nullable=True)
    verification_code_polling_started_at = Column(DateTime, nullable=True)
    failure_category = Column(JSON, nullable=True)
    attempt_number = Column(Integer, nullable=True)
    task_queue = Column(String, nullable=True)


class StepModel(Base):
    __tablename__ = "steps"
    __table_args__ = (
        Index("org_task_index", "organization_id", "task_id"),
        Index("created_at_org_index", "created_at", "organization_id"),
    )

    step_id = Column(String, primary_key=True, default=generate_step_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"))
    task_id = Column(String, ForeignKey("tasks.task_id"), index=True)
    status = Column(String)
    output = Column(JSON)
    order = Column(Integer)
    is_last = Column(Boolean, default=False)
    retry_index = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    input_token_count = Column(Integer, default=0)
    output_token_count = Column(Integer, default=0)
    reasoning_token_count = Column(Integer, default=0)
    cached_token_count = Column(Integer, default=0)
    step_cost = Column(Numeric, default=0)
    last_llm_model = Column(String, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    created_by = Column(String, nullable=True)


class OrganizationModel(Base):
    __tablename__ = "organizations"
    __table_args__ = (
        Index(
            "uq_organizations_slug",
            "slug",
            unique=True,
            postgresql_where=text("slug IS NOT NULL"),
            sqlite_where=text("slug IS NOT NULL"),
        ),
    )

    organization_id = Column(String, primary_key=True, default=generate_org_id)
    organization_name = Column(String, nullable=False)
    slug = Column(String, nullable=True)
    webhook_callback_url = Column(UnicodeText)
    max_steps_per_run = Column(Integer, nullable=True)
    max_steps_per_workflow_run = Column(Integer, nullable=True)
    max_retries_per_step = Column(Integer, nullable=True)
    domain = Column(String, nullable=True, index=True)
    bw_organization_id = Column(String, nullable=True, default=None)
    bw_collection_ids = Column(JSON, nullable=True, default=None)
    artifact_url_expiry_seconds = Column(Integer, nullable=True)
    selfheal_screenshot_capture_enabled = Column(
        Boolean, default=False, nullable=False, server_default=sqlalchemy.false()
    )
    selfheal_artifact_retention_days = Column(Integer, nullable=True)
    default_llm_key = Column(String, nullable=True)
    default_secondary_llm_key = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class OrganizationAuthTokenModel(Base):
    __tablename__ = "organization_auth_tokens"
    __table_args__ = (
        Index(
            "uq_organization_auth_tokens_key_lookup_digest",
            "key_lookup_digest",
            unique=True,
            postgresql_where=text("valid AND key_lookup_digest IS NOT NULL"),
            sqlite_where=text("valid AND key_lookup_digest IS NOT NULL"),
        ),
        Index(
            "ix_organization_auth_tokens_key_lookup_digest",
            "key_lookup_digest",
            postgresql_where=text("key_lookup_digest IS NOT NULL"),
            sqlite_where=text("key_lookup_digest IS NOT NULL"),
        ),
    )

    id = Column(
        String,
        primary_key=True,
        index=True,
        default=generate_organization_auth_token_id,
    )

    organization_id = Column(String, ForeignKey("organizations.organization_id"), index=True, nullable=False)
    token_type = Column(String, nullable=False)
    token = Column(String, index=True, nullable=True)
    encrypted_token = Column(String, index=True, nullable=True)
    encrypted_method = Column(String, nullable=True)
    valid = Column(Boolean, nullable=False, default=True)
    expires_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)
    key_lookup_digest = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class OrganizationSMSConfigModel(Base):
    __tablename__ = "organization_sms_configs"
    __table_args__ = (
        Index(
            "uq_org_sms_configs_one_connected",
            "organization_id",
            unique=True,
            postgresql_where=text("mode = 'connected' AND deleted_at IS NULL"),
            sqlite_where=text("mode = 'connected' AND deleted_at IS NULL"),
        ),
        Index(
            "uq_org_sms_configs_one_managed",
            "organization_id",
            unique=True,
            postgresql_where=text("mode = 'managed' AND deleted_at IS NULL"),
            sqlite_where=text("mode = 'managed' AND deleted_at IS NULL"),
        ),
        UniqueConstraint(
            "sms_config_id",
            "organization_id",
            name="uq_organization_sms_configs_id_org",
        ),
    )

    sms_config_id = Column(String, primary_key=True, default=generate_sms_config_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False, index=True)
    mode = Column(String, nullable=False)
    encrypted_webhook_secret = Column(String, nullable=False)
    webhook_secret_encrypted_method = Column(String, nullable=False, default="aes", server_default="aes")
    encrypted_signing_token = Column(String, nullable=True)
    signing_token_encrypted_method = Column(String, nullable=True)
    daily_ingest_cap = Column(Integer, nullable=False, default=100, server_default="100")
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class OrganizationPhoneNumberModel(Base):
    __tablename__ = "organization_phone_numbers"
    __table_args__ = (
        ForeignKeyConstraint(
            ["sms_config_id", "organization_id"],
            [
                "organization_sms_configs.sms_config_id",
                "organization_sms_configs.organization_id",
            ],
            name="fk_organization_phone_numbers_sms_config_org",
        ),
        ForeignKeyConstraint(
            ["credential_id", "organization_id"],
            ["credentials.credential_id", "credentials.organization_id"],
            name="fk_organization_phone_numbers_credential_org",
        ),
        Index(
            "uq_org_phone_numbers_org_number",
            "organization_id",
            "phone_number",
            unique=True,
            postgresql_where=text(
                "status IN ('active', 'provisioning', 'quarantined', 'quarantining', 'releasing', 'surrendering', 'reversal_pending') AND deleted_at IS NULL"
            ),
            sqlite_where=text(
                "status IN ('active', 'provisioning', 'quarantined', 'quarantining', 'releasing', 'surrendering', 'reversal_pending') AND deleted_at IS NULL"
            ),
        ),
        Index(
            "uq_org_phone_numbers_stripe_subscription",
            "stripe_subscription_id",
            unique=True,
            postgresql_where=text("stripe_subscription_id IS NOT NULL AND deleted_at IS NULL"),
            sqlite_where=text("stripe_subscription_id IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    phone_number_id = Column(String, primary_key=True, default=generate_phone_number_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False, index=True)
    sms_config_id = Column(String, nullable=False, index=True)
    phone_number = Column(String, nullable=False)
    provider = Column(String, nullable=False, default="twilio", server_default="twilio")
    provider_number_sid = Column(String, nullable=True)
    previous_sms_url = Column(String, nullable=True)
    previous_sms_method = Column(String, nullable=True)
    previous_sms_application_sid = Column(String, nullable=True)
    credential_id = Column(String, nullable=True)
    provider_cost_cents = Column(Integer, nullable=True)
    price_cents = Column(Integer, nullable=True)
    status = Column(String, nullable=False, default="active", server_default="active")
    quarantined_until = Column(DateTime, nullable=True)
    stripe_subscription_id = Column(String, nullable=True)
    stripe_subscription_item_id = Column(String, nullable=True)
    stripe_payment_intent_id = Column(String, nullable=True)
    stripe_invoice_id = Column(String, nullable=True)
    stripe_refund_id = Column(String, nullable=True)
    stripe_credit_note_id = Column(String, nullable=True)
    purchase_generation = Column(String, nullable=True)
    current_period_start = Column(DateTime, nullable=True)
    current_period_end = Column(DateTime, nullable=True)
    provisioning_claimed_at = Column(DateTime, nullable=True)
    cancel_at = Column(DateTime, nullable=True)
    maintenance_checked_at = Column(DateTime, nullable=True)
    billing_exempt = Column(Boolean, nullable=False, default=False, server_default=sqlalchemy.false())
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class ArtifactModel(Base):
    __tablename__ = "artifacts"
    __table_args__ = (
        Index("org_task_step_index", "organization_id", "task_id", "step_id"),
        Index("artifacts_org_created_at_index", "organization_id", "created_at"),
        Index(
            "ix_artifacts_workflow_run_block_id_partial",
            "workflow_run_block_id",
            postgresql_where=text("workflow_run_block_id IS NOT NULL"),
        ),
        Index(
            "ix_artifacts_observer_thought_id_partial",
            "observer_thought_id",
            postgresql_where=text("observer_thought_id IS NOT NULL"),
        ),
        Index(
            "ix_artifacts_observer_cruise_id_partial",
            "observer_cruise_id",
            postgresql_where=text("observer_cruise_id IS NOT NULL"),
        ),
        Index(
            "ix_artifacts_run_id_partial",
            "run_id",
            postgresql_where=text("run_id IS NOT NULL"),
        ),
        Index(
            "ix_artifacts_browser_session_id_partial",
            "browser_session_id",
            postgresql_where=text("browser_session_id IS NOT NULL"),
        ),
    )

    artifact_id = Column(String, primary_key=True, default=generate_artifact_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"))
    workflow_run_id = Column(String, index=True)
    workflow_run_block_id = Column(String)
    observer_cruise_id = Column(String)
    observer_thought_id = Column(String)
    ai_suggestion_id = Column(String)
    task_id = Column(String)
    step_id = Column(String, index=True)
    artifact_type = Column(String)
    uri = Column(String)
    bundle_key = Column(String, nullable=True)
    run_id = Column(String, nullable=True)
    browser_session_id = Column(String, nullable=True)
    checksum = Column(String, nullable=True)
    file_size = Column(BigInteger, nullable=True)
    # The checksum of the content a configured download name was given to; it vouches for no other content.
    configured_name_sha256 = Column(String(64), nullable=True)
    download_filename = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class FolderModel(Base):
    __tablename__ = "folders"
    __table_args__ = (
        Index("folder_organization_id_idx", "organization_id"),
        Index("folder_organization_title_idx", "organization_id", "title"),
    )

    folder_id = Column(String, primary_key=True, default=generate_folder_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id", ondelete="CASCADE"), nullable=False)
    title = Column(String, nullable=False)
    description = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class WorkflowTagEventModel(Base):
    """Append-only event log for workflow tags.

    Every state change writes a new row. SET events carry value; DELETE
    events carry their own attribution (and a value only for standalone-label
    deletes, which are identified by value). A tag is a label (value, always
    present) with an optional group (key): grouped labels are identified by
    key, standalone labels by value. Two partial unique indexes keep exactly
    one active SET per (org, wpid, key) for grouped labels and per
    (org, wpid, value) for standalone labels. superseded_at means "no longer
    current but still historical fact"; deleted_at follows
    the same soft-delete convention as SoftDeleteMixin (via a manual column)
    and is separate.

    workflow_permanent_id is intentionally NOT a foreign key: WorkflowModel
    only has a unique constraint on (organization_id, workflow_permanent_id,
    version), so the column itself isn't a valid FK target. Mirrors
    WorkflowScheduleModel; integrity enforced at app level.
    """

    __tablename__ = "workflow_tag_events"
    # workflow_permanent_id has no single-column index: it's only ever queried alongside
    # organization_id, so the (organization_id, workflow_permanent_id, ...) composites below
    # cover it. Skipping the redundant index saves write throughput on this append-only table.
    __table_args__ = (
        Index("workflow_tag_events_org_wpid_set_at_idx", "organization_id", "workflow_permanent_id", "set_at"),
        Index(
            "workflow_tag_events_org_wpid_key_set_at_idx",
            "organization_id",
            "workflow_permanent_id",
            "key",
            "set_at",
        ),
        Index(
            "workflow_tag_events_org_key_value_active_idx",
            "organization_id",
            "key",
            "value",
            postgresql_include=["workflow_permanent_id"],
            postgresql_where=text("superseded_at IS NULL AND event_type = 'set'"),
        ),
        # Powers the value-only ("filter by label") term, which matches a value
        # across any/no group.
        Index(
            "workflow_tag_events_org_value_active_idx",
            "organization_id",
            "value",
            postgresql_include=["workflow_permanent_id"],
            postgresql_where=text("superseded_at IS NULL AND event_type = 'set'"),
        ),
        Index("workflow_tag_events_org_set_at_idx", "organization_id", "set_at"),
        # One active SET per group (key) on a workflow = one-label-per-group.
        Index(
            "workflow_tag_events_active_grouped_unique",
            "organization_id",
            "workflow_permanent_id",
            "key",
            unique=True,
            postgresql_where=text("superseded_at IS NULL AND event_type = 'set' AND key IS NOT NULL"),
            sqlite_where=text("superseded_at IS NULL AND event_type = 'set' AND key IS NOT NULL"),
        ),
        # A standalone label (no group) is identified by its value, so it gets
        # its own one-active-SET-per-value uniqueness.
        Index(
            "workflow_tag_events_active_label_unique",
            "organization_id",
            "workflow_permanent_id",
            "value",
            unique=True,
            postgresql_where=text("superseded_at IS NULL AND event_type = 'set' AND key IS NULL"),
            sqlite_where=text("superseded_at IS NULL AND event_type = 'set' AND key IS NULL"),
        ),
        CheckConstraint("event_type IN ('set', 'delete')", name="ck_workflow_tag_events_event_type"),
        CheckConstraint(
            "source IN ('manual', 'bulk_apply', 'backfill', 'inherited', 'import', 'system')",
            name="ck_workflow_tag_events_source",
        ),
        CheckConstraint(
            "caller_type IS NULL OR caller_type IN ('user', 'api_key', 'system')",
            name="ck_workflow_tag_events_caller_type",
        ),
        # SET rows require a value; DELETE rows carry a value (standalone-label
        # delete) or null (grouped delete, identified by key).
        CheckConstraint("event_type != 'set' OR value IS NOT NULL", name="ck_workflow_tag_events_set_has_value"),
    )

    tag_event_id = Column(String, primary_key=True, default=generate_tag_event_id)
    workflow_permanent_id = Column(String, nullable=False)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    # Nullable: null = standalone label (group-less); non-null = grouped label.
    key = Column(String, nullable=True)
    value = Column(String, nullable=True)
    event_type = Column(String, nullable=False)
    set_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    set_by = Column(String, nullable=False)
    source = Column(String, nullable=False)
    caller_type = Column(String, nullable=True)
    superseded_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class WorkflowRunTagEventModel(Base):
    __tablename__ = "workflow_run_tag_events"
    __table_args__ = (
        Index("workflow_run_tag_events_org_wr_set_at_idx", "organization_id", "workflow_run_id", "set_at"),
        Index(
            "workflow_run_tag_events_org_key_value_active_idx",
            "organization_id",
            "key",
            "value",
            postgresql_include=["workflow_run_id"],
            postgresql_where=text("superseded_at IS NULL AND event_type = 'set'"),
        ),
        Index(
            "workflow_run_tag_events_org_value_active_idx",
            "organization_id",
            "value",
            postgresql_include=["workflow_run_id"],
            postgresql_where=text("superseded_at IS NULL AND event_type = 'set'"),
        ),
        Index("workflow_run_tag_events_org_set_at_idx", "organization_id", "set_at"),
        Index(
            "workflow_run_tag_events_active_grouped_unique",
            "organization_id",
            "workflow_run_id",
            "key",
            unique=True,
            postgresql_where=text("superseded_at IS NULL AND event_type = 'set' AND key IS NOT NULL"),
            sqlite_where=text("superseded_at IS NULL AND event_type = 'set' AND key IS NOT NULL"),
        ),
        Index(
            "workflow_run_tag_events_active_label_unique",
            "organization_id",
            "workflow_run_id",
            "value",
            unique=True,
            postgresql_where=text("superseded_at IS NULL AND event_type = 'set' AND key IS NULL"),
            sqlite_where=text("superseded_at IS NULL AND event_type = 'set' AND key IS NULL"),
        ),
        CheckConstraint("event_type IN ('set', 'delete')", name="ck_workflow_run_tag_events_event_type"),
        CheckConstraint(
            "source IN ('manual', 'bulk_apply', 'backfill', 'inherited', 'import', 'system')",
            name="ck_workflow_run_tag_events_source",
        ),
        CheckConstraint(
            "caller_type IS NULL OR caller_type IN ('user', 'api_key', 'system')",
            name="ck_workflow_run_tag_events_caller_type",
        ),
        CheckConstraint("event_type != 'set' OR value IS NOT NULL", name="ck_workflow_run_tag_events_set_has_value"),
    )

    tag_event_id = Column(String, primary_key=True, default=generate_run_tag_event_id)
    workflow_run_id = Column(String, ForeignKey("workflow_runs.workflow_run_id"), nullable=False)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    key = Column(String, nullable=True)
    value = Column(String, nullable=True)
    event_type = Column(String, nullable=False)
    set_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    set_by = Column(String, nullable=False)
    source = Column(String, nullable=False)
    caller_type = Column(String, nullable=True)
    superseded_at = Column(DateTime, nullable=True)
    inherited_from_tag_event_id = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class TagKeyModel(Base):
    """Org-scoped registry of tag keys and their descriptions. Auto-registered
    on first use; partial UNIQUE on (org, key) WHERE deleted_at IS NULL races
    concurrent first-use writers — the losing writer surfaces IntegrityError to the caller."""

    __tablename__ = "tag_keys"
    __table_args__ = (
        Index(
            "ix_tag_keys_org_key_active",
            "organization_id",
            "key",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
    )

    tag_key_id = Column(String, primary_key=True, default=generate_tag_key_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    key = Column(String, nullable=False)
    description = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class TagValueModel(Base):
    """Org-scoped registry of the color for each grouped tag ``(key, value)``, auto-registered
    on first SET (random palette unless supplied). Partial-UNIQUE on (org, key, value)
    WHERE deleted_at IS NULL mirrors TagKeyModel; standalone labels (no key) are not colored."""

    __tablename__ = "tag_values"
    __table_args__ = (
        Index(
            "ix_tag_values_org_key_value_active",
            "organization_id",
            "key",
            "value",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
    )

    tag_value_id = Column(String, primary_key=True, default=generate_tag_value_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    key = Column(String, nullable=False)
    value = Column(String, nullable=False)
    color = Column(String, nullable=False)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


# TODO: ~22 other models with manual deleted_at columns could inherit SoftDeleteMixin.
# WorkflowModel is the proof of concept; remaining models will be migrated in a follow-up PR.
class WorkflowModel(SoftDeleteMixin, Base):
    __tablename__ = "workflows"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "workflow_permanent_id",
            "version",
            name="uc_org_permanent_id_version",
        ),
        Index("permanent_id_version_idx", "workflow_permanent_id", "version"),
        Index("organization_id_title_idx", "organization_id", "title"),
        Index("workflow_oid_status_idx", "organization_id", "status"),
        Index("workflow_folder_id_idx", "folder_id"),
    )

    workflow_id = Column(String, primary_key=True, default=generate_workflow_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"))
    title = Column(String, nullable=False)
    description = Column(String, nullable=True)
    workflow_definition = Column(JSON, nullable=False)
    proxy_location = Column(String)
    webhook_callback_url = Column(String)
    max_screenshot_scrolling_times = Column(Integer, nullable=True)
    max_elapsed_time_minutes = Column(Integer, nullable=True)
    extra_http_headers = Column(JSON, nullable=True)
    cdp_connect_headers = Column(JSON, nullable=True)
    totp_verification_url = Column(String)
    totp_identifier = Column(String)
    persist_browser_session = Column(Boolean, default=False, nullable=False)
    reuse_browser_session = Column(Boolean, default=False, nullable=False, server_default=sqlalchemy.false())
    mask_secrets = Column(Boolean, default=False, nullable=False, server_default=sqlalchemy.false())
    pin_saved_session_ip = Column(Boolean, default=False, nullable=False, server_default=sqlalchemy.false())
    browser_profile_id = Column(String, nullable=True)
    browser_profile_key = Column(String, nullable=True)
    model = Column(JSON, nullable=True)
    status = Column(String, nullable=False, default="published")
    generate_script = Column(Boolean, default=False, nullable=False)
    run_with = Column(String, nullable=True)  # 'agent' or 'code'
    browser_type = Column(String, nullable=True)  # BrowserType value; None means system default
    ai_fallback = Column(Boolean, default=True, nullable=False, server_default=sqlalchemy.true())
    cache_key = Column(String, nullable=True)
    adaptive_caching = Column(Boolean, default=False, nullable=False, server_default=sqlalchemy.false())
    enable_self_healing = Column(Boolean, default=False, nullable=False, server_default=sqlalchemy.false())
    code_version = Column(Integer, nullable=True, server_default=sqlalchemy.text("2"))
    generate_script_on_terminal = Column(Boolean, default=False, nullable=False, server_default=sqlalchemy.false())
    run_sequentially = Column(Boolean, nullable=True)
    sequential_key = Column(String, nullable=True)
    folder_id = Column(String, ForeignKey("folders.folder_id", ondelete="SET NULL"), nullable=True)
    import_error = Column(String, nullable=True)  # Error message if import failed
    created_by = Column(String, nullable=True)
    edited_by = Column(String, nullable=True)
    # The person a Copilot save was made for; run start holds them accountable for the version's Trigger targets.
    edited_for = Column(String, nullable=True)
    build_source = Column(String, nullable=True)  # WorkflowBuildSource
    # Key actor or verified interactive save marker; null means save provenance is unknown.
    requested_by = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    workflow_permanent_id = Column(String, nullable=False, default=generate_workflow_permanent_id, index=True)
    version = Column(Integer, default=1, nullable=False)
    is_saved_task = Column(Boolean, default=False, nullable=False)


class BrowserRecordingModel(SoftDeleteMixin, Base):
    __tablename__ = "browser_recordings"
    __table_args__ = (
        Index(
            "uq_browser_recordings_org_attempt_active",
            "organization_id",
            "recording_attempt_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
        UniqueConstraint("workflow_id", name="uc_browser_recordings_workflow_id"),
        Index("ix_browser_recordings_org_wpid", "organization_id", "workflow_permanent_id"),
    )

    recording_id = Column(String, primary_key=True, default=generate_browser_recording_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    recording_attempt_id = Column(String, nullable=False)
    browser_session_id = Column(String, nullable=False)
    workflow_permanent_id = Column(String, nullable=False)
    workflow_id = Column(String, ForeignKey("workflows.workflow_id", ondelete="CASCADE"), nullable=True)
    evidence = Column(JSON, nullable=False)
    recording_metadata = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


# TODO: Apply SoftDeleteMixin to WorkflowScheduleModel (requires migration + query audit)
class WorkflowScheduleModel(Base):
    __tablename__ = "workflow_schedules"
    __table_args__ = (
        Index(
            "idx_workflow_schedules_org_workflow",
            "organization_id",
            "workflow_permanent_id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("idx_workflow_schedules_org_enabled", "organization_id", "enabled"),
        CheckConstraint(
            "(CASE WHEN cron_expression IS NULL THEN 0 ELSE 1 END + CASE WHEN interval_seconds IS NULL THEN 0 ELSE 1 END "
            "+ CASE WHEN run_at IS NULL THEN 0 ELSE 1 END) = 1 "
            "AND (interval_seconds IS NULL) = (first_fire_at IS NULL) "
            "AND (run_at IS NULL) = (dispatch_status IS NULL)",
            name="ck_workflow_schedules_one_cadence",
        ),
    )

    workflow_schedule_id = Column(String, primary_key=True, default=generate_workflow_schedule_id)
    organization_id = Column(String, nullable=False)
    workflow_permanent_id = Column(String, nullable=False, index=True)
    cron_expression = Column(String, nullable=True)
    interval_seconds = Column(Integer, nullable=True)
    first_fire_at = Column(DateTime, nullable=True)
    run_at = Column(DateTime, nullable=True)
    dispatch_status = Column(String, nullable=True)
    workflow_run_id = Column(String, nullable=True)
    timezone = Column(String, nullable=False)
    enabled = Column(Boolean, nullable=False, default=True, server_default=sqlalchemy.true())
    parameters = Column(JSON, nullable=True)
    backend_schedule_id = Column("temporal_schedule_id", String, nullable=True)
    name = Column(String, nullable=True)
    description = Column(String, nullable=True)
    created_by = Column(String, nullable=True)
    requested_by = Column(String, nullable=True)
    desktop_machine_id = Column(String, nullable=True)
    pause_on_credits_exhausted = Column(Boolean, nullable=False, default=False, server_default=sqlalchemy.false())

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class WorkflowRunGroupModel(Base):
    __tablename__ = "workflow_run_groups"
    __table_args__ = (
        UniqueConstraint("organization_id", "submission_key", name="uq_workflow_run_groups_org_submission_key"),
        Index(
            "idx_workflow_run_groups_unfinished_modified_at",
            "modified_at",
            postgresql_where=text("status IN ('active', 'cancel_requested')"),
        ),
        Index(
            "idx_workflow_run_groups_paused_modified_at",
            "modified_at",
            postgresql_where=text("status = 'paused'"),
        ),
    )

    workflow_run_group_id = Column(String, primary_key=True, default=generate_workflow_run_group_id)
    organization_id = Column(String, nullable=False)
    workflow_permanent_id = Column(String, nullable=False)
    requested_version = Column(Integer, nullable=True)
    workflow_id = Column(String, nullable=False)
    submission_key = Column(String, nullable=False)
    input_fingerprint = Column(String, nullable=False)
    status = Column(String, nullable=False, default="active")
    created_by = Column(String, nullable=True)
    requested_by = Column(String, nullable=True)
    max_concurrency = Column(Integer, nullable=True, server_default="1")
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    finished_at = Column(DateTime, nullable=True)


class WorkflowRunGroupItemModel(Base):
    __tablename__ = "workflow_run_group_items"
    __table_args__ = (
        UniqueConstraint("workflow_run_group_id", "item_key", name="uq_workflow_run_group_items_group_item_key"),
        UniqueConstraint("workflow_run_id", name="uq_workflow_run_group_items_workflow_run_id"),
        Index("ix_workflow_run_group_items_item_key_created_at", "item_key", "created_at"),
    )

    workflow_run_group_id = Column(String, primary_key=True)
    position = Column(Integer, primary_key=True)
    item_key = Column(String, nullable=False)
    parameters = Column(JSON, nullable=False)
    workflow_run_id = Column(String, nullable=False)
    state = Column(String, nullable=False, default="pending")
    dispatch_token = Column(String, nullable=True)
    claimed_at = Column(DateTime, nullable=True)
    dispatch_attempts = Column(Integer, nullable=False, default=0)
    failure_reason = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class WorkflowRunGroupProgressSubscriptionModel(Base):
    __tablename__ = "workflow_run_group_progress_subscriptions"

    organization_id = Column(String, primary_key=True)
    consumer_key = Column(String, primary_key=True)
    workflow_run_group_id = Column(
        String, ForeignKey("workflow_run_groups.workflow_run_group_id", ondelete="CASCADE"), primary_key=True
    )
    arm_id = Column(String, nullable=False)
    initiated_by_user_id = Column(String, nullable=True)
    initiated_by_api_key_id = Column(String, nullable=True)
    target_final_count = Column(Integer, nullable=True)
    claim_token = Column(String, nullable=True)
    claim_expires_at = Column(DateTime, nullable=True)
    failure_count = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class WorkflowTemplateModel(Base):
    """
    Tracks which workflows are marked as templates.
    Keyed by workflow_permanent_id (not versioned workflow_id) because
    template status is a property of the workflow identity, not a version.
    """

    __tablename__ = "workflow_templates"

    workflow_template_id = Column(String, primary_key=True, default=generate_workflow_template_id)
    workflow_permanent_id = Column(String, nullable=False, index=True)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class WorkflowRunModel(Base):
    __tablename__ = "workflow_runs"
    __table_args__ = (
        Index("idx_workflow_runs_org_created", "organization_id", "created_at"),
        Index("idx_workflow_runs_wpid_created", "workflow_permanent_id", "created_at"),
        Index(
            "ix_workflow_runs_nonterminal_status",
            "status",
            "modified_at",
            "created_at",
            postgresql_where=text("status IN ('created', 'queued', 'running', 'paused')"),
        ),
        Index(
            "ix_workflow_runs_sequential_key_lookup",
            "workflow_permanent_id",
            "sequential_key",
            "queued_at",
            postgresql_where=text("status IN ('queued', 'running', 'paused') AND browser_session_id IS NULL"),
        ),
        Index(
            "ix_workflow_runs_sequential_credential_gate",
            "organization_id",
            "sequential_credential_id",
            "queued_at",
            postgresql_where=text("sequential_credential_id IS NOT NULL AND status IN ('queued', 'running', 'paused')"),
        ),
        Index(
            "ix_workflow_runs_serialized_ticket",
            "organization_id",
            text("queued_at DESC"),
            postgresql_where=text("status IN ('queued', 'running', 'paused')"),
        ),
        Index(
            "ix_workflow_runs_job_recipe_listing",
            "organization_id",
            text("created_at DESC"),
            text("workflow_run_id DESC"),
            postgresql_where=text("trigger_type IN ('job_recipe_apply', 'job_recipe_extract')"),
        ),
        Index(
            "ix_workflow_runs_retried_from_workflow_run_id",
            "retried_from_workflow_run_id",
            unique=True,
            postgresql_where=text("retried_from_workflow_run_id IS NOT NULL"),
            sqlite_where=text("retried_from_workflow_run_id IS NOT NULL"),
        ),
    )

    workflow_run_id = Column(String, primary_key=True, default=generate_workflow_run_id)
    workflow_id = Column(String, nullable=False)
    workflow_permanent_id = Column(String, nullable=False, index=True)
    # workfow runs with parent_workflow_run_id are nested workflow runs which won't show up in the workflow run history
    parent_workflow_run_id = Column(String, nullable=True, index=True)
    organization_id = Column(String, nullable=False, index=True)
    browser_session_id = Column(String, nullable=True, index=True)
    browser_profile_id = Column(String, nullable=True, index=True)
    browser_seed_source = Column(String, nullable=True)
    browser_sink_profile_id = Column(String, nullable=True)
    start_fresh_browser = Column(Boolean, nullable=True)
    reuse_browser_session = Column(Boolean, nullable=True)
    reuse_bound_key = Column(String, nullable=True)
    workflow_definition_sha256 = Column(String, nullable=True)
    status = Column(String, nullable=False)
    failure_reason = Column(String)
    proxy_location = Column(String)
    webhook_callback_url = Column(String)
    webhook_failure_reason = Column(String, nullable=True)
    webhook_delivery_status = Column(String, nullable=True)
    webhook_delivery_finalized_at = Column(DateTime, nullable=True)
    totp_verification_url = Column(String)
    totp_identifier = Column(String)
    otp_request_id = Column(String, nullable=True)
    max_screenshot_scrolling_times = Column(Integer, nullable=True)
    max_elapsed_time_minutes = Column(Integer, nullable=True)
    browser_runtime = Column(String, nullable=True)
    extra_http_headers = Column(JSON, nullable=True)
    cdp_connect_headers = Column(JSON, nullable=True)
    browser_address = Column(String, nullable=True, index=True)
    script_run = Column(JSON, nullable=True)
    job_id = Column(String, nullable=True, index=True)
    setup_completed = Column(Boolean, nullable=False, default=True, server_default=sqlalchemy.true())
    task_queue = Column(String, nullable=True)
    target_cluster = Column(String, nullable=True)
    depends_on_workflow_run_id = Column(String, nullable=True, index=True)
    sequential_key = Column(String, nullable=True)
    sequential_credential_id = Column(String, nullable=True)
    run_with = Column(String, nullable=True)  # 'agent' or 'code'
    browser_type = Column(String, nullable=True)  # BrowserType value; None means system default
    browser_settings = Column(JSON, nullable=True)
    browser_settings_receipt = Column(JSON, nullable=True)
    debug_session_id: Column = Column(String, nullable=True)
    trigger_type = Column(String, nullable=True)
    workflow_schedule_id = Column(String, nullable=True, index=True)
    retried_from_workflow_run_id = Column(String, nullable=True)
    fallback_attempt = Column(Integer, nullable=True)
    ai_fallback = Column(Boolean, nullable=True)
    code_gen = Column(Boolean, nullable=True)
    waiting_for_verification_code = Column(Boolean, nullable=False, default=False, server_default=sqlalchemy.false())
    verification_code_identifier = Column(String, nullable=True)
    verification_code_polling_started_at = Column(DateTime, nullable=True)
    failure_category = Column(JSON, nullable=True)
    # Internal-only infra-failure attribution document (SKY-16588). Bounded codes only,
    # written on the first non-success terminal write; never exposed to customers. NULL
    # means pre-classifier / not evaluated; an explicit "unattributed" component means the
    # classifier ran and abstained. none_as_null=True so clearing it (ORM `= None` or Core
    # `.values(...=None)`) stores SQL NULL, not the JSON token `null`: reopen/reset/timeout
    # clears must be SQL NULL for the COALESCE repair and the completed-run NULL invariant to
    # hold at the SQL level and for downstream replication, not just when deserialized back to
    # Python None.
    failure_attribution = Column(JSON(none_as_null=True), nullable=True)
    # When True, this run was spawned by a WorkflowTriggerBlock whose
    # ignore_workflow_system_prompt flag was set, and the child must not
    # inherit the parent chain's workflow_system_prompt. Set at spawn time so
    # async (Temporal-dispatched) child runs can honor the flag even though
    # they start in a separate worker without in-process context.
    ignore_inherited_workflow_system_prompt = Column(
        Boolean, nullable=False, default=False, server_default=sqlalchemy.false()
    )
    # The secure-CodeBlock verdict resolved when this run was routed. The routing decision it
    # feeds (which cluster the run lands on) is made once, at publication, but the gates that
    # consume it run later in a different process; re-resolving the rollout flag there lets a
    # mid-run flag edit strand the run on a cluster with no runner. NULL means the run predates
    # the pin, and the gates resolve the flag as before.
    secure_runner_pinned = Column(Boolean, nullable=True)
    ember_session_id = Column("copilot_session_id", String, nullable=True)
    created_by = Column(String, nullable=True)
    # The actor that authorized the start when it is not created_by: the person Copilot started the run for, or the
    # org's synthetic user for an API key. Run start and its Trigger children are judged as them.
    requested_by = Column(String, nullable=True)

    # Internal Apply admission decision; NULL retains legacy pricing lookup behavior.
    billing_exempt_at_admission = Column(Boolean, nullable=True)
    credits_used = Column(Integer, nullable=True, default=0, server_default="0")
    cached_credits_used = Column(Integer, nullable=True, default=0, server_default="0")
    topup_credits_used = Column(Integer, nullable=True, default=0, server_default="0")

    queued_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
        index=True,
    )


class WorkflowRunAttemptModel(Base):
    __tablename__ = "workflow_run_attempts"
    __table_args__ = (
        Index("ix_workflow_run_attempts_organization_created_at", "organization_id", "created_at"),
        Index(
            "ix_workflow_run_attempts_profile_run_lookup",
            "browser_profile_id",
            "workflow_run_id",
            postgresql_where=text("browser_profile_id IS NOT NULL"),
        ),
        # Folder access resolves a browser session to the runs whose attempts pinned it.
        Index(
            "ix_workflow_run_attempts_pinned_session_run_lookup",
            "pinned_browser_session_id",
            "workflow_run_id",
            postgresql_where=text("pinned_browser_session_id IS NOT NULL"),
        ),
        Index(
            "ix_workflow_run_attempts_pending_retries",
            "next_attempt_at",
            "workflow_run_id",
            "attempt_number",
            postgresql_where=text(
                "retry_decision = 'retry' AND next_attempt_prepared_at IS NULL AND next_attempt_at IS NOT NULL"
            ),
        ),
        Index(
            "ix_workflow_run_attempts_terminal_releases",
            "side_effects_released_at",
            postgresql_where=text("retry_decision IN ('final', 'revoked', 'abandoned') AND webhook_sent_at IS NULL"),
        ),
        Index(
            "ix_workflow_run_attempts_prepared_not_started",
            "modified_at",
            postgresql_where=text("retry_decision IS NULL AND status = 'queued' AND started_at IS NULL"),
        ),
    )

    workflow_run_id = Column(String, primary_key=True)
    attempt_number = Column(Integer, primary_key=True)
    organization_id = Column(String, nullable=False)
    status = Column(String, nullable=False)
    failure_reason = Column(Text, nullable=True)
    failure_category = Column(JSON, nullable=True)
    error_codes = Column(JSON, nullable=True)
    retry_decision = Column(String, nullable=True)
    decision_reason = Column(String, nullable=True)
    next_attempt_at = Column(DateTime, nullable=True)
    next_attempt_prepared_at = Column(DateTime, nullable=True)
    webhook_sent_at = Column(DateTime, nullable=True)
    interim_webhook_sent_at = Column(DateTime, nullable=True)
    side_effects_released_at = Column(DateTime, nullable=True)
    interim_side_effects_progress = Column(JSON, nullable=True)
    final_side_effects_progress = Column(JSON, nullable=True)
    pinned_browser_session_id = Column(String, nullable=True)
    browser_profile_id = Column(String, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=naive_utc_now, nullable=False)
    modified_at = Column(
        DateTime,
        default=naive_utc_now,
        onupdate=naive_utc_now,
        nullable=False,
    )


class WorkflowParameterModel(Base):
    __tablename__ = "workflow_parameters"

    workflow_parameter_id = Column(String, primary_key=True, default=generate_workflow_parameter_id)
    workflow_parameter_type = Column(String, nullable=False)
    key = Column(String, nullable=False)
    description = Column(String, nullable=True)
    workflow_id = Column(String, index=True, nullable=False)
    default_value = Column(String, nullable=True)
    sensitivity = Column(String, nullable=False, default="permissive", server_default="permissive")
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class OutputParameterModel(Base):
    __tablename__ = "output_parameters"

    output_parameter_id = Column(String, primary_key=True, default=generate_output_parameter_id)
    key = Column(String, nullable=False)
    description = Column(String, nullable=True)
    workflow_id = Column(String, index=True, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class AWSSecretParameterModel(Base):
    __tablename__ = "aws_secret_parameters"

    aws_secret_parameter_id = Column(String, primary_key=True, default=generate_aws_secret_parameter_id)
    workflow_id = Column(String, index=True, nullable=False)
    key = Column(String, nullable=False)
    description = Column(String, nullable=True)
    aws_key = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class BitwardenLoginCredentialParameterModel(Base):
    __tablename__ = "bitwarden_login_credential_parameters"

    bitwarden_login_credential_parameter_id = Column(
        String,
        primary_key=True,
        index=True,
        default=generate_bitwarden_login_credential_parameter_id,
    )
    workflow_id = Column(String, index=True, nullable=False)
    key = Column(String, nullable=False)
    description = Column(String, nullable=True)
    bitwarden_client_id_aws_secret_key = Column(String, nullable=False)
    bitwarden_client_secret_aws_secret_key = Column(String, nullable=False)
    bitwarden_master_password_aws_secret_key = Column(String, nullable=False)
    bitwarden_collection_id = Column(String, nullable=True, default=None)
    bitwarden_item_id = Column(String, nullable=True, default=None)
    url_parameter_key = Column(String, nullable=True, default=None)
    totp_identifier = Column(String, nullable=True, default=None)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class BitwardenSensitiveInformationParameterModel(Base):
    __tablename__ = "bitwarden_sensitive_information_parameters"

    bitwarden_sensitive_information_parameter_id = Column(
        String,
        primary_key=True,
        index=True,
        default=generate_bitwarden_sensitive_information_parameter_id,
    )
    workflow_id = Column(String, index=True, nullable=False)
    key = Column(String, nullable=False)
    description = Column(String, nullable=True)
    bitwarden_client_id_aws_secret_key = Column(String, nullable=False)
    bitwarden_client_secret_aws_secret_key = Column(String, nullable=False)
    bitwarden_master_password_aws_secret_key = Column(String, nullable=False)
    bitwarden_collection_id = Column(String, nullable=False)
    bitwarden_identity_key = Column(String, nullable=False)
    # This is a list of fields to extract from the Bitwarden Identity.
    bitwarden_identity_fields = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class BitwardenCreditCardDataParameterModel(Base):
    __tablename__ = "bitwarden_credit_card_data_parameters"

    bitwarden_credit_card_data_parameter_id = Column(
        String,
        primary_key=True,
        index=True,
        default=generate_bitwarden_credit_card_data_parameter_id,
    )
    workflow_id = Column(String, index=True, nullable=False)
    key = Column(String, nullable=False)
    description = Column(String, nullable=True)
    bitwarden_client_id_aws_secret_key = Column(String, nullable=False)
    bitwarden_client_secret_aws_secret_key = Column(String, nullable=False)
    bitwarden_master_password_aws_secret_key = Column(String, nullable=False)
    bitwarden_collection_id = Column(String, nullable=False)
    bitwarden_item_id = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    deleted_at = Column(DateTime, nullable=True)


class CredentialParameterModel(Base):
    __tablename__ = "credential_parameters"
    __table_args__ = (Index("ix_credential_parameters_credential_workflow_lookup", "credential_id", "workflow_id"),)

    credential_parameter_id = Column(String, primary_key=True, default=generate_credential_parameter_id)
    workflow_id = Column(String, index=True, nullable=False)
    key = Column(String, nullable=False)
    description = Column(String, nullable=True)

    credential_id = Column(String, nullable=False)
    credential_ids = Column(JSON, nullable=True)
    selection_strategy = Column(String, nullable=True)
    fallback_credential_ids = Column(JSON, nullable=True)
    fallback_trigger = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    deleted_at = Column(DateTime, nullable=True)


class WorkflowRunLoginCredentialModel(Base):
    __tablename__ = "workflow_run_login_credentials"
    __table_args__ = (Index("ix_wr_login_credentials_lookup", "organization_id", "credential_id", "workflow_run_id"),)

    workflow_run_id = Column(String, ForeignKey("workflow_runs.workflow_run_id", ondelete="CASCADE"), primary_key=True)
    organization_id = Column(String, primary_key=True)
    credential_id = Column(String, primary_key=True)


class WorkflowRunCredentialSelectionModel(Base):
    __tablename__ = "workflow_run_credential_selections"
    __table_args__ = (
        UniqueConstraint("workflow_run_id", "parameter_key", name="uq_wrcs_workflow_run_parameter_key"),
        Index("ix_wrcs_credential_run_lookup", "credential_id", "workflow_run_id"),
        Index(
            "idx_wrcs_lru_lookup",
            "organization_id",
            "workflow_permanent_id",
            "parameter_key",
            "credential_id",
            "created_at",
        ),
    )

    selection_id = Column(String, primary_key=True, default=generate_workflow_run_credential_selection_id)
    organization_id = Column(String, nullable=False)
    workflow_run_id = Column(String, nullable=False)
    workflow_permanent_id = Column(String, nullable=False)
    parameter_key = Column(String, nullable=False)
    credential_id = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class OnePasswordCredentialParameterModel(Base):
    __tablename__ = "onepassword_credential_parameters"

    onepassword_credential_parameter_id = Column(
        String, primary_key=True, default=generate_onepassword_credential_parameter_id
    )
    workflow_id = Column(String, index=True, nullable=False)
    key = Column(String, nullable=False)
    description = Column(String, nullable=True)
    vault_id = Column(String, nullable=False)
    item_id = Column(String, nullable=False)
    totp_identifier = Column(String, nullable=True, default=None)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class AzureVaultCredentialParameterModel(Base):
    __tablename__ = "azure_vault_credential_parameters"

    azure_vault_credential_parameter_id = Column(
        String, primary_key=True, default=generate_azure_vault_credential_parameter_id
    )
    workflow_id = Column(String, index=True, nullable=False)
    key = Column(String, nullable=False)
    description = Column(String, nullable=True)
    vault_name = Column(String, nullable=False)
    username_key = Column(String, nullable=False)
    password_key = Column(String, nullable=False)
    totp_secret_key = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class WorkflowRunParameterModel(Base):
    __tablename__ = "workflow_run_parameters"

    workflow_run_id = Column(
        String,
        primary_key=True,
        index=True,
    )
    workflow_parameter_id = Column(
        String,
        primary_key=True,
        index=True,
    )
    # Can be bool | int | float | str | dict | list depending on the workflow parameter type
    value = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class WorkflowRunOutputParameterModel(Base):
    __tablename__ = "workflow_run_output_parameters"

    workflow_run_id = Column(
        String,
        primary_key=True,
        index=True,
    )
    output_parameter_id = Column(
        String,
        primary_key=True,
        index=True,
    )
    value = Column(JSON, nullable=False)
    # SQL NULL marks an absent cache so COALESCE falls through to the authoritative value.
    capped_value = deferred(Column(JSON(none_as_null=True), nullable=True))
    capped_extracted_information = deferred(Column(JSON(none_as_null=True), nullable=True))
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class TaskGenerationModel(Base):
    """
    Generate a task based on the prompt (natural language description of the task) from the user
    """

    __tablename__ = "task_generations"

    task_generation_id = Column(String, primary_key=True, default=generate_task_generation_id)
    organization_id = Column(String, nullable=False)
    user_prompt = Column(String, nullable=False)
    user_prompt_hash = Column(String, index=True)
    url = Column(String)
    navigation_goal = Column(String)
    navigation_payload = Column(JSON)
    data_extraction_goal = Column(String)
    extracted_information_schema = Column(JSON)
    suggested_title = Column(String)  # task title suggested by the language model

    llm = Column(String)  # language model to use
    llm_prompt = Column(String)  # The prompt sent to the language model
    llm_response = Column(String)  # The response from the language model

    source_task_generation_id = Column(String, index=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)


class AISuggestionModel(Base):
    __tablename__ = "ai_suggestions"

    ai_suggestion_id = Column(String, primary_key=True, default=generate_ai_suggestion_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"))
    ai_suggestion_type = Column(String)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)


class _StrictOTPCodeIndexKey(FunctionElement):
    inherit_cache = True
    name = "strict_otp_code_index_key"


@compiles(_StrictOTPCodeIndexKey, "postgresql")
def _compile_strict_otp_code_index_key_postgresql(element: FunctionElement, compiler: object, **kw: object) -> str:
    code = next(iter(element.clauses))
    return f"skyvern_sha256_text_utf8({compiler.process(code, **kw)})"  # type: ignore[attr-defined]


@compiles(_StrictOTPCodeIndexKey)
def _compile_strict_otp_code_index_key_default(element: FunctionElement, compiler: object, **kw: object) -> str:
    return compiler.process(next(iter(element.clauses)), **kw)  # type: ignore[attr-defined,no-any-return]


class TOTPCodeModel(Base):
    __tablename__ = "totp_codes"
    __table_args__ = (
        Index("ix_totp_codes_org_created_at", "organization_id", "created_at"),
        Index("ix_totp_codes_otp_type", "organization_id", "otp_type"),
        Index(
            "ix_totp_codes_strict_claim",
            "organization_id",
            "otp_request_id",
            "totp_identifier",
            "created_at",
            postgresql_where=text("otp_request_id IS NOT NULL AND claimed_at IS NULL"),
            sqlite_where=text("otp_request_id IS NOT NULL AND claimed_at IS NULL"),
        ),
        Index(
            "uq_totp_codes_strict_code",
            "organization_id",
            "otp_request_id",
            "totp_identifier",
            _StrictOTPCodeIndexKey(sqlalchemy.column("code")),
            unique=True,
            postgresql_where=text("otp_request_id IS NOT NULL AND code IS NOT NULL"),
            sqlite_where=text("otp_request_id IS NOT NULL AND code IS NOT NULL"),
        ),
        Index(
            "uq_totp_codes_strict_webhook_code",
            "organization_id",
            "otp_request_id",
            _StrictOTPCodeIndexKey(sqlalchemy.column("code")),
            unique=True,
            postgresql_where=text(
                "otp_request_id IS NOT NULL AND totp_identifier IS NULL "
                "AND source = 'verification_url' AND code IS NOT NULL"
            ),
            sqlite_where=text(
                "otp_request_id IS NOT NULL AND totp_identifier IS NULL "
                "AND source = 'verification_url' AND code IS NOT NULL"
            ),
        ),
        Index(
            "uq_totp_codes_strict_code_digest",
            "organization_id",
            "otp_request_id",
            "totp_identifier",
            "code_digest",
            unique=True,
            postgresql_where=text("otp_request_id IS NOT NULL AND code_digest IS NOT NULL"),
            sqlite_where=text("otp_request_id IS NOT NULL AND code_digest IS NOT NULL"),
        ),
        Index(
            "uq_totp_codes_strict_webhook_code_digest",
            "organization_id",
            "otp_request_id",
            "code_digest",
            unique=True,
            postgresql_where=text(
                "otp_request_id IS NOT NULL AND totp_identifier IS NULL "
                "AND source = 'verification_url' AND code_digest IS NOT NULL"
            ),
            sqlite_where=text(
                "otp_request_id IS NOT NULL AND totp_identifier IS NULL "
                "AND source = 'verification_url' AND code_digest IS NOT NULL"
            ),
        ),
        Index(
            "uq_totp_codes_org_external_message_id",
            "organization_id",
            "external_message_id",
            unique=True,
            postgresql_where=text("external_message_id IS NOT NULL"),
            sqlite_where=text("external_message_id IS NOT NULL"),
        ),
    )

    totp_code_id = Column(String, primary_key=True, default=generate_totp_code_id)
    # External pushed deliveries always carry an identifier. Strict verification-URL
    # responses use the explicit request marker as their source scope and therefore do
    # not fabricate an email/phone identifier.
    totp_identifier = Column(String, nullable=True, index=True)
    organization_id = Column(String, ForeignKey("organizations.organization_id"))
    task_id = Column(String, ForeignKey("tasks.task_id"))
    workflow_id = Column(String, ForeignKey("workflows.workflow_id"))
    workflow_run_id = Column(String, ForeignKey("workflow_runs.workflow_run_id"))
    otp_request_id = Column(String, nullable=True)
    claimed_by_task_id = Column(String, nullable=True)
    claimed_by_workflow_run_id = Column(String, nullable=True)
    claimed_at = Column(DateTime, nullable=True)
    rejected_at = Column(DateTime, nullable=True)
    content = Column(String, nullable=False)
    code = Column(String)
    code_digest = Column(String, nullable=True)
    # Set only by our writer. Readers never infer ciphertext from a value's prefix, so caller text is never decrypted.
    fields_encrypted = Column(Boolean, nullable=True)
    source = Column(String)
    external_message_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False, index=True)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    expired_at = Column(DateTime, index=True)
    otp_type = Column(String, server_default=sqlalchemy.text("'totp'"))
    parse_status = Column(String, nullable=False, server_default=sqlalchemy.text("'parsed'"))


class OTPRequestBindingModel(Base):
    """Durable original owner and strict browser lifecycle receipt for one marker."""

    __tablename__ = "otp_request_bindings"
    __table_args__ = (
        CheckConstraint(
            "(owner_type = 'task' AND owner_task_id IS NOT NULL AND owner_workflow_run_id IS NULL) OR "
            "(owner_type = 'workflow_run' AND owner_task_id IS NULL AND owner_workflow_run_id IS NOT NULL)",
            name="ck_otp_request_bindings_single_owner",
        ),
    )

    organization_id = Column(
        String,
        ForeignKey("organizations.organization_id"),
        primary_key=True,
        nullable=False,
    )
    otp_request_id = Column(String, primary_key=True, nullable=False)
    owner_type = Column(String, nullable=False)
    owner_task_id = Column(String, ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=True)
    owner_workflow_run_id = Column(
        String,
        ForeignKey("workflow_runs.workflow_run_id", ondelete="CASCADE"),
        nullable=True,
    )
    owner_store = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class OTPRequestAcquisitionModel(Base):
    """One immutable strict browser acquisition attempt beneath an OTP binding."""

    __tablename__ = "otp_request_acquisitions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "otp_request_id"],
            ["otp_request_bindings.organization_id", "otp_request_bindings.otp_request_id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "organization_id",
            "otp_request_id",
            "execution_owner_type",
            "execution_owner_id",
            "execution_attempt",
            name="uq_otp_request_acquisitions_attempt",
        ),
    )

    acquisition_id = Column(String, primary_key=True)
    organization_id = Column(String, nullable=False)
    otp_request_id = Column(String, nullable=False)
    execution_owner_type = Column(String, nullable=False)
    execution_owner_id = Column(String, nullable=False)
    execution_attempt = Column(String, nullable=False)
    browser_type = Column(String, nullable=True)
    browser_engine = Column(String, nullable=True)
    worker_pid = Column(Integer, nullable=False)
    worker_process_started_at = Column(String, nullable=False)
    pod_uid = Column(String, nullable=True)
    container_identity = Column(String, nullable=True)
    lifecycle_state = Column(String, nullable=False, default="sealed", server_default="sealed")
    acquisition_sealed_at = Column(DateTime, nullable=False)
    stop_started_at = Column(DateTime, nullable=True)
    stop_confirmed_at = Column(DateTime, nullable=True)
    failure_reason = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class OrganizationEmailConfigModel(Base):
    __tablename__ = "organization_email_configs"
    __table_args__ = (Index("ix_organization_email_configs_org", "organization_id"),)

    email_config_id = Column(String, primary_key=True, default=generate_email_config_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    mode = Column(String, nullable=False)
    webhook_secret_hash = Column(String, nullable=True)
    daily_inbound_cap = Column(Integer, nullable=False, default=500, server_default="500")
    drop_flagged_spam = Column(Boolean, nullable=False, default=True, server_default=sqlalchemy.true())
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class OrganizationForwardingAddressModel(Base):
    __tablename__ = "organization_forwarding_addresses"
    __table_args__ = (
        Index("ix_organization_forwarding_addresses_org", "organization_id"),
        Index("ix_organization_forwarding_addresses_config", "email_config_id"),
        Index(
            "ix_organization_forwarding_addresses_revoked_email",
            text("lower(email_address)"),
            postgresql_where=text("status = 'revoked'"),
            sqlite_where=text("status = 'revoked'"),
        ),
        Index(
            "uq_organization_forwarding_addresses_email",
            "email_address",
            unique=True,
            postgresql_where=text("status != 'revoked' AND deleted_at IS NULL"),
            sqlite_where=text("status != 'revoked' AND deleted_at IS NULL"),
        ),
    )

    forwarding_address_id = Column(String, primary_key=True, default=generate_forwarding_address_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    email_config_id = Column(String, ForeignKey("organization_email_configs.email_config_id"), nullable=False)
    email_address = Column(String, nullable=False)
    org_slug = Column(String, nullable=False)
    match_mode = Column(String, nullable=False, default="dedicated")
    credential_id = Column(String, ForeignKey("credentials.credential_id", ondelete="SET NULL"), nullable=True)
    sender_allowlist = Column(JSON().with_variant(ARRAY(Text()), "postgresql"), nullable=True)
    identifier_instruction = Column(Text, nullable=True)
    status = Column(String, nullable=False, default="pending")
    last_received_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class OrganizationInboundEmailModel(Base):
    __tablename__ = "organization_inbound_emails"
    __table_args__ = (
        Index("ix_organization_inbound_emails_address_created", "forwarding_address_id", "created_at"),
        Index("ix_organization_inbound_emails_created_at", "created_at"),
        UniqueConstraint(
            "organization_id",
            "external_message_id",
            name="uq_organization_inbound_emails_external_message",
        ),
    )

    inbound_email_id = Column(String, primary_key=True, default=generate_inbound_email_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    forwarding_address_id = Column(
        String,
        ForeignKey("organization_forwarding_addresses.forwarding_address_id"),
        nullable=False,
    )
    external_message_id = Column(Text, nullable=True)
    from_address = Column(Text, nullable=False)
    original_recipient = Column(Text, nullable=True)
    original_sender = Column(Text, nullable=True)
    subject = Column(Text, nullable=False)
    body_text = Column(Text, nullable=False)
    links = Column(JSON, nullable=False, default=list)
    category = Column(String, nullable=False)
    verdicts = Column(JSON, nullable=True)
    totp_code_id = Column(String, ForeignKey("totp_codes.totp_code_id", ondelete="SET NULL"), nullable=True)
    # True when subject, body_text and links_ciphertext hold labeled ciphertext; links is then empty.
    fields_encrypted = Column(Boolean, nullable=True)
    links_ciphertext = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class ActionModel(Base):
    __tablename__ = "actions"
    __table_args__ = (
        Index("action_org_task_step_index", "organization_id", "task_id", "step_id"),
        Index("action_org_created_at_index", "organization_id", desc("created_at")),
    )

    action_id = Column(String, primary_key=True, default=generate_action_id)
    action_type = Column(String, nullable=False)
    source_action_id = Column(String, nullable=True, index=True)
    organization_id = Column(String, nullable=True)
    workflow_run_id = Column(String, nullable=True)
    task_id = Column(String, nullable=False, index=True)
    step_id = Column(String, nullable=False)
    step_order = Column(Integer, nullable=False)
    action_order = Column(Integer, nullable=False)
    status = Column(String, nullable=False)
    reasoning = Column(String, nullable=True)
    intention = Column(String, nullable=True)
    response = Column(String, nullable=True)
    element_id = Column(String, nullable=True)
    skyvern_element_hash = Column(String, nullable=True)
    skyvern_element_data = Column(JSON, nullable=True)
    action_json = Column(JSON, nullable=True)
    input_or_select_context = Column(JSON, nullable=True)
    confidence_float = Column(Numeric, nullable=True)
    screenshot_artifact_id = Column(String, nullable=True)

    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    created_by = Column(String, nullable=True)


class WorkflowRunBlockModel(Base):
    __tablename__ = "workflow_run_blocks"
    __table_args__ = (
        Index("wfrb_org_wfr_index", "organization_id", "workflow_run_id"),
        Index("ix_workflow_run_blocks_org_created_at", "organization_id", "created_at"),
    )

    workflow_run_block_id = Column(String, primary_key=True, default=generate_workflow_run_block_id)
    workflow_run_id = Column(String, nullable=False)
    # this is the inner workflow run id of the taskv2 block
    block_workflow_run_id = Column(String, nullable=True)
    parent_workflow_run_block_id = Column(String, nullable=True)
    organization_id = Column(String, nullable=True)
    description = Column(String, nullable=True)
    task_id = Column(String, index=True, nullable=True)
    label = Column(String, nullable=True)
    block_type = Column(String, nullable=False)
    status = Column(String, nullable=False)
    output = Column(JSON, nullable=True)
    capped_output = deferred(Column(JSON(none_as_null=True), nullable=True))
    continue_on_failure = Column(Boolean, nullable=False, default=False)
    failure_reason = Column(String, nullable=True)
    # Page URL at the moment the block failed. Distinct from the task's target url, which is
    # where the block was aimed rather than where it ended up.
    final_url = Column(String, nullable=True)
    finish_reason = Column(String, nullable=True)
    error_codes = Column(JSON, nullable=True)
    engine = Column(String, nullable=True)

    # for loop block
    loop_values = Column(JSON, nullable=True)
    current_value = Column(String, nullable=True)
    current_index = Column(Integer, nullable=True)

    # email block
    recipients = Column(JSON, nullable=True)
    attachments = Column(JSON, nullable=True)
    subject = Column(String, nullable=True)
    body = Column(String, nullable=True)

    # prompt block
    prompt = Column(String, nullable=True)

    # wait block
    wait_sec = Column(Integer, nullable=True)

    # http request block
    http_request_method = Column(String(10), nullable=True)
    http_request_url = Column(String, nullable=True)
    http_request_headers = Column(JSON, nullable=True)
    http_request_body = Column(JSON, nullable=True)
    http_request_parameters = Column(JSON, nullable=True)
    http_request_timeout = Column(Integer, nullable=True)
    http_request_follow_redirects = Column(Boolean, nullable=True)

    # human interaction block
    instructions = Column(String, nullable=True)
    positive_descriptor = Column(String, nullable=True)
    negative_descriptor = Column(String, nullable=True)

    # conditional block
    executed_branch_id = Column(String, nullable=True)
    executed_branch_expression = Column(String, nullable=True)
    executed_branch_result = Column(Boolean, nullable=True)
    executed_branch_next_block = Column(String, nullable=True)

    # Accumulates LLM cost for block-scoped calls (no step/thought attribution).
    llm_cost = Column(Numeric, default=0, nullable=False)

    # Per-block cached-script execution state, and the execution-mode marker:
    # non-null iff the block was created by the cached-script path. Stamped with
    # the initial `ai_fallback_triggered=false` state at block creation in
    # `services/script_service.py`, then overwritten with `true` by the writer
    # bridge (`_update_workflow_block`) if the block falls back to AI
    # mid-execution. Null for always-agent blocks, whose execution mode is
    # instead carried by `engine`. Mirrors the `script_run` column on
    # `WorkflowRunModel` but at block granularity.
    script_run = Column(JSON, nullable=True)

    # Scalar mirror of output["downloaded_files"] length: the JSON output column is
    # not replicated downstream, so download success would not otherwise be queryable.
    downloaded_file_count = Column(Integer, nullable=True)
    # A large display-only list, so block reads load it only when asked for.
    tool_calls = deferred(Column(JSON, nullable=True))
    attempt_number = Column(Integer, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)


class TaskV2Model(Base):
    __tablename__ = "observer_cruises"
    __table_args__ = (
        Index("oc_org_wfr_index", "organization_id", "workflow_run_id"),
        Index("ix_observer_cruises_org_created_at", "organization_id", "created_at"),
    )

    # observer_cruise_id is the task_id for task v2
    observer_cruise_id = Column(String, primary_key=True, default=generate_task_v2_id)
    status = Column(String, nullable=False, default="created")
    organization_id = Column(String, nullable=True)
    workflow_run_id = Column(String, nullable=True)
    workflow_id = Column(String, nullable=True)
    workflow_permanent_id = Column(String, nullable=True)
    browser_session_id = Column(String, nullable=True, index=True)
    prompt = Column(UnicodeText, nullable=True)
    url = Column(String, nullable=True)
    summary = Column(String, nullable=True)
    output = Column(JSON, nullable=True)
    webhook_callback_url = Column(String, nullable=True)
    webhook_failure_reason = Column(String, nullable=True)
    totp_verification_url = Column(String, nullable=True)
    totp_identifier = Column(String, nullable=True)
    otp_request_id = Column(String, nullable=True)
    proxy_location = Column(String, nullable=True)
    extracted_information_schema = Column(JSON, nullable=True)
    error_code_mapping = Column(JSON, nullable=True)
    workflow_system_prompt = Column(UnicodeText, nullable=True)
    max_steps = Column(Integer, nullable=True)
    max_screenshot_scrolling_times = Column(Integer, nullable=True)
    extra_http_headers = Column(JSON, nullable=True)
    cdp_connect_headers = Column(JSON, nullable=True)
    browser_address = Column(String, nullable=True)
    generate_script = Column(Boolean, default=False, nullable=False)
    run_with = Column(String, nullable=True)  # 'agent' or 'code'

    queued_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    model = Column(JSON, nullable=True)
    failure_category = Column(JSON, nullable=True)


class ThoughtModel(Base):
    __tablename__ = "observer_thoughts"
    __table_args__ = (
        Index("observer_cruise_index", "organization_id", "observer_cruise_id"),
        Index("ix_observer_thoughts_org_created_at", "organization_id", "created_at"),
    )

    observer_thought_id = Column(String, primary_key=True, default=generate_thought_id)
    organization_id = Column(String, nullable=True)
    observer_cruise_id = Column(String, nullable=False)
    workflow_run_id = Column(String, nullable=True)
    workflow_run_block_id = Column(String, nullable=True)
    workflow_id = Column(String, nullable=True)
    workflow_permanent_id = Column(String, nullable=True)
    user_input = Column(UnicodeText, nullable=True)
    observation = Column(String, nullable=True)
    thought = Column(String, nullable=True)
    answer = Column(String, nullable=True)
    input_token_count = Column(Integer, nullable=True)
    output_token_count = Column(Integer, nullable=True)
    reasoning_token_count = Column(Integer, nullable=True)
    cached_token_count = Column(Integer, nullable=True)
    thought_cost = Column(Numeric, nullable=True)
    last_llm_model = Column(String, nullable=True)

    observer_thought_type = Column(String, nullable=True, default=ThoughtType.plan)
    observer_thought_scenario = Column(String, nullable=True)
    output = Column(JSON, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)


class PersistentBrowserSessionModel(Base):
    __tablename__ = "persistent_browser_sessions"
    __table_args__ = (
        Index(
            "idx_persistent_browser_sessions_org_created_started_completed",
            "organization_id",
            "created_at",
            "started_at",
            "completed_at",
        ),
        Index(
            "idx_persistent_browser_sessions_org_status_created",
            "organization_id",
            "status",
            desc("created_at"),
        ),
        # The orphan sweep is deliberately cross-organization, so it matches neither
        # index above. The partial predicate is what does the work: it restricts the index to live
        # rows of the shape the sweep can identify from this table alone, a small subset, which is
        # why plain column keys are enough even though the sweep orders by
        # COALESCE(last_activity_at, started_at). Rows whose provider is recorded elsewhere are not
        # identifiable by shape and are swept off that table's own index instead — a partial
        # predicate cannot reference another table's columns.
        # Do NOT "fix" the keys to that COALESCE expression: alembic cannot reliably compare
        # expression-based indexes, so an expression key here reads as drift and fails `alembic
        # check`. Its postgresql_where is never compared, so the partial predicate is safe.
        Index(
            "idx_pbs_vendor_held_lease",
            "last_activity_at",
            "started_at",
            postgresql_where=text(
                "upstream_cdp_url IS NOT NULL AND browser_address IS NULL "
                "AND completed_at IS NULL AND deleted_at IS NULL"
            ),
        ),
        Index(
            "uq_pbs_live_workflow_binding",
            "organization_id",
            "bound_workflow_permanent_id",
            text("COALESCE(bound_key, '')"),
            unique=True,
            postgresql_where=text(
                "bound_workflow_permanent_id IS NOT NULL AND deleted_at IS NULL "
                "AND status IN ('created', 'running', 'retry')"
            ),
        ),
    )

    persistent_browser_session_id = Column(String, primary_key=True, default=generate_persistent_browser_session_id)
    organization_id = Column(String, nullable=False, index=True)
    runnable_type = Column(String, nullable=True)
    runnable_id = Column(String, nullable=True, index=True)
    runnable_generation_id = Column(String, nullable=True)
    # Browser target id of the tab the last released owner was working on; the next connection starts there.
    current_target_id = Column(String, nullable=True)
    # Canonical download-dir key of the occupying run (``resolve_run_download_id``). Distinct from
    # ``runnable_id``, the lease id, which diverges on nested/inherited runs.
    download_run_id = Column(String, nullable=True)
    browser_id = Column(String, nullable=True)
    browser_address = Column(String, nullable=True, unique=True)
    status = Column(String, nullable=True, default="created")
    timeout_minutes = Column(Integer, nullable=True)
    ip_address = Column(String, nullable=True)
    ecs_task_arn = Column(String, nullable=True)
    # Server-side CDP routing. browser_address stays the client-facing proxy URL; these name the
    # upstream the proxy dials and the adapter that dials it. Never a long-lived operator
    # credential; may carry a session-scoped token. Never returned to clients (BrowserSessionResponse.
    # from_browser_session allowlists the client-facing fields).
    upstream_cdp_url = Column(String, nullable=True)
    browser_vendor = Column(String, nullable=True)
    proxy_location = Column(String, nullable=True)
    proxy_session_id = Column(String, nullable=True)
    extensions = Column(JSON, nullable=True)
    browser_type = Column(String, nullable=True)
    browser_profile_id = Column(String, nullable=True, index=True)
    bound_workflow_permanent_id = Column(String, nullable=True)
    bound_key = Column(String, nullable=True)
    browser_settings = Column(JSON, nullable=True)
    browser_settings_receipt = Column(JSON, nullable=True)
    created_for_workflow_run_id = Column(String, nullable=True)
    # The workflow a Copilot chat provisioned this browser for; folder access follows it. Not a reuse binding.
    created_for_workflow_permanent_id = Column(String, nullable=True)
    browser_embed_id = Column(String, nullable=True)
    generate_browser_profile = Column(Boolean, default=False, nullable=False, server_default=sqlalchemy.false())
    browser_profile_loaded = Column(Boolean, default=True, nullable=False, server_default=sqlalchemy.true())
    profile_read_only = Column(Boolean, default=False, nullable=False, server_default=sqlalchemy.false())
    exit_identity_digest = Column(String, nullable=True)
    instance_type = Column(String, nullable=True)
    # Retained, unwritten columns: the pod-share estimator that filled them was replaced by the
    # pool rate card, which prices whole run-hours and has no per-pod share to record.
    vcpu_millicores = Column(Integer, nullable=True)
    memory_mb = Column(Integer, nullable=True)
    duration_ms = Column(BigInteger, nullable=True)
    compute_cost = Column(Numeric, nullable=True)
    # Which compute_hourly_rates row priced this session. No FK: an audit pointer that must never
    # make a rate row undeletable, nor fail a session write when the card is missing.
    compute_hourly_rate_id = Column(BigInteger, nullable=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    # Last client CDP command seen by the proxy; drives activity-based lease renewal so an
    # actively-driven session stays alive past its idle budget (capped by MAX_TIMEOUT, or by an
    # extended budget up to MAX_EXTENDED_TIMEOUT).
    last_activity_at = Column(DateTime, nullable=True)
    # Set when a close is requested, so the session activity can observe it without waiting for the
    # workflow's cancellation to ride a throttled heartbeat. Write-once: it marks the first request.
    close_requested_at = Column(DateTime, nullable=True)
    cdp_unreachable_at = Column(DateTime, nullable=True)
    # When a Copilot pre-started browser was claimed by a test; uptime is billed from this, not started_at.
    claimed_at = Column(DateTime, nullable=True)
    # A BrowserSessionCloseReason, write-once; NULL when the session timed out, failed, or predates the column.
    close_reason = Column(String, nullable=True)
    # Retained, unwritten column: the asynchronous-create contract that populated it was reverted,
    # and dropping it would rewrite a hot table for no gain. Keep it in sync with `alembic check`.
    provisioning_deadline_at = Column(DateTime, nullable=True)
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False, index=True)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    deleted_at = Column(DateTime, nullable=True)


class BrowserProfileModel(Base):
    __tablename__ = "browser_profiles"
    __table_args__ = (
        Index("idx_browser_profiles_org", "organization_id"),
        Index("idx_browser_profiles_org_name", "organization_id", "name"),
        Index(
            "uq_browser_profiles_org_name_user",
            "organization_id",
            "name",
            unique=True,
            postgresql_where=text("is_managed = false AND deleted_at IS NULL"),
            sqlite_where=text("is_managed = false AND deleted_at IS NULL"),
        ),
        Index(
            "uq_browser_profiles_managed_segment",
            "organization_id",
            "workflow_permanent_id",
            "browser_profile_key_digest",
            unique=True,
            postgresql_where=text("is_managed = true AND deleted_at IS NULL"),
            sqlite_where=text("is_managed = true AND deleted_at IS NULL"),
        ),
        Index("idx_browser_profiles_wpid", "workflow_permanent_id"),
    )

    browser_profile_id = Column(String, primary_key=True, default=generate_browser_profile_id)
    organization_id = Column(String, nullable=False)
    name = Column(String, nullable=False)
    description = Column(String, nullable=True)
    source_browser_type = Column(String, nullable=True)
    proxy_location = Column(String, nullable=True)
    proxy_session_id = Column(String, nullable=True)
    is_managed = Column(Boolean, nullable=False, server_default=sqlalchemy.false(), default=False)
    workflow_permanent_id = Column(String, nullable=True)
    browser_profile_key_digest = Column(String, nullable=True)
    # The session or workflow run a profile was saved from; the profile keeps that source's access rules.
    source_browser_session_id = Column(String, nullable=True)
    source_workflow_run_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    deleted_at = Column(DateTime, nullable=True)
    last_verified_login_at = Column(DateTime, nullable=True)


class TaskRunModel(Base):
    __tablename__ = "task_runs"
    __table_args__ = (
        Index("task_run_org_url_index", "organization_id", "url_hash", "cached"),
        Index("task_run_org_run_id_index", "organization_id", "run_id"),
        Index("ix_task_runs_org_created_at", "organization_id", "created_at"),
        Index(
            "ix_task_runs_org_toplevel_created",
            "organization_id",
            desc("created_at"),
            postgresql_using="btree",
            postgresql_where=text("parent_workflow_run_id IS NULL AND debug_session_id IS NULL"),
        ),
        Index(
            "ix_task_runs_org_status_created",
            "organization_id",
            "status",
            desc("created_at"),
            postgresql_using="btree",
        ),
        Index(
            "ix_task_runs_searchable_text_gin",
            "searchable_text",
            postgresql_using="gin",
            postgresql_ops={"searchable_text": "gin_trgm_ops"},
        ),
        Index(
            "ix_task_runs_nonterminal",
            "run_id",
            "task_run_type",
            postgresql_where=sqlalchemy.or_(
                sqlalchemy.column("status").is_(None),
                ~sqlalchemy.column("status").in_(TERMINAL_STATUSES),
            ),
        ),
    )

    task_run_id = Column(String, primary_key=True, default=generate_task_run_id)
    organization_id = Column(String, nullable=False)
    task_run_type = Column(String, nullable=False)
    run_id = Column(String, nullable=False)
    title = Column(String, nullable=True)
    url = Column(String, nullable=True)
    url_hash = Column(String, nullable=True)
    cached = Column(Boolean, nullable=False, default=False)
    # Run history fields
    # status is an open-ended str (not an enum) because task_runs covers multiple
    # run types (task, workflow, observer) each with its own status set.
    status = Column(String, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    workflow_permanent_id = Column(String, nullable=True)
    script_run = Column(JSON, nullable=True)
    parent_workflow_run_id = Column(String, nullable=True)
    debug_session_id = Column(String, nullable=True)
    searchable_text = Column(Text, nullable=True)
    # Compute cost tracking fields. instance_type names the provider that ran the compute rather than
    # the machine shape; vcpu_millicores and memory_mb are retained but unwritten.
    instance_type = Column(String, nullable=True)
    vcpu_millicores = Column(Integer, nullable=True)
    memory_mb = Column(Integer, nullable=True)
    duration_ms = Column(BigInteger, nullable=True)
    compute_cost = Column(Numeric, nullable=True)
    # Which compute_hourly_rates row priced this run; see PersistentBrowserSessionModel.
    compute_hourly_rate_id = Column(BigInteger, nullable=True)
    llm_cost = Column(Numeric, nullable=True)
    proxy_cost = Column(Numeric, nullable=True)
    captcha_cost = Column(Numeric, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)


class OrganizationBitwardenCollectionModel(Base):
    __tablename__ = "organization_bitwarden_collections"

    organization_bitwarden_collection_id = Column(
        String, primary_key=True, default=generate_organization_bitwarden_collection_id
    )

    organization_id = Column(String, nullable=False, index=True)
    collection_id = Column(String, nullable=False)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    deleted_at = Column(DateTime, nullable=True)


class CredentialFolderModel(Base):
    __tablename__ = "credential_folders"
    __table_args__ = (
        Index("credential_folder_organization_id_idx", "organization_id"),
        Index("credential_folder_organization_title_idx", "organization_id", "title"),
    )

    folder_id = Column(String, primary_key=True, default=generate_credential_folder_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id", ondelete="CASCADE"), nullable=False)
    title = Column(String, nullable=False)
    description = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class CredentialModel(Base):
    __tablename__ = "credentials"
    __table_args__ = (
        Index("credential_folder_id_idx", "folder_id"),
        UniqueConstraint("credential_id", "organization_id", name="uq_credentials_id_org"),
        Index(
            "uq_credentials_browser_profile_id",
            "browser_profile_id",
            unique=True,
            postgresql_where=text("browser_profile_id IS NOT NULL AND deleted_at IS NULL"),
            sqlite_where=text("browser_profile_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "uq_credentials_org_vault_item",
            "organization_id",
            "vault_id",
            "item_id",
            unique=True,
            postgresql_where=text("vault_id IS NOT NULL AND deleted_at IS NULL"),
            sqlite_where=text("vault_id IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    credential_id = Column(String, primary_key=True, default=generate_credential_id)
    organization_id = Column(String, nullable=False)
    vault_type = Column(String, nullable=True)
    vault_id = Column(String, nullable=True)
    item_id = Column(String, nullable=True)

    name = Column(String, nullable=False)
    credential_type = Column(String, nullable=False)
    username = Column(String, nullable=True)
    totp_type = Column(String, nullable=False, default="none")
    totp_identifier = Column(String, nullable=True, default=None)
    has_totp_seed = Column(Boolean, nullable=True)
    card_last4 = Column(String, nullable=True)
    card_brand = Column(String, nullable=True)
    secret_label = Column(String, nullable=True)
    browser_profile_id = Column(String, nullable=True)
    auto_profile_disabled = Column(Boolean, nullable=True, default=False)
    tested_url = Column(String, nullable=True)
    extra_site_urls = Column(JSON, nullable=True)
    user_context = Column(String(1000), nullable=True)
    save_browser_session_intent = Column(Boolean, nullable=True, default=False)
    pin_saved_session_ip = Column(Boolean, nullable=False, default=False, server_default=sqlalchemy.false())
    run_sequentially = Column(Boolean, nullable=False, default=False, server_default=sqlalchemy.false())
    proxy_location = Column(String, nullable=True)
    proxy_session_id = Column(String, nullable=True)
    folder_id = Column(String, ForeignKey("credential_folders.folder_id", ondelete="SET NULL"), nullable=True)
    created_by = Column(String, nullable=True)
    is_test_login_temporary = Column(Boolean, nullable=True)
    is_passkey_setup_pending = Column(Boolean, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    upstream_missing_at = Column(DateTime, nullable=True)
    deleted_at = Column(DateTime, nullable=True)


class DebugSessionModel(Base):
    __tablename__ = "debug_sessions"
    __table_args__ = (
        Index(
            "ix_debug_sessions_org_wpid_user_created_at",
            "organization_id",
            "workflow_permanent_id",
            "user_id",
            "created_at",
        ),
    )

    debug_session_id = Column(String, primary_key=True, default=generate_debug_session_id)
    organization_id = Column(String, nullable=False)
    browser_session_id = Column(String, nullable=False, index=True)
    vnc_streaming_supported = Column(Boolean, nullable=True, server_default=sqlalchemy.true())
    workflow_permanent_id = Column(String, nullable=True)
    user_id = Column(String, nullable=True)  # comes from identity vendor (Clerk at time of writing)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    deleted_at = Column(DateTime, nullable=True)
    status = Column(String, nullable=False, default="created")
    user_controlled_at = Column(DateTime, nullable=True)


class BlockRunModel(Base):
    """
    When a block is run in the debugger, it runs "as a 'workflow run'". A run of
    several blocks records only its last block here. This table ties a block run to
    the workflow run, and a particular output parameter id (which gets
    overwritten on each run.)

    Use the `created_at` timestamp to find the latest workflow run (and output
    param id) for a given `(org_id, user_id, block_label)`.
    """

    __tablename__ = "block_runs"

    organization_id = Column(String, nullable=False)
    user_id = Column(String, nullable=False)
    block_label = Column(String, nullable=False)
    output_parameter_id = Column(String, nullable=False)
    workflow_run_id = Column(String, primary_key=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class ScriptModel(Base):
    __tablename__ = "scripts"
    __table_args__ = (
        Index("script_org_created_at_index", "organization_id", "created_at"),
        Index("script_org_run_id_index", "organization_id", "run_id"),
        UniqueConstraint("organization_id", "script_id", "version", name="uc_org_script_version"),
    )

    script_revision_id = Column(String, primary_key=True, default=generate_script_revision_id)
    script_id = Column(String, default=generate_script_id, nullable=False)  # User-facing, consistent across versions
    organization_id = Column(String, nullable=False)
    # The workflow run or task run id that this script is generated
    run_id = Column(String, nullable=True)
    version = Column(Integer, default=1, nullable=False)
    # Set only when the platform pins one of its static modules; a main.py header naming any other module is ignored.
    static_module = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class ScriptFileModel(Base):
    __tablename__ = "script_files"
    __table_args__ = (
        Index("file_script_path_index", "script_revision_id", "file_path"),
        Index("ix_script_files_dedup", "script_id", "organization_id", "content_hash"),
        Index(
            "ix_script_files_artifact_id",
            "artifact_id",
            postgresql_where=text("artifact_id IS NOT NULL"),
            sqlite_where=text("artifact_id IS NOT NULL"),
        ),
        UniqueConstraint("script_revision_id", "file_path", name="unique_script_file_path"),
    )

    file_id = Column(String, primary_key=True, default=generate_script_file_id)
    script_revision_id = Column(String, nullable=False)
    script_id = Column(String, nullable=False)
    organization_id = Column(String, nullable=False)

    file_path = Column(String, nullable=False)  # e.g., "src/utils.py"
    file_name = Column(String, nullable=False)  # e.g., "utils.py"
    file_type = Column(String, nullable=False)  # "file" or "directory"

    # File content and metadata
    content_hash = Column(String, nullable=True)  # SHA-256 hash for deduplication
    file_size = Column(Integer, nullable=True)  # Size in bytes
    mime_type = Column(String, nullable=True)  # e.g., "text/python"
    encoding = Column(String, default="utf-8", nullable=True)

    # Storage reference (could be S3 key, artifact_id, etc.)
    artifact_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    deleted_at = Column(DateTime, nullable=True)


class WorkflowScriptModel(Base):
    __tablename__ = "workflow_scripts"
    __table_args__ = (
        Index("idx_workflow_scripts_org_created", "organization_id", "created_at"),
        Index(
            "idx_workflow_scripts_wpid_cache_key_value", "workflow_permanent_id", "cache_key_value", "workflow_run_id"
        ),
        Index("idx_workflow_scripts_org_script_id", "organization_id", "script_id"),
    )

    workflow_script_id = Column(String, primary_key=True, default=generate_workflow_script_id)
    script_id = Column(String, nullable=False)
    organization_id = Column(String, nullable=False)
    workflow_permanent_id = Column(String, nullable=False)
    workflow_id = Column(String, nullable=True)
    workflow_run_id = Column(String, nullable=True)
    cache_key = Column(String, nullable=False)  # e.g. "test-{{ website_url }}-cache"
    cache_key_value = Column(String, nullable=False)  # e.g. "jobs.example.com/job/1-cache"
    status = Column(String, nullable=True, default="published")

    # Script pinning
    is_pinned = Column(Boolean, default=False, nullable=False, server_default="false")
    pinned_at = Column(DateTime, nullable=True)
    pinned_by = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
    deleted_at = Column(DateTime, nullable=True)


class ScriptBlockModel(Base):
    __tablename__ = "script_blocks"
    __table_args__ = (
        UniqueConstraint(
            "script_revision_id",
            "script_block_label",
            name="uc_script_revision_id_script_block_label",
        ),
    )

    script_block_id = Column(String, primary_key=True, default=generate_script_block_id)
    organization_id = Column(String, nullable=False)
    script_id = Column(String, nullable=False)
    script_revision_id = Column(String, nullable=False, index=True)
    script_block_label = Column(String, nullable=False)
    script_file_id = Column(String, nullable=True)
    run_signature = Column(String, nullable=True)
    workflow_run_id = Column(String, nullable=True)
    workflow_run_block_id = Column(String, nullable=True)
    input_fields = Column(JSON, nullable=True)
    requires_agent = Column(Boolean, nullable=False, server_default=sqlalchemy.false())

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    deleted_at = Column(DateTime, nullable=True)


class EmberChatModel(Base):
    __tablename__ = "workflow_copilot_chats"
    __table_args__ = (Index("wcc_org_created_at_index", "organization_id", "created_at"),)

    ember_chat_id = Column("workflow_copilot_chat_id", String, primary_key=True, default=generate_ember_chat_id)
    organization_id = Column(String, nullable=False)
    workflow_permanent_id = Column(String, nullable=False, index=True)
    proposed_workflow = Column(JSON, nullable=True)
    accepted_turn_ids = Column(JSON, nullable=True)
    auto_accept = Column(Boolean, nullable=True, default=False)
    pending_turns = Column(JSON, nullable=True)
    work_plan = Column(JSON, nullable=True)
    accepted_tested_run = Column(JSON, nullable=True)
    created_spreadsheets = Column(JSON, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class EmberChatMessageModel(Base):
    __tablename__ = "workflow_copilot_chat_messages"
    __table_args__ = (Index("wccm_org_chat_index", "organization_id", "workflow_copilot_chat_id"),)

    ember_chat_message_id = Column(
        "workflow_copilot_chat_message_id", String, primary_key=True, default=generate_ember_chat_message_id
    )
    ember_chat_id = Column("workflow_copilot_chat_id", String, nullable=False, index=True)
    organization_id = Column(String, nullable=False)
    sender = Column(String, nullable=False)
    content = Column(UnicodeText, nullable=False)
    audio_artifact_id = Column(String, nullable=True)
    attached_files = Column(JSON, nullable=True)
    global_llm_context = Column(UnicodeText, nullable=True)
    turn_outcome = Column(JSON, nullable=True)
    narrative_payload = Column(JSON, nullable=True)
    feedback_rating = Column(String, nullable=True)
    feedback_reason = Column(UnicodeText, nullable=True)
    feedback_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class EmberCompletionCriteriaSetModel(Base):
    __tablename__ = "workflow_copilot_completion_criteria_sets"
    __table_args__ = (Index("wcccs_org_chat_index", "organization_id", "workflow_copilot_chat_id"),)

    completion_criteria_set_id = Column(String, primary_key=True, default=generate_ember_completion_criteria_set_id)
    organization_id = Column(String, nullable=False)
    ember_chat_id = Column("workflow_copilot_chat_id", String, nullable=False)
    goal_epoch = Column(Integer, nullable=False)
    status = Column(String, nullable=False, default="active")
    criteria = Column(JSON, nullable=False)
    source_turn_id = Column(String, nullable=True)
    source_goal_text = Column(UnicodeText, nullable=True)
    consecutive_all_no_evidence = Column(Integer, nullable=False, default=0)
    tripwire_fired = Column(Boolean, nullable=False, default=False)
    last_fully_satisfied_workflow_yaml = Column(UnicodeText, nullable=True)
    superseded_by_set_id = Column(String, nullable=True)
    superseded_at = Column(DateTime, nullable=True)
    supersede_reason = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class ScriptFallbackEpisodeModel(Base):
    __tablename__ = "script_fallback_episodes"
    __table_args__ = (
        Index("sfe_org_wpid_index", "organization_id", "workflow_permanent_id"),
        Index("sfe_org_created_at_index", "organization_id", "created_at"),
        Index("sfe_org_wrid_idx", "organization_id", "workflow_run_id"),
    )

    episode_id = Column(String, primary_key=True, default=generate_script_fallback_episode_id)
    organization_id = Column(String, nullable=False)
    workflow_permanent_id = Column(String, nullable=False)
    workflow_run_id = Column(String, nullable=False)
    script_revision_id = Column(String, nullable=True)
    block_label = Column(String, nullable=False)
    fallback_type = Column(String, nullable=False)  # "element", "full_block", or "conditional_agent"
    error_message = Column(UnicodeText, nullable=True)
    classify_result = Column(String, nullable=True)
    agent_actions = Column(JSON, nullable=True)
    page_url = Column(String, nullable=True)
    page_text_snapshot = Column(UnicodeText, nullable=True)
    fallback_succeeded = Column(Boolean, nullable=True)  # None for legacy/element episodes
    reviewed = Column(Boolean, default=False, nullable=False, server_default=sqlalchemy.false())
    reviewer_output = Column(UnicodeText, nullable=True)
    new_script_revision_id = Column(String, nullable=True)
    reviewer_version = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class HealEpisodeModel(Base):
    __tablename__ = "heal_episodes"
    __table_args__ = (
        Index("he_org_wpid_index", "organization_id", "workflow_permanent_id", "created_at"),
        Index("he_org_wpid_block_label_index", "organization_id", "workflow_permanent_id", "block_label", "created_at"),
        Index("he_org_created_at_index", "organization_id", "created_at"),
        Index("he_org_wrid_created_at_index", "organization_id", "workflow_run_id", "created_at"),
    )

    heal_episode_id = Column(String, primary_key=True, default=generate_heal_episode_id)
    organization_id = Column(String, nullable=False)
    workflow_permanent_id = Column(String, nullable=False)
    workflow_id = Column(String, nullable=False)
    workflow_run_id = Column(String, nullable=False)
    workflow_run_block_id = Column(String, nullable=False)
    block_label = Column(String, nullable=False)
    engine = Column(String, nullable=False)
    status = Column(String, nullable=False)
    skip_reason = Column(String, nullable=True)
    block_prompt = Column(UnicodeText, nullable=True)
    block_code = Column(UnicodeText, nullable=True)
    block_steps = Column(JSON, nullable=True)
    snapshot_available = Column(Boolean, default=False, nullable=False, server_default=sqlalchemy.false())
    convergence_eligible = Column(Boolean, default=False, nullable=False, server_default=sqlalchemy.false())
    parameter_binding_keys = Column(JSON, nullable=True)
    exception_class = Column(String, nullable=True)
    failing_line = Column(Integer, nullable=True)
    matched_step_index = Column(Integer, nullable=True)
    failure_message = Column(UnicodeText, nullable=True)
    escalation_task_id = Column(String, nullable=True)
    wall_clock_ms = Column(Integer, nullable=True)
    action_count = Column(Integer, nullable=True)
    output_obligation = Column(String, nullable=True)
    dom_snapshot_artifact_id = Column(String, nullable=True)
    scout_transcript_artifact_id = Column(String, nullable=True)
    screenshot_artifact_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class WorkflowHealProposalModel(Base):
    __tablename__ = "workflow_heal_proposals"
    __table_args__ = (Index("hp_org_wpid_index", "organization_id", "workflow_permanent_id"),)

    heal_proposal_id = Column(String, primary_key=True, default=generate_heal_proposal_id)
    organization_id = Column(String, nullable=False)
    workflow_permanent_id = Column(String, nullable=False)
    block_label = Column(String, nullable=False)
    candidate_definition = Column(JSON, nullable=False)
    provenance = Column(JSON, nullable=True)
    episode_ids = Column(JSON, nullable=False)
    rendered_diff = Column(UnicodeText, nullable=True)
    base_version = Column(Integer, nullable=False)
    base_definition_hash = Column(String, nullable=False)
    status = Column(String, nullable=False, default="proposed", server_default=sqlalchemy.text("'proposed'"))
    adopted_workflow_id = Column(String, nullable=True)
    episode_window = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class ScriptBranchHitModel(Base):
    """Tracks which classify branches are accessed during cached script execution.

    Used for TTL-based branch pruning — branches not accessed for a long time
    can be removed by the script reviewer.
    """

    __tablename__ = "script_branch_hits"
    __table_args__ = (Index("sbh_org_wpid_index", "organization_id", "workflow_permanent_id"),)

    organization_id = Column(String, primary_key=True)
    workflow_permanent_id = Column(String, primary_key=True)
    block_label = Column(String, primary_key=True)
    branch_key = Column(String, primary_key=True)  # The classify result string (e.g., "success", "error")

    hit_count = Column(Integer, default=1, nullable=False)
    first_hit_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    last_hit_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class GoogleOAuthCredentialModel(Base):
    """Single-row lifecycle: pending_consent -> active -> revoked/error"""

    __tablename__ = "google_oauth_credentials"
    __table_args__ = (
        Index(
            "ux_google_oauth_credentials_consent_nonce",
            "consent_nonce",
            unique=True,
            postgresql_where=text("consent_nonce IS NOT NULL"),
        ),
        CheckConstraint(
            "state IN ('pending_consent', 'active', 'revoked', 'error')",
            name="ck_google_oauth_credentials_state",
        ),
    )

    id = Column(String, primary_key=True, default=generate_google_oauth_credential_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), index=True, nullable=False)
    credential_name = Column(String, nullable=False, default="Default")
    email_address = Column(String, nullable=True)
    google_subject = Column(String, nullable=True)
    provider = Column(String, nullable=False, default="google")
    state = Column(String, nullable=False, default="pending_consent", index=True)
    scopes_requested = Column(JSON, nullable=False, default=list)
    scopes_granted = Column(JSON, nullable=False, default=list)
    encrypted_refresh_token = Column(String, nullable=True)
    encrypted_method = Column(String, nullable=True)
    consent_nonce = Column(String, nullable=True)
    consent_redirect_uri = Column(String, nullable=True)
    consent_code_verifier = Column(String, nullable=True)
    consent_app_origin = Column(String, nullable=True)
    consent_expires_at = Column(DateTime, nullable=True)
    client_id = Column(String, nullable=True)
    # The user whose consent last made this row active; null when no signed-in person completed it.
    initiating_user_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class GmailSendDispatchModel(Base):
    """One row per logical send_email execution that reached the Gmail send call."""

    __tablename__ = "gmail_send_dispatches"
    __table_args__ = (
        UniqueConstraint("workflow_run_id", "execution_key", name="uq_gmail_send_dispatches_execution"),
        CheckConstraint(
            "status IN ('dispatching', 'accepted', 'failed', 'unknown')",
            name="ck_gmail_send_dispatches_status",
        ),
        Index(
            "ix_gmail_send_dispatches_accepted_message",
            "organization_id",
            "provider_message_id",
            postgresql_where=text("status = 'accepted'"),
        ),
    )

    gmail_send_dispatch_id = Column(String, primary_key=True, default=generate_gmail_send_dispatch_id)
    organization_id = Column(String, nullable=False)
    workflow_run_id = Column(String, nullable=False)
    execution_key = Column(String, nullable=False)
    block_label = Column(String, nullable=False)
    credential_id = Column(String, nullable=False)
    status = Column(String, nullable=False, default="dispatching")
    provider_message_id = Column(String, nullable=True)
    error_code = Column(String, nullable=True)
    provider_status = Column(Integer, nullable=True)
    provider_reason = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class OutlookSendDispatchModel(Base):
    __tablename__ = "outlook_send_dispatches"
    __table_args__ = (
        UniqueConstraint("workflow_run_id", "execution_key", name="uq_outlook_send_dispatches_execution"),
        CheckConstraint(
            "status IN ('dispatching', 'accepted', 'failed', 'unknown')", name="ck_outlook_send_dispatches_status"
        ),
    )

    outlook_send_dispatch_id = Column(String, primary_key=True, default=generate_outlook_send_dispatch_id)
    organization_id = Column(String, nullable=False)
    workflow_run_id = Column(String, nullable=False)
    execution_key = Column(String, nullable=False)
    block_label = Column(String, nullable=False)
    credential_id = Column(String, nullable=False)
    status = Column(String, nullable=False, default="dispatching")
    error_code = Column(String, nullable=True)
    provider_status = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)


class MicrosoftOAuthCredentialModel(Base):
    __tablename__ = "microsoft_oauth_credentials"
    __table_args__ = (
        Index(
            "ux_microsoft_oauth_credentials_consent_nonce",
            "consent_nonce",
            unique=True,
            postgresql_where=text("consent_nonce IS NOT NULL"),
        ),
        CheckConstraint(
            "state IN ('pending_consent', 'active', 'revoked', 'error')",
            name="ck_microsoft_oauth_credentials_state",
        ),
    )

    id = Column(String, primary_key=True, default=generate_microsoft_oauth_credential_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), index=True, nullable=False)
    credential_name = Column(String, nullable=False, default="Default")
    email_address = Column(String, nullable=True)
    state = Column(String, nullable=False, default="pending_consent", index=True)
    scopes_requested = Column(JSON, nullable=False, default=list)
    scopes_granted = Column(JSON, nullable=False, default=list)
    encrypted_refresh_token = Column(String, nullable=True)
    encrypted_method = Column(String, nullable=True)
    tenant_id = Column(String, nullable=True)
    object_id = Column(String, nullable=True)
    initiating_user_id = Column(String, nullable=True)
    connection_id = Column(String, nullable=True)
    custody_mode = Column(String, nullable=True)
    consent_nonce = Column(String, nullable=True)
    consent_redirect_uri = Column(String, nullable=True)
    consent_code_verifier = Column(String, nullable=True)
    consent_app_origin = Column(String, nullable=True)
    consent_expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class UploadedFileModel(Base):
    __tablename__ = "uploaded_files"
    __table_args__ = (
        # Defense in depth: one live row per storage object even if a future storage-key
        # change reintroduces a collision. File ids make normal upload keys unique per row.
        Index(
            "ux_uploaded_files_org_storage_uri_live",
            "organization_id",
            "storage_uri",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_uploaded_files_expires_at_live",
            "expires_at",
            postgresql_where=text("deleted_at IS NULL AND expires_at IS NOT NULL"),
        ),
        Index("ix_uploaded_files_organization_id", "organization_id"),
        Index(
            "ix_uploaded_files_run_id_live",
            "run_id",
            postgresql_where=text("deleted_at IS NULL AND run_id IS NOT NULL"),
        ),
        CheckConstraint("size_bytes >= 0", name="ck_uploaded_files_size_bytes_non_negative"),
    )

    file_id = Column(String, primary_key=True, default=generate_uploaded_file_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id", ondelete="CASCADE"), nullable=False)
    # Server-generated. Never accept a caller-supplied URI here: it is the only thing the
    # delete and purge paths dereference.
    storage_uri = Column(String, nullable=False)
    filename = Column(String, nullable=False)
    size_bytes = Column(BigInteger, nullable=True)
    # NULL means the file has no caller-specified lifetime and is governed only by the
    # organization's existing data-retention policy.
    expires_at = Column(DateTime, nullable=True)
    # The run this file is attached to, deleted when that run reaches a terminal state. No
    # foreign key: a run id is a task id, a workflow run id, or a task v2 id depending on the
    # engine, so there is no single table to point at.
    run_id = Column(String, nullable=True)
    deleted_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class RunFeedbackModel(Base):
    __tablename__ = "run_feedback"
    __table_args__ = (Index("ux_run_feedback_org_target", "organization_id", "target_type", "target_id", unique=True),)

    run_feedback_id = Column(String, primary_key=True, default=generate_run_feedback_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False, index=True)
    target_type = Column(String, nullable=False)
    # No foreign key: a workflow run id and a task id live in different tables.
    target_id = Column(String, nullable=False)
    context_id = Column(String, nullable=True)
    rating = Column(String, nullable=False)
    reason = Column(UnicodeText, nullable=True)
    needs_support = Column(Boolean, nullable=False, default=False, server_default=sqlalchemy.false())
    submitted_by = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class AgentFeedbackModel(Base):
    __tablename__ = "agent_feedback"
    __table_args__ = (Index("ix_agent_feedback_org_created_at", "organization_id", "created_at"),)

    agent_feedback_id = Column(String, primary_key=True, default=generate_agent_feedback_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    category = Column(String, nullable=False)
    severity = Column(String, nullable=True)
    summary = Column(UnicodeText, nullable=False)
    details = Column(UnicodeText, nullable=True)
    tool_name = Column(String, nullable=True)
    context = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class BrowserEmbedModel(Base):
    __tablename__ = "browser_embeds"

    browser_embed_id = Column(String, primary_key=True, default=generate_browser_embed_id)
    organization_id = Column(String, nullable=False, index=True)
    parent_origin = Column(String, nullable=False)
    allowed_browsing_hosts = Column(JSON, nullable=False, default=list)
    allow_file_uploads = Column(Boolean, nullable=False)
    max_open_browsers = Column(Integer, nullable=False)
    browser_minutes = Column(Integer, nullable=False)
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.datetime.utcnow)
    turned_off_by = Column(String, nullable=True)
    turned_off_at = Column(DateTime, nullable=True)


class OrganizationEmbedSettingsModel(Base):
    __tablename__ = "organization_embed_settings"

    organization_id = Column(String, ForeignKey("organizations.organization_id"), primary_key=True)
    # No longer read; kept so pods still running the allowlist code can read and write the row during a rollout.
    allowed_parent_origins = Column(JSON, nullable=False, default=list)
    allowed_browsing_hosts = Column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    allow_file_uploads = Column(Boolean, nullable=False, default=True, server_default=sqlalchemy.true())
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class EmbedTokenRedemptionModel(Base):
    __tablename__ = "embed_token_redemptions"

    token_id = Column(String, primary_key=True)
    organization_id = Column(String, nullable=False)
    expires_at = Column(DateTime, nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class EmployeeModel(SoftDeleteMixin, Base):
    __tablename__ = "employees"
    __table_args__ = (
        UniqueConstraint("workflow_permanent_id", name="uq_employees_workflow_permanent_id"),
        Index("ix_employees_org_created_at", "organization_id", "created_at"),
    )

    employee_id = Column(String, primary_key=True, default=generate_employee_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    name = Column(String, nullable=False)
    title = Column(String, nullable=False)
    # One of the ready-made pictures. Empty when the customer brought their own.
    picture_key = Column(String, nullable=True)
    picture = deferred(Column(LargeBinary, nullable=True))
    # Part of the picture's public address: nobody can guess it, and it changes with the picture.
    picture_sha256 = Column(String, nullable=True)
    role_id = Column(String, nullable=True)
    status = Column(String, nullable=False, default="training", server_default="training")
    created_by = Column(String, nullable=False)
    # The version in force: its number, its lines, and who saved it when. An older one that a run has used is in the
    # versions of the agent.
    responsibilities = Column(JSON, nullable=False)
    workflow_permanent_id = Column(String, nullable=True)
    # Every run starts exactly this version, so a version that was saved another way never runs.
    workflow_version = Column(Integer, nullable=True)
    model = Column(String, nullable=True)
    monthly_budget_credits = Column(Integer, nullable=False, default=100000, server_default="100000")
    reminder_minutes = Column(Integer, nullable=False, default=15, server_default="15")
    cancel_minutes = Column(Integer, nullable=False, default=1440, server_default="1440")
    time_zone = Column(String, nullable=False)
    signature_says_ai = Column(Boolean, nullable=False, default=True, server_default=sqlalchemy.true())
    started_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class EmployeeCaseModel(Base):
    __tablename__ = "employee_cases"
    __table_args__ = (
        UniqueConstraint("employee_id", "external_key", name="uq_employee_cases_employee_external_key"),
        Index("ix_employee_cases_org_employee_modified_at", "organization_id", "employee_id", "modified_at"),
        Index(
            "ix_employee_cases_waiting_wake_at",
            "wake_at",
            postgresql_where=text("state = 'waiting' AND wake_at IS NOT NULL"),
            sqlite_where=text("state = 'waiting' AND wake_at IS NOT NULL"),
        ),
    )

    case_id = Column(String, primary_key=True, default=generate_employee_case_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    employee_id = Column(String, ForeignKey("employees.employee_id"), nullable=False)
    kind = Column(String, nullable=False)
    external_key = Column(String, nullable=False)
    title = Column(UnicodeText, nullable=True)
    state = Column(String, nullable=False, default="open", server_default="open")
    waiting_for = Column(String, nullable=True)
    wake_at = Column(DateTime, nullable=True)
    approved_sender = Column(String, nullable=True)
    notes = Column(UnicodeText, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )


class EmployeeRunHistoryModel(Base):
    """Everything that is said and done in a case. A question is an entry, and its answer is another one."""

    __tablename__ = "employee_run_history"
    __table_args__ = (
        Index(
            "ux_employee_run_history_employee_dedupe_key",
            "employee_id",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL"),
            sqlite_where=text("dedupe_key IS NOT NULL"),
        ),
        Index("ix_employee_run_history_case_created_at", "case_id", "created_at"),
        Index("ix_employee_run_history_org_employee_created_at", "organization_id", "employee_id", "created_at"),
        Index(
            "ix_employee_run_history_open",
            "organization_id",
            "employee_id",
            postgresql_where=text("status = 'open'"),
            sqlite_where=text("status = 'open'"),
        ),
    )

    entry_id = Column(String, primary_key=True, default=generate_employee_entry_id)
    organization_id = Column(String, ForeignKey("organizations.organization_id"), nullable=False)
    employee_id = Column(String, ForeignKey("employees.employee_id"), nullable=False)
    case_id = Column(String, ForeignKey("employee_cases.case_id"), nullable=False)
    kind = Column(String, nullable=False)
    written_by = Column(String, nullable=False)
    text = Column(UnicodeText, nullable=True)
    data = Column(JSON(none_as_null=True), nullable=True)
    status = Column(String, nullable=True)
    # Only for a question: the exact call that waits for a yes, when Skyvern reminds the person of the question, and
    # when it cancels the question.
    asked_step = Column(JSON(none_as_null=True), nullable=True)
    remind_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    # No foreign key, as in uploaded_files.run_id.
    workflow_run_id = Column(String, nullable=True)
    dedupe_key = Column(String, nullable=True)
    read_by_run_id = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    modified_at = Column(
        DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )
