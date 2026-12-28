import { DesktopIcon, GlobeIcon } from "@radix-ui/react-icons";

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

export type DemonstrationMode = "browser" | "computer";

type Props = {
  open: boolean;
  // Browser opens Skyvern Chrome on this Mac when there is one, else the editor keeps its cloud browser.
  browserOnThisMac: boolean;
  // Set when the browser failed to start; the cloud browser is then offered by name.
  browserFailed: boolean;
  busy: boolean;
  onChoose: (mode: DemonstrationMode | "cloud") => void;
  onCancel: () => void;
};

function Choice({
  icon,
  title,
  detail,
  disabled,
  onClick,
}: {
  icon: React.ReactNode;
  title: string;
  detail: string;
  disabled: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={onClick}
      className="flex flex-1 flex-col items-start gap-2 rounded-lg border border-slate-700 p-4 text-left hover:border-sky-500 hover:bg-slate-800 disabled:opacity-50"
    >
      {icon}
      <span className="text-sm font-medium">{title}</span>
      <span className="text-xs text-slate-400">{detail}</span>
    </button>
  );
}

export function DemonstrationModeDialog({
  open,
  browserOnThisMac,
  browserFailed,
  busy,
  onChoose,
  onCancel,
}: Props) {
  return (
    <Dialog open={open} onOpenChange={(next) => !next && onCancel()}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>What will you show?</DialogTitle>
          {browserFailed ? (
            <DialogDescription>The browser didn't open.</DialogDescription>
          ) : null}
        </DialogHeader>
        <div className="flex gap-3">
          {browserFailed ? (
            <Choice
              icon={<GlobeIcon className="size-5" />}
              title="Cloud browser"
              detail="Skyvern's browser in the side panel"
              disabled={busy}
              onClick={() => onChoose("cloud")}
            />
          ) : (
            <Choice
              icon={<GlobeIcon className="size-5" />}
              title={busy ? "Opening Chrome…" : "Browser"}
              detail={
                browserOnThisMac
                  ? "Skyvern Chrome on this Mac"
                  : "Skyvern's browser in the side panel"
              }
              disabled={busy}
              onClick={() => onChoose("browser")}
            />
          )}
          <Choice
            icon={<DesktopIcon className="size-5" />}
            title="Computer"
            detail="Records your clicks and keys in any app on this Mac"
            disabled={busy}
            onClick={() => onChoose("computer")}
          />
        </div>
      </DialogContent>
    </Dialog>
  );
}
