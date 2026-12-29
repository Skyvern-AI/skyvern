import { useState } from "react";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";
import { useOAuthConnectionOptions } from "@/hooks/useOAuthConnections";
import { useRequiredFieldAria } from "../RequiredField";
import { isTemplate, toText, UNSET_OPTION, type JsonSchema } from "./types";

type Props = {
  schema: JsonSchema;
  value: unknown;
  disabled: boolean;
  connectionId?: string;
  provider?: string;
  siblingInputs?: Record<string, unknown>;
  onChange: (value: string | undefined) => void;
  id?: string;
  "aria-describedby"?: string;
  "aria-labelledby"?: string;
} & ({ plain: true } | { plain?: false; nodeId: string; name: string });

const MANUAL_OPTION = "__manual__";

export function ConnectionOptionInput(props: Props) {
  const requiredAria = useRequiredFieldAria();
  const { schema, value, disabled, connectionId, onChange } = props;
  const aria = {
    ...requiredAria,
    id: props.id,
    "aria-describedby":
      props["aria-describedby"] ?? requiredAria["aria-describedby"],
  };
  const kind = schema["x-option-kind"];
  const parentKey = schema["x-option-parent"];
  const parentValue = parentKey ? toText(props.siblingInputs?.[parentKey]) : "";
  const parent = /^[A-Za-z0-9_-]{1,128}$/.test(parentValue)
    ? parentValue
    : undefined;
  const text = toText(value);
  const listKey = connectionId ? `${connectionId}/${parent ?? ""}` : null;
  const [manualFor, setManualFor] = useState<string | null>(null);
  if (manualFor !== null && manualFor !== listKey) setManualFor(null);
  const manual = manualFor !== null && manualFor === listKey;
  const waitingForParent = Boolean(parentKey) && !parent;
  const skipList = waitingForParent || manual || isTemplate(value);
  const options = useOAuthConnectionOptions(
    props.provider,
    connectionId,
    kind,
    parent,
    !skipList,
  );
  const listed = options.data?.options ?? [];
  const unlisted =
    text !== "" && !listed.some((option) => option.value === text);
  if (
    skipList ||
    !connectionId ||
    options.isError ||
    (options.isSuccess && unlisted)
  ) {
    const placeholder = !connectionId
      ? "Choose an account first"
      : !waitingForParent
        ? "Paste an ID or link"
        : parentValue
          ? "Choices load when the field above holds a picked item or a plain ID. Paste an ID or link here"
          : "Choose the field above first, or paste an ID or link";
    const inputProps = { ...aria, value: text, disabled, placeholder };
    const changeText = (next: string) => {
      // Stay in the text box while typing, even once the text matches a listed choice.
      setManualFor(next ? listKey : null);
      onChange(next || undefined);
    };
    return props.plain ? (
      <Input
        {...inputProps}
        className="text-ellipsis max-md:h-11"
        onChange={(event) => changeText(event.target.value)}
      />
    ) : (
      <WorkflowBlockInputTextarea
        {...inputProps}
        nodeId={props.nodeId}
        name={props.name}
        className="nopan text-xs"
        onChange={changeText}
      />
    );
  }
  return (
    <Select
      value={text || UNSET_OPTION}
      disabled={disabled || options.isLoading}
      onValueChange={(selected) => {
        if (selected === MANUAL_OPTION) {
          setManualFor(listKey);
          return;
        }
        onChange(selected === UNSET_OPTION ? undefined : selected);
      }}
    >
      <SelectTrigger
        {...aria}
        aria-labelledby={props["aria-labelledby"]}
        className={props.plain ? undefined : "nopan text-xs"}
      >
        <SelectValue placeholder={options.isLoading ? "Loading…" : "Choose"} />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={UNSET_OPTION}>None</SelectItem>
        {unlisted ? (
          // Shows the saved ID while the choices load, instead of a blank field.
          <SelectItem value={text}>{text}</SelectItem>
        ) : null}
        {listed.map((option) => (
          <SelectItem key={option.value} value={option.value}>
            {option.label}
          </SelectItem>
        ))}
        <SelectItem value={MANUAL_OPTION}>
          {options.data?.truncated
            ? "Not all are listed. Enter an ID or link…"
            : "Enter an ID or link…"}
        </SelectItem>
      </SelectContent>
    </Select>
  );
}
