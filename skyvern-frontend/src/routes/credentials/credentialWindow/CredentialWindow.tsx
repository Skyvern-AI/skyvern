import {
  useContext,
  useId,
  useRef,
  useState,
  type InputHTMLAttributes,
  type ReactNode,
} from "react";
import * as CheckboxPrimitive from "@radix-ui/react-checkbox";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import * as PopoverPrimitive from "@radix-ui/react-popover";
import * as SelectPrimitive from "@radix-ui/react-select";
import * as TooltipPrimitive from "@radix-ui/react-tooltip";
import {
  CaretSortIcon,
  CheckIcon,
  Cross2Icon,
  EyeNoneIcon,
  EyeOpenIcon,
  Pencil1Icon,
  QuestionMarkCircledIcon,
  ReloadIcon,
} from "@radix-ui/react-icons";
import { OpenerCapture } from "@/components/ui/dialog";
import { SelectPortalContainer } from "@/components/ui/select";
import { cn } from "@/util/utils";
import type { CredentialModalType } from "../useCredentialModalState";
import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import "./credentialWindow.css";

const words = {
  password: { noun: "login", example: "Vendor portal" },
  "credit-card": { noun: "card", example: "Office card" },
  secret: { noun: "secret", example: "Billing API key" },
} satisfies Record<CredentialModalType, { noun: string; example: string }>;

export function Hint({
  side,
  disabled = false,
  open = false,
  text,
  children,
}: {
  side?: "top" | "bottom";
  disabled?: boolean;
  open?: boolean;
  text: string;
  children: ReactNode;
}) {
  const container = useContext(SelectPortalContainer);
  const [visible, setVisible] = useState(false);
  return (
    <TooltipPrimitive.Provider delayDuration={200}>
      <TooltipPrimitive.Root
        open={open || (visible && !disabled)}
        onOpenChange={(next) => {
          // Between blur and focus, removing the tip makes the dialog take the focus.
          if (!next && document.activeElement === document.body)
            requestAnimationFrame(() => setVisible(false));
          else setVisible(next && !disabled);
        }}
      >
        <TooltipPrimitive.Trigger asChild>{children}</TooltipPrimitive.Trigger>
        <TooltipPrimitive.Portal container={container}>
          <TooltipPrimitive.Content
            className="cw-tip"
            onPointerDownOutside={(event) => {
              if (event.detail.originalEvent.defaultPrevented)
                event.preventDefault();
            }}
            onEscapeKeyDown={(event) => {
              event.preventDefault();
              setVisible(false);
            }}
            side={side}
            sideOffset={6}
          >
            {text}
          </TooltipPrimitive.Content>
        </TooltipPrimitive.Portal>
      </TooltipPrimitive.Root>
    </TooltipPrimitive.Provider>
  );
}

function Help({ label, text }: { label: string; text: string }) {
  const container = useContext(SelectPortalContainer);
  const [open, setOpen] = useState(false);
  const name = `Help: ${label}`;
  const descriptionId = useId();
  return (
    <PopoverPrimitive.Root open={open} onOpenChange={setOpen}>
      <Hint text={text} disabled={open}>
        <PopoverPrimitive.Trigger
          type="button"
          className="cw-help"
          aria-label={name}
          {...(open && { "aria-describedby": descriptionId })}
        >
          <QuestionMarkCircledIcon />
        </PopoverPrimitive.Trigger>
      </Hint>
      <PopoverPrimitive.Portal container={container}>
        <PopoverPrimitive.Content
          aria-label={name}
          className="cw-tip"
          side="top"
          sideOffset={6}
          collisionPadding={12}
          onEscapeKeyDown={(event) => {
            event.preventDefault();
            setOpen(false);
          }}
          onOpenAutoFocus={(event) => event.preventDefault()}
          onCloseAutoFocus={(event) => event.preventDefault()}
        >
          <span id={descriptionId}>{text}</span>
        </PopoverPrimitive.Content>
      </PopoverPrimitive.Portal>
    </PopoverPrimitive.Root>
  );
}

