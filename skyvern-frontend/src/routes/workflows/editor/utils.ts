import { WorkflowApiResponse } from "@/routes/workflows/types/workflowTypes";
import {
  isDisplayedInWorkflowEditor,
  WorkflowEditorParameterTypes,
  WorkflowParameterTypes,
  WorkflowParameterValueType,
} from "../types/workflowTypes";
import {
  AzureVaultCredentialParameterYAML,
  BitwardenCreditCardDataParameterYAML,
  BitwardenLoginCredentialParameterYAML,
  BitwardenSensitiveInformationParameterYAML,
  ContextParameterYAML,
  CredentialParameterYAML,
  OnePasswordCredentialParameterYAML,
  WorkflowParameterYAML,
} from "../types/workflowYamlTypes";
import {
  BITWARDEN_CLIENT_ID_AWS_SECRET_KEY,
  BITWARDEN_CLIENT_SECRET_AWS_SECRET_KEY,
  BITWARDEN_MASTER_PASSWORD_AWS_SECRET_KEY,
} from "./constants";
import { loadedSettingsOf, restoreLoadedSettings } from "./loadedSettings";
import {
  ParametersState,
  parameterIsAzureVaultCredential,
  parameterIsBitwardenCredential,
  parameterIsOnePasswordCredential,
  parameterIsSkyvernCredential,
  SkyvernCredential,
} from "./types";

const ROTATION_SELECTION_STRATEGY = "round_robin" as const;

/**
 * A single credential serializes to an editable workflow `credential_id`
 * parameter (overridable at run/rerun time); only a rotation pool (2+
 * credentials) becomes a block-scoped credential parameter.
 */
function skyvernCredentialToParameterYAML(
  parameter: SkyvernCredential,
): WorkflowParameterYAML | CredentialParameterYAML {
  const hasCredentialRotation = (parameter.credentialIds?.length ?? 0) >= 2;
  const hasFallbackCredentials =
    (parameter.fallbackCredentialIds?.length ?? 0) > 0;
  // An at-will credential (no default selected) cannot rotate or fall back — the pool
  // shape requires a non-empty credential_id, so it serializes as a workflow parameter
  // with a null default_value (the backend treats a no-default credential as at-will).
  const hasPrimaryCredential = parameter.credentialId !== "";
  if (
    !hasPrimaryCredential ||
    (!hasCredentialRotation && !hasFallbackCredentials)
  ) {
    return {
      parameter_type: WorkflowParameterTypes.Workflow,
      workflow_parameter_type: WorkflowParameterValueType.CredentialId,
      default_value: parameter.credentialId || null,
      key: parameter.key,
      description: parameter.description || null,
    };
  }
  return {
    parameter_type: WorkflowParameterTypes.Credential,
    credential_id: parameter.credentialId,
    credential_ids: parameter.credentialIds ?? null,
    selection_strategy: parameter.selectionStrategy ?? null,
    fallback_credential_ids: parameter.fallbackCredentialIds ?? null,
    fallback_trigger: parameter.fallbackTrigger ?? null,
    key: parameter.key,
    description: parameter.description || null,
  };
}

/**
 * An edit that leaves credentialIds undefined carries over the rotation pool
 * and fallback config the panel can't see — a plain rebuild silently wipes
 * them. When the primary credential changes it is removed from the fallback
 * list (a credential may not be its own fallback) and swapped into the head of
 * the rotation pool. A defined credentialIds replaces the pool, primary first.
 */
