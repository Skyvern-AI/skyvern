CONNECT_ACCOUNT_DIRECTLY = (
    "Connect the account directly on the Integrations page, then ensure it is selected again in your workflow."
)
_RETIRED_ACCOUNT_ID_PREFIX = "ngc_"


def is_retired_account_id(value: str | None) -> bool:
    """An account id from before accounts were connected directly. Saved workflows still hold some; none can run."""
    return bool(value) and str(value).strip().startswith(_RETIRED_ACCOUNT_ID_PREFIX)
