import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

import skyvern.forge.sdk.ember.tools.integrations as ember_integrations
from skyvern.cli.mcp_tools import mcp as skyvern_mcp
from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.ember.agent import _make_agent_result
from skyvern.forge.sdk.ember.browser_ablation import (
    REPAIR_PROBE_MODES,
    EmberBrowserCodeMode,
    EmberEvalMode,
    resolve_ember_tool_surface,
    surface_runs_blocks,
)
from skyvern.forge.sdk.ember.context import USER_FACING_REASON_PARAM, EmberContext
from skyvern.forge.sdk.ember.request_policy import RequestPolicy, _ground_user_provided_sites
from skyvern.forge.sdk.ember.tools import (
    _LIST_INTEGRATIONS_RUN_GUIDANCE,
    _build_skyvern_mcp_overlays,
    ember_native_tools,
    get_skyvern_mcp_alias_map,
    list_integrations_tool,
    offer_demonstration_tool,
)
from skyvern.forge.sdk.ember.tools.integrations import (
    _list_integrations,
    _read_google_sheet,
    _request_connection,
)
from skyvern.forge.sdk.integrations import catalog
from skyvern.forge.sdk.integrations.catalog import integrations_for_org, page_payload, serialize_oauth_account
from skyvern.forge.sdk.schemas.ember_turn_outcome import ResponseKind, TurnOutcome
from skyvern.forge.sdk.schemas.google_oauth import GoogleOAuthCredentialBase
from skyvern.forge.sdk.schemas.microsoft_oauth import MicrosoftOAuthCredentialBase
from skyvern.forge.sdk.schemas.organizations import BitwardenCredential, BitwardenOrganizationAuthToken
from skyvern.forge.sdk.services.request_principal import AuthKind, RequestPrincipal
from skyvern.forge.sdk.settings_manager import SettingsManager
from tests.unit.ember_test_helpers import make_ember_ctx

ORGANIZATION_ID = "o_test_org"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
GMAIL_READ_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
DRIVE_METADATA_SCOPE = "https://www.googleapis.com/auth/drive.metadata.readonly"

TOKEN_FIELD_NAMES = (
    "access_token",
    "refresh_token",
    "token",
    "client_secret",
    "secret",
    "id_token",
    "encrypted_refresh_token",
)


def _google(**overrides: object) -> GoogleOAuthCredentialBase:
    defaults = {
        "id": "goac_1",
        "organization_id": ORGANIZATION_ID,
        "credential_name": "Sheets account",
        "state": "active",
        "scopes_requested": ["https://www.googleapis.com/auth/spreadsheets"],
        "scopes_granted": ["https://www.googleapis.com/auth/spreadsheets"],
        "created_at": datetime(2026, 6, 19, tzinfo=UTC),
        "modified_at": datetime(2026, 6, 19, tzinfo=UTC),
    }
    return GoogleOAuthCredentialBase(**{**defaults, **overrides})


def _microsoft(**overrides: object) -> MicrosoftOAuthCredentialBase:
    defaults = {
        "id": "msoac_1",
        "organization_id": ORGANIZATION_ID,
        "credential_name": "Outlook account",
        "state": "active",
        "scopes_requested": ["Mail.Send"],
        "scopes_granted": ["Mail.Send"],
        "created_at": datetime(2026, 6, 19, tzinfo=UTC),
        "modified_at": datetime(2026, 6, 19, tzinfo=UTC),
    }
    return MicrosoftOAuthCredentialBase(**{**defaults, **overrides})


SKYVERN_ENTRY_IDS = [
    "google_sheets",
    "gmail",
    "outlook",
    "twilio",
    "google_drive",
    "mcp",
    "onepassword",
    "bitwarden",
    "azure_key_vault",
    "custom_credential_service",
    "powerbi",
    "email_forwarding",
]
SENTINELS = (
    "SENTINEL-gmail-access-token",
    "SENTINEL-gmail-refresh-token",
    "SENTINEL-bitwarden-master-password",
    "SENTINEL-instance-onepassword-token",
)


class _TokenBearingGoogleCredential(GoogleOAuthCredentialBase):
    access_token: str
    refresh_token: str


@dataclass
class _OrgState:
    google: list[GoogleOAuthCredentialBase] = field(default_factory=list)
    microsoft: list[MicrosoftOAuthCredentialBase] = field(default_factory=list)
    configured: set[OrganizationAuthTokenType] = field(default_factory=set)
    stored_tokens: dict[OrganizationAuthTokenType, BitwardenOrganizationAuthToken] = field(default_factory=dict)
    failing: set[str] = field(default_factory=set)
    stalled: set[str] = field(default_factory=set)


@pytest.fixture
def org(monkeypatch: pytest.MonkeyPatch) -> _OrgState:
    state = _OrgState()
    never_set = asyncio.Event()

    async def google(organization_id: str) -> list[GoogleOAuthCredentialBase]:
        assert organization_id == ORGANIZATION_ID
        if "google" in state.failing:
            raise RuntimeError("google listing failed")
        return state.google

    async def microsoft(organization_id: str, *, user_id: str | None = None) -> list[MicrosoftOAuthCredentialBase]:
        assert organization_id == ORGANIZATION_ID
        if "microsoft" in state.failing:
            raise RuntimeError("microsoft listing failed")
        if "microsoft" in state.stalled:
            await never_set.wait()
        return state.microsoft

    async def has_valid(organization_id: str, token_type: OrganizationAuthTokenType) -> bool:
        return token_type in state.configured or token_type in state.stored_tokens

    async def get_valid(organization_id: str, token_type: str) -> BitwardenOrganizationAuthToken | None:
        return state.stored_tokens.get(OrganizationAuthTokenType(token_type))

    monkeypatch.setattr(catalog.google_oauth_service, "get_visible_credentials_for_org", google)
    monkeypatch.setattr(catalog.microsoft_oauth_service, "get_visible_credentials_for_org", microsoft)
    monkeypatch.setattr(app.DATABASE.organizations, "has_valid_org_auth_token", has_valid)
    monkeypatch.setattr(app.DATABASE.organizations, "get_valid_org_auth_token", get_valid)
    monkeypatch.setattr(catalog.settings, "OP_SERVICE_ACCOUNT_TOKEN", None)
    monkeypatch.setattr(app, "AGENT_FUNCTION", AgentFunction())
    monkeypatch.setattr(app.AGENT_FUNCTION, "is_onepassword_instance_default_allowed", AsyncMock(return_value=False))
    monkeypatch.setattr(SettingsManager.get_settings(), "TWILIO_SMS_2FA_ENABLED", False)
    monkeypatch.setattr(catalog, "ACCOUNT_READ_TIMEOUT_SECONDS", 0.05)
    return state


