import { ProxyLocation, RunEngine } from "@/api/types";
import {
  AgentStepApprovedDestinations,
  CodeBlockDataSchema,
  CodeBlockStep,
  CredentialFallbackTrigger,
  CredentialSelectionStrategy,
  EmailBodyFormat,
  EmailOrganizeAction,
  EmailTransport,
  PrintPageCaptureFormat,
  WorkflowBlockDocFields,
  WorkflowBlockType,
  WorkflowModel,
  WorkflowRetryPolicy,
} from "./workflowTypes";

export type WorkflowCreateYAMLRequest = {
  title: string;
  description?: string | null;
  proxy_location?: ProxyLocation | null;
  webhook_callback_url?: string | null;
  persist_browser_session?: boolean;
  reuse_browser_session?: boolean;
  pin_saved_session_ip?: boolean;
  browser_profile_id?: string | null;
  browser_profile_key?: string | null;
  model?: WorkflowModel | null;
  totp_identifier?: string | null;
  totp_verification_url?: string | null;
  workflow_definition: WorkflowDefinitionYAML;
  is_saved_task?: boolean;
  max_screenshot_scrolls?: number | null;
  max_elapsed_time_minutes?: number | null;
  extra_http_headers?: Record<string, string> | null;
  cdp_connect_headers?: Record<string, string> | null;
  status?: string | null;
  run_with?: string | null;
  browser_type?: string | null;
  cache_key?: string | null;
  ai_fallback?: boolean | null;
  enable_self_healing?: boolean | null;
  adaptive_caching?: boolean;
  generate_script_on_terminal?: boolean;
  code_version?: number | null;
  mask_secrets?: boolean | null;
  run_sequentially?: boolean;
  sequential_key?: string | null;
  folder_id?: string | null;
};

export type WorkflowDefinitionYAML = {
  retry_policy?: WorkflowRetryPolicy | null;
  version?: number | null;
  parameters: Array<ParameterYAML>;
  blocks: Array<BlockYAML>;
  finally_block_label?: string | null;
  workflow_system_prompt?: string | null;
  error_code_mapping?: Record<string, string> | null;
  completion_contract?: Record<string, unknown> | null;
  browser_settings?: Record<string, unknown> | null;
};

export type ParameterYAML =
  | WorkflowParameterYAML
  | BitwardenLoginCredentialParameterYAML
  | AWSSecretParameterYAML
  | BitwardenSensitiveInformationParameterYAML
  | BitwardenCreditCardDataParameterYAML
  | OnePasswordCredentialParameterYAML
  | AzureVaultCredentialParameterYAML
  | ContextParameterYAML
  | OutputParameterYAML
  | CredentialParameterYAML;

export type ParameterYAMLBase = {
  parameter_type: string;
  key: string;
  description?: string | null;
};

export type WorkflowParameterYAML = ParameterYAMLBase & {
  parameter_type: "workflow";
  workflow_parameter_type: string;
  default_value?: unknown;
  sensitivity?: "permissive" | "redacted" | "secret";
};

export type BitwardenLoginCredentialParameterYAML = ParameterYAMLBase & {
  parameter_type: "bitwarden_login_credential";
  bitwarden_collection_id: string | null;
  bitwarden_item_id: string | null;
  url_parameter_key: string | null;
  totp_identifier?: string | null;
  bitwarden_client_id_aws_secret_key: string;
  bitwarden_client_secret_aws_secret_key: string;
  bitwarden_master_password_aws_secret_key: string;
};

export type AWSSecretParameterYAML = ParameterYAMLBase & {
  parameter_type: "aws_secret";
  aws_key: string;
};

export type BitwardenSensitiveInformationParameterYAML = ParameterYAMLBase & {
  parameter_type: "bitwarden_sensitive_information";
  bitwarden_collection_id: string;
  bitwarden_identity_key: string;
  bitwarden_identity_fields: Array<string>;
  bitwarden_client_id_aws_secret_key: string;
  bitwarden_client_secret_aws_secret_key: string;
  bitwarden_master_password_aws_secret_key: string;
};

