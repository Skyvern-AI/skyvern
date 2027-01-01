import { useQuery } from "@tanstack/react-query";
import { useId, useState, type ReactNode } from "react";

import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import type {
  WorkflowApiResponse,
  WorkflowParameter,
} from "@/routes/workflows/types/workflowTypes";
import { isMaskedValue } from "@/routes/workflows/workflowRun/secretMarkers";
import {
  getActiveOrgQueryKeyScope,
  useActiveOrgId,
} from "@/store/ActiveOrgContext";

import { workflowRunByIdQueryOptions } from "../../hooks/useWorkflowRunQuery";
import { parseList, type RunGroupItem } from "./nextStepAccounts";
import { hidesAny, inputName } from "./nextStepInputs";
import { Note, Rows } from "./nextStepParts";
import type { GroupItem } from "./runGroup";

type Props = Readonly<{
  workflow: WorkflowApiResponse;
  parameters: ReadonlyArray<WorkflowParameter>;
  disabled: boolean;
  // The runs of these lines may have started already, so the text can't change any more.
  locked: boolean;
  children: (items: RunGroupItem[]) => ReactNode;
}>;

function Line({ children }: { children: string }) {
  return (
    <li className="px-3 py-2 text-xs leading-4 [overflow-wrap:anywhere] max-md:text-[13px]">
      {children}
    </li>
  );
}

export function FailedLine({
  item,
  columns,
  workflow,
}: {
  item: GroupItem;
  columns: ReadonlyArray<string>;
  workflow: WorkflowApiResponse;
}) {
  const credentialGetter = useCredentialGetter();
  const scope = getActiveOrgQueryKeyScope(useActiveOrgId());
  const { data, error } = useQuery({
    ...workflowRunByIdQueryOptions(
      credentialGetter,
      item.workflow_run_id,
      scope,
    ),
    enabled: item.run_status !== null,
    // A run's inputs never change.
    refetchInterval: false,
  });
  const shown =
    data &&
    !error &&
    !hidesAny(data.workflow, columns) &&
    !hidesAny(workflow, columns);
  const values = shown ? columns.map((key) => data.parameters[key]) : [];
  const known =
    values.length > 0 &&
    values.every((value) => value != null && !isMaskedValue(value));
  // The platform later removes the key and the inputs of an old run.
  const number = item.key.startsWith("line-")
    ? item.key.slice("line-".length)
    : item.position + 1;
  return <Line>{known ? values.join(", ") : `Line ${number}`}</Line>;
}

export function NextStepListForm({
  workflow,
  parameters,
  disabled,
  locked,
  children,
}: Props) {
  const id = useId();
  const [text, setText] = useState("");
  const { items, error } = parseList(text, parameters);
  const columns = parameters.map(({ key }) => inputName(key)).join(", ");
  if (locked) {
    // Somebody can hide an input after the person typed these lines.
    const covered = hidesAny(
      workflow,
      parameters.map(({ key }) => key),
    );
    return (
      <>
        <Rows className="max-h-44">
          {items.map((item) => (
            <Line key={item.key}>
              {covered
                ? `Line ${item.key.slice("line-".length)}`
                : Object.values(item.parameters).join(", ")}
            </Line>
          ))}
        </Rows>
        {children(items)}
      </>
    );
  }

  return (
    <>
      <div data-form className="flex min-w-0 flex-col gap-1.5">
        <Label
          htmlFor={id}
          className="block break-words text-xs first-letter:uppercase max-md:text-[13px]"
        >
          {parameters.length === 1 ? columns : "Paste a list"}
        </Label>
        <Note>
          Paste your list, and the agent runs once for each line.
          {parameters.length > 1
            ? ` Separate columns with tabs in this order: ${columns}.`
            : null}
        </Note>
        <Textarea
          id={id}
          disabled={disabled}
          rows={5}
          className="min-w-0 resize-y"
          value={text}
          aria-invalid={!!error}
          onChange={(event) => setText(event.target.value)}
        />
        {error ? (
          <p
            role="alert"
            className="break-words text-xs text-destructive max-md:text-[13px]"
          >
            {error}
          </p>
        ) : null}
      </div>
      {children(items)}
    </>
  );
}