def _by_id(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["id"]: entry for entry in result["data"]["integrations"]}


@pytest.mark.asyncio
async def test_lists_every_entry_with_gmail_and_bitwarden_accounts_and_no_secret(
    org: _OrgState, monkeypatch: pytest.MonkeyPatch
) -> None:
    org.google = [
        _TokenBearingGoogleCredential(
            id="goac_gmail",
            organization_id=ORGANIZATION_ID,
            credential_name="Inbox",
            email_address="inbox@example.com",
            state="active",
            scopes_requested=[GMAIL_READ_SCOPE],
            scopes_granted=[GMAIL_READ_SCOPE],
            created_at=datetime(2026, 6, 19, tzinfo=UTC),
            modified_at=datetime(2026, 6, 19, tzinfo=UTC),
            access_token="SENTINEL-gmail-access-token",
            refresh_token="SENTINEL-gmail-refresh-token",
        )
    ]
    org.stored_tokens = {
        OrganizationAuthTokenType.bitwarden_credential: BitwardenOrganizationAuthToken(
            id="oat_bitwarden",
            organization_id=ORGANIZATION_ID,
            token_type=OrganizationAuthTokenType.bitwarden_credential,
            valid=True,
            created_at=datetime(2026, 6, 19, tzinfo=UTC),
            modified_at=datetime(2026, 6, 19, tzinfo=UTC),
            credential=BitwardenCredential(
                email="vault@example.com", master_password="SENTINEL-bitwarden-master-password"
            ),
        )
    }
    monkeypatch.setattr(catalog.settings, "OP_SERVICE_ACCOUNT_TOKEN", "SENTINEL-instance-onepassword-token")

    result = await _list_integrations({}, SimpleNamespace(organization_id=ORGANIZATION_ID))
    page = [page_payload(entry) for entry in await integrations_for_org(ORGANIZATION_ID)]

    entries = _by_id(result)
    assert list(entries) == SKYVERN_ENTRY_IDS
    assert result["data"]["count"] == len(SKYVERN_ENTRY_IDS)
    assert entries["gmail"]["accounts"] == [
        {
            "connection_id": "goac_gmail",
            "provider": "google",
            "name": "Inbox",
            "email_address": "inbox@example.com",
            "state": "active",
            "scopes_granted": [GMAIL_READ_SCOPE],
        }
    ]
    assert entries["bitwarden"]["accounts"] == [{"provider": "bitwarden", "state": "active"}]
    assert entries["google_sheets"]["accounts"] == []
    assert entries["azure_key_vault"]["accounts"] == []
    assert entries["powerbi"]["status"] == "comingSoon"
    drive_actions = {action["id"]: action for action in entries["google_drive"]["actions"]}
    assert drive_actions["list_folder"]["credential_backends"] == ["native", "nango"]
    assert drive_actions["list_folder"]["drive_hop_operations"] == ["list"]
    assert drive_actions["upload_files"]["credential_backends"] == ["native"]
    assert entries["mcp"]["accounts"] is None
    for serialized in (json.dumps(result), json.dumps(page)):
        for sentinel in SENTINELS:
            assert sentinel not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("org_token", "instance_token", "allowed", "expected"),
    [
        (True, "instance-token", True, [{"provider": "onepassword", "state": "active", "source": "organization"}]),
        (False, "instance-token", True, [{"provider": "onepassword", "state": "active", "source": "instance_default"}]),
        (False, "instance-token", False, []),
        (False, None, True, []),
    ],
)
async def test_onepassword_reports_the_token_the_status_route_would_use(
    org: _OrgState,
    monkeypatch: pytest.MonkeyPatch,
    org_token: bool,
    instance_token: str | None,
    allowed: bool,
    expected: list[dict[str, str]],
) -> None:
    if org_token:
        org.configured = {OrganizationAuthTokenType.onepassword_service_account}
    monkeypatch.setattr(catalog.settings, "OP_SERVICE_ACCOUNT_TOKEN", instance_token)
    monkeypatch.setattr(app.AGENT_FUNCTION, "is_onepassword_instance_default_allowed", AsyncMock(return_value=allowed))

    result = await _list_integrations({}, SimpleNamespace(organization_id=ORGANIZATION_ID))

    assert _by_id(result)["onepassword"]["accounts"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["failing", "stalled"])
async def test_a_failing_or_stalled_account_source_marks_only_its_own_entries(org: _OrgState, failure: str) -> None:
    org.google = [_google()]
    setattr(org, failure, {"microsoft"})

    entries = _by_id(await _list_integrations({}, SimpleNamespace(organization_id=ORGANIZATION_ID)))

    assert entries["outlook"]["accounts"] is None
    assert entries["outlook"]["accounts_unavailable"] == "read_failed"
    assert [account["connection_id"] for account in entries["google_sheets"]["accounts"]] == ["goac_1"]
    assert "accounts_unavailable" not in entries["google_sheets"]


@pytest.mark.asyncio
async def test_ember_passes_only_the_trusted_human_to_microsoft_account_lookup(
    org: _OrgState, monkeypatch: pytest.MonkeyPatch
) -> None:
    org.microsoft = []
    monkeypatch.setattr(
        catalog,
        "SKYVERN_INTEGRATIONS",
        tuple(
            entry.model_copy(update={"status": "live"}) if entry.id == "powerbi" else entry
            for entry in catalog.SKYVERN_INTEGRATIONS
        ),
    )
    microsoft_reader = AsyncMock(return_value=[])
    monkeypatch.setattr(catalog.microsoft_oauth_service, "get_visible_credentials_for_org", microsoft_reader)
    monkeypatch.setattr(
        ember_integrations,
        "get_request_principal",
        lambda: RequestPrincipal(ORGANIZATION_ID, AuthKind.bearer, user_id="trusted_user"),
    )

    result = await _list_integrations({}, SimpleNamespace(organization_id=ORGANIZATION_ID))

    microsoft_reader.assert_awaited_once_with(ORGANIZATION_ID, user_id="trusted_user")
    assert _by_id(result)["powerbi"]["accounts"] == []