export type BitwardenCreditCardDataParameterYAML = ParameterYAMLBase & {
  parameter_type: "bitwarden_credit_card_data";

  // bitwarden ids for the credit card item
  bitwarden_collection_id: string;
  bitwarden_item_id: string;

  bitwarden_client_id_aws_secret_key: string;
  bitwarden_client_secret_aws_secret_key: string;
  bitwarden_master_password_aws_secret_key: string;
};

export type OnePasswordCredentialParameterYAML = ParameterYAMLBase & {
  parameter_type: "onepassword";
  vault_id: string;
  item_id: string;
  totp_field_name?: string | null;
  totp_identifier?: string | null;
};

export type AzureVaultCredentialParameterYAML = ParameterYAMLBase & {
  parameter_type: "azure_vault_credential";
  vault_name: string;
  username_key: string;
  password_key: string;
  totp_secret_key: string | null;
};

export type ContextParameterYAML = ParameterYAMLBase & {
  parameter_type: "context";
  source_parameter_key: string;
};

export type OutputParameterYAML = ParameterYAMLBase & {
  parameter_type: "output";
};

export type CredentialParameterYAML = ParameterYAMLBase & {
  parameter_type: "credential";
  credential_id: string;
  credential_ids?: Array<string> | null;
  selection_strategy?: CredentialSelectionStrategy | null;
  fallback_credential_ids?: Array<string> | null;
  fallback_trigger?: CredentialFallbackTrigger | null;
};

export type BlockYAML =
  | TaskBlockYAML
  | CodeBlockYAML
  | TextPromptBlockYAML
  | DownloadToS3BlockYAML
  | UploadToS3BlockYAML
  | FileUploadBlockYAML
  | SendEmailBlockYAML
  | FileUrlParserBlockYAML
  | ForLoopBlockYAML
  | WhileLoopBlockYAML
  | ConditionalBlockYAML
  | ValidationBlockYAML
  | HumanInteractionBlockYAML
  | DataExportBlockYAML
  | ActionBlockYAML
  | NavigationBlockYAML
  | ComputerUseBlockYAML
  | ExtractionBlockYAML
  | LoginBlockYAML
  | WaitBlockYAML
  | TerminateBlockYAML
  | AgentStepBlockYAML
  | FileDownloadBlockYAML
  | PDFParserBlockYAML
  | Taskv2BlockYAML
  | URLBlockYAML
  | HttpRequestBlockYAML
  | WebSearchBlockYAML
  | PrintPageBlockYAML
  | WorkflowTriggerBlockYAML
  | EmailInboxBlockYAML
  | GoogleSheetsReadBlockYAML
  | GoogleSheetsWriteBlockYAML
  | PowerBIQueryBlockYAML
  | PdfFillBlockYAML
  | SplitPdfBlockYAML
  | IntegrationActionBlockYAML;

export type BlockYAMLBase = WorkflowBlockDocFields & {
  block_type: WorkflowBlockType;
  label: string;
  continue_on_failure?: boolean;
  next_loop_on_failure?: boolean;
  next_block_label?: string | null;
  ignore_workflow_system_prompt?: boolean;
  notes?: string | null;
  trailing_notes?: string | null;
  description?: string | null;
};

export type TaskBlockYAML = BlockYAMLBase & {
  block_type: "task";
  complete_verification?: boolean;
  url: string | null;
  title?: string;
  navigation_goal: string | null;
  data_extraction_goal: string | null;
  data_schema: Record<string, unknown> | string | null;
  error_code_mapping: Record<string, string> | null;
  max_retries?: number;
  max_steps_per_run?: number | null;
  parameter_keys?: Array<string> | null;
  complete_on_download?: boolean;
  download_suffix?: string | null;
  totp_verification_url?: string | null;
  totp_identifier?: string | null;
  disable_cache: boolean;
  complete_criterion: string | null;
  terminate_criterion: string | null;
  include_action_history_in_verification: boolean;
  engine: RunEngine | null;
  engine_pinned?: boolean;
};

