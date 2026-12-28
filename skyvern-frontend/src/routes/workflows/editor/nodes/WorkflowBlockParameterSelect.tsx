import { useEdges, useNodes } from "@xyflow/react";
import { useWorkflowParametersStore } from "@/store/WorkflowParametersStore";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { useIntegrationCatalogQuery } from "@/hooks/useIntegrationCatalogQuery";
import { usePageSlots, type WorkflowInputFields } from "@/store/PageSlots";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import { useWorkflowPermanentId } from "../../WorkflowPermanentIdContext";
import type { AppNode } from ".";
import {
  getAvailableOutputParameterKeys,
  getOutputParameterKey,
  isNodeInsideForLoop,
} from "../workflowEditorUtils";
import { type IntegrationCatalogEntryWithActions } from "./IntegrationActionNode/types";
import {
  GLOBAL_RESERVED_PARAMETERS,
  LOOP_RESERVED_PARAMETERS,
} from "../constants";
import { outputRowsForKey } from "./mappedOutputRows";
import { PlusIcon } from "@radix-ui/react-icons";
import { SwitchBar } from "@/components/SwitchBar";
import { useState } from "react";
import { ScrollArea } from "@/components/ui/scroll-area";
import { ScrollAreaViewport } from "@radix-ui/react-scroll-area";

type Props = {
  nodeId: string;
  onAdd: (parameterKey: string) => void;
  wholeKeysOnly?: boolean;
};

type Row = {
  key: string;
  label: string;
  detail?: string | null;
  group?: string;
};

function WorkflowBlockParameterSelect({ nodeId, onAdd, wholeKeysOnly }: Props) {
  const enabled =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true;
  const workflowPermanentId = useWorkflowPermanentId();
  const { workflowInputFields: WorkflowInputFields } = usePageSlots();
  if (enabled && !wholeKeysOnly && WorkflowInputFields && workflowPermanentId) {
    return (
      <WorkflowInputFields workflowPermanentId={workflowPermanentId}>
        {(inputs) => (
          <UpdatedParameterList nodeId={nodeId} onAdd={onAdd} inputs={inputs} />
        )}
      </WorkflowInputFields>
    );
  }
  return enabled && !wholeKeysOnly ? (
    <UpdatedParameterList nodeId={nodeId} onAdd={onAdd} inputs={[]} />
  ) : (
    <ParameterList
      nodeId={nodeId}
      onAdd={onAdd}
      enabled={enabled}
      inputs={[]}
      wholeKeysOnly={wholeKeysOnly}
    />
  );
}

function UpdatedParameterList(
  props: Props & { inputs: ReadonlyArray<WorkflowInputFields> },
) {
  const { data: catalog } =
    useIntegrationCatalogQuery<IntegrationCatalogEntryWithActions>();
  return <ParameterList {...props} enabled catalog={catalog} />;
}