type FieldProps = Omit<InputHTMLAttributes<HTMLInputElement>, "size"> & {
  label: string;
  help?: string;
  wide?: boolean;
  saved?: string;
  replaceHint?: string;
  action?: ReactNode;
  eyeLabel?: string;
  icon?: ReactNode;
  mark?: ReactNode;
  hideEye?: boolean;
};

export function Field({
  label,
  help,
  action,
  wide,
  saved,
  replaceHint,
  eyeLabel,
  icon,
  mark,
  hideEye,
  ...input
}: FieldProps) {
  const fieldId = useId();
  const id = input.id ?? fieldId;
  const [focused, setFocused] = useState(false);
  const [shown, setShown] = useState(false);
  const canShow =
    !hideEye && input.type === "password" && (!saved || Boolean(input.value));
  if (shown && !canShow) setShown(false);
  const replace =
    saved && input.type === "password" && !input.value ? (
      <button
        type="button"
        className="cw-link"
        onClick={() => document.getElementById(id)?.focus()}
      >
        Replace
      </button>
    ) : null;
  return (
    <div
      className={cn("cw-cell", wide && "cw-wide")}
      onClick={(event) => {
        if (event.target === event.currentTarget) {
          document.getElementById(id)?.focus();
        }
      }}
    >
      <div className="cw-label">
        {input["aria-label"] ? (
          <span>{label}</span>
        ) : (
          <label htmlFor={id}>
            {label}
            {input["aria-required"] && (
              <span aria-hidden="true" className="cw-error">
                {" "}
                *
              </span>
            )}
          </label>
        )}
        {help && <Help label={label} text={help} />}
        {action}
        {replace &&
          (replaceHint ? <Hint text={replaceHint}>{replace}</Hint> : replace)}
      </div>
      <div className="cw-read">
        {mark}
        <input
          {...input}
          type={shown && canShow ? "text" : input.type}
          id={id}
          className={cn(
            "cw-input",
            input.className,
            ((saved && !input.placeholder) || input.readOnly) && "cw-saved",
          )}
          autoComplete={
            input.type === "password"
              ? "new-password"
              : (input.autoComplete ?? "off")
          }
          spellCheck={false}
          placeholder={
            input.placeholder ??
            (saved ? (focused ? saved : "••••••••••") : undefined)
          }
          onFocus={(event) => {
            setFocused(true);
            input.onFocus?.(event);
          }}
          onBlur={(event) => {
            setFocused(false);
            input.onBlur?.(event);
          }}
        />
      </div>
      {canShow && (
        <button
          type="button"
          className="cw-eye"
          aria-label={eyeLabel ?? (shown ? "Hide password" : "Show password")}
          onClick={() => setShown(!shown)}
        >
          {shown ? <EyeOpenIcon /> : <EyeNoneIcon />}
        </button>
      )}
      {icon}
    </div>
  );
}

export function RoundButton({
  label,
  labelOpen,
  className,
  disabled,
  onClick,
  children,
}: {
  label: string;
  labelOpen?: boolean;
  className?: string;
  disabled?: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <Hint text={label} open={labelOpen}>
      <button
        className={cn("cw-round", className)}
        type="button"
        aria-label={label}
        // Keeps the label open through a click, so it shows what the button does next.
        onPointerDown={(event) => event.preventDefault()}
        onClick={(event) => {
          event.preventDefault();
          onClick();
        }}
        disabled={disabled}
      >
        {children}
      </button>
    </Hint>
  );
}

export function MenuOption({
  value,
  label,
  badge,
}: {
  value: string;
  label: string;
  badge?: ReactNode;
}) {
  const badgeId = useId();
  return (
    <SelectPrimitive.Item
      value={value}
      className="cw-option"
      aria-describedby={badge ? badgeId : undefined}
    >
      <SelectPrimitive.ItemText>{label}</SelectPrimitive.ItemText>
      {badge && (
        <span id={badgeId} className="cw-plan">
          {badge}
        </span>
      )}
      <SelectPrimitive.ItemIndicator>
        <CheckIcon width={18} height={18} />
      </SelectPrimitive.ItemIndicator>
    </SelectPrimitive.Item>
  );
}