export type Taskv2BlockYAML = BlockYAMLBase & {
  block_type: "task_v2";
  url: string | null;
  prompt: string;
  totp_verification_url: string | null;
  totp_identifier: string | null;
  max_steps: number | null;
  max_iterations?: number;
  disable_cache: boolean;
};

export type ValidationBlockYAML = BlockYAMLBase & {
  block_type: "validation";
  complete_criterion: string | null;
  terminate_criterion: string | null;
  error_code_mapping: Record<string, string> | null;
  max_steps_per_run?: number | null;
  without_page_information?: boolean;
  parameter_keys?: Array<string> | null;
  engine: RunEngine | null;
  engine_pinned?: boolean;
};

export type HumanInteractionBlockYAML = BlockYAMLBase & {
  block_type: "human_interaction";

  instructions: string;
  positive_descriptor: string;
  negative_descriptor: string;
  timeout_seconds: number;

  sender: string;
  recipients: Array<string>;
  subject: string;
  body: string;
  body_format?: EmailBodyFormat;
};

export type DataExportBlockYAML = BlockYAMLBase & {
  block_type: "data_export";
  data: string;
  data_schema: Record<string, unknown>;
  file_name: string | null;
  parameter_keys?: Array<string> | null;
};

export type ActionBlockYAML = BlockYAMLBase & {
  block_type: "action";
  selector?: string | null;
  ai_fallback?: "fallback" | "proactive";
  url: string | null;
  title?: string;
  navigation_goal: string | null;
  error_code_mapping: Record<string, string> | null;
  max_retries?: number;
  max_steps_per_run?: number | null;
  parameter_keys?: Array<string> | null;
  complete_on_download?: boolean;
  download_suffix?: string | null;
  totp_verification_url?: string | null;
  totp_identifier?: string | null;
  disable_cache: boolean;
  engine: RunEngine | null;
  engine_pinned?: boolean;
};

export type NavigationBlockYAML = BlockYAMLBase & {
  block_type: "navigation";
  complete_verification?: boolean;
  complete_criterion_is_untrusted?: boolean;
  url: string | null;
  title?: string;
  navigation_goal: string | null;
  error_code_mapping: Record<string, string> | null;
  max_retries?: number;
  max_steps_per_run?: number | null;
  parameter_keys?: Array<string> | null;
  complete_on_download?: boolean;
  download_suffix?: string | null;
  totp_verification_url?: string | null;
  totp_identifier?: string | null;
  disable_cache: boolean;
  complete_criterion: string | null;
  terminate_criterion: string | null;
  engine: RunEngine | null;
  engine_pinned?: boolean;
  model: WorkflowModel | null;
  include_action_history_in_verification: boolean;
};

export type ComputerUseBlockYAML = BlockYAMLBase & {
  block_type: "computer_use";
  navigation_goal: string;
  engine?: RunEngine;
  max_retries?: number;
  max_steps_per_run?: number | null;
  parameter_keys?: Array<string> | null;
  complete_criterion?: string | null;
  terminate_criterion?: string | null;
  model: WorkflowModel | null;
};

export type ExtractionBlockYAML = BlockYAMLBase & {
  block_type: "extraction";
  url: string | null;
  title?: string;
  data_extraction_goal: string | null;
  data_schema: Record<string, unknown> | string | null;
  max_retries?: number;
  max_steps_per_run?: number | null;
  parameter_keys?: Array<string> | null;
  disable_cache: boolean;
  engine: RunEngine | null;
  engine_pinned?: boolean;
  export_enabled?: boolean;
  export_data_schema?: Record<string, unknown> | null;
  export_file_name?: string | null;
  export_records?: string | null;
};

