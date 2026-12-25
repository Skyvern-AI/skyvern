import { isLockedByOther } from "@/store/WorkflowYamlEditorStore";
import { useDeferredLockedEdit } from "@/hooks/useDeferredLockedEdit";
import { PlusIcon } from "@radix-ui/react-icons";
import { cn } from "@/util/utils";
import { AutoResizingTextarea } from "./AutoResizingTextarea/AutoResizingTextarea";
import { Popover, PopoverContent, PopoverTrigger } from "./ui/popover";
import { WorkflowBlockParameterSelect } from "@/routes/workflows/editor/nodes/WorkflowBlockParameterSelect";
import { useRef, useState } from "react";
import { useParameterAutocomplete } from "@/hooks/useParameterAutocomplete";
import {
  useWorkflowFieldsReadOnly,
  useWorkflowScopeId,
} from "@/routes/workflows/editor/WorkflowScopeContext";
import { ParameterAutocompleteDropdown } from "./ParameterAutocompleteDropdown";
import { ParameterGhostText } from "./ParameterGhostText";

import { ImprovePrompt } from "./ImprovePrompt";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import { MappedValueField, MappedValuesUsed } from "./MappedValue";
import { wholeReference } from "./mappedValuePaths";

interface AiImprove {
  context?: Record<string, unknown>;
  useCase: string;
}

type Props = Omit<
  React.ComponentProps<typeof AutoResizingTextarea>,
  "onChange"
> & {
  aiImprove?: AiImprove;
  extraAction?: React.ReactNode;
  hideActions?: boolean;
  onChange: (value: string) => void;
  nodeId: string;
  name?: string;
};