function ParameterList({
  nodeId,
  onAdd,
  enabled,
  inputs,
  catalog,
  wholeKeysOnly,
}: Props & {
  enabled: boolean;
  inputs: ReadonlyArray<WorkflowInputFields>;
  catalog?: IntegrationCatalogEntryWithActions[];
}) {
  const [content, setContent] = useState("parameters");
  const { parameters } = useWorkflowParametersStore();
  const nodes = useNodes<AppNode>();
  const edges = useEdges();
  const outputKeys = getAvailableOutputParameterKeys(nodes, edges, nodeId);
  const inputRows: Row[] = parameters.flatMap(({ key }) => {
    const input = enabled && inputs.find((item) => item.inputKey === key);
    return input
      ? [
          ...input.fields.map((field) => ({
            key: `${key}.${field.path}`,
            label: field.label,
            group: `${key} · from Gmail: New email`,
            detail: field.example ? `e.g. ${field.example}` : null,
          })),
          {
            key,
            label: `Whole ${key}`,
            group: `${key} · from Gmail: New email`,
            detail: "every field, as one value",
          },
        ]
      : [{ key, label: key }];
  });
  const outputRows: Row[] = outputKeys.flatMap((key) => {
    const node = enabled
      ? nodes.find(
          (item) =>
            item.type !== "start" &&
            item.type !== "nodeAdder" &&
            getOutputParameterKey(item.data.label) === key,
        )
      : undefined;
    return outputRowsForKey(key, node, catalog);
  });
  const reservedParameters = [
    ...GLOBAL_RESERVED_PARAMETERS,
    ...(isNodeInsideForLoop(nodes, nodeId) ? LOOP_RESERVED_PARAMETERS : []),
  ].filter(
    ({ key }) =>
      !enabled ||
      !wholeKeysOnly ||
      parameters.some((parameter) => parameter.key === key),
  );
  const allParameterKeys = parameters.map((parameter) => parameter.key);
  const renderRows = (rows: Row[]) =>
    rows.map((row, index) => (
      <div key={row.key}>
        {row.group && row.group !== rows[index - 1]?.group ? (
          <div className="truncate px-1 pb-2 pt-1 text-[0.625rem] text-muted-foreground">
            {row.group}
          </div>
        ) : null}
        <button
          type="button"
          className="block w-full rounded-md bg-slate-elevation1 px-3 py-2 text-left text-xs hover:bg-slate-elevation2"
          onClick={() => onAdd(row.key)}
        >
          <span className="block">{row.label}</span>
          {row.detail ? (
            <span className="block truncate text-[0.625rem] text-muted-foreground">
              {row.detail}
            </span>
          ) : null}
        </button>
      </div>
    ));

  return (
    <div className="cursor-auto space-y-3">
      <header className="flex justify-between">
        <h1>Add Input</h1>
      </header>
      <SwitchBar
        className="w-full"
        onChange={(value) => setContent(value)}
        value={content}
        options={[
          {
            label: "Inputs",
            value: "parameters",
          },
          {
            label: "Block Outputs",
            value: "outputs",
          },
          {
            label: "System",
            value: "system",
          },
        ]}
      />
      <ScrollArea>
        <ScrollAreaViewport className="max-h-96">
          {content === "parameters" && (
            <div className="space-y-2">
              {enabled
                ? renderRows(inputRows)
                : allParameterKeys.map((parameterKey) => {
                    return (
                      <div
                        key={parameterKey}
                        className="flex cursor-pointer justify-between rounded-md bg-slate-elevation1 px-3 py-2 text-xs hover:bg-slate-elevation2"
                        onClick={() => {
                          onAdd(parameterKey);
                        }}
                      >
                        {parameterKey}
                        <PlusIcon />
                      </div>
                    );
                  })}
              {allParameterKeys.length === 0 && (
                <div className="text-xs">No inputs</div>
              )}
            </div>
          )}
          {content === "outputs" && (
            <div className="space-y-2">
              {enabled
                ? renderRows(outputRows)
                : outputKeys.map((parameterKey) => {
                    return (
                      <div
                        key={parameterKey}
                        className="flex cursor-pointer justify-between rounded-md bg-slate-elevation1 px-3 py-2 text-xs hover:bg-slate-elevation2"
                        onClick={() => {
                          onAdd?.(parameterKey);
                        }}
                      >
                        {parameterKey}
                        <PlusIcon />
                      </div>
                    );
                  })}
              {outputKeys.length === 0 && (
                <div className="text-xs">No outputs</div>
              )}
            </div>
          )}
          {content === "system" && (
            <div className="space-y-2">
              {enabled
                ? renderRows(
                    reservedParameters.map(({ key, description }) => ({
                      key,
                      label: key,
                      detail: description,
                    })),
                  )
                : reservedParameters.map(({ key, description }) => (
                    <div
                      key={key}
                      className="flex cursor-pointer items-center justify-between rounded-md bg-slate-elevation1 px-3 py-2 text-xs hover:bg-slate-elevation2"
                      onClick={() => {
                        onAdd(key);
                      }}
                    >
                      <div>
                        <div>{key}</div>
                        <div className="text-[0.625rem] text-muted-foreground">
                          {description}
                        </div>
                      </div>
                      <PlusIcon className="shrink-0" />
                    </div>
                  ))}
              {reservedParameters.length === 0 && (
                <div className="text-xs">No system values</div>
              )}
            </div>
          )}
        </ScrollAreaViewport>
      </ScrollArea>
    </div>
  );
}

export { WorkflowBlockParameterSelect };