export type LoginBlockYAML = BlockYAMLBase & {
  block_type: "login";
  complete_verification?: boolean;
  skip_saved_profile?: boolean;
  url: string | null;
  title?: string;
  navigation_goal: string | null;
  error_code_mapping: Record<string, string> | null;
  max_retries?: number;
  max_steps_per_run?: number | null;
  parameter_keys?: Array<string> | null;
  totp_verification_url?: string | null;
  totp_identifier?: string | null;
  disable_cache: boolean;
  complete_criterion: string | null;
  terminate_criterion: string | null;
  include_action_history_in_verification: boolean;
  engine: RunEngine | null;
  engine_pinned?: boolean;
};

export type WaitBlockYAML = BlockYAMLBase & {
  block_type: "wait";
  wait_sec?: number;
};

export type TerminateBlockYAML = BlockYAMLBase & {
  block_type: "terminate";
  reason: string;
  error_code: string | null;
};

export type AgentStepBlockYAML = BlockYAMLBase & {
  block_type: "agent_step";
  prompt: string;
  data_schema: Record<string, unknown> | string | null;
  max_turns: number;
  model?: WorkflowModel | null;
  tools?: Array<string> | null;
  error_code_mapping?: Record<string, string> | null;
  approved_destinations?: Record<string, AgentStepApprovedDestinations> | null;
  allow_open_destinations_after_private_read?: boolean;
  parameter_keys?: Array<string> | null;
};

export type FileDownloadBlockYAML = BlockYAMLBase & {
  block_type: "file_download";
  download_target?: "website" | "s3" | "azure" | "google_drive" | "sftp";
  path?: string | null;
  prompt?: string | null;
  s3_bucket?: string | null;
  region_name?: string | null;
  endpoint_url?: string | null;
  aws_access_key_id?: string | null;
  aws_secret_access_key?: string | null;
  azure_storage_account_name?: string | null;
  azure_storage_account_key?: string | null;
  azure_tenant_id?: string | null;
  azure_client_id?: string | null;
  azure_client_secret?: string | null;
  azure_blob_container_name?: string | null;
  google_credential_id?: string | null;
  google_drive_folder_id?: string | null;
  sftp_host?: string | null;
  sftp_port?: number | null;
  sftp_username?: string | null;
  sftp_password?: string | null;
  sftp_private_key?: string | null;
  sftp_private_key_passphrase?: string | null;
  sftp_remote_path?: string | null;
  sftp_host_key?: string | null;
  sftp_source_path?: string | null;
  continue_on_empty?: boolean;
  url: string | null;
  title?: string;
  navigation_goal: string | null;
  error_code_mapping: Record<string, string> | null;
  max_retries?: number;
  max_steps_per_run?: number | null;
  parameter_keys?: Array<string> | null;
  download_suffix?: string | null;
  totp_verification_url?: string | null;
  totp_identifier?: string | null;
  disable_cache: boolean;
  engine: RunEngine | null;
  engine_pinned?: boolean;
  download_timeout?: number | null;
};

export type CodeBlockYAML = BlockYAMLBase & {
  block_type: "code";
  code: string;
  parameter_keys?: Array<string> | null;
  error_code_mapping: Record<string, string> | null;
  prompt?: string | null;
  steps?: Array<CodeBlockStep> | null;
  data_schema?: CodeBlockDataSchema;
  user_owned_goal?: boolean | null;
  goal_needs_regeneration?: boolean | null;
  code_edited_by_hand?: boolean | null;
  totp_verification_url?: string | null;
};

export type TextPromptBlockYAML = BlockYAMLBase & {
  block_type: "text_prompt";
  llm_key?: string | null;
  prompt: string;
  json_schema?: Record<string, unknown> | null;
  parameter_keys?: Array<string> | null;
};

export type DownloadToS3BlockYAML = BlockYAMLBase & {
  block_type: "download_to_s3";
  url: string;
};

export type UploadToS3BlockYAML = BlockYAMLBase & {
  block_type: "upload_to_s3";
  path?: string | null;
};

