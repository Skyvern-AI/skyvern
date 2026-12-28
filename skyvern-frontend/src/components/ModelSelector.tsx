import { HelpTooltip } from "@/components/HelpTooltip";
import { Label } from "@/components/ui/label";
import { ModelCombobox } from "@/components/ModelCombobox";
import type { ModelOption } from "@/components/modelOptions";
import { getClient } from "@/api/AxiosClient";
import { useQuery } from "@tanstack/react-query";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { ModelsResponse } from "@/api/types";
import { WorkflowModel } from "@/routes/workflows/types/workflowTypes";
import { cn } from "@/util/utils";
import { useWorkflowScopeReadOnly } from "@/routes/workflows/editor/WorkflowScopeContext";
import {
  deprecatedModelNames,
  SKYVERN_OPTIMIZED_LABEL,
  withDeprecationSuffix,
} from "@/components/modelLabels";

type Props = {
  className?: string;
  clearable?: boolean;
  hideLabel?: boolean;
  value: WorkflowModel | null;
  // --
  onChange: (value: WorkflowModel | null) => void;
};

const constants = { SkyvernOptimized: SKYVERN_OPTIMIZED_LABEL } as const;

const enterpriseModelNames = new Set<string>([
  "us.anthropic.claude-opus-4-20250514-v1:0",
  "claude-opus-4-5-20251101",
  "claude-opus-4-6",
  "claude-opus-4-7",
  "claude-opus-4-8",
  "claude-opus-5",
  "claude-opus-5-5",
  "claude-opus-5-6",
  "claude-opus-5-6-medium",
  "claude-opus-5-6-high",
]);

function ModelSelector({
  clearable = true,
  hideLabel = false,
  value,
  onChange,
  className,
}: Props) {
  const credentialGetter = useCredentialGetter();
  const scopeReadOnly = useWorkflowScopeReadOnly();

  const { data: availableModels, isLoading } = useQuery<ModelsResponse>({
    queryKey: ["models"],
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      return client.get("/models").then((res) => res.data);
    },
    enabled: !scopeReadOnly,
  });

  const rawModels = availableModels?.models ?? {};
  const models = Object.fromEntries(
    Object.entries(rawModels).map(([modelName, label]) => [
      modelName,
      withDeprecationSuffix(modelName, label),
    ]),
  );

  const visibleEntries = Object.entries(models).filter(
    ([modelName]) =>
      !deprecatedModelNames.has(modelName) || value?.model_name === modelName,
  );

  // Two ids can share a label; the later one is offered, unless the block already uses the earlier one.
  const byLabel = new Map<string, ModelOption>();
  for (const [modelName, label] of visibleEntries) {
    if (byLabel.get(label)?.value === value?.model_name && value) continue;
    byLabel.set(label, {
      value: modelName,
      label,
      badge: enterpriseModelNames.has(modelName) ? "Enterprise" : undefined,
    });
  }
  const options: Array<ModelOption> = [
    {
      value: constants.SkyvernOptimized,
      label: `${constants.SkyvernOptimized} ✨`,
    },
    ...byLabel.values(),
  ];
  const chosen =
    value && value.model_name in models
      ? value.model_name
      : constants.SkyvernOptimized;

  // Read-only diff shows the stored model verbatim, not remapped through the gated-off /models list.
  if (scopeReadOnly) {
    return (
      <div className="flex items-center justify-between">
        {!hideLabel && (
          <div className="flex gap-2">
            <Label className="text-xs font-normal text-slate-300">Model</Label>
            <HelpTooltip content="The LLM model to use for this block" />
          </div>
        )}
        <div
          data-testid="model-selector-readonly"
          className={
            "flex h-9 items-center rounded-md border border-input px-3 text-sm text-slate-300 " +
            (className || "")
          }
        >
          {value?.model_name ?? constants.SkyvernOptimized}
        </div>
      </div>
    );
  }

  return (
    <div className="flex items-center justify-between">
      {!hideLabel && (
        <div className="flex gap-2">
          <Label className="text-xs font-normal text-slate-300">Model</Label>
          <HelpTooltip content="The LLM model to use for this block" />
        </div>
      )}
      <div className="relative flex items-center">
        <ModelCombobox
          value={chosen}
          options={options}
          loading={isLoading}
          onChange={(next) =>
            onChange(
              next === constants.SkyvernOptimized ? null : { model_name: next },
            )
          }
          className={cn(className, value && clearable && "pr-10")}
        />
        {value && clearable && (
          <>
            <div
              className="pointer-events-none absolute right-8 top-1/2 h-5 w-px -translate-y-1/2 bg-slate-200 opacity-70 dark:bg-slate-700"
              aria-hidden="true"
            />
            <button
              type="button"
              aria-label="Clear selection"
              className="absolute right-0 z-10 flex h-9 w-8 items-center justify-center text-slate-400 hover:text-red-500 focus:outline-none"
              onClick={() => onChange(null)}
              tabIndex={0}
            >
              ×
            </button>
          </>
        )}
      </div>
    </div>
  );
}

ModelSelector.displayName = "ModelSelector";

export { ModelSelector };