@pytest.mark.asyncio
async def test_ember_keeps_org_outlook_and_hides_unowned_powerbi_for_synthetic_principal(
    org: _OrgState, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        catalog,
        "SKYVERN_INTEGRATIONS",
        tuple(
            entry.model_copy(update={"status": "live"}) if entry.id == "powerbi" else entry
            for entry in catalog.SKYVERN_INTEGRATIONS
        ),
    )
    outlook = _microsoft(id="msoac_outlook", scopes_requested=["Mail.Read"], scopes_granted=["Mail.Read"])
    microsoft_reader = AsyncMock(return_value=[outlook])
    monkeypatch.setattr(catalog.microsoft_oauth_service, "get_visible_credentials_for_org", microsoft_reader)
    monkeypatch.setattr(
        ember_integrations,
        "get_request_principal",
        lambda: RequestPrincipal(ORGANIZATION_ID, AuthKind.api_key, user_id=f"{ORGANIZATION_ID}_user"),
    )

    result = await _list_integrations({}, SimpleNamespace(organization_id=ORGANIZATION_ID))

    microsoft_reader.assert_awaited_once_with(ORGANIZATION_ID, user_id=None)
    entries = _by_id(result)
    assert [account["connection_id"] for account in entries["outlook"]["accounts"]] == [outlook.id]
    assert entries["powerbi"]["accounts"] == []
    assert "powerbi_owner" not in json.dumps(result)


@pytest.mark.asyncio
async def test_ember_lists_coming_soon_integrations_with_their_status(monkeypatch: pytest.MonkeyPatch) -> None:
    powerbi = next(entry for entry in catalog.SKYVERN_INTEGRATIONS if entry.id == "powerbi")
    monkeypatch.setattr(
        ember_integrations,
        "integrations_for_org",
        AsyncMock(return_value=[powerbi.model_copy(update={"status": "comingSoon"})]),
    )
    monkeypatch.setattr(ember_integrations, "get_request_principal", lambda: None)

    entries = _by_id(await _list_integrations({}, SimpleNamespace(organization_id=ORGANIZATION_ID)))

    assert entries["powerbi"]["status"] == "comingSoon"


@pytest.mark.parametrize(
    ("requested", "granted", "expected_entries"),
    [
        ([SHEETS_SCOPE], [SHEETS_SCOPE], {"google_sheets"}),
        ([SHEETS_SCOPE, DRIVE_METADATA_SCOPE], [], {"google_sheets"}),
        ([], [SHEETS_SCOPE], {"google_sheets"}),
        ([GMAIL_READ_SCOPE], [GMAIL_READ_SCOPE], {"gmail"}),
        ([GMAIL_SEND_SCOPE, "openid", "email"], [], {"gmail"}),
        ([DRIVE_SCOPE], [DRIVE_SCOPE, SHEETS_SCOPE], {"google_drive"}),
        (["openid"], ["openid"], set()),
    ],
)
def test_a_google_account_belongs_to_the_entries_the_page_shows_it_under(
    requested: list[str], granted: list[str], expected_entries: set[str]
) -> None:
    credential = _google(scopes_requested=requested, scopes_granted=granted)
    google_entries = [entry for entry in catalog.SKYVERN_INTEGRATIONS if entry.oauth_provider == "google"]

    assert catalog.google_entry_ids_for_credential(credential, google_entries) == expected_entries


@pytest.mark.asyncio
async def test_reports_unconnected_entries_as_empty_without_erroring(org: _OrgState) -> None:
    entries = _by_id(await _list_integrations({}, SimpleNamespace(organization_id=ORGANIZATION_ID)))

    assert {entry_id for entry_id, entry in entries.items() if entry["accounts"] == []} == {
        "google_sheets",
        "gmail",
        "outlook",
        "google_drive",
        "onepassword",
        "bitwarden",
        "azure_key_vault",
        "custom_credential_service",
    }
    assert entries["twilio"]["accounts"] is None
    assert entries["twilio"]["accounts_unavailable"] == "not_enabled"
    assert entries["mcp"]["accounts"] is None
    assert "accounts_unavailable" not in entries["mcp"]


def test_serializer_is_an_allowlist_so_a_new_token_field_cannot_leak() -> None:
    leaky_google = SimpleNamespace(
        id="goac_1",
        credential_name="Sheets account",
        state="active",
        email_address="mailbox@example.com",
        scopes_granted=["https://www.googleapis.com/auth/spreadsheets"],
        **{name: f"SECRET_{name}" for name in TOKEN_FIELD_NAMES},
    )

    entry = serialize_oauth_account(leaky_google, "google")

    assert set(entry) == {"connection_id", "provider", "name", "state", "scopes_granted", "email_address"}
    for name in TOKEN_FIELD_NAMES:
        assert name not in entry
    assert not any("SECRET_" in str(value) for value in entry.values())


@pytest.mark.asyncio
async def test_lists_a_google_connection_whose_grant_expired(org: _OrgState) -> None:
    org.google = [_google(state="error")]

    entries = _by_id(await _list_integrations({}, SimpleNamespace(organization_id=ORGANIZATION_ID)))

    assert [account["state"] for account in entries["google_sheets"]["accounts"]] == ["error"]


def test_tool_description_states_facts_without_prescribing_dialogue() -> None:
    description = list_integrations_tool.description

    assert "state` is `active`" in description
    assert "state` is `error`" in description
    assert "Connected Google Drive" in description
    assert "`list_folder` and `download_from_drive`" in description
    assert "action's `credential_backends` includes `nango`" in description
    assert "ask the user" not in description.lower()
    assert "reconnect" not in description.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, *REPAIR_PROBE_MODES, EmberEvalMode.BROWSER_ABLATION])
