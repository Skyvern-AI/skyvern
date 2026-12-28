import { useQuery } from "@tanstack/react-query";
import { useNodesData } from "@xyflow/react";

import { getClient } from "@/api/AxiosClient";
import { HelpTooltip } from "@/components/HelpTooltip";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { MultiSelect } from "@/components/ui/multi-select";
import { Switch } from "@/components/ui/switch";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { AGENT_STEP_DATA_FLOW_FLAG } from "@/util/featureFlags";
import { WorkflowBlockInputSet } from "@/components/WorkflowBlockInputSet";
import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";
import { WorkflowDataSchemaInputGroup } from "@/components/DataSchemaInputGroup/WorkflowDataSchemaInputGroup";
import { ErrorCodeMappingEditor } from "@/routes/workflows/editor/ErrorCodeMappingEditor";
import type { WorkflowBlockType } from "@/routes/workflows/types/workflowTypes";
import { useWorkflowParametersStore } from "@/store/WorkflowParametersStore";
import { deepEqualStringArrays } from "@/util/equality";

import { helpTooltips } from "../../helpContent";
import { useUpdate } from "../../useUpdate";
import { useWorkflowScopeReadOnly } from "../../WorkflowScopeContext";
import { errorMappingExampleValue, workflowBlockTitle } from "../types";
import {
  AGENT_STEP_MAX_TURNS_LIMIT,
  agentStepDefaultDataSchema,
  agentStepToolTitles,
  approvalFieldInputs,
  type AgentStepNode,
  type AgentStepNodeData,
  type ApprovalField,
} from "./types";

type AgentStepTool = {
  name: string;
  description: string;
  block_type: WorkflowBlockType | null;
  reads_private?: boolean;
  open_destination?: boolean;
  approval_fields?: Array<ApprovalField>;
};

function agentStepToolTitle(tool: AgentStepTool): string {
  return (
    agentStepToolTitles[tool.name] ||
    (tool.block_type && workflowBlockTitle[tool.block_type]) ||
    tool.name
  );
}

function useAgentStepToolsQuery() {
  const credentialGetter = useCredentialGetter();

  return useQuery<Array<AgentStepTool>>({
    queryKey: ["agent-step-tools"],
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      return client
        .get<Array<AgentStepTool>>("/agent_step_tools")
        .then((response) => response.data);
    },
    staleTime: 60 * 60 * 1000,
  });
}

function AgentStepEditor({ blockId }: { blockId: string }) {
  const nodeSlice = useNodesData<AgentStepNode>(blockId);
  if (!nodeSlice || nodeSlice.type !== "agentStep") {
    return null;
  }
  return <AgentStepEditorBody blockId={blockId} data={nodeSlice.data} />;
}