function applySkyvernCredentialEdit(
  previous: ParametersState[number] | null | undefined,
  edit: {
    key: string;
    credentialId: string;
    description?: string | null;
    credentialIds?: Array<string>;
  },
): SkyvernCredential {
  const base: SkyvernCredential = {
    key: edit.key,
    parameterType: "credential",
    credentialId: edit.credentialId,
    description: edit.description ?? null,
  };
  if (!edit.credentialId) {
    // Clearing the credential (at-will, no default) drops rotation/fallback
    // config — those shapes require a primary credential.
    return base;
  }
  const editedPool =
    edit.credentialIds && edit.credentialIds.length >= 2
      ? [
          edit.credentialId,
          ...edit.credentialIds.filter((id) => id !== edit.credentialId),
        ]
      : null;
  if (
    !previous ||
    previous.parameterType !== "credential" ||
    !parameterIsSkyvernCredential(previous)
  ) {
    return editedPool
      ? {
          ...base,
          credentialIds: editedPool,
          selectionStrategy: ROTATION_SELECTION_STRATEGY,
        }
      : base;
  }

  const previousPool = previous.credentialIds ?? [];
  const rotationPool =
    edit.credentialIds !== undefined
      ? (editedPool ?? [])
      : previousPool.length >= 2
        ? [
            edit.credentialId,
            ...previousPool.filter(
              (id) => id !== previous.credentialId && id !== edit.credentialId,
            ),
          ]
        : [];
  const credentialIds = rotationPool.length >= 2 ? rotationPool : null;

  const fallbackCredentialIds = (previous.fallbackCredentialIds ?? []).filter(
    (id) => id !== edit.credentialId,
  );
  const hasFallback = fallbackCredentialIds.length > 0;

  return {
    ...base,
    credentialIds,
    selectionStrategy: credentialIds
      ? (previous.selectionStrategy ?? ROTATION_SELECTION_STRATEGY)
      : null,
    fallbackCredentialIds: hasFallback ? fallbackCredentialIds : null,
    fallbackTrigger: hasFallback ? (previous.fallbackTrigger ?? null) : null,
    // A pool saves as a credential parameter, never as a credential_id input.
    dataType: credentialIds ? undefined : previous.dataType,
  };
}

const getInitialParameters = (workflow: WorkflowApiResponse) => {
  const saved = workflow.workflow_definition.parameters.filter((parameter) =>
    isDisplayedInWorkflowEditor(parameter),
  );
  const initial = saved
    .map((parameter) => {
      if (parameter.parameter_type === WorkflowParameterTypes.Workflow) {
        if (
          parameter.workflow_parameter_type ===
          WorkflowParameterValueType.CredentialId
        ) {
          return {
            key: parameter.key,
            parameterType: WorkflowEditorParameterTypes.Credential,
            credentialId: (parameter.default_value as string | null) ?? "",
            dataType: WorkflowParameterValueType.CredentialId,
            description: parameter.description,
          };
        }
        return {
          key: parameter.key,
          parameterType: WorkflowEditorParameterTypes.Workflow,
          dataType: parameter.workflow_parameter_type,
          defaultValue: parameter.default_value,
          description: parameter.description,
          ...(parameter.sensitivity
            ? { sensitivity: parameter.sensitivity }
            : {}),
        };
      } else if (parameter.parameter_type === WorkflowParameterTypes.Context) {
        return {
          key: parameter.key,
          parameterType: WorkflowEditorParameterTypes.Context,
          sourceParameterKey: parameter.source.key,
          description: parameter.description,
        };
      } else if (
        parameter.parameter_type ===
        WorkflowParameterTypes.Bitwarden_Sensitive_Information
      ) {
        return {
          key: parameter.key,
          parameterType: WorkflowEditorParameterTypes.Secret,
          collectionId: parameter.bitwarden_collection_id,
          identityKey: parameter.bitwarden_identity_key,
          identityFields: parameter.bitwarden_identity_fields,
          description: parameter.description,
        };
      } else if (
        parameter.parameter_type ===
        WorkflowParameterTypes.Bitwarden_Credit_Card_Data
      ) {
        return {
          key: parameter.key,
          parameterType: WorkflowEditorParameterTypes.CreditCardData,
          collectionId: parameter.bitwarden_collection_id,
          itemId: parameter.bitwarden_item_id,
          description: parameter.description,
        };
      } else if (
        parameter.parameter_type === WorkflowParameterTypes.Credential
      ) {
        return {
          key: parameter.key,
          parameterType: WorkflowEditorParameterTypes.Credential,
          credentialId: parameter.credential_id,
          credentialIds: parameter.credential_ids ?? null,
          selectionStrategy: parameter.selection_strategy ?? null,
          fallbackCredentialIds: parameter.fallback_credential_ids ?? null,
          fallbackTrigger: parameter.fallback_trigger ?? null,
          description: parameter.description,
        };
      } else if (
        parameter.parameter_type === WorkflowParameterTypes.OnePassword
      ) {
        return {
          key: parameter.key,
          parameterType: WorkflowEditorParameterTypes.OnePassword,
          vaultId: parameter.vault_id,
          itemId: parameter.item_id,
          totpFieldName: parameter.totp_field_name,
          description: parameter.description,
        };
      } else if (
        parameter.parameter_type ===
        WorkflowParameterTypes.Azure_Vault_Credential
      ) {
        return {
          key: parameter.key,
          parameterType: WorkflowEditorParameterTypes.Credential,
          vaultName: parameter.vault_name,
          usernameKey: parameter.username_key,
          passwordKey: parameter.password_key,
          totpSecretKey: parameter.totp_secret_key,
          description: parameter.description,
        };
      } else if (
        parameter.parameter_type ===
        WorkflowParameterTypes.Bitwarden_Login_Credential
      ) {
        return {
          key: parameter.key,
          parameterType: WorkflowEditorParameterTypes.Credential,
          collectionId: parameter.bitwarden_collection_id,
          itemId: parameter.bitwarden_item_id,
          urlParameterKey: parameter.url_parameter_key,
          description: parameter.description,
        };
      }
      return undefined;
    })
    .filter(Boolean) as ParametersState;
  const written = buildParametersYAML(initial);
  return initial.map((parameter) => {
    const isThis = ({ key }: { key: string }) => key === parameter.key;
    const loadedSettings = loadedSettingsOf(
      { ...saved.find(isThis) },
      { ...written.find(isThis) },
    );
    return loadedSettings ? { ...parameter, loadedSettings } : parameter;
  });
};

