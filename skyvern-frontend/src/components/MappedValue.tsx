import { Cross2Icon } from "@radix-ui/react-icons";
import { useNodes } from "@xyflow/react";
import { useId } from "react";
import { integrationLogo } from "@/components/icons/integrationLogos";
import { useIntegrationCatalogQuery } from "@/hooks/useIntegrationCatalogQuery";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import type { AppNode } from "@/routes/workflows/editor/nodes";
import {
  catalogActionForNode,
  outputRowsForKey,
} from "@/routes/workflows/editor/nodes/mappedOutputRows";
import { type IntegrationCatalogEntryWithActions } from "@/routes/workflows/editor/nodes/IntegrationActionNode/types";
import { getOutputParameterKey } from "@/routes/workflows/editor/workflowEditorUtils";
import { usePageSlots, type WorkflowInputFields } from "@/store/PageSlots";
import { cn } from "@/util/utils";
import { references, wholeReference } from "./mappedValuePaths";

function displayName(path: string): string {
  const [source, ...fields] = path.split(".");
  return fields.length
    ? `${source?.replace(/_output$/, "")} › ${fields.join(".")}`
    : path;
}

export function ValueChip({
  name,
  value,
  detail,
  logo,
}: {
  name: string;
  value: string;
  detail?: string | null;
  logo?: string;
}) {
  const Logo = integrationLogo(logo);
  return (
    <span
      title={detail ? `${value} · ${detail}` : value}
      className="inline-flex min-w-0 max-w-full items-center gap-1.5 rounded-md border border-border bg-slate-elevation3 px-2 py-0.5 text-xs"
    >
      {Logo && <Logo className="size-3.5 shrink-0" />}
      <span className="truncate">{name}</span>
    </span>
  );
}

function WithInputFields({
  children,
}: {
  children: (inputs: ReadonlyArray<WorkflowInputFields>) => React.ReactNode;
}) {
  const { workflowInputFields: Fields } = usePageSlots();
  const workflowPermanentId = useWorkflowPermanentId();
  return Fields && workflowPermanentId ? (
    <Fields workflowPermanentId={workflowPermanentId}>{children}</Fields>
  ) : (
    <>{children([])}</>
  );
}

function ResolvedChip({
  path,
  value,
  inputs,
}: {
  path: string;
  value: string;
  inputs: ReadonlyArray<WorkflowInputFields>;
}) {
  const nodes = useNodes<AppNode>();
  const { data: catalog } =
    useIntegrationCatalogQuery<IntegrationCatalogEntryWithActions>();
  const boundary = path.search(/[.[]/);
  const source = boundary < 0 ? path : path.slice(0, boundary);
  const remainder = boundary < 0 ? "" : path.slice(boundary).replace(/^\./, "");
  const input = inputs.find((item) => item.inputKey === source);
  const inputField = input?.fields.find((field) => field.path === remainder);
  if (input && (!remainder || inputField)) {
    return (
      <ValueChip
        name={`${source} › ${inputField?.label ?? `Whole ${source}`}`}
        value={value}
        detail={inputField?.example ? `e.g. ${inputField.example}` : undefined}
        logo={input.logo}
      />
    );
  }
  const node = nodes.find(
    (item) =>
      item.type !== "start" &&
      item.type !== "nodeAdder" &&
      getOutputParameterKey(item.data.label) === source,
  );
  const row =
    node &&
    outputRowsForKey(source, node, catalog).find((item) => item.key === path);
  const entry = catalogActionForNode(node, catalog)?.entry;
  return (
    <ValueChip
      name={
        node &&
        node.type !== "start" &&
        node.type !== "nodeAdder" &&
        row &&
        row.key !== row.label
          ? `${node.data.label} › ${row.label}`
          : displayName(path)
      }
      value={value}
      detail={row && "detail" in row ? row.detail : undefined}
      logo={entry?.logo}
    />
  );
}

export function MappedValueField({
  path,
  value,
  disabled,
  readOnly,
  className,
  fieldProps,
  onEdit,
  onClear,
}: {
  path: string;
  value: string;
  disabled: boolean;
  readOnly: boolean;
  className?: string;
  fieldProps: Pick<
    React.InputHTMLAttributes<HTMLInputElement>,
    "id" | "name" | "required"
  > &
    React.AriaAttributes;
  onEdit: () => void;
  onClear: () => void;
}) {
  const requiredDescriptionId = useId();
  const valueDescriptionId = useId();
  const required = fieldProps["aria-required"] ?? fieldProps.required;
  const isRequired = required === true || required === "true";
  const fieldAttributes = Object.fromEntries(
    Object.entries(fieldProps).filter(
      ([key]) =>
        key === "id" ||
        key === "name" ||
        (key.startsWith("aria-") && key !== "aria-required") ||
        key.startsWith("data-"),
    ),
  );
  return (
    <div
      className={cn(
        "nopan flex min-h-9 w-full items-center gap-2 rounded-md border border-input px-2 py-1.5",
        className,
      )}
    >
      <button
        {...fieldAttributes}
        aria-describedby={
          [
            fieldProps["aria-describedby"],
            valueDescriptionId,
            isRequired && requiredDescriptionId,
          ]
            .filter(Boolean)
            .join(" ") || undefined
        }
        type="button"
        title="Edit as text"
        disabled={disabled}
        onClick={onEdit}
        className="min-w-0 text-left"
      >
        <span id={valueDescriptionId}>
          <WithInputFields>
            {(inputs) => (
              <ResolvedChip path={path} value={value} inputs={inputs} />
            )}
          </WithInputFields>
        </span>
      </button>
      {isRequired && (
        <span id={requiredDescriptionId} className="sr-only">
          Required
        </span>
      )}
      {!disabled && !readOnly && (
        <button
          type="button"
          aria-label="Remove this value"
          onClick={onClear}
          className="ml-auto rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
        >
          <Cross2Icon className="size-3.5" />
        </button>
      )}
    </div>
  );
}

export function MappedValuesUsed({ value }: { value: string }) {
  const paths = references(value);
  if (!paths.length || wholeReference(value)) return null;
  return (
    <div className="flex flex-wrap items-center gap-1.5 pt-1.5 text-xs text-muted-foreground">
      <span>Uses</span>
      <WithInputFields>
        {(inputs) =>
          paths.map((path) => (
            <ResolvedChip
              key={path}
              path={path}
              value={`{{${path}}}`}
              inputs={inputs}
            />
          ))
        }
      </WithInputFields>
    </div>
  );
}
