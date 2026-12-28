from __future__ import annotations

from skyvern.schemas.credential_type import CredentialType


def test_login_overload_literal_values_match_credential_type_values() -> None:
    assert CredentialType.skyvern.value == "skyvern"
    assert CredentialType.bitwarden.value == "bitwarden"
    assert CredentialType.onepassword.value == "1password"
    assert CredentialType.azure_vault.value == "azure_vault"