function AgentStepEditorBody({
  blockId,
  data,
}: {
  blockId: string;
  data: AgentStepNodeData;
}) {
  const update = useUpdate<AgentStepNodeData>({
    id: blockId,
    editable: data.editable,
  });
  const { data: tools } = useAgentStepToolsQuery();
  const dataFlowRule = useFeatureFlag(AGENT_STEP_DATA_FLOW_FLAG) === true;
  const { parameters } = useWorkflowParametersStore();
  const readOnlyScope = useWorkflowScopeReadOnly();
  const needsCredential =
    !readOnlyScope &&
    data.tools.includes("login") &&
    !data.parameterKeys.some((key) =>
      parameters.some(
        (parameter) =>
          parameter.key === key &&
          (parameter.parameterType === "credential" ||
            parameter.parameterType === "onepassword"),
      ),
    );
  const toolOptions = tools
    ? tools
        .map((tool) => ({
          label: agentStepToolTitle(tool),
          value: tool.name,
          description: tool.description,
        }))
        .sort((a, b) => a.label.localeCompare(b.label))
    : data.tools.map((tool) => ({ label: tool, value: tool }));
  const listedTools = (tools ?? []).filter((tool) =>
    data.tools.includes(tool.name),
  );
  const approvableTools = listedTools.filter(
    (tool) => (tool.approval_fields ?? []).length > 0,
  );
  const privateReaders = listedTools.filter((tool) => tool.reads_private);
  const openSenders = listedTools.filter(
    (tool) =>
      tool.open_destination &&
      !(tool.approval_fields ?? []).some((field) =>
        data.approvedDestinations[tool.name]?.[field]?.trim(),
      ),
  );
  const toolTitles = (list: Array<AgentStepTool>) =>
    list.map(agentStepToolTitle).sort().join(", ");

  return (
    <div data-testid="agent-step-block-form" className="space-y-4">
      <div className="space-y-2">
        <div className="flex gap-2">
          <Label className="text-xs text-tertiary-foreground">Prompt</Label>
          <HelpTooltip content={helpTooltips["agentStep"]["prompt"]} />
        </div>
        <WorkflowBlockInputTextarea
          name="prompt"
          nodeId={blockId}
          onChange={(value) => update({ prompt: value })}
          value={data.prompt}
          placeholder="What should the agent find out or do?"
          className="nopan text-xs"
        />
      </div>
      <WorkflowDataSchemaInputGroup
        deferKey={JSON.stringify([blockId, "dataSchema"])}
        exampleValue={agentStepDefaultDataSchema}
        helpTooltip={helpTooltips["agentStep"]["dataSchema"]}
        hideEnableToggle
        onChange={(dataSchema) => update({ dataSchema })}
        suggestionContext={{ current_schema: data.dataSchema }}
        value={data.dataSchema}
      />
      <div className="space-y-2">
        <Label className="text-xs text-tertiary-foreground">Inputs</Label>
        <WorkflowBlockInputSet
          nodeId={blockId}
          onChange={(parameterKeys) => {
            const newParameterKeys = Array.from(parameterKeys);
            if (!deepEqualStringArrays(data.parameterKeys, newParameterKeys)) {
              update({ parameterKeys: newParameterKeys });
            }
          }}
          values={new Set(data.parameterKeys ?? [])}
        />
      </div>
      <div className="space-y-2">
        <div className="flex gap-2">
          <Label className="text-xs text-tertiary-foreground">Max Turns</Label>
          <HelpTooltip content={helpTooltips["agentStep"]["maxTurns"]} />
        </div>
        <Input
          className="nopan w-52 text-xs"
          disabled={!data.editable}
          max={AGENT_STEP_MAX_TURNS_LIMIT}
          min={1}
          onChange={(event) => {
            const value = Number.parseInt(event.target.value, 10);
            if (Number.isNaN(value)) {
              return;
            }
            update({
              maxTurns: Math.min(
                AGENT_STEP_MAX_TURNS_LIMIT,
                Math.max(1, value),
              ),
            });
          }}
          type="number"
          value={data.maxTurns}
        />
      </div>
      <div className="space-y-2">
        <div className="flex gap-2">
          <Label
            className="text-xs text-tertiary-foreground"
            htmlFor={`${blockId}-tools`}
          >
            Tools
          </Label>
          <HelpTooltip content={helpTooltips["agentStep"]["tools"]} />
        </div>
        <MultiSelect
          className="nopan"
          disabled={!data.editable || !tools}
          id={`${blockId}-tools`}
          maxCount={50}
          onValueChange={(tools) => update({ tools })}
          options={toolOptions}
          placeholder="Choose the tools this step may call"
          value={data.tools}
        />
        {needsCredential && (
          <p className="text-xs text-tertiary-foreground">
            Login needs a saved login: add one under Inputs.
          </p>
        )}
      </div>
      <div className="space-y-2">
        <div className="flex items-center justify-between">
          <div className="flex gap-2">
            <Label className="text-xs font-normal text-tertiary-foreground">
              Error Messages
            </Label>
            <HelpTooltip
              content={helpTooltips["agentStep"]["errorCodeMapping"]}
            />
          </div>
          <div className="w-52">
            <Switch
              checked={data.errorCodeMapping !== "null"}
              onCheckedChange={(checked) => {
                if (!data.editable) return;
                update({
                  errorCodeMapping: checked
                    ? JSON.stringify(errorMappingExampleValue, null, 2)
                    : "null",
                });
              }}
            />
          </div>
        </div>
        {data.errorCodeMapping !== "null" && (
          <ErrorCodeMappingEditor
            deferKey={JSON.stringify([blockId, "errorCodeMapping"])}
            label={data.label}
            value={data.errorCodeMapping}
            onChange={(value) => update({ errorCodeMapping: value })}
            readOnly={!data.editable}
          />
        )}
      </div>
      {dataFlowRule && approvableTools.length > 0 && (
        <div
          data-testid="agent-step-approved-destinations"
          className="space-y-2"
        >
          <div className="flex gap-2">
            <Label className="text-xs text-tertiary-foreground">
              Approved destinations
            </Label>
            <HelpTooltip
              content={helpTooltips["agentStep"]["approvedDestinations"]}
            />
          </div>
          {approvableTools.map((tool) => (
            <div key={tool.name} className="space-y-1">
              <p className="text-xs">{agentStepToolTitle(tool)}</p>
              {(tool.approval_fields ?? []).map((field) => (
                <Input
                  key={field}
                  aria-label={`${agentStepToolTitle(tool)}: ${approvalFieldInputs[field].label}`}
                  className="nopan text-xs"
                  disabled={!data.editable}
                  onChange={(event) =>
                    update({
                      approvedDestinations: {
                        ...data.approvedDestinations,
                        [tool.name]: {
                          ...data.approvedDestinations[tool.name],
                          [field]: event.target.value,
                        },
                      },
                    })
                  }
                  placeholder={`${approvalFieldInputs[field].label}: ${approvalFieldInputs[field].placeholder}`}
                  value={data.approvedDestinations[tool.name]?.[field] ?? ""}
                />
              ))}
            </div>
          ))}
        </div>
      )}
      {dataFlowRule && (
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <Label className="truncate text-xs font-normal text-tertiary-foreground">
              Allow any destination
            </Label>
            <HelpTooltip
              content={helpTooltips["agentStep"]["allowOpenDestinations"]}
            />
          </div>
          <div className="w-52 shrink-0">
            <Switch
              aria-label="Allow any destination"
              checked={data.allowOpenDestinationsAfterPrivateRead}
              data-testid="agent-step-allow-open-destinations-switch"
              disabled={!data.editable}
              onCheckedChange={(checked) =>
                update({ allowOpenDestinationsAfterPrivateRead: checked })
              }
            />
          </div>
        </div>
      )}
      {dataFlowRule &&
        !data.allowOpenDestinationsAfterPrivateRead &&
        privateReaders.length > 0 &&
        openSenders.length > 0 && (
          <p
            data-testid="agent-step-destination-warning"
            className="text-xs text-amber-700 dark:text-amber-400"
          >
            This step can read private data ({toolTitles(privateReaders)}) and
            send it anywhere ({toolTitles(openSenders)}). Add approved
            destinations where a tool takes them, or allow any destination.
          </p>
        )}
    </div>
  );
}

export { AgentStepEditor };
