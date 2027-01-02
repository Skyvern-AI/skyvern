import { Checkbox } from "@/components/ui/checkbox";
import { TableCell, TableHead } from "@/components/ui/table";
import { cn } from "@/util/utils";

type SelectionCheckboxProps = {
  index: number; // -1 = inert (non-selectable row)
  checked: boolean;
  hasSelection: boolean; // any selection active keeps boxes visible
  onSelect: (index: number, shiftKey: boolean) => void;
  ariaLabel: string;
  gutter?: boolean;
};

// Gutter mode: the checkbox column takes no width and the box hangs in a 3rem gutter left of the
// table, which the page must provide as left padding (WorkflowsPageLayout) with the table's scroll box
// pulled out over it (SELECTION_GUTTER_TABLE_CONTAINER). The row background is carried across the gutter.
const GUTTER_CELL = "relative w-0 p-0";
const GUTTER_ROW_BACKGROUND =
  "bg-inherit before:pointer-events-none before:absolute before:inset-y-0 before:right-0 before:w-12 before:bg-inherit";
const GUTTER_HIT_AREA =
  "absolute right-full top-1/2 mr-3 flex h-8 w-6 -translate-y-1/2 items-center justify-center";
const GUTTER_FOCUS_RING =
  "focus-visible:ring-offset-2 focus-visible:ring-offset-background";
const SELECTION_GUTTER_TABLE_CONTAINER = "w-auto md:-ml-12 md:pl-12";

function SelectionCheckbox({
  index,
  checked,
  hasSelection,
  onSelect,
  ariaLabel,
  gutter = false,
}: SelectionCheckboxProps) {
  return (
    <div
      className={cn("select-none", gutter && GUTTER_HIT_AREA)}
      onMouseDown={(event) => {
        if (event.shiftKey) {
          event.preventDefault();
        }
      }}
      onClick={(event) => {
        event.preventDefault();
        event.stopPropagation();
        if (index >= 0) {
          onSelect(index, event.shiftKey);
        }
      }}
    >
      <Checkbox
        checked={checked}
        aria-label={ariaLabel}
        // Mouse goes through the container for shift-range; onCheckedChange covers keyboard.
        onCheckedChange={() => {
          if (index >= 0) {
            onSelect(index, false);
          }
        }}
        className={cn(
          "pointer-events-none transition-opacity",
          gutter && GUTTER_FOCUS_RING,
          !hasSelection &&
            "opacity-0 focus-visible:opacity-100 group-hover/row:opacity-100 group-data-[row-active]/row:opacity-100",
        )}
      />
    </div>
  );
}

function SelectionCheckboxCell(
  props: SelectionCheckboxProps & { className?: string },
) {
  const { className, ...checkbox } = props;
  return (
    <TableCell
      className={cn(
        checkbox.gutter && [GUTTER_CELL, GUTTER_ROW_BACKGROUND],
        className,
      )}
    >
      <SelectionCheckbox {...checkbox} />
    </TableCell>
  );
}

function SelectionHeaderCheckboxCell({
  allSelected,
  someSelected,
  hasSelection,
  onToggleAll,
  ariaLabel,
  className,
  gutter = false,
}: {
  allSelected: boolean;
  someSelected: boolean;
  hasSelection: boolean;
  onToggleAll: () => void;
  ariaLabel: string;
  className?: string;
  gutter?: boolean;
}) {
  const checkbox = (
    <Checkbox
      checked={someSelected ? "indeterminate" : allSelected}
      onCheckedChange={onToggleAll}
      aria-label={ariaLabel}
      className={cn(
        "transition-opacity",
        gutter && GUTTER_FOCUS_RING,
        !hasSelection &&
          "opacity-0 focus-visible:opacity-100 group-hover/header:opacity-100",
      )}
    />
  );
  return (
    <TableHead className={cn(gutter && GUTTER_CELL, className)}>
      {gutter ? <div className={GUTTER_HIT_AREA}>{checkbox}</div> : checkbox}
    </TableHead>
  );
}

export {
  SELECTION_GUTTER_TABLE_CONTAINER,
  SelectionCheckbox,
  SelectionCheckboxCell,
  SelectionHeaderCheckboxCell,
};
