import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { type CredentialApiResponse } from "@/api/types";

import { useCredentialQuery } from "../../hooks/useCredentialQuery";
import {
  WorkflowParameterValueType,
  type WorkflowParameter,
} from "../../types/workflowTypes";
import { OverviewCodeBlock } from "./OverviewCodeBlock";
import {
  type RunDataFocusPath,
  type RunDataMode,
  RunDataEntry,
  RunDataModeToggle,
  RunDataRow,
  RunDataSection,
  RunDataValue,
} from "./RunDataTable";
import { scrollToCenterInPane } from "./scrollToCenterInPane";
import { isEmptyRunValue } from "../runProjections";

// An empty value hides the row; `to` links the value.
export type RunInputMeta = { label: string; value: string; to?: string };

const VAULT_LABELS: Record<
  NonNullable<CredentialApiResponse["vault_type"]>,
  string
> = {
  skyvern: "Skyvern",
  bitwarden: "Bitwarden",
  bitwarden_connected: "Bitwarden",
  onepassword: "1Password",
  azure_vault: "Azure Key Vault",
  gcp: "GCP Secret Manager",
  aws_secrets_manager: "AWS Secrets Manager",
  custom: "Custom",
};

type RunInputsSectionProps = {
  // Ordered [key, value, definition] entries for the agent (workflow) inputs this run used.
  parameters: Array<[string, unknown, WorkflowParameter?]>;
  // Run-level settings (browser, started by, webhook, proxy, …).
  meta: RunInputMeta[];
  // The run's raw parameters, shown as-is in the JSON view.
  rawInputs?: Record<string, unknown>;
  // An input picked from a block's prompt, and the path inside its value: scrolled to and ringed briefly.
  focused?: { key: string; path: RunDataFocusPath } | null;
};

function CredentialValue({ credentialId }: { credentialId: string }) {
  const { data: credential } = useCredentialQuery(credentialId, {
    retry: false,
  });
  const source = credential?.vault_type
    ? VAULT_LABELS[credential.vault_type]
    : null;
  return (
    <>
      {credential?.name ?? credentialId}
      {source ? (
        <span className="text-muted-foreground"> · {source}</span>
      ) : null}
    </>
  );
}

export function RunInputsSection({
  parameters,
  meta,
  rawInputs = {},
  focused = null,
}: RunInputsSectionProps) {
  const [mode, setMode] = useState<RunDataMode>("table");
  const rootRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!focused) return;
    scrollToCenterInPane(rootRef.current?.querySelector("[data-focused]"));
  }, [focused]);
  const filledParameters = parameters.filter(
    ([, value]) => !isEmptyRunValue(value),
  );
  const credentials = filledParameters.filter(
    ([, , definition]) =>
      definition?.workflow_parameter_type ===
      WorkflowParameterValueType.CredentialId,
  );
  const plainParameters = filledParameters.filter(
    (entry) => !credentials.includes(entry),
  );
  const settings = meta.filter((entry) => !isEmptyRunValue(entry.value));

  return (
    <div ref={rootRef} className="flex flex-col gap-4">
      <div className="flex justify-end">
        <RunDataModeToggle mode={mode} onModeChange={setMode} />
      </div>
      {mode === "json" ? (
        <OverviewCodeBlock
          value={JSON.stringify(rawInputs, null, 2)}
          maxHeight="none"
        />
      ) : (
        <div className="flex flex-col gap-10">
          {plainParameters.length + credentials.length + settings.length ===
          0 ? (
            <p className="text-sm text-muted-foreground">
              No inputs for this run
            </p>
          ) : null}
          {plainParameters.length > 0 ? (
            <RunDataSection title="Parameters">
              {plainParameters.map(([key, value]) => (
                <RunDataEntry
                  key={key}
                  label={key}
                  value={value}
                  focusPath={key === focused?.key ? focused.path : null}
                />
              ))}
            </RunDataSection>
          ) : null}
          {credentials.length > 0 ? (
            <RunDataSection title="Credentials">
              {credentials.map(([key, value]) => (
                <RunDataRow
                  key={key}
                  label={key}
                  focused={key === focused?.key}
                >
                  {typeof value === "string" ? (
                    <CredentialValue credentialId={value} />
                  ) : (
                    <RunDataValue value={value} />
                  )}
                </RunDataRow>
              ))}
            </RunDataSection>
          ) : null}
          {settings.length > 0 ? (
            <RunDataSection title="Run settings">
              {settings.map((entry) => (
                <RunDataRow
                  key={entry.label}
                  label={entry.label}
                  copyValue={entry.value}
                >
                  {entry.to ? (
                    <Link
                      to={entry.to}
                      className="underline decoration-muted-foreground/50 underline-offset-4 hover:decoration-current"
                    >
                      {entry.value}
                    </Link>
                  ) : (
                    <RunDataValue value={entry.value} />
                  )}
                </RunDataRow>
              ))}
            </RunDataSection>
          ) : null}
        </div>
      )}
    </div>
  );
}