function WorkflowBlockInputTextarea(props: Props) {
  const {
    aiImprove,
    extraAction,
    hideActions,
    nodeId,
    onChange,
    disabled,
    ...textAreaProps
  } = props;
  const workflowId = useWorkflowScopeId();
  const field = props.name ?? props.id ?? props["aria-label"];
  const scopeReadOnly = useWorkflowFieldsReadOnly();
  const deferKey =
    field && !scopeReadOnly && !props.readOnly
      ? JSON.stringify([workflowId, nodeId, field])
      : undefined;
  const {
    value: internalValue,
    onChange: doOnChange,
    onBlur: flushChange,
    mutationLocked,
  } = useDeferredLockedEdit({ value: props.value ?? "", onChange, deferKey });
  const chipsEnabled =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true;
  const showActions =
    !disabled &&
    !hideActions &&
    !scopeReadOnly &&
    !(chipsEnabled && textAreaProps.readOnly);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const pickerRef = useRef<HTMLButtonElement>(null);
  const [focused, setFocused] = useState(false);
  const [editingText, setEditingText] = useState(false);
  const [pickerOpen, setPickerOpen] = useState(false);
  const mappedPath =
    chipsEnabled && !focused && !editingText && !pickerOpen
      ? wholeReference(internalValue)
      : undefined;
  const [cursorPosition, setCursorPosition] = useState<{
    start: number;
    end: number;
  } | null>(null);

  const handleTextareaSelect = () => {
    if (textareaRef.current) {
      setCursorPosition({
        start: textareaRef.current.selectionStart,
        end: textareaRef.current.selectionEnd,
      });
    }
  };

  const insertParameterAtCursor = (parameterKey: string) => {
    if (disabled || scopeReadOnly || isLockedByOther()) return;
    const value = props.value ?? "";
    const parameterText = `{{${parameterKey}}}`;

    if (cursorPosition && textareaRef.current) {
      const { start, end } = cursorPosition;
      const newValue =
        value.substring(0, start) + parameterText + value.substring(end);

      doOnChange(newValue);

      setTimeout(() => {
        if (textareaRef.current) {
          const newPosition = start + parameterText.length;
          textareaRef.current.focus();
          textareaRef.current.setSelectionRange(newPosition, newPosition);
        }
      }, 0);
    } else {
      doOnChange(`${value}${parameterText}`);
    }
  };

  const handleOnChange = (value: string) => {
    if (disabled || scopeReadOnly || isLockedByOther()) return;
    handleTextareaSelect();
    doOnChange(value);
  };

  const autocomplete = useParameterAutocomplete({
    nodeId,
    value: String(internalValue),
    inputRef: textareaRef,
    variant: "textarea",
  });

  const handleAutocompleteSelect = (key: string) => {
    if (disabled || scopeReadOnly || isLockedByOther()) return;
    const { newValue, cursorPos } = autocomplete.buildSelectedValue(key);
    doOnChange(newValue);
    autocomplete.dismiss();
    setTimeout(() => {
      if (textareaRef.current) {
        textareaRef.current.focus();
        textareaRef.current.setSelectionRange(cursorPos, cursorPos);
      }
    }, 0);
  };

  const ACTION_ZONE_PADDING = { 1: "pr-9", 2: "pr-12", 3: "pr-16" } as const;
  const actionSlots = 1 + (aiImprove ? 1 : 0) + (extraAction ? 1 : 0);
  // Fall back to the widest padding if a future caller adds a 4th action;
  // dropping right-padding entirely would let icons overlap input text.
  const actionZonePadding =
    ACTION_ZONE_PADDING[actionSlots as keyof typeof ACTION_ZONE_PADDING] ??
    "pr-16";

  if (mappedPath) {
    return (
      <MappedValueField
        path={mappedPath}
        value={internalValue}
        disabled={!!(disabled || mutationLocked)}
        readOnly={!!(textAreaProps.readOnly || scopeReadOnly || hideActions)}
        className={props.className}
        fieldProps={textAreaProps}
        onEdit={() => {
          setEditingText(true);
          window.setTimeout(() => textareaRef.current?.focus(), 0);
        }}
        onClear={() => {
          handleOnChange("");
          flushChange();
        }}
      />
    );
  }

  return (
    <div className="relative">
      <AutoResizingTextarea
        {...textAreaProps}
        disabled={disabled || mutationLocked}
        readOnly={scopeReadOnly || textAreaProps.readOnly}
        value={internalValue}
        ref={textareaRef}
        onFocus={(event) => {
          setFocused(true);
          textAreaProps.onFocus?.(event);
        }}
        onBlur={(event) => {
          flushChange();
          setFocused(false);
          setEditingText(
            pickerRef.current !== null &&
              event.relatedTarget === pickerRef.current,
          );
          textAreaProps.onBlur?.(event);
        }}
        onChange={(event) => {
          handleOnChange(event.target.value);
        }}
        onClick={handleTextareaSelect}
        onKeyUp={handleTextareaSelect}
        onKeyDown={(e) => {
          if (autocomplete.isOpen) {
            const handled = autocomplete.handleKeyDown(e);
            if (handled && (e.key === "Enter" || e.key === "Tab")) {
              const param = autocomplete.getSelectedParameter();
              if (param) {
                handleAutocompleteSelect(param.key);
              }
            }
          }
        }}
        onSelect={handleTextareaSelect}
        className={cn(
          showActions && actionZonePadding,
          showActions && chipsEnabled && !internalValue && "pr-28",
          props.className,
        )}
      />
      <ParameterGhostText
        ghostText={autocomplete.ghostText}
        textBeforeCursor={autocomplete.textBeforeCursor}
        inputRef={textareaRef}
        variant="textarea"
      />
      <ParameterAutocompleteDropdown
        items={autocomplete.filteredItems}
        selectedIndex={autocomplete.selectedIndex}
        anchorPosition={autocomplete.anchorPosition}
        visible={autocomplete.isOpen && !mutationLocked}
        onSelect={handleAutocompleteSelect}
        onDismiss={autocomplete.dismiss}
      />

      {showActions && (
        <div
          data-testid="block-textarea-actions"
          className={cn(
            "absolute right-1 top-0 flex h-9 items-center justify-end",
            !(chipsEnabled && !internalValue) && "w-9",
          )}
        >
          <div className="flex items-center justify-center gap-1">
            {aiImprove && (
              <ImprovePrompt
                disabled={mutationLocked}
                context={aiImprove.context}
                isVisible={Boolean(internalValue.trim())}
                size="small"
                prompt={internalValue}
                onImprove={(prompt) => handleOnChange(prompt)}
                useCase={aiImprove.useCase}
              />
            )}
            {!mutationLocked && (
              <>
                {extraAction}
                <div className="cursor-pointer">
                  <Popover open={pickerOpen} onOpenChange={setPickerOpen}>
                    <PopoverTrigger asChild>
                      {chipsEnabled ? (
                        <button
                          ref={pickerRef}
                          type="button"
                          aria-label="Use a value"
                          onMouseDown={(event) => event.preventDefault()}
                          onBlur={() => setEditingText(false)}
                          className="flex items-center gap-1 rounded p-1 hover:bg-muted"
                        >
                          <PlusIcon className="size-4" />
                          {!internalValue && (
                            <span className="whitespace-nowrap text-sm">
                              Use a value
                            </span>
                          )}
                        </button>
                      ) : (
                        <div className="rounded p-1 hover:bg-muted">
                          <PlusIcon className="size-4" />
                        </div>
                      )}
                    </PopoverTrigger>
                    <PopoverContent className="w-fit max-w-sm">
                      <WorkflowBlockParameterSelect
                        nodeId={nodeId}
                        onAdd={insertParameterAtCursor}
                      />
                    </PopoverContent>
                  </Popover>
                </div>
              </>
            )}
          </div>
        </div>
      )}
      {chipsEnabled && <MappedValuesUsed value={internalValue} />}
    </div>
  );
}

export { WorkflowBlockInputTextarea };
