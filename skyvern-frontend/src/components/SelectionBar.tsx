import { Cross2Icon } from "@radix-ui/react-icons";
import { useEffect } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { useIsBelowMd } from "@/hooks/useIsBelowMd";

type Props = {
  count: number; // pass selectedItems.length, never selected.size
  isOperating: boolean;
  onClear: () => void;
  onSelectAll?: () => void;
  children?: React.ReactNode;
};

function SelectionBar({
  count,
  isOperating,
  onClear,
  onSelectAll,
  children,
}: Props) {
  const isPhone = useIsBelowMd();
  useEffect(() => {
    function handleKeyDown(event: KeyboardEvent) {
      // Radix layers (dialogs, popovers) preventDefault on the Escape that dismisses them.
      if (event.key === "Escape" && !event.defaultPrevented && !isOperating) {
        onClear();
      }
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [isOperating, onClear]);

  if (isPhone) {
    return (
      <>
        <div aria-hidden className="h-16 shrink-0" />
        <div
          role="toolbar"
          aria-label="Bulk actions"
          data-phone-action-bar
          className="fixed inset-x-0 bottom-[var(--phone-tab-bar-height,0px)] z-30 flex items-center border-t border-border bg-background py-2.5 pl-4 pr-2 text-[13px]"
        >
          <span className="shrink-0 font-medium" aria-live="polite">
            {isOperating ? "Processing…" : `${count} selected`}
          </span>
          {onSelectAll && (
            <Button
              size="sm"
              variant="ghost"
              className="h-11 shrink-0 px-2.5 text-[13px] text-blue-400"
              onClick={onSelectAll}
              disabled={isOperating}
            >
              Select all
            </Button>
          )}
          <div className="ml-auto flex min-w-0 items-center overflow-x-auto [scrollbar-width:none] [&>*]:shrink-0 [&_button]:min-h-11 [&_button]:min-w-11 [&_button]:text-[13px]">
            {children}
          </div>
          <Button
            size="icon"
            variant="ghost"
            className="size-11 shrink-0 text-muted-foreground"
            onClick={onClear}
            disabled={isOperating}
            aria-label="Clear selection"
          >
            <Cross2Icon className="size-5" />
          </Button>
        </div>
      </>
    );
  }

  return (
    <div
      role="toolbar"
      aria-label="Bulk actions"
      className="fixed inset-x-0 bottom-6 z-50 mx-auto flex w-fit max-w-[calc(100vw-2rem)] flex-wrap items-center gap-1.5 rounded-lg border border-border bg-background px-4 py-2.5 shadow-xl"
    >
      <span className="whitespace-nowrap text-sm text-muted-foreground">
        {isOperating ? "Processing…" : `${count} selected`}
      </span>
      <Button
        size="icon"
        variant="ghost"
        className="h-7 w-7 text-muted-foreground hover:text-foreground"
        onClick={onClear}
        disabled={isOperating}
        aria-label="Clear selection"
      >
        <Cross2Icon className="h-4 w-4" />
      </Button>
      <SelectionBarDivider />
      {children}
    </div>
  );
}

function SelectionBarDivider() {
  return <div className="mx-1 h-6 w-px bg-border" />;
}

function PhoneBulkPicker({
  label,
  icon,
  showLabel,
  disabled,
  onClose,
  children,
}: {
  label: string;
  icon: React.ReactNode;
  showLabel?: boolean;
  disabled: boolean;
  onClose?: () => void;
  children: React.ReactNode;
}) {
  return (
    <Dialog
      onOpenChange={(open) => {
        if (!open) onClose?.();
      }}
    >
      <DialogTrigger asChild>
        <Button
          size={showLabel ? "sm" : "icon"}
          className="gap-2"
          variant="ghost"
          aria-label={label}
          disabled={disabled}
        >
          {icon}
          {showLabel && label}
        </Button>
      </DialogTrigger>
      <DialogContent
        aria-describedby={undefined}
        className="[&_[cmdk-input]]:h-11 [&_[cmdk-item]]:min-h-11"
      >
        <DialogTitle>{label}</DialogTitle>
        {children}
      </DialogContent>
    </Dialog>
  );
}

export { SelectionBar, SelectionBarDivider, PhoneBulkPicker };
