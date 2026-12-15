import { useState, type ReactNode } from "react";

import { HelpTooltip } from "@/components/HelpTooltip";
import { WorkflowBlockInput } from "@/components/WorkflowBlockInput";
import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

import { helpTooltips } from "../../helpContent";

type AzureBlobAuthMethod = "account_key" | "service_principal";

type AzureBlobAuthValues = {
  azureStorageAccountKey: string | null;
  azureTenantId: string | null;
  azureClientId: string | null;
  azureClientSecret: string | null;
};

type AzureBlobAuthFieldsProps = AzureBlobAuthValues & {
  blockId: string;
  editable: boolean;
  labelClassName: string;
  update: (patch: Partial<AzureBlobAuthValues>) => void;
};

const AUTH_METHOD_HELP =
  "Account key signs requests with the storage account's access key. Service principal signs in with a Microsoft Entra ID app registration, so the account can have access keys disabled. Give the app the Storage Blob Data Contributor role on the account or container.";

function initialAuthMethod(values: AzureBlobAuthValues): AzureBlobAuthMethod {
  if (values.azureStorageAccountKey) {
    return "account_key";
  }
  if (
    values.azureTenantId ||
    values.azureClientId ||
    values.azureClientSecret
  ) {
    return "service_principal";
  }
  return "account_key";
}

function AzureBlobAuthFields({
  blockId,
  editable,
  labelClassName,
  update,
  ...values
}: AzureBlobAuthFieldsProps) {
  const [method, setMethod] = useState<AzureBlobAuthMethod>(() =>
    initialAuthMethod(values),
  );

  const field = (label: string, help: string, input: ReactNode) => (
    <div className="space-y-2">
      <div className="flex items-center gap-2">
        <Label className={labelClassName}>{label}</Label>
        <HelpTooltip content={help} />
      </div>
      {input}
    </div>
  );

  return (
    <>
      {field(
        "Authentication",
        AUTH_METHOD_HELP,
        <Select
          value={method}
          onValueChange={(value) => {
            if (!value || value === method) {
              return;
            }
            const next = value as AzureBlobAuthMethod;
            setMethod(next);
            // The backend prefers the account key when both are set, so switching clears the other method.
            update(
              next === "service_principal"
                ? { azureStorageAccountKey: null }
                : {
                    azureTenantId: null,
                    azureClientId: null,
                    azureClientSecret: null,
                  },
            );
          }}
          disabled={!editable}
        >
          <SelectTrigger className="nopan text-xs" aria-label="Authentication">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="account_key">Account key</SelectItem>
            <SelectItem value="service_principal">
              Service principal (Entra ID)
            </SelectItem>
          </SelectContent>
        </Select>,
      )}
      {method === "account_key" &&
        field(
          "Storage Account Key",
          helpTooltips["fileUpload"]["azure_storage_account_key"],
          <WorkflowBlockInput
            name="azureStorageAccountKey"
            nodeId={blockId}
            type="password"
            value={values.azureStorageAccountKey ?? ""}
            className="nopan text-xs"
            onChange={(value) => update({ azureStorageAccountKey: value })}
          />,
        )}
      {method === "service_principal" && (
        <>
          {field(
            "Tenant ID",
            "The Directory (tenant) ID of the Microsoft Entra ID app registration.",
            <WorkflowBlockInputTextarea
              name="azureTenantId"
              nodeId={blockId}
              value={values.azureTenantId ?? ""}
              className="nopan text-xs"
              onChange={(value) => update({ azureTenantId: value })}
            />,
          )}
          {field(
            "Client ID",
            "The Application (client) ID of the app registration.",
            <WorkflowBlockInputTextarea
              name="azureClientId"
              nodeId={blockId}
              value={values.azureClientId ?? ""}
              className="nopan text-xs"
              onChange={(value) => update({ azureClientId: value })}
            />,
          )}
          {field(
            "Client Secret",
            "A client secret of the app registration. Use a credential parameter to keep it out of the workflow.",
            <WorkflowBlockInput
              name="azureClientSecret"
              nodeId={blockId}
              type="password"
              value={values.azureClientSecret ?? ""}
              className="nopan text-xs"
              onChange={(value) => update({ azureClientSecret: value })}
            />,
          )}
        </>
      )}
    </>
  );
}

export { AzureBlobAuthFields };
