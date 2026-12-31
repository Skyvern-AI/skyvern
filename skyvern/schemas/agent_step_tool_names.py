AGENT_STEP_TOOL_NAMES = frozenset(
    {
        "browser_task",
        "code",
        "data_export",
        "download_to_s3",
        "email_inbox",
        "fail",
        "file_download",
        "file_upload",
        "file_url_parser",
        "finish",
        "http_request",
        "human_interaction",
        "load_skill",
        "login",
        "page_click",
        "page_extract",
        "page_fill",
        "page_goto",
        "pdf_fill",
        "print_page",
        "read_run_data",
        "send_email",
        "split_pdf",
        "text_prompt",
        "upload_to_s3",
        "wait",
        "web_search",
    }
)
# Tools that drive the browser, whose destinations no per-argument approval can bound yet.
BROWSER_TOOL_NAMES = frozenset(
    {
        "browser_task",
        "file_download",
        "login",
        "page_click",
        "page_extract",
        "page_fill",
        "page_goto",
        "print_page",
    }
)
# Offered whatever the step's list says: none runs a block or acts on the page.
ALWAYS_OFFERED_TOOLS = frozenset({"fail", "finish", "read_run_data"})
LEGACY_AGENT_STEP_TOOL_NAMES = {
    "pdf_parser": "file_url_parser",
    "google_sheets_read": "google_sheets__read_rows",
    "google_sheets_write": "google_sheets__write_rows",
}
# The built-in catalog actions a step may list, as "<integration id>__<action id>"; a names-only copy so this module
# need not import the catalog. agent_step_tools.py raises at import if it differs from the catalog.
CATALOG_TOOL_NAMES = frozenset(
    {
        "gmail__archive_email",
        "gmail__label_email",
        "gmail__mark_email_read",
        "gmail__move_email",
        "gmail__read_inbox",
        "gmail__send_email",
        "outlook__send_email",
        "google_calendar__add_guests",
        "google_calendar__create_event",
        "google_calendar__find_events",
        "google_calendar__get_event",
        "google_drive__create_folder",
        "google_drive__create_file",
        "google_drive__download_files",
        "google_drive__list_folder",
        "google_drive__move_file",
        "google_drive__read_file",
        "google_drive__search",
        "google_drive__download_from_drive",
        "google_drive__upload_files",
        "google_sheets__read_rows",
        "google_sheets__write_rows",
        "onedrive__create_folder",
        "onedrive__download_files",
        "onedrive__list_folder",
        "onedrive__upload_files",
        "outlook__archive_email",
        "outlook__label_email",
        "outlook__mark_email_read",
        "outlook__move_email",
        "outlook__read_inbox",
        "powerbi__query",
    }
)


def catalog_tool_name(integration_id: str, action_id: str) -> str:
    return f"{integration_id}__{action_id}"


def is_known_tool_name(name: str) -> bool:
    return name in AGENT_STEP_TOOL_NAMES or name in CATALOG_TOOL_NAMES


def current_tool_names(names: list[str]) -> list[str]:
    return list(dict.fromkeys(LEGACY_AGENT_STEP_TOOL_NAMES.get(name, name) for name in names))