@pytest.mark.parametrize("browser_tools_available", [True, False])
@pytest.mark.parametrize("browser_code_mode", [EmberBrowserCodeMode.ADD, EmberBrowserCodeMode.REPLACE])
async def test_run_guidance_joins_the_description_only_on_a_surface_that_runs_blocks(
    mode: EmberEvalMode | None, browser_tools_available: bool, browser_code_mode: EmberBrowserCodeMode
) -> None:
    surface = resolve_ember_tool_surface(
        mode=mode,
        native_tools=ember_native_tools(
            supports_question_tool=True,
            browser_code_available=browser_code_mode == EmberBrowserCodeMode.REPLACE,
            run_tools_available=surface_runs_blocks(mode=mode, browser_tools_available=browser_tools_available),
        ),
        alias_map=get_skyvern_mcp_alias_map(),
        overlays=_build_skyvern_mcp_overlays(),
        registered_mcp_tools=(
            await skyvern_mcp.list_tools(run_middleware=False) if mode == EmberEvalMode.BROWSER_ABLATION else None
        ),
        browser_tools_available=browser_tools_available,
        browser_code_mode=browser_code_mode,
    )
    [tool] = [tool for tool in surface.native_tools if tool.name == "list_integrations"]

    runs_blocks = "update_and_run_blocks" in surface.ordered_native_names
    assert tool.description == (
        f"{list_integrations_tool.description}\n\n{_LIST_INTEGRATIONS_RUN_GUIDANCE}"
        if runs_blocks
        else list_integrations_tool.description
    )


SPREADSHEET_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
OTHER_SPREADSHEET_ID = "1ZyXwVuTsRqPoNmLkJiHgFeDcBa9876543210"
BUDGET_GID = 1226505961
SHEET_URL = f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}/edit?gid={BUDGET_GID}#gid={BUDGET_GID}"
OPENING_TOKEN = "ya29.a0AfB_byC-opening-account-access-token"
DENIED_TOKEN = "ya29.a0AfB_byC-denied-account-access-token"
SHEET_METADATA = {
    "properties": {"title": "Fleet metrics"},
    "sheets": [
        {"properties": {"sheetId": 0, "title": "Summary", "gridProperties": {"rowCount": 1000, "columnCount": 26}}},
        {
            "properties": {
                "sheetId": BUDGET_GID,
                "title": "Budget",
                "gridProperties": {"rowCount": 12, "columnCount": 3},
            }
        },
    ],
}

SheetRows = list[list[str]]
TransportInstaller = Callable[[Callable[[httpx.Request], httpx.Response]], None]
SheetsApiInstaller = Callable[..., list[httpx.Request]]


def _grid_payload(rows: SheetRows) -> dict[str, object]:
    row_data = [{"values": [{"formattedValue": cell} for cell in row]} for row in rows]
    return {"sheets": [{"data": [{"rowData": row_data}]}]}


def _sheet_ctx(user_message: str = f"read Sessions Started and update {SHEET_URL}") -> EmberContext:
    policy = RequestPolicy()
    _ground_user_provided_sites(policy, user_message, [])
    return make_ember_ctx(organization_id=ORGANIZATION_ID, request_policy=policy)


@pytest.fixture
def sheets_api(monkeypatch: pytest.MonkeyPatch, mock_sheets_transport: TransportInstaller) -> SheetsApiInstaller:
    def _apply(
        connections: list[GoogleOAuthCredentialBase],
        tokens: dict[str, str | None],
        rows: SheetRows | None = None,
        values_response: httpx.Response | None = None,
    ) -> list[httpx.Request]:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.headers["Authorization"] != f"Bearer {OPENING_TOKEN}":
                denied = {"error": {"code": 403, "message": "The caller does not have permission"}}
                return httpx.Response(403, json=denied)
            if "ranges" in request.url.params:
                if values_response is not None:
                    return values_response
                return httpx.Response(200, json=_grid_payload(rows or [["Metric", "Value"], ["Sessions", "72.51k"]]))
            return httpx.Response(200, json=SHEET_METADATA)

        async def mint(organization_id: str, connection_id: str) -> str | None:
            assert organization_id == ORGANIZATION_ID
            return tokens[connection_id]

        async def visible(organization_id: str) -> list[GoogleOAuthCredentialBase]:
            return connections

        mock_sheets_transport(handler)
        monkeypatch.setattr(app.AGENT_FUNCTION, "get_google_sheets_credentials", mint)
        monkeypatch.setattr(
            "skyvern.forge.sdk.ember.tools.integrations.google_oauth_service.get_visible_credentials_for_org",
            visible,
        )
        return requests

    return _apply


@pytest.mark.asyncio
async def test_read_google_sheet_reports_each_connection_and_reads_the_gid_tab_without_token_material(
    sheets_api: SheetsApiInstaller,
) -> None:
    requests = sheets_api(
        [
            _google(id="goac_denied", credential_name="Personal"),
            _google(id="goac_opens", credential_name="Ops", email_address="ops@example.com"),
            _google(id="goac_expired_grant", credential_name="Old"),
            _google(id="goac_gmail_only", scopes_granted=["https://www.googleapis.com/auth/gmail.readonly"]),
            _google(id="goac_needs_reconnect", state="error"),
        ],
        {"goac_denied": DENIED_TOKEN, "goac_opens": OPENING_TOKEN, "goac_expired_grant": None},
    )

    result = await _read_google_sheet({"spreadsheet_url": SHEET_URL}, _sheet_ctx())

    assert result["ok"] is True
    data = result["data"]
    assert data["connections"] == [
        {
            "connection_id": "goac_denied",
            "name": "Personal",
            "status": "no_access",
            "reason": "403: The caller does not have permission",
        },
        {"connection_id": "goac_opens", "name": "Ops", "status": "opened", "email_address": "ops@example.com"},
        {"connection_id": "goac_expired_grant", "name": "Old", "status": "token_unavailable"},
    ]
    assert data["title"] == "Fleet metrics"
    assert data["tabs"] == [
        {"title": "Summary", "gid": 0, "row_count": 1000, "column_count": 26},
        {"title": "Budget", "gid": BUDGET_GID, "row_count": 12, "column_count": 3},
    ]
    assert data["read_through"] == "goac_opens"
    assert data["range"] == "'Budget'!A1:C12"
    assert data["values"] == [["Metric", "Value"], ["Sessions", "72.51k"]]
    assert data["truncated"] is False
    assert requests[-1].url.params["ranges"] == "'Budget'!A1:C12"
    serialized = json.dumps(result)
    assert "ya29." not in serialized
    assert not any(name in serialized for name in ("access_token", "refresh_token", "client_secret", "id_token"))


