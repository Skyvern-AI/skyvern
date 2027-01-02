import {
  ChevronDownIcon,
  MixerVerticalIcon,
  PlayIcon,
  ReloadIcon,
} from "@radix-ui/react-icons";
import { useIsMutating, useQueryClient } from "@tanstack/react-query";
import { usePostHog } from "posthog-js/react";
import { type ComponentProps, useId, useRef, useState } from "react";

import { type FileInputValue, FileUpload } from "@/components/FileUpload";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useWorkflowHasChangesStore } from "@/store/WorkflowHasChangesStore";
import { useWorkflowParametersStore } from "@/store/WorkflowParametersStore";
import {
  refuseMutationDuringYamlCommit,
  selectSaveLockReason,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";
import { cn, isRecord } from "@/util/utils";

import { CredentialsModal } from "@/routes/credentials/CredentialsModal";
import {
  holdsRedactedExample,
  redactedExample,
  takesList,
} from "@/routes/discover/templateCatalog";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";

import { useSaveWorkflow } from "../../editor/hooks/useSaveWorkflow";
import {
  type Marks,
  placeInHistory,
  useRunReadyMadeAgent,
} from "../../hooks/useRunReadyMadeAgent";
import { ControlTooltip } from "../../studio/ControlTooltip";
import { CredentialCombobox } from "../../components/CredentialCombobox";
import { validateBitwardenLoginCredential } from "../../editor/panels/util";
import {
  parameterIsAzureVaultCredential,
  parameterIsBitwardenCredential,
  parameterIsSkyvernCredential,
  type ParametersState,
} from "../../editor/types";
import { nameOfItem, readableName } from "../../readableName";
import {
  filesKind,
  type FilesKind,
  isNothingYet,
  isTextList,
  onSamplePage,
  sampleCompany,
} from "../../templateGuidance";
import {
  type WorkflowApiResponse,
  WorkflowParameterValueType,
} from "../../types/workflowTypes";
import {
  parseJsonWorkflowParameterValue,
  validateJsonWorkflowParameterValue,
} from "../../utils";
import { isSecretInput } from "../../workflowRun/secretMarkers";
import { CardHeader, CardPill, EmberCard } from "./cardChrome";
import { FilesInput } from "./FilesInput";

type FieldKind =
  | "login"
  | "text"
  | "date"
  | "list"
  | "json"
  | "file"
  | FilesKind
  | "elsewhere";

const KINDS: Partial<Record<string, FieldKind>> = {
  [WorkflowParameterValueType.String]: "text",
  [WorkflowParameterValueType.Integer]: "text",
  [WorkflowParameterValueType.Float]: "text",
  [WorkflowParameterValueType.JSON]: "json",
  [WorkflowParameterValueType.FileURL]: "file",
};

const FILL_IN: Partial<Record<FieldKind, string>> = {
  login: "Choose a login, or add one.",
  date: "Choose a date.",
  file: "Add a file first.",
  files: "Add a file first.",
  photos: "Add a photo first.",
};

// An agent that says this about an input reads the day first. The browser's own calendar field shows every
// person the order that they know, so the card turns the date around and nobody has to read the hint.
const DAY_FIRST_HINT = /^day\/month\/year(, such as [\d/]+)?$/i;

function isDate(description: string | null | undefined, value: string) {
  return (
    DAY_FIRST_HINT.test(description ?? "") &&
    /^(\d{2}\/\d{2}\/\d{4})?$/.test(value)
  );
}

function turnAround(date: string, from: string, to: string): string {
  return date.split(from).reverse().join(to);
}

function isNumber(dataType?: string): boolean {
  return (
    dataType === WorkflowParameterValueType.Integer ||
    dataType === WorkflowParameterValueType.Float
  );
}

function numericError(
  dataType: string | undefined,
  value: string,
): string | null {
  const trimmed = value.trim();
  if (trimmed === "") return null;
  if (dataType === WorkflowParameterValueType.Integer) {
    return /^-?\d+$/.test(trimmed) ? null : "Enter a whole number";
  }
  if (dataType === WorkflowParameterValueType.Float) {
    return /^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$/.test(trimmed)
      ? null
      : "Enter a number";
  }
  return null;
}

// The stored value as text for the field, and the typed text as the value that the run takes.
function toText(stored: unknown): string {
  if (isTextList(stored)) return stored.join("\n");
  return typeof stored === "object" && stored !== null
    ? JSON.stringify(stored, null, 2)
    : String(stored ?? "");
}

function toLines(text: string): string[] {
  return text.split("\n").flatMap((line) => line.trim() || []);
}

function isFiles(kind: FieldKind): kind is FilesKind {
  return kind === "photos" || kind === "files";
}

function fromText(text: string, kind: FieldKind, dataType?: string): unknown {
  if (kind === "list" || isFiles(kind)) return toLines(text);
  if (kind === "json") return parseJsonWorkflowParameterValue(text);
  return isNumber(dataType) && text.trim() === "" ? null : text;
}

function addressOf(file: FileInputValue | undefined): string {
  return typeof file === "string" ? file : (file?.s3uri ?? "");
}

// A login that stays in Bitwarden or Azure Key Vault has no value here: its settings are on the start block.
function isVaultLoginSetUp(parameter: ParametersState[number]): boolean {
  if (parameter.parameterType !== "credential") return false;
  if (parameterIsBitwardenCredential(parameter)) {
    return !validateBitwardenLoginCredential(
      parameter.collectionId,
      parameter.itemId,
      parameter.urlParameterKey,
    );
  }
  return (
    parameterIsAzureVaultCredential(parameter) &&
    Boolean(
      parameter.vaultName && parameter.usernameKey && parameter.passwordKey,
    )
  );
}

type Edits = Record<string, string | undefined>;

function toField(
  parameter: ParametersState[number],
  edits: Edits,
  // Set for our original: the app has the examples of its hidden inputs.
  originalId: string | undefined,
) {
  const login =
    parameter.parameterType === "credential" &&
    parameterIsSkyvernCredential(parameter);
  const isInput = parameter.parameterType === "workflow";
  const hidden = isInput && isSecretInput(parameter);
  // A text typed into a hidden input never turns up in one that is less hidden and takes its name later.
  const editKey = hidden
    ? `${parameter.key} (${parameter.sensitivity})`
    : parameter.key;
  const defaultValue = isInput
    ? parameter.defaultValue
    : login
      ? parameter.credentialId
      : undefined;
  const dataType = "dataType" in parameter ? parameter.dataType : undefined;
  const stored = hidden
    ? redactedExample(originalId, parameter.key, dataType)
    : defaultValue;
  const storedText = toText(stored);
  const edit = Object.prototype.hasOwnProperty.call(edits, editKey)
    ? edits[editKey]
    : undefined;
  const typed = edit === storedText ? undefined : edit;
  const value = typed ?? storedText;
  // Nothing says what an empty hidden JSON input holds, so it takes both: a list, one on each line, or JSON.
  const isList = hidden
    ? dataType === WorkflowParameterValueType.JSON &&
      isTextList(defaultValue || []) &&
      !/^\s*[[{]/.test(value)
    : isTextList(stored);
  const byType: FieldKind = login
    ? "login"
    : isInput
      ? isList
        ? (isTextList(stored) && filesKind(parameter.key, stored)) || "list"
        : (KINDS[parameter.dataType] ?? "elsewhere")
      : "elsewhere";
  const kind =
    !hidden && byType === "text" && isDate(parameter.description, value)
      ? "date"
      : byType;
  // Where nothing says that it takes a list, a text that JSON gives back as it was typed goes as JSON: 123 is a
  // number then. 1.10 and a very long number would change, so they stay texts.
  const sentAs: FieldKind =
    kind === "list" &&
    hidden &&
    !defaultValue &&
    !takesList(parameter.key) &&
    JSON.stringify(parseJsonWorkflowParameterValue(value)) === value.trim()
      ? "json"
      : kind;
  return {
    key: parameter.key,
    editKey,
    name: readableName(parameter.key),
    description: parameter.description,
    kind,
    dataType,
    value,
    storedText,
    hidden,
    mark: isInput ? parameter.sensitivity : undefined,
    edited: typed !== undefined,
    hasStoredValue:
      isVaultLoginSetUp(parameter) ||
      (hidden && !originalId && defaultValue != null && defaultValue !== ""),
    hasOurExample: holdsRedactedExample(parameter.key, defaultValue),
    // What the run gets: the stored value as it is, unless something was typed. Without a login it gets null:
    // the server runs an agent without one only if its default is null, not an empty text.
    sent: login
      ? value || null
      : typed === undefined
        ? stored
        : fromText(typed, sentAs, dataType),
    // An input that may stay empty has an empty text as its value, and so has a login whose default is null: the
    // server runs the agent without it. A login without a type is part of the agent, which can't run without it.
    optional:
      (hidden || kind === "text" || (login && dataType !== undefined)) &&
      defaultValue === "",
    error:
      kind === "json" &&
      value !== "" &&
      validateJsonWorkflowParameterValue(value) !== true
        ? "Not valid yet: check the quotes, commas and brackets."
        : numericError(dataType, value),
  };
}

function toFields(
  parameters: ParametersState,
  edits: Edits,
  originalId: string | undefined,
) {
  const inputs = parameters
    .filter(
      (parameter) =>
        parameter.parameterType === "workflow" ||
        parameter.parameterType === "credential",
    )
    .map((parameter) => toField(parameter, edits, originalId));
  // Where one of our sample files stands says nothing about the website that the agent opens.
  const mayBeWebsite = (field: (typeof inputs)[number]) =>
    !field.hidden && field.kind !== "file" && !isFiles(field.kind);
  const opensOurPage = onSamplePage(
    inputs.filter(mayBeWebsite).map((field) => field.value),
  );
  // Our hidden examples are one made-up person on our sample page, so they only count there, and together. Next to a
  // value or a website of their own, nobody would see that the rest is ours.
  const onlyOurExamples =
    opensOurPage &&
    inputs
      .filter((field) => field.hidden)
      .every(
        (field) => !field.edited && (field.hasOurExample || field.optional),
      );
  return inputs.map((field) => {
    const unneeded =
      field.kind === "login" && field.dataType !== undefined && opensOurPage;
    return {
      ...field,
      hasStoredValue:
        field.hasStoredValue && (onlyOurExamples || !field.hasOurExample),
      optional: field.optional || unneeded,
      hint:
        field.kind === "login" &&
        field.optional &&
        !unneeded &&
        field.value === ""
          ? "Choose a login if the website asks you to sign in."
          : null,
      // About the example, as long as it stands there.
      description: unneeded
        ? "Not needed for the example"
        : ((mayBeWebsite(field) ? sampleCompany(field.value) : undefined) ??
          field.description),
    };
  });
}

function isMissing(field: ReturnType<typeof toFields>[number]): boolean {
  return (
    !field.optional &&
    !field.hasStoredValue &&
    (field.kind === "elsewhere"
      ? field.sent == null
      : isNothingYet(field.value))
  );
}

function isItemList(value: unknown): value is Record<string, unknown>[] {
  return Array.isArray(value) && value.length > 0 && value.every(isRecord);
}

const MAX_ITEMS = 5;

// A list of things, such as products, as people read it. Its code opens only to change it.
function ItemList({ items }: { items: Record<string, unknown>[] }) {
  return (
    <ul className="divide-y rounded-md border">
      {items.slice(0, MAX_ITEMS).map((item, index) => {
        const name = nameOfItem(item);
        const about = Object.entries(item)
          .map(([key, value]) => [key, String(value ?? "")] as const)
          .filter(
            ([, text]) => text !== "" && text !== name && !text.includes("://"),
          );
        return (
          <li key={index} className="break-words px-3 py-2 text-sm">
            {name}
            <div className="text-[11px] text-muted-foreground">
              {about
                .map(([key, text]) => `${readableName(key)} ${text}`)
                .join(" · ")}
            </div>
          </li>
        );
      })}
      {items.length > MAX_ITEMS ? (
        <li className="px-3 py-2 text-[11px] text-muted-foreground">
          and {items.length - MAX_ITEMS} more
        </li>
      ) : null}
    </ul>
  );
}

function OpenButton({
  children,
  onClick,
}: {
  children: string;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      className="flex items-center gap-1 rounded text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring max-md:min-h-11"
      onClick={onClick}
    >
      <ChevronDownIcon className="size-3.5" aria-hidden="true" />
      {children}
    </button>
  );
}

// One line would hide most of a long value, and drop its line breaks on the first key. The hidden copy
// gives the height: a field that measures itself shrinks for a moment, and the chat loses its place.
function TextInput({
  value,
  className,
  ...props
}: ComponentProps<typeof Textarea> & { value: string }) {
  return (
    <div className="grid">
      <Textarea
        rows={1}
        value={value}
        className={cn("col-start-1 row-start-1 min-h-0 resize-none", className)}
        {...props}
      />
      <div
        aria-hidden="true"
        // Whole lines, the space above them and the border: a longer text never ends in half a line.
        // Six of them on a phone and in a low window, where twelve push the button out of view.
        className={cn(
          "invisible col-start-1 row-start-1 max-h-[calc(12lh+0.75rem)] overflow-hidden whitespace-pre-wrap break-words border px-3 py-2 text-sm max-md:max-h-[calc(6lh+0.75rem)] max-md:text-base [@media(max-height:800px)]:max-h-[calc(6lh+0.75rem)]",
          className,
        )}
      >
        {`${value} `}
      </div>
    </div>
  );
}

type Props = {
  // Starts the run and opens its page. Whatever goes wrong has been said by the time this settles.
  onRun: (
    values: Record<string, unknown>,
    pressedOn: string,
    marks: Marks,
    // The agent as it was saved for this run, if something had to be saved.
    savedAgent?: WorkflowApiResponse,
  ) => Promise<unknown>;
  // Our original can't be saved: the copy that onRun makes takes the values.
  original?: boolean;
};

function TemplateInputsCard({ onRun, original = false }: Props) {
  const postHog = usePostHog();
  const workflowPermanentId = useWorkflowPermanentId();
  const { parameters, setParametersFromUser } = useWorkflowParametersStore();
  const setHasChanges = useWorkflowHasChangesStore(
    (state) => state.setHasChanges,
  );
  const saveLockReason = useWorkflowYamlEditorStore(selectSaveLockReason);
  const saveBlockedReason =
    useWorkflowHasChangesStore((state) => state.saveBlockedReason) ||
    saveLockReason;
  const [edits, setEdits] = useState<Edits>({});
  // The edits hold the address of an uploaded file; its name is only known here.
  const [uploads, setUploads] = useState<Record<string, FileInputValue>>({});
  const onSave = useSaveWorkflow();
  const [saved, setSaved] = useState<"saved" | "applied" | null>(null);
  const [saving, setSaving] = useState(false);
  const [starting, setStarting] = useState(false);
  const runInFlight = useRef(false);
  const [pressedRun, setPressedRun] = useState(false);
  const [creatingFor, setCreatingFor] = useState<string | null>(null);
  const [showsOptional, setShowsOptional] = useState(false);
  // The list whose code is open.
  const [openList, setOpenList] = useState<string | null>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const cardId = useId();
  const uploading = useIsMutating({ mutationKey: [cardId] }) > 0;

  const originalId = original ? workflowPermanentId : undefined;
  const fields = toFields(parameters, edits, originalId);
  const edited = fields.some((field) => field.edited);
  const savable = fields.filter((field) => field.edited && !field.hidden);
  const hasInvalidEdit = fields.some((field) => field.error !== null);
  const hasInvalidDefault = fields.some(
    (field) => !field.hidden && field.error !== null,
  );
  const missing = fields.filter(isMissing);
  // What may stay empty would only push the button out of view. A login stays: it shows what the
  // person's own website will need.
  const folded = showsOptional
    ? []
    : fields.filter(
        (field) =>
          field.optional && field.kind !== "login" && !(field.editKey in edits),
      );

  // What a save leaves behind: a hidden input's value goes to the run only.
  const hiddenEdits = Object.fromEntries(
    fields
      .filter((field) => field.hidden && field.editKey in edits)
      .map((field) => [field.editKey, edits[field.editKey]]),
  );

  const setEdit = (
    key: string,
    change: string | ((current: string) => string),
  ) => {
    const stored = fields.find((field) => field.editKey === key)?.storedText;
    setSaved(null);
    setEdits((prev) => {
      const value =
        typeof change === "string" ? change : change(prev[key] ?? stored ?? "");
      // Set back to the stored value is no change, also when that value changes later.
      return { ...prev, [key]: value === stored ? undefined : value };
    });
  };

  const save = async (
    onSaved?: (agent: WorkflowApiResponse) => void,
  ): Promise<boolean> => {
    if (hasInvalidDefault || refuseMutationDuringYamlCommit()) return false;
    const values = new Map(savable.map((field) => [field.key, field.sent]));
    // Without a change here, writing the inputs would only make an open YAML draft count as outdated.
    if (values.size > 0) {
      setParametersFromUser(
        parameters.map((parameter) => {
          if (!values.has(parameter.key)) return parameter;
          if (parameter.parameterType === "workflow") {
            return { ...parameter, defaultValue: values.get(parameter.key) };
          }
          if (
            parameter.parameterType === "credential" &&
            parameterIsSkyvernCredential(parameter)
          ) {
            // A rotation pool would override the primary the user just chose.
            return {
              ...parameter,
              credentialId: edits[parameter.key] ?? "",
              credentialIds: null,
              selectionStrategy: null,
              fallbackCredentialIds: null,
              fallbackTrigger: null,
            };
          }
          return parameter;
        }),
      );
      setHasChanges(true);
    }
    setEdits(hiddenEdits);
    setOpenList(null);
    setSaving(true);
    // onSave already toasts a failure; the values stay applied in the editor for a retry via Save.
    try {
      const agent = await onSave();
      if (agent) onSaved?.(agent);
      setSaved("saved");
      return true;
    } catch {
      setSaved("applied");
      return false;
    } finally {
      setSaving(false);
    }
  };

  const run = async () => {
    if (runInFlight.current) return;
    // Every press, also one that starts nothing because an input is empty.
    postHog.capture("studio.template.run_clicked", {
      workflow_permanent_id: workflowPermanentId,
      on_original: original,
      example_values: !edited && saved === null,
      missing_inputs: missing.length,
    });
    setPressedRun(true);
    const first =
      missing.find((field) => field.kind !== "elsewhere") ??
      fields.find((field) => field.error !== null);
    if (first) {
      cardRef.current
        ?.querySelector<HTMLElement>(
          `[data-input="${CSS.escape(first.key)}"] :is(input, textarea, button)`,
        )
        ?.focus();
    }
    if (missing.length > 0 || hasInvalidEdit) return;
    const pressedOn = placeInHistory();
    runInFlight.current = true;
    setStarting(true);
    try {
      let current = fields;
      let savedAgent: WorkflowApiResponse | undefined;
      // A run starts from what is saved, so a change made in the editor goes along too.
      const unsaved =
        savable.length > 0 || useWorkflowHasChangesStore.getState().hasChanges;
      if (!original && unsaved) {
        if (!(await save((agent) => (savedAgent = agent)))) return;
        const inputs = useWorkflowParametersStore.getState();
        // Somebody who has left the page meanwhile still gets the run. The store may hold another agent's inputs then.
        if (inputs.parametersWorkflowPermanentId === workflowPermanentId) {
          // The YAML that was saved along may have changed what an input is, or whether it's hidden.
          current = toFields(inputs.parameters, hiddenEdits, originalId);
          if (
            current.some((field) => isMissing(field) || field.error !== null)
          ) {
            return;
          }
        }
      }
      await onRun(
        Object.fromEntries(current.map((field) => [field.key, field.sent])),
        pressedOn,
        Object.fromEntries(current.map((field) => [field.key, field.mark])),
        savedAgent,
      );
    } catch {
      // Said already, by the copy or by the run.
    } finally {
      runInFlight.current = false;
      setStarting(false);
    }
  };

  const heading =
    missing.length > 0
      ? `${missing.length} to fill in`
      : !edited && saved === null && fields.some((field) => field.value !== "")
        ? "example values"
        : undefined;

  return (
    <EmberCard>
      <div ref={cardRef}>
        <CardHeader
          icon={<MixerVerticalIcon className="size-3.5" />}
          title={fields.length > 0 ? "Inputs" : "Ready to run"}
          meta={heading}
          right={
            saved ? (
              <CardPill tone={saved === "saved" ? "green" : "amber"}>
                {saved === "saved" ? "Saved" : "Not saved"}
              </CardPill>
            ) : null
          }
        />
        <div className="space-y-3 px-3 pb-3">
          {fields.map((field, index) => {
            if (folded.includes(field)) return null;
            const pickerId = `${cardId}-${index}`;
            const labelId = `${pickerId}-label`;
            const belowId = `${pickerId}-below`;
            const marked = pressedRun && !uploading && missing.includes(field);
            const problem =
              field.error ??
              (marked ? (FILL_IN[field.kind] ?? "Fill this in first.") : null);
            const below = problem ?? field.hint;
            const inputProps = {
              "aria-label": field.name,
              "aria-invalid": problem !== null,
              value: field.value,
              placeholder: field.hasStoredValue ? "Saved value" : undefined,
              className: cn({
                "border-destructive focus-visible:ring-destructive":
                  problem !== null,
                "font-mono": field.kind === "json",
                // Not flex: that would leave the calendar's icon in the middle of the field.
                "block [color-scheme:light] dark:[color-scheme:dark]":
                  field.kind === "date",
              }),
            };
            const note = field.optional
              ? "optional"
              : field.kind === "list"
                ? "one on each line"
                : isFiles(field.kind) && field.value !== ""
                  ? toLines(field.value).length
                  : null;
            return (
              <div
                // Hidden or open is another field: an upload that's still on its way must not end up in an open one.
                key={field.editKey}
                data-input={field.key}
                className={cn("space-y-1", field.hidden && "ph-no-capture")}
                data-private={field.hidden || undefined}
              >
                <div
                  id={labelId}
                  className="text-xs font-semibold text-foreground"
                  title={field.key}
                >
                  {field.name}
                  {note ? (
                    <span className="font-normal text-muted-foreground">
                      {" "}
                      · {note}
                    </span>
                  ) : null}
                </div>
                {field.description && field.kind !== "date" ? (
                  <div className="text-[11px] text-muted-foreground">
                    {field.description}
                  </div>
                ) : null}
                {field.kind === "login" ? (
                  <CredentialCombobox
                    value={field.value}
                    selectedCredentialId={field.value || undefined}
                    onValueChange={(value) => setEdit(field.key, value)}
                    onAddNew={() => setCreatingFor(field.key)}
                    triggerProps={{
                      id: pickerId,
                      "aria-labelledby": `${labelId} ${pickerId}`,
                      "aria-describedby": below ? belowId : undefined,
                      "aria-invalid": problem !== null,
                    }}
                  />
                ) : field.kind === "elsewhere" ? (
                  <div className="text-[11px] text-muted-foreground">
                    Set this one from Inputs on the start block.
                  </div>
                ) : field.kind === "file" ? (
                  <FileUpload
                    // The editor may hold another file than the one that was added here.
                    value={
                      addressOf(uploads[field.editKey]) === field.value
                        ? (uploads[field.editKey] ?? null)
                        : field.value
                    }
                    onChange={(file) => {
                      setUploads((prev) => ({
                        ...prev,
                        [field.editKey]: file,
                      }));
                      setEdit(field.editKey, addressOf(file));
                    }}
                  />
                ) : isFiles(field.kind) ? (
                  <FilesInput
                    kind={field.kind}
                    addresses={toLines(field.value)}
                    onChange={(change) =>
                      setEdit(field.editKey, (text) =>
                        change(toLines(text)).join("\n"),
                      )
                    }
                    mutationKey={[cardId, field.editKey]}
                    labelledBy={labelId}
                    describedBy={below ? belowId : undefined}
                  />
                ) : field.hidden &&
                  field.dataType === WorkflowParameterValueType.String ? (
                  <Input
                    {...inputProps}
                    type="password"
                    autoComplete="new-password"
                    // Our example is readable, and gone with the first letter: a rest of it between the dots
                    // would go unnoticed.
                    {...(!(field.editKey in edits) &&
                      field.value !== "" && {
                        value: "",
                        placeholder: field.value,
                        className: "placeholder:text-foreground",
                      })}
                    onChange={(event) =>
                      setEdit(field.editKey, event.target.value)
                    }
                  />
                ) : field.kind === "date" ? (
                  <Input
                    {...inputProps}
                    type="date"
                    value={turnAround(field.value, "/", "-")}
                    onChange={(event) =>
                      setEdit(
                        field.key,
                        turnAround(event.target.value, "-", "/"),
                      )
                    }
                  />
                ) : isNumber(field.dataType) ? (
                  <Input
                    {...inputProps}
                    onChange={(event) =>
                      setEdit(field.editKey, event.target.value)
                    }
                  />
                ) : isItemList(field.sent) &&
                  openList !== field.key &&
                  !(field.editKey in edits) ? (
                  <>
                    <ItemList items={field.sent} />
                    <OpenButton onClick={() => setOpenList(field.key)}>
                      Change the list
                    </OpenButton>
                  </>
                ) : (
                  <TextInput
                    {...inputProps}
                    autoFocus={openList === field.key}
                    onChange={(event) =>
                      setEdit(field.editKey, event.target.value)
                    }
                  />
                )}
                {below ? (
                  <div
                    id={belowId}
                    className={cn(
                      "text-[11px]",
                      problem ? "text-destructive" : "text-muted-foreground",
                    )}
                  >
                    {below}
                  </div>
                ) : null}
              </div>
            );
          })}
          {folded.length > 0 ? (
            <OpenButton onClick={() => setShowsOptional(true)}>
              {folded.length === 1
                ? `${folded[0]!.name} · optional`
                : `${folded.length} more inputs · optional`}
            </OpenButton>
          ) : null}
          <TooltipProvider>
            <div className="flex flex-wrap gap-2">
              <ControlTooltip
                reason={original ? null : saveBlockedReason}
                blocked={!original && saveBlockedReason !== null}
              >
                <Button
                  size="sm"
                  className="aria-disabled:cursor-default aria-disabled:opacity-50 max-md:h-11 max-md:flex-1"
                  // Off while something is missing: a press then marks what it is and starts nothing.
                  aria-disabled={missing.length > 0 || hasInvalidEdit}
                  disabled={
                    starting ||
                    saving ||
                    uploading ||
                    (!original && Boolean(saveBlockedReason))
                  }
                  onClick={() => void run()}
                >
                  {starting ? (
                    <ReloadIcon className="mr-2 size-3.5 animate-spin" />
                  ) : (
                    <PlayIcon className="mr-2 size-3.5" />
                  )}
                  {starting ? "Starting" : "Run agent"}
                </Button>
              </ControlTooltip>
              {!original && savable.length > 0 && !starting ? (
                <ControlTooltip
                  reason={saveBlockedReason}
                  blocked={saveBlockedReason !== null}
                >
                  <Button
                    size="sm"
                    variant="ghost"
                    className="max-md:h-11"
                    disabled={
                      saving ||
                      uploading ||
                      hasInvalidDefault ||
                      Boolean(saveBlockedReason)
                    }
                    aria-label={
                      saveBlockedReason ? "Save inputs (paused)" : undefined
                    }
                    onClick={() => void save()}
                  >
                    Save inputs
                  </Button>
                </ControlTooltip>
              ) : null}
            </div>
          </TooltipProvider>
        </div>
      </div>
      <CredentialsModal
        isOpen={creatingFor !== null}
        onOpenChange={(open) => {
          if (!open) setCreatingFor(null);
        }}
        onCredentialCreated={(id) => {
          if (creatingFor) setEdit(creatingFor, id);
          setCreatingFor(null);
        }}
      />
    </EmberCard>
  );
}

// In the chat of somebody's own copy: the card runs the agent that is open.
function CopyInputsCard() {
  const workflowPermanentId = useWorkflowPermanentId();
  const queryClient = useQueryClient();
  const { run } = useRunReadyMadeAgent();
  return (
    <TemplateInputsCard
      onRun={async (values, pressedOn, _marks, savedAgent) => {
        // The save may have changed a setting that the run takes. Once somebody has left the page, only the save's
        // answer holds it.
        const agent =
          savedAgent ??
          queryClient.getQueryData<WorkflowApiResponse>([
            "workflow",
            workflowPermanentId,
          ]);
        if (agent) await run(agent, values, pressedOn);
      }}
    />
  );
}

export { CopyInputsCard, TemplateInputsCard };
