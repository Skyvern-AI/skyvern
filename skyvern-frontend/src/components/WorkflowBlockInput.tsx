import { isLockedByOther } from "@/store/WorkflowYamlEditorStore";
import { useDeferredLockedEdit } from "@/hooks/useDeferredLockedEdit";
import { PlusIcon, EyeOpenIcon, EyeClosedIcon } from "@radix-ui/react-icons";
import { useRef, useState } from "react";
import { cn } from "@/util/utils";
import { Input } from "./ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "./ui/popover";
import { WorkflowBlockParameterSelect } from "@/routes/workflows/editor/nodes/WorkflowBlockParameterSelect";
import { useParameterAutocomplete } from "@/hooks/useParameterAutocomplete";
import {
  useWorkflowFieldsReadOnly,
  useWorkflowScopeId,
} from "@/routes/workflows/editor/WorkflowScopeContext";
import { ParameterAutocompleteDropdown } from "./ParameterAutocompleteDropdown";
import { ParameterGhostText } from "./ParameterGhostText";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import { MappedValueField, MappedValuesUsed } from "./MappedValue";
import { wholeReference } from "./mappedValuePaths";

type Props = Omit<React.ComponentProps<typeof Input>, "onChange"> & {
  onChange: (value: string) => void;
  nodeId: string;
  hideParameterSelect?: boolean;
};

function WorkflowBlockInput(props: Props) {
  const { nodeId, onChange, type, value, hideParameterSelect, ...inputProps } =
    props;
  const workflowId = useWorkflowScopeId();
  const field = props.name ?? props.id ?? props["aria-label"];
  const scopeReadOnly = useWorkflowFieldsReadOnly();
  const deferKey =
    field && !scopeReadOnly && !props.readOnly
      ? JSON.stringify([workflowId, nodeId, field])
      : undefined;
  const {
    value: localValue,
    onChange: handleChange,
    mutationLocked,
  } = useDeferredLockedEdit({
    value: String(value ?? ""),
    onChange,
    debounceMs: 0,
    deferKey,
  });
  const [showPassword, setShowPassword] = useState(false);
  const [focused, setFocused] = useState(false);
  const [editingText, setEditingText] = useState(false);
  const [pickerOpen, setPickerOpen] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const pickerRef = useRef<HTMLButtonElement>(null);

  const isPasswordField = type === "password";
  const chipsEnabled =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true &&
    (!type || ["text", "email", "url", "search", "tel"].includes(type));
  const mappedPath =
    chipsEnabled && !focused && !editingText && !pickerOpen
      ? wholeReference(String(localValue))
      : undefined;
  const actualType = isPasswordField && showPassword ? "text" : type;

  const autocomplete = useParameterAutocomplete({
    nodeId,
    value: String(localValue),
    inputRef,
    variant: "input",
  });

  const handleAutocompleteSelect = (key: string) => {
    if (isLockedByOther()) return;
    const { newValue, cursorPos } = autocomplete.buildSelectedValue(key);
    handleChange(newValue);
    autocomplete.dismiss();
    setTimeout(() => {
      if (inputRef.current) {
        inputRef.current.focus();
        inputRef.current.setSelectionRange(cursorPos, cursorPos);
      }
    }, 0);
  };

  if (mappedPath) {
    return (
      <MappedValueField
        path={mappedPath}
        value={String(localValue)}
        disabled={!!(inputProps.disabled || mutationLocked)}
        readOnly={!!(inputProps.readOnly || scopeReadOnly)}
        className={props.className}
        fieldProps={inputProps}
        onEdit={() => {
          setEditingText(true);
          window.setTimeout(() => inputRef.current?.focus(), 0);
        }}
        onClear={() => {
          if (!isLockedByOther()) handleChange("");
        }}
      />
    );
  }

  return (
    <div className="relative">
      <Input
        {...inputProps}
        disabled={inputProps.disabled || mutationLocked}
        ref={inputRef}
        readOnly={scopeReadOnly || inputProps.readOnly}
        value={localValue}
        type={actualType}
        className={cn(
          isPasswordField
            ? "pr-18"
            : hideParameterSelect
              ? ""
              : chipsEnabled && !localValue
                ? "pr-28"
                : "pr-9",
          props.className,
        )}
        onFocus={(event) => {
          setFocused(true);
          inputProps.onFocus?.(event);
        }}
        onBlur={(event) => {
          setFocused(false);
          setEditingText(
            pickerRef.current !== null &&
              event.relatedTarget === pickerRef.current,
          );
          inputProps.onBlur?.(event);
        }}
        onChange={(event) => {
          if (isLockedByOther()) return;
          handleChange(event.target.value);
        }}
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
      />
      <ParameterGhostText
        ghostText={autocomplete.ghostText}
        textBeforeCursor={autocomplete.textBeforeCursor}
        inputRef={inputRef}
        variant="input"
      />
      <ParameterAutocompleteDropdown
        items={autocomplete.filteredItems}
        selectedIndex={autocomplete.selectedIndex}
        anchorPosition={autocomplete.anchorPosition}
        visible={autocomplete.isOpen && !mutationLocked}
        onSelect={handleAutocompleteSelect}
        onDismiss={autocomplete.dismiss}
      />
      {(isPasswordField || !hideParameterSelect) &&
        !scopeReadOnly &&
        !(chipsEnabled && (inputProps.disabled || inputProps.readOnly)) &&
        !mutationLocked && (
          <div
            data-testid="block-input-actions"
            className="absolute right-0 top-0 flex cursor-pointer items-center justify-center"
          >
            {isPasswordField && (
              <div className="flex size-9 items-center justify-center">
                <div
                  className="rounded p-1 hover:bg-muted"
                  onClick={() => setShowPassword(!showPassword)}
                >
                  {showPassword ? (
                    <EyeClosedIcon className="size-4" />
                  ) : (
                    <EyeOpenIcon className="size-4" />
                  )}
                </div>
              </div>
            )}
            {!hideParameterSelect && (
              <div
                className={cn(
                  "flex h-9 items-center justify-center",
                  chipsEnabled && !localValue ? "px-1" : "w-9",
                )}
              >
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
                        {!localValue && (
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
                      onAdd={(parameterKey) => {
                        if (isLockedByOther()) return;
                        const newValue = `${localValue}{{${parameterKey}}}`;
                        handleChange(newValue);
                      }}
                    />
                  </PopoverContent>
                </Popover>
              </div>
            )}
          </div>
        )}
      {chipsEnabled && <MappedValuesUsed value={String(localValue)} />}
    </div>
  );
}

export { WorkflowBlockInput };