export type FileUploadBlockYAML = BlockYAMLBase & {
  block_type: "file_upload";
  path?: string | null;
  prompt?: string | null;
  storage_type: string;
  s3_bucket: string;
  region_name: string;
  endpoint_url?: string | null;
  aws_access_key_id: string;
  aws_secret_access_key: string;
  azure_storage_account_name?: string | null;
  azure_storage_account_key?: string | null;
  azure_tenant_id?: string | null;
  azure_client_id?: string | null;
  azure_client_secret?: string | null;
  azure_blob_container_name?: string | null;
  google_credential_id?: string | null;
  google_drive_folder_id?: string | null;
  google_drive_save_as_sheet?: boolean;
  sftp_host?: string | null;
  sftp_port?: number | null;
  sftp_username?: string | null;
  sftp_password?: string | null;
  sftp_private_key?: string | null;
  sftp_private_key_passphrase?: string | null;
  sftp_remote_path?: string | null;
  sftp_host_key?: string | null;
};

export type SendEmailBlockYAML = BlockYAMLBase & {
  block_type: "send_email";

  smtp_host_secret_parameter_key?: string;
  smtp_port_secret_parameter_key?: string;
  smtp_username_secret_parameter_key?: string;
  smtp_password_secret_parameter_key?: string;

  custom_smtp_host?: string | null;
  custom_smtp_port?: number | null;
  custom_smtp_username?: string | null;
  custom_smtp_password?: string | null;

  sender: string;
  recipients: Array<string>;
  subject: string;
  body: string;
  body_format?: EmailBodyFormat;
  file_attachments?: Array<string> | null;
  transport?: EmailTransport | null;
  credential_id?: string | null;
  credential_source?: "native" | "nango";
  connection_id?: string | null;
  cc?: Array<string>;
  bcc?: Array<string>;
  reply_to_message_id?: string | null;
};

export type FileUrlParserBlockYAML = BlockYAMLBase & {
  block_type: "file_url_parser";
  file_url: string;
  file_type: "auto_detect" | "csv" | "excel" | "pdf" | "image" | "docx" | "zip";
  json_schema?: Record<string, unknown> | null;
  worksheet?: string | null;
  force_ocr?: boolean;
};

export type ForLoopBlockYAML = BlockYAMLBase & {
  block_type: "for_loop";
  loop_over_parameter_key?: string;
  loop_blocks: Array<BlockYAML>;
  loop_variable_reference: string | null;
  complete_if_empty: boolean;
  data_schema?: Record<string, unknown> | string | null;
};

export type WhileLoopBlockYAML = BlockYAMLBase & {
  block_type: "while_loop";
  loop_blocks: Array<BlockYAML>;
  condition: BranchCriteriaYAML;
};

export type BranchCriteriaYAML = {
  criteria_type: string;
  expression: string;
  description?: string | null;
};

export type BranchConditionYAML = {
  id: string;
  criteria: BranchCriteriaYAML | null;
  next_block_label: string | null;
  description?: string | null;
  is_default: boolean;
};

export type ConditionalBlockYAML = BlockYAMLBase & {
  block_type: "conditional";
  branch_conditions: Array<BranchConditionYAML>;
};

export type PDFParserBlockYAML = BlockYAMLBase & {
  block_type: "pdf_parser";
  file_url: string;
  json_schema: Record<string, unknown> | null;
};

export type URLBlockYAML = BlockYAMLBase & {
  block_type: "goto_url";
  url: string;
};

export type WebSearchBlockYAML = BlockYAMLBase & {
  block_type: "web_search";
  model?: WorkflowModel | null;
  query: string;
  provider: "auto" | "google" | "exa";
  num_results: number;
  prompt: string | null;
  error_code_mapping: Record<string, string> | null;
  no_results_error_code: string | null;
  no_match_error_code: string | null;
  json_schema: Record<string, unknown> | null;
  parameter_keys?: Array<string> | null;
};