@pytest.mark.asyncio
async def test_read_google_sheet_reads_a_requested_range_on_the_gid_tab(sheets_api: SheetsApiInstaller) -> None:
    requests = sheets_api([_google(id="goac_opens")], {"goac_opens": OPENING_TOKEN}, rows=[["72.51k"]])

    result = await _read_google_sheet(
        {"spreadsheet_url": SHEET_URL, "connection_id": "goac_opens", "range": "B2"}, _sheet_ctx()
    )

    assert result["data"]["range"] == "'Budget'!B2"
    assert result["data"]["values"] == [["72.51k"]]
    assert requests[-1].url.params["ranges"] == "'Budget'!B2"


@pytest.mark.asyncio
async def test_read_google_sheet_refuses_a_spreadsheet_the_user_did_not_give_before_any_call(
    sheets_api: SheetsApiInstaller,
) -> None:
    requests = sheets_api([_google(id="goac_opens")], {})
    ctx = _sheet_ctx()

    result = await _read_google_sheet(
        {"spreadsheet_url": f"https://docs.google.com/spreadsheets/d/{OTHER_SPREADSHEET_ID}/edit"}, ctx
    )

    assert result["ok"] is False
    assert "data" not in result
    assert requests == []


def test_every_spreadsheet_url_the_user_wrote_is_readable_not_one_per_origin() -> None:
    policy = RequestPolicy()
    second_url = f"https://docs.google.com/spreadsheets/d/{OTHER_SPREADSHEET_ID}/edit"

    _ground_user_provided_sites(policy, f"move the totals from {SHEET_URL} to {second_url}.", [])

    assert policy.user_provided_spreadsheet_ids == [SPREADSHEET_ID, OTHER_SPREADSHEET_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize("connection_id", ["goac_needs_reconnect", "goac_unknown"])
async def test_read_google_sheet_reports_an_inactive_or_unknown_connection_id_without_trying_it(
    sheets_api: SheetsApiInstaller, connection_id: str
) -> None:
    requests = sheets_api([_google(id="goac_opens"), _google(id="goac_needs_reconnect", state="error")], {})

    result = await _read_google_sheet({"spreadsheet_url": SHEET_URL, "connection_id": connection_id}, _sheet_ctx())

    assert result["ok"] is True
    assert result["data"]["connections"] == [{"connection_id": connection_id, "status": "not_eligible"}]
    assert requests == []


@pytest.mark.asyncio
async def test_read_google_sheet_tries_a_named_connection_without_the_sheets_scope_and_reports_googles_answer(
    sheets_api: SheetsApiInstaller,
) -> None:
    requests = sheets_api(
        [
            _google(id="goac_opens"),
            _google(id="goac_gmail_only", credential_name="Mail", scopes_granted=[GMAIL_READ_SCOPE]),
        ],
        {"goac_gmail_only": DENIED_TOKEN},
    )

    result = await _read_google_sheet({"spreadsheet_url": SHEET_URL, "connection_id": "goac_gmail_only"}, _sheet_ctx())

    assert result["data"]["connections"] == [
        {
            "connection_id": "goac_gmail_only",
            "name": "Mail",
            "status": "no_access",
            "reason": "403: The caller does not have permission",
        }
    ]
    assert [request.headers["Authorization"] for request in requests] == [f"Bearer {DENIED_TOKEN}"]


@pytest.mark.asyncio
async def test_read_google_sheet_reports_a_hung_connection_as_a_timeout_row(
    monkeypatch: pytest.MonkeyPatch, sheets_api: SheetsApiInstaller
) -> None:
    sheets_api([_google(id="goac_hung"), _google(id="goac_opens")], {"goac_opens": OPENING_TOKEN})
    mint = app.AGENT_FUNCTION.get_google_sheets_credentials

    async def hung_mint(organization_id: str, connection_id: str) -> str | None:
        if connection_id == "goac_hung":
            await asyncio.Event().wait()
        return await mint(organization_id, connection_id)

    monkeypatch.setattr(app.AGENT_FUNCTION, "get_google_sheets_credentials", hung_mint)
    monkeypatch.setattr("skyvern.forge.sdk.ember.tools.integrations._SHEET_READ_TIMEOUT_SECONDS", 0.05)

    result = await asyncio.wait_for(_read_google_sheet({"spreadsheet_url": SHEET_URL}, _sheet_ctx()), timeout=2)

    assert result["ok"] is True
    assert [(row["connection_id"], row["status"]) for row in result["data"]["connections"]] == [
        ("goac_hung", "error"),
        ("goac_opens", "opened"),
    ]
    assert result["data"]["connections"][0]["reason"] == "timeout"
    assert result["data"]["read_through"] == "goac_opens"


@pytest.mark.asyncio
async def test_read_google_sheet_reads_a_named_tab_as_given_and_reports_a_gid_no_tab_has(
    sheets_api: SheetsApiInstaller,
) -> None:
    requests = sheets_api([_google(id="goac_opens")], {"goac_opens": OPENING_TOKEN})
    stale_gid_url = SHEET_URL.replace(str(BUDGET_GID), "424242")

    named_tab = await _read_google_sheet({"spreadsheet_url": SHEET_URL, "range": "Summary"}, _sheet_ctx())
    stale_gid = await _read_google_sheet({"spreadsheet_url": stale_gid_url}, _sheet_ctx())

    assert named_tab["data"]["range"] == "Summary"
    assert "424242" in stale_gid["data"]["values_error"]
    assert "values" not in stale_gid["data"]
    assert [request.url.params.get("ranges") for request in requests] == [None, "Summary", None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values_response", "values_error"),
    [
        (httpx.Response(200, text="<html>not json</html>"), "JSONDecodeError"),
        (
            httpx.Response(400, json={"error": {"message": f"Unable to parse range for {OPENING_TOKEN}"}}),
            "400: Unable to parse range for [token]",
        ),
    ],
)
async def test_read_google_sheet_keeps_the_opened_connection_and_no_token_when_the_values_read_fails(
    sheets_api: SheetsApiInstaller, values_response: httpx.Response, values_error: str
) -> None:
    sheets_api([_google(id="goac_opens")], {"goac_opens": OPENING_TOKEN}, values_response=values_response)

    result = await _read_google_sheet({"spreadsheet_url": SHEET_URL}, _sheet_ctx())

    assert result["ok"] is True
    assert result["data"]["connections"][0]["status"] == "opened"
    assert result["data"]["values_error"] == values_error
    assert "ya29." not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("cell_character", ["x", "表", "😀"])
async def test_read_google_sheet_bounds_an_oversized_sheet_and_says_so(
    sheets_api: SheetsApiInstaller, cell_character: str
) -> None:
    sheets_api([_google(id="goac_opens")], {"goac_opens": OPENING_TOKEN}, rows=[[cell_character * 300] * 30] * 60)

    result = await _read_google_sheet({"spreadsheet_url": SHEET_URL, "range": "A1:ZZ400"}, _sheet_ctx())

    values = result["data"]["values"]
    assert 0 < len(values) <= 50
    assert all(len(row) <= 26 and all(len(cell) <= 200 for cell in row) for row in values)
    assert result["data"]["truncated"] is True
    assert len(json.dumps(result)) < 20_000


def test_read_google_sheet_description_states_facts_without_steering() -> None:
    registered = {
        tool.name: tool
        for tool in ember_native_tools(
            supports_question_tool=True, browser_code_available=False, run_tools_available=True
        )
    }
    tool = registered["read_google_sheet"]
    description = tool.description.lower()

    assert set(tool.params_json_schema["properties"]) == {
        "spreadsheet_url",
        "connection_id",
        "range",
        USER_FACING_REASON_PARAM,
    }
    for status in ("opened", "no_access", "token_unavailable", "not_eligible"):
        assert status in description
    for steering in ("ask the user", "reconnect", "instead of", "prefer", "do not", "must call", "browser ui"):
        assert steering not in description


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("integration_id", "connection_id", "provider", "reconnect_id", "action_id"),
    [
        ("outlook", None, "microsoft", None, None),
        ("outlook", "msoac_1", "microsoft", None, None),
        ("outlook", "msoac_send_only", "microsoft", None, None),
        ("google_sheets", "goac_sheets_expired", "google", "goac_sheets_expired", None),
        ("google_sheets", "goac_gmail_only", "google", "goac_gmail_only", None),
        ("gmail", "goac_gmail_only", "google", None, "mark_email_read"),
    ],
    ids=[
        "outlook_new",
        "outlook_never_in_place",
        "outlook_scope_gap_new",
        "google_reconnect",
        "google_scope_gap_reconnect",
        "gmail_organize_never_reconnects_google_sign_in",
    ],
)
async def test_request_connection_builds_one_card_from_the_list_entry_without_touching_the_workflow(
    org: _OrgState,
    monkeypatch: pytest.MonkeyPatch,
    integration_id: str,
    connection_id: str | None,
    provider: str,
    reconnect_id: str | None,
    action_id: str | None,
) -> None:
    monkeypatch.setattr(
        ember_integrations,
        "get_request_principal",
        lambda: RequestPrincipal(ORGANIZATION_ID, AuthKind.bearer, user_id="trusted_user"),
    )
    monkeypatch.setattr(app.AGENT_FUNCTION, "nango_gmail_catalog_available", AsyncMock(return_value=True))
    monkeypatch.setattr(app.AGENT_FUNCTION, "nango_google_drive_catalog_available", AsyncMock(return_value=True))
    cloud_accounts = AsyncMock(
        return_value={
            "gmail": [catalog.IntegrationAccount(connection_id="ngc_connected", provider="nango", state="active")],
            "google_drive": [catalog.IntegrationAccount(connection_id="ngc_drive", provider="nango", state="active")],
        }
    )
    monkeypatch.setattr(app.AGENT_FUNCTION, "get_cloud_integration_accounts", cloud_accounts)
    org.google = [
        _google(
            id="goac_sheets_expired",
            credential_name="Sheets expired",
            state="error",
            scopes_requested=[SHEETS_SCOPE, DRIVE_METADATA_SCOPE],
        ),
        _google(
            id="goac_gmail_only",
            credential_name="Gmail only",
            scopes_requested=[GMAIL_READ_SCOPE],
            scopes_granted=[GMAIL_READ_SCOPE],
        ),
        _google(id="goac_drive", scopes_requested=[DRIVE_SCOPE], scopes_granted=[DRIVE_SCOPE]),
    ]
    org.microsoft = [
        _microsoft(scopes_requested=["Mail.Read"], scopes_granted=["Mail.Read"]),
        _microsoft(id="msoac_send_only", credential_name="Send only"),
    ]
    ctx = make_ember_ctx(organization_id=ORGANIZATION_ID, workflow_yaml="title: untouched\n")

    result = await _request_connection(integration_id, connection_id, ctx, action_id)
    await _request_connection(integration_id, connection_id, ctx, action_id)

    entry = next(entry for entry in catalog.SKYVERN_INTEGRATIONS if entry.id == integration_id)
    assert result["data"]["status"] == "offered"
    assert result["data"]["reconnect_in_place"] is (reconnect_id is not None)
    assert ctx.connection_cards == [
        {
            "integrationId": integration_id,
            "integrationName": entry.name,
            "provider": provider,
            "scopeProfile": entry.oauth_scope_profile,
            "requiredScopes": list(entry.capability_scopes or entry.required_scopes or []),
            "reconnectConnectionId": reconnect_id,
            "credentialBackends": (["nango"] if action_id else sorted(catalog.entry_credential_backends(entry))),
            **({"connectedGmailOnly": True} if action_id else {}),
        }
    ]
    assert ctx.workflow_yaml == "title: untouched\n"
    serialized = json.dumps(result)
    for name in TOKEN_FIELD_NAMES:
        assert f'"{name}"' not in serialized
    if integration_id == "outlook" and connection_id is None:
        # A read-only account cannot serve a send step, so its card asks for send access, and a later Outlook call in
        # the turn keeps that access.
        monkeypatch.setattr(SettingsManager.get_settings(), "WORKFLOW_INTEGRATION_UPDATES_ENABLED", True)
        mail_read = {"scopes_requested": ["Mail.Read"], "scopes_granted": ["Mail.Read"]}
        org.microsoft = [
            *org.microsoft,
            _microsoft(id="msoac_ownerless", **mail_read),
            _microsoft(id="msoac_colleague", **mail_read),
        ]
        everyone = [("msoac_1", "active"), ("msoac_ownerless", "active"), ("msoac_colleague", "active")]

        def listed(result: dict[str, Any]) -> list[tuple[str, str]]:
            return [(account["connection_id"], account["state"]) for account in result["data"]["accounts"]]

        # Without an owner lookup (self-hosted), a send card lists every account, as its route does.
        self_hosted = await _request_connection(
            "outlook", None, make_ember_ctx(organization_id=ORGANIZATION_ID), "send_email"
        )
        assert listed(self_hosted) == everyone
        monkeypatch.setattr(
            app.AGENT_FUNCTION,
            "outlook_send_visible_owners",
            AsyncMock(return_value={"msoac_1": True, "msoac_ownerless": False}),
        )
        send_ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)
        send = await _request_connection("outlook", None, send_ctx, "send_email")
        send_card = send_ctx.connection_cards[0]
        assert send_card["scopeProfile"] == "outlook_mail_send"
        assert send["data"]["required_scopes"] == ["Mail.Read", "Mail.Send"]
        assert send_card["requiredScopes"] == ["Mail.Read", "Mail.Send"]
        # The send card lists only the user's own accounts and an ownerless one as error; the result says the same.
        own = [("msoac_1", "active"), ("msoac_ownerless", "error")]
        assert listed(send) == own
        for later_action_id in (None, "read_inbox"):
            later = await _request_connection("outlook", None, send_ctx, later_action_id)
            assert later["data"]["required_scopes"] == ["Mail.Read", "Mail.Send"]
            assert send_ctx.connection_cards == [send_card]
            assert listed(later) == own
            read = await _request_connection(
                "outlook", None, make_ember_ctx(organization_id=ORGANIZATION_ID), later_action_id
            )
            assert listed(read) == everyone
    if action_id:
        with monkeypatch.context() as native_organize:
            native_organize.setattr(app.AGENT_FUNCTION, "google_gmail_organize_available", AsyncMock(return_value=True))
            native_ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)
            native_result = await _request_connection("gmail", "goac_gmail_only", native_ctx, "mark_email_read")
            assert native_result["data"]["reconnect_in_place"] is True
            assert native_ctx.connection_cards[0]["scopeProfile"] == "gmail_organize"
            assert native_ctx.connection_cards[0]["requiredScopes"] == ["https://www.googleapis.com/auth/gmail.modify"]
        assert "required_scopes" not in result["data"]
        assert [account["connection_id"] for account in result["data"]["accounts"]] == ["ngc_connected"]
        plain = await _request_connection(integration_id, None, make_ember_ctx(organization_id=ORGANIZATION_ID))
        assert any(account["provider"] == "google" for account in plain["data"]["accounts"])
        # A later plain call for the entry replaces the card but keeps it Connected-Gmail-only.
        await _request_connection(integration_id, None, ctx)
        assert ctx.connection_cards[0].get("connectedGmailOnly") is True
        # Without Connected Gmail no card can connect an account that runs the action, so the earlier card is dropped,
        # even on a plain call that only inherits the restriction.
        monkeypatch.setattr(app.AGENT_FUNCTION, "nango_gmail_catalog_available", AsyncMock(return_value=False))
        refused = await _request_connection(integration_id, None, ctx)
        assert refused["data"]["status"] == "not_offered"
        assert refused["data"]["earlier_card_withdrawn"] is True
        assert ctx.connection_cards == []
        # New accounts cannot be added; unusable rows need a working in-place sign-in repair to get a card.
        with monkeypatch.context() as broker_gmail:
            broker_gmail.setattr(app.AGENT_FUNCTION, "nango_gmail_catalog_available", AsyncMock(return_value=True))
            accounts = cloud_accounts.return_value
            cloud_accounts.return_value = {**accounts, "gmail": []}
            none_ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)
            no_own = await _request_connection(integration_id, None, none_ctx, action_id)
            assert no_own["data"]["status"] == "not_offered"
            assert none_ctx.connection_cards == []
            for state, sign_in_failed, offered in (
                ("active", False, True),
                ("needs_reconnect", True, True),
                ("needs_reconnect", False, False),
                ("revoked", False, False),
                ("error", False, False),
                ("quarantined", False, False),
                ("pending_consent", False, False),
                ("pending_verification", False, False),
            ):
                account = catalog.IntegrationAccount(
                    connection_id="ngc_connected", provider="nango", state=state, sign_in_failed=sign_in_failed
                )
                cloud_accounts.return_value = {**accounts, "gmail": [account]}
                own_ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)
                own = await _request_connection(integration_id, None, own_ctx, action_id)
                assert own["data"]["status"] == ("offered" if offered else "not_offered")
                assert [card.get("connectedGmailOnly") for card in own_ctx.connection_cards] == (
                    [True] if offered else []
                )
            cloud_accounts.return_value = accounts
            read_failed_ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)
            await _request_connection(integration_id, None, read_failed_ctx, action_id)
            earlier_cards = read_failed_ctx.connection_cards.copy()
            cloud_accounts.return_value = {**accounts, "gmail": "read_failed"}
            read_failed = await _request_connection(integration_id, None, read_failed_ctx, action_id)
            assert read_failed["data"]["status"] == "offered"
            assert read_failed["data"]["accounts_unavailable"] == "read_failed"
            assert "earlier_card_withdrawn" not in read_failed["data"]
            assert read_failed_ctx.connection_cards == earlier_cards
            cloud_accounts.return_value = accounts
        drive_read = await _request_connection(
            "google_drive", None, make_ember_ctx(organization_id=ORGANIZATION_ID), "list_folder"
        )
        drive_write = await _request_connection(
            "google_drive", None, make_ember_ctx(organization_id=ORGANIZATION_ID), "upload_files"
        )
        assert {(account["connection_id"], account["provider"]) for account in drive_read["data"]["accounts"]} == {
            ("goac_drive", "google"),
            ("ngc_drive", "nango"),
        }
        assert [(account["connection_id"], account["provider"]) for account in drive_write["data"]["accounts"]] == [
            ("goac_drive", "google")
        ]
        org.google = [account for account in org.google if account.id != "goac_drive"]
        drive_scope_upgrade_ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)
        drive_scope_upgrade = await _request_connection(
            "google_drive", "goac_gmail_only", drive_scope_upgrade_ctx, "upload_files"
        )
        assert drive_scope_upgrade["data"]["status"] == "offered"
        assert drive_scope_upgrade["data"]["reconnect_in_place"] is True
        assert drive_scope_upgrade_ctx.connection_cards[0]["reconnectConnectionId"] == "goac_gmail_only"
        broker_only_ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)
        broker_only_drive = await _request_connection("google_drive", None, broker_only_ctx, "list_folder")
        assert "connected_gmail_limit" not in broker_only_drive["data"]
        broker_only_write = await _request_connection("google_drive", None, broker_only_ctx, "upload_files")
        assert broker_only_write["data"]["status"] == "offered"
        assert [card["credentialBackends"] for card in broker_only_ctx.connection_cards] == [["native"]]
        with monkeypatch.context() as api_key:
            api_key.setattr(
                ember_integrations,
                "get_request_principal",
                lambda: RequestPrincipal(ORGANIZATION_ID, AuthKind.api_key, user_id=f"{ORGANIZATION_ID}_user"),
            )
            no_user_ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)
            no_user_write = await _request_connection("google_drive", None, no_user_ctx, "upload_files")
            assert no_user_write["data"]["status"] == "offered"
            assert no_user_ctx.connection_cards[0]["credentialBackends"] == ["native"]
        cloud_accounts.return_value = {"google_drive": "read_failed"}
        broker_read_failed_ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)
        broker_read_failed_write = await _request_connection(
            "google_drive", None, broker_read_failed_ctx, "upload_files"
        )
        assert broker_read_failed_write["data"]["status"] == "offered"
        assert "native_accounts_unavailable" not in json.dumps(broker_read_failed_write)
        assert [card["credentialBackends"] for card in broker_read_failed_ctx.connection_cards] == [["native"]]
        org.failing.add("google")
        read_failed_ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)
        read_failed_write = await _request_connection("google_drive", None, read_failed_ctx, "upload_files")
        assert read_failed_write["data"]["status"] == "offered"
        assert read_failed_ctx.connection_cards[0]["credentialBackends"] == ["native"]
        # A single-backend entry, such as a credential-form vault, offers every account the catalog lists for it.
        org.configured = {OrganizationAuthTokenType.bitwarden_credential}
        monkeypatch.setattr(app.AGENT_FUNCTION, "integration_setup_path", lambda entry: f"/integrations/{entry.id}")
        vault = await _request_connection("bitwarden", None, make_ember_ctx(organization_id=ORGANIZATION_ID))
        assert (vault["data"]["status"], vault["data"]["accounts"]) == (
            "setup_page",
            [{"provider": "bitwarden", "state": "active"}],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("integration_id", "connection_id", "reconnect_id"),
    [("google_sheets", "goac_sheets_expired", "goac_sheets_expired"), ("gmail", None, None)],
)
async def test_request_connection_offers_a_google_card_when_the_microsoft_read_fails(
    org: _OrgState, integration_id: str, connection_id: str | None, reconnect_id: str | None
) -> None:
    org.google = [
        _google(id="goac_sheets_expired", state="error", scopes_requested=[SHEETS_SCOPE, DRIVE_METADATA_SCOPE])
    ]
    org.failing = {"microsoft"}
    ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)

    result = await _request_connection(integration_id, connection_id, ctx)

    assert result["data"]["status"] == "offered"
    assert [card["reconnectConnectionId"] for card in ctx.connection_cards] == [reconnect_id]