export function MenuField({
  label,
  value,
  onChange,
  action,
  children,
  selected,
  onOpen,
  half,
  compact,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  action?: ReactNode;
  children: ReactNode;
  selected: ReactNode;
  onOpen?: () => void;
  half?: boolean;
  compact?: boolean;
}) {
  const container = useContext(SelectPortalContainer);
  const selectionId = useId();
  return (
    <div className={cn("cw-menu-field", !half && "cw-wide")}>
      <SelectPrimitive.Root
        value={value}
        onValueChange={onChange}
        onOpenChange={(open) => {
          if (open) onOpen?.();
        }}
      >
        <SelectPrimitive.Trigger
          aria-label={label}
          aria-describedby={selectionId}
          className={compact ? "cw-profile" : "cw-cell cw-pick"}
        >
          {!compact && <span className="cw-label">{label}</span>}
          <span id={selectionId}>{selected}</span>
          <span className="cw-pick-icon">
            <CaretSortIcon width={18} height={18} />
          </span>
        </SelectPrimitive.Trigger>
        <SelectPrimitive.Portal container={container}>
          <SelectPrimitive.Content
            className={cn(
              "cw-theme cw-menu",
              (half || compact) && "cw-menu-half",
            )}
            position="popper"
            align={compact ? "end" : "start"}
            sideOffset={4}
            collisionPadding={8}
          >
            <SelectPrimitive.Viewport>{children}</SelectPrimitive.Viewport>
          </SelectPrimitive.Content>
        </SelectPrimitive.Portal>
      </SelectPrimitive.Root>
      {action && <div className="cw-menu-action">{action}</div>}
    </div>
  );
}

export function Setting({
  label,
  help,
  checked,
  onChange,
  disabled,
  status,
}: {
  label: string;
  help?: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
  status?: ReactNode;
}) {
  const id = useId();
  return (
    <div className="cw-setting cw-wide">
      <div className="cw-setting-main">
        <CheckboxPrimitive.Root
          id={id}
          className="cw-tick"
          checked={checked}
          disabled={disabled}
          onCheckedChange={(next) => onChange(next === true)}
        >
          <CheckboxPrimitive.Indicator>
            <CheckIcon />
          </CheckboxPrimitive.Indicator>
        </CheckboxPrimitive.Root>
        <label htmlFor={id}>{label}</label>
        {help && <Help label={label} text={help} />}
      </div>
      {status && <div className="cw-status">{status}</div>}
    </div>
  );
}