export type HttpRequestBlockYAML = BlockYAMLBase & {
  block_type: "http_request";
  method: string;
  url: string | null;
  headers: Record<string, string> | null;
  body: Record<string, unknown> | null;
  files?: Record<string, string> | null; // Dictionary mapping field names to file paths/URLs
  timeout: number;
  follow_redirects: boolean;
  parameter_keys?: Array<string> | null;
  download_filename?: string | null;
  save_response_as_file?: boolean;
  secret_response_paths?: Array<string> | null;
  max_retries?: number;
  retry_delay_seconds?: number;
  retry_non_idempotent?: boolean;
};

export type PrintPageBlockYAML = BlockYAMLBase & {
  block_type: "print_page";
  capture_format?: PrintPageCaptureFormat;
  include_timestamp: boolean;
  custom_filename: string | null;
  format: string;
  landscape: boolean;
  print_background: boolean;
  parameter_keys?: Array<string> | null;
};

export type WorkflowTriggerBlockYAML = BlockYAMLBase & {
  block_type: "workflow_trigger";
  workflow_permanent_id: string;
  payload: Record<string, unknown> | null;
  wait_for_completion: boolean;
  browser_session_id?: string | null;
  use_parent_browser_session?: boolean;
  parameter_keys?: Array<string> | null;
};

export type EmailInboxBlockYAML = BlockYAMLBase & {
  block_type: "email_inbox";
  email_client: "gmail" | "outlook";
  credential_id: string | null;
  credential_source?: "native" | "nango";
  connection_id?: string | null;
  folder: string;
  prompt: string;
  sender: string | null;
  subject: string | null;
  newer_than_days: number | null;
  max_results: number;
  include_body: boolean;
  download_attachments: boolean;
  message_id?: string | null;
  trigger_email?: boolean;
  organize_action?: EmailOrganizeAction | null;
  organize_label?: string | null;
  unread_only?: boolean;
  skip_label?: string | null;
  received_since_run_start?: boolean;
  received_after?: string | null;
  max_wait_seconds?: number | null;
  skip_known_senders?: boolean;
  skip_senders?: Array<string>;
  checked_label?: string | null;
  parameter_keys?: Array<string> | null;
};

export type GoogleSheetsReadBlockYAML = BlockYAMLBase & {
  block_type: "google_sheets_read";
  spreadsheet_url: string;
  sheet_name: string | null;
  range: string | null;
  credential_id: string | null;
  has_header_row: boolean;
  parameter_keys?: Array<string> | null;
};

export type GoogleSheetsWriteBlockYAML = BlockYAMLBase & {
  block_type: "google_sheets_write";
  spreadsheet_url: string;
  sheet_name: string | null;
  range: string | null;
  credential_id: string | null;
  write_mode: "append" | "update";
  values: string;
  column_mapping: Record<string, string> | null;
  create_sheet_if_missing?: boolean;
  parameter_keys?: Array<string> | null;
};

export type PowerBIQueryBlockYAML = BlockYAMLBase & {
  block_type: "powerbi_query";
  credential_source?: "native" | "nango";
  connection_id: string;
  dataset_id: string;
  query: string;
  max_rows: number;
  parameter_keys?: Array<string> | null;
};

export type PdfFillBlockYAML = BlockYAMLBase & {
  block_type: "pdf_fill";
  file_url: string;
  prompt: string;
  payload: Record<string, unknown> | Array<unknown> | string | null;
  llm_key?: string | null;
  parameter_keys?: Array<string> | null;
};

export type SplitPdfBlockYAML = BlockYAMLBase & {
  block_type: "split_pdf";
  file_url: string;
  prompt: string;
  llm_key?: string | null;
  parameter_keys?: Array<string> | null;
};

export type IntegrationActionBlockYAML = BlockYAMLBase & {
  block_type: "integration_action";
  integration_id: string;
  action_id: string;
  connection_id: string | null;
  inputs: Record<string, unknown>;
  parameter_keys?: Array<string> | null;
};