@pytest.mark.asyncio
async def test_request_connection_offers_no_card_for_an_entry_that_is_not_live(org: _OrgState) -> None:
    ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)

    result = await _request_connection("powerbi", None, ctx)

    assert result["data"] == {"status": "not_offered", "integration_status": "comingSoon", "kind": "oauth"}
    assert ctx.connection_cards == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("integration_id", "kind", "url"),
    [
        ("twilio", "credential_form", None),
        ("mcp", "internal", None),
        ("example_external", "external", "https://external.example.test/skyvern"),
    ],
)
async def test_request_connection_links_only_a_setup_page_this_deployment_renders(
    org: _OrgState, monkeypatch: pytest.MonkeyPatch, integration_id: str, kind: str, url: str | None
) -> None:
    external = catalog.IntegrationEntry(
        id="example_external",
        name="Example External",
        category="Automation",
        description="An external integration.",
        status="live",
        kind="external",
        logo="robot",
        learn_more_url="https://external.example.test/skyvern",
        position=99,
    )
    monkeypatch.setattr(app.AGENT_FUNCTION, "get_cloud_integration_entries", lambda: [external])
    monkeypatch.setattr(ember_integrations.settings, "SKYVERN_APP_URL", "https://app.example.test/")
    monkeypatch.setattr(SettingsManager.get_settings(), "TWILIO_SMS_2FA_ENABLED", True)
    ctx = make_ember_ctx(organization_id=ORGANIZATION_ID)

    result = await _request_connection(integration_id, None, ctx)

    if url is None:
        assert result["data"] == {"status": "not_offered", "integration_status": "live", "kind": kind}
    else:
        assert result["data"]["status"] == "setup_page"
        assert result["data"]["url"] == url
    assert ctx.connection_cards == []


