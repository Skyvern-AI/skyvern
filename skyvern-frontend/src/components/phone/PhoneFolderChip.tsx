import { Pencil1Icon, TrashIcon } from "@radix-ui/react-icons";
import { RowActionsKebab, type RowActionItem } from "@/components/RowActions";

import { FolderIcon } from "@/components/icons/FolderIcon";
import { cn } from "@/util/utils";

type Props = {
  title: string;
  count: number;
  selected: boolean;
  onClick: () => void;
  onEdit?: () => void;
  onDelete?: () => void;
};

/** One folder in a phone folder row: tap to filter the list below by it. */
function PhoneFolderChip({
  title,
  count,
  selected,
  onClick,
  onEdit,
  onDelete,
}: Props) {
  const actions: RowActionItem[] = [];
  if (onEdit) {
    actions.push({
      kind: "item",
      label: "Edit folder",
      icon: <Pencil1Icon className="mr-2 size-4" />,
      onSelect: onEdit,
    });
  }
  if (onDelete) {
    actions.push({
      kind: "item",
      label: "Delete folder",
      icon: <TrashIcon className="mr-2 size-4" />,
      onSelect: onDelete,
      destructive: true,
    });
  }
  return (
    <div
      className={cn(
        "flex items-center gap-1 rounded-xl border pl-3",
        actions.length ? "pr-0.5" : "pr-3",
        selected
          ? "border-blue-400 bg-slate-elevation3"
          : "border-border bg-slate-elevation1",
      )}
    >
      <button
        type="button"
        className="flex h-11 min-w-0 flex-1 items-center gap-2 text-sm font-medium"
        onClick={onClick}
        aria-pressed={selected}
      >
        <FolderIcon className="size-4 shrink-0 text-blue-400" />
        <span className="max-w-40 truncate">{title}</span>
        <span className="text-[13px] font-normal text-muted-foreground">
          {count}
        </span>
      </button>
      {actions.length > 0 && (
        <RowActionsKebab
          className="size-10"
          ariaLabel={`Actions for folder ${title}`}
          items={actions}
        />
      )}
    </div>
  );
}

export { PhoneFolderChip };