export function CredentialWindow({
  type,
  edit,
  heading,
  name,
  onNameChange,
  children,
  settings,
  testButton,
  saveDisabled,
  saving,
  onSave,
  confirmation,
}: {
  type: CredentialModalType;
  edit: boolean;
  heading?: string;
  name: string;
  onNameChange: (name: string) => void;
  children: ReactNode;
  settings: ReactNode;
  testButton?: ReactNode;
  saveDisabled: boolean;
  saving: boolean;
  onSave: () => void;
  confirmation: { name: string; folderTitle: string } | null;
}) {
  const isPhone = useIsBelowMd();
  const [sheet, setSheet] = useState<HTMLDivElement | null>(null);
  const nameInput = useRef<HTMLInputElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const nameId = useId();
  const { noun, example } = words[type];
  const nameLabel = noun.charAt(0).toUpperCase() + noun.slice(1) + " name";
  const savedTextId = useId();
  return (
    <DialogPrimitive.Portal>
      <DialogPrimitive.Overlay className="cw-theme cw-overlay" />
      <DialogPrimitive.Content
        ref={setSheet}
        className="ph-no-capture cw-theme cw-sheet"
        aria-describedby={undefined}
        onEscapeKeyDown={(event) => {
          if (sheet?.querySelector(".cw-tip")) event.preventDefault();
          // The page behind may act on the Escape that closes this window.
          else event.stopPropagation();
        }}
        onInteractOutside={(event) => {
          if (
            sheet?.querySelector(
              ':is(.cw-help, .cw-pick)[aria-expanded="true"]',
            ) ||
            (event.target as Element | null)?.closest(
              ".driver-popover, .driver-overlay",
            )
          )
            event.preventDefault();
        }}
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          const content = event.currentTarget as HTMLElement;
          if (edit || isPhone) content.focus();
          else
            content
              .querySelector<HTMLInputElement>(".cw-fields input")
              ?.focus();
        }}
        onCloseAutoFocus={(event) => {
          const opener = openerRef.current;
          openerRef.current = null;
          if (!opener?.isConnected) return;
          event.preventDefault();
          opener.focus();
        }}
      >
        <OpenerCapture openerRef={openerRef} />
        <SelectPortalContainer.Provider value={sheet ?? undefined}>
          <div className="cw-scroll">
            <header className="cw-head">
              {confirmation ? (
                <DialogPrimitive.Title className="cw-new">
                  Login saved
                </DialogPrimitive.Title>
              ) : edit ? (
                <>
                  <div className="cw-mark" aria-hidden="true">
                    {name.slice(0, 1).toUpperCase()}
                  </div>
                  <div className="cw-titles">
                    <DialogPrimitive.Title className="cw-kind">
                      Edit {noun}
                    </DialogPrimitive.Title>
                    <div className="cw-rename">
                      <label className="sr-only" htmlFor={nameId}>
                        {nameLabel}
                      </label>
                      <input
                        ref={nameInput}
                        id={nameId}
                        className="cw-name"
                        placeholder={nameLabel}
                        value={name}
                        autoComplete="off"
                        spellCheck={false}
                        onChange={(event) => onNameChange(event.target.value)}
                      />
                      <button
                        type="button"
                        className="cw-pencil"
                        aria-label={`Rename this ${noun}`}
                        onClick={() => nameInput.current?.focus()}
                      >
                        <Pencil1Icon />
                      </button>
                    </div>
                  </div>
                </>
              ) : (
                <DialogPrimitive.Title className="cw-new">
                  {heading ?? `Add ${noun}`}
                </DialogPrimitive.Title>
              )}
              <DialogPrimitive.Close className="cw-close" aria-label="Close">
                <Cross2Icon width={16} height={16} />
              </DialogPrimitive.Close>
            </header>
            {confirmation ? (
              <p
                id={savedTextId}
                role="status"
                className="mx-6 mb-6 max-md:mx-4"
              >
                “{confirmation.name}” is saved in the folder “
                {confirmation.folderTitle}”.
              </p>
            ) : (
              <>
                <div className="cw-fields">
                  {!edit && (
                    <Field
                      wide
                      label={`Name for this ${noun}`}
                      placeholder={`For example, ${example}`}
                      value={name}
                      onChange={(event) => onNameChange(event.target.value)}
                    />
                  )}
                  {children}
                </div>
                <div className="cw-settings">{settings}</div>
              </>
            )}
          </div>
          <footer className="cw-foot">
            {confirmation ? (
              <DialogPrimitive.Close asChild>
                <button
                  className="cw-save"
                  autoFocus
                  aria-describedby={savedTextId}
                >
                  Continue
                </button>
              </DialogPrimitive.Close>
            ) : (
              <>
                {testButton}
                <DialogPrimitive.Close className="cw-quiet">
                  Cancel
                </DialogPrimitive.Close>
                <button
                  type="button"
                  className="cw-save"
                  data-tour="credential-save"
                  disabled={saveDisabled}
                  onClick={onSave}
                >
                  {saving && (
                    <ReloadIcon className="mr-2 size-4 animate-spin" />
                  )}
                  {edit ? "Save changes" : `Add ${noun}`}
                </button>
              </>
            )}
          </footer>
        </SelectPortalContainer.Provider>
      </DialogPrimitive.Content>
    </DialogPrimitive.Portal>
  );
}