@pytest.mark.parametrize("supports_connection_card", [False, True])
def test_request_connection_is_offered_only_to_a_client_that_renders_the_card(supports_connection_card: bool) -> None:
    names = {
        tool.name
        for tool in ember_native_tools(
            supports_question_tool=True,
            browser_code_available=False,
            run_tools_available=True,
            supports_connection_card=supports_connection_card,
        )
    }

    assert ("request_connection" in names) is supports_connection_card


@pytest.mark.parametrize("supports_demonstration_offer", [False, True])
def test_offer_demonstration_is_offered_only_to_a_client_that_renders_the_card(
    supports_demonstration_offer: bool,
) -> None:
    names = {
        tool.name
        for tool in ember_native_tools(
            supports_question_tool=True,
            browser_code_available=False,
            run_tools_available=True,
            supports_demonstration_offer=supports_demonstration_offer,
        )
    }

    assert ("offer_demonstration" in names) is supports_demonstration_offer


@pytest.mark.asyncio
async def test_offer_demonstration_sets_the_turn_flag_and_narrative_payload() -> None:
    ctx = make_ember_ctx()

    await offer_demonstration_tool.on_invoke_tool(
        SimpleNamespace(context=ctx, tool_name="offer_demonstration"),
        "{}",
    )
    result = _make_agent_result(
        ctx,
        user_response="Show me.",
        updated_workflow=None,
        global_llm_context=None,
        narrative_payload={"turnId": "turn-1", "terminal": "response"},
        turn_outcome=TurnOutcome(response_kind=ResponseKind.ANSWER),
    )

    assert ctx.demonstration_offered is True
    assert result.narrative_payload is not None
    assert result.narrative_payload["demonstrationOffer"] is True