function convertToParametersYAML(parameters: ParametersState) {
  const loaded = new Map(
    parameters.map(({ key, loadedSettings }) => [key, loadedSettings]),
  );
  return buildParametersYAML(parameters).map((built) =>
    restoreLoadedSettings(built, loaded.get(built.key)),
  );
}

function buildParametersYAML(
  parameters: ParametersState,
): Array<
  | WorkflowParameterYAML
  | BitwardenLoginCredentialParameterYAML
  | ContextParameterYAML
  | BitwardenSensitiveInformationParameterYAML
  | BitwardenCreditCardDataParameterYAML
  | OnePasswordCredentialParameterYAML
  | AzureVaultCredentialParameterYAML
  | CredentialParameterYAML
> {
  return parameters
    .map(
      (
        parameter: ParametersState[number],
      ):
        | WorkflowParameterYAML
        | BitwardenLoginCredentialParameterYAML
        | ContextParameterYAML
        | BitwardenSensitiveInformationParameterYAML
        | BitwardenCreditCardDataParameterYAML
        | OnePasswordCredentialParameterYAML
        | AzureVaultCredentialParameterYAML
        | CredentialParameterYAML
        | undefined => {
        if (parameter.parameterType === WorkflowEditorParameterTypes.Workflow) {
          // Convert boolean default values to strings for backend
          let defaultValue = parameter.defaultValue;
          if (
            parameter.dataType === "boolean" &&
            typeof parameter.defaultValue === "boolean"
          ) {
            defaultValue = String(parameter.defaultValue);
          }
          if (
            (parameter.dataType === "integer" ||
              parameter.dataType === "float") &&
            (typeof parameter.defaultValue === "number" ||
              typeof parameter.defaultValue === "string")
          ) {
            defaultValue =
              parameter.defaultValue === null
                ? parameter.defaultValue
                : String(parameter.defaultValue);
          }

          return {
            parameter_type: WorkflowParameterTypes.Workflow,
            key: parameter.key,
            description: parameter.description || null,
            workflow_parameter_type: parameter.dataType,
            ...(parameter.defaultValue === null
              ? {}
              : { default_value: defaultValue }),
            ...(parameter.sensitivity
              ? { sensitivity: parameter.sensitivity }
              : {}),
          };
        } else if (
          parameter.parameterType === WorkflowEditorParameterTypes.Context
        ) {
          return {
            parameter_type: WorkflowParameterTypes.Context,
            key: parameter.key,
            description: parameter.description || null,
            source_parameter_key: parameter.sourceParameterKey,
          };
        } else if (
          parameter.parameterType === WorkflowEditorParameterTypes.Secret
        ) {
          return {
            parameter_type:
              WorkflowParameterTypes.Bitwarden_Sensitive_Information,
            key: parameter.key,
            bitwarden_identity_key: parameter.identityKey,
            bitwarden_identity_fields: parameter.identityFields,
            description: parameter.description || null,
            bitwarden_collection_id: parameter.collectionId,
            bitwarden_client_id_aws_secret_key:
              BITWARDEN_CLIENT_ID_AWS_SECRET_KEY,
            bitwarden_client_secret_aws_secret_key:
              BITWARDEN_CLIENT_SECRET_AWS_SECRET_KEY,
            bitwarden_master_password_aws_secret_key:
              BITWARDEN_MASTER_PASSWORD_AWS_SECRET_KEY,
          };
        } else if (
          parameter.parameterType ===
          WorkflowEditorParameterTypes.CreditCardData
        ) {
          return {
            parameter_type: WorkflowParameterTypes.Bitwarden_Credit_Card_Data,
            key: parameter.key,
            description: parameter.description || null,
            bitwarden_item_id: parameter.itemId,
            bitwarden_collection_id: parameter.collectionId,
            bitwarden_client_id_aws_secret_key:
              BITWARDEN_CLIENT_ID_AWS_SECRET_KEY,
            bitwarden_client_secret_aws_secret_key:
              BITWARDEN_CLIENT_SECRET_AWS_SECRET_KEY,
            bitwarden_master_password_aws_secret_key:
              BITWARDEN_MASTER_PASSWORD_AWS_SECRET_KEY,
          };
        } else {
          if (parameterIsBitwardenCredential(parameter)) {
            return {
              parameter_type: WorkflowParameterTypes.Bitwarden_Login_Credential,
              key: parameter.key,
              description: parameter.description || null,
              bitwarden_collection_id: parameter.collectionId,
              bitwarden_item_id: parameter.itemId,
              url_parameter_key: parameter.urlParameterKey,
              bitwarden_client_id_aws_secret_key:
                BITWARDEN_CLIENT_ID_AWS_SECRET_KEY,
              bitwarden_client_secret_aws_secret_key:
                BITWARDEN_CLIENT_SECRET_AWS_SECRET_KEY,
              bitwarden_master_password_aws_secret_key:
                BITWARDEN_MASTER_PASSWORD_AWS_SECRET_KEY,
            };
          } else if (parameterIsSkyvernCredential(parameter)) {
            return skyvernCredentialToParameterYAML(parameter);
          } else if (parameterIsOnePasswordCredential(parameter)) {
            return {
              parameter_type: WorkflowParameterTypes.OnePassword,
              key: parameter.key,
              description: parameter.description || null,
              vault_id: parameter.vaultId,
              item_id: parameter.itemId,
              totp_field_name: parameter.totpFieldName || null,
            };
          } else if (parameterIsAzureVaultCredential(parameter)) {
            return {
              parameter_type: WorkflowParameterTypes.Azure_Vault_Credential,
              key: parameter.key,
              description: parameter.description || null,
              vault_name: parameter.vaultName,
              username_key: parameter.usernameKey,
              password_key: parameter.passwordKey,
              totp_secret_key: parameter.totpSecretKey,
            };
          }
        }
        return undefined;
      },
    )
    .filter(
      (
        param:
          | WorkflowParameterYAML
          | BitwardenLoginCredentialParameterYAML
          | ContextParameterYAML
          | BitwardenSensitiveInformationParameterYAML
          | BitwardenCreditCardDataParameterYAML
          | OnePasswordCredentialParameterYAML
          | AzureVaultCredentialParameterYAML
          | CredentialParameterYAML
          | undefined,
      ): param is
        | WorkflowParameterYAML
        | BitwardenLoginCredentialParameterYAML
        | ContextParameterYAML
        | BitwardenSensitiveInformationParameterYAML
        | BitwardenCreditCardDataParameterYAML
        | OnePasswordCredentialParameterYAML
        | AzureVaultCredentialParameterYAML
        | CredentialParameterYAML => param !== undefined,
    );
}

export {
  applySkyvernCredentialEdit,
  convertToParametersYAML,
  getInitialParameters,
  ROTATION_SELECTION_STRATEGY,
  skyvernCredentialToParameterYAML,
};
