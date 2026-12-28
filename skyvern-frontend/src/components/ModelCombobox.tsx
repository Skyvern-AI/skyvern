import { useMemo, useState } from "react";
import { CaretSortIcon, CheckIcon } from "@radix-ui/react-icons";

import { BadgeLabel } from "@/components/BadgeLabel";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { cn } from "@/util/utils";

import {
  filterModelOptions,
  type ModelOption,
} from "@/components/modelOptions";

type Props = {
  value: string;
  options: Array<ModelOption>;
  onChange: (value: string) => void;
  // Offers whatever was typed as the model id when the list doesn't have it.
  allowCustom?: boolean;
  loading?: boolean;
  disabled?: boolean;
  placeholder?: string;
  emptyText?: string;
  className?: string;
  id?: string;
  "aria-label"?: string;
  // Set by FormControl.
  "aria-describedby"?: string;
  "aria-invalid"?: boolean;
};

function ModelCombobox({
  value,
  options,
  onChange,
  allowCustom = false,
  loading = false,
  disabled = false,
  placeholder = "Select a model",
  emptyText = "No models found",
  className,
  id,
  "aria-label": ariaLabel = "Model",
  "aria-describedby": ariaDescribedBy,
  "aria-invalid": ariaInvalid,
}: Props) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const matches = useMemo(
    () => filterModelOptions(options, query),
    [options, query],
  );
  const selected = options.find((option) => option.value === value);
  const custom = query.trim();
  const showCustom =
    allowCustom &&
    custom !== "" &&
    !/\s/.test(custom) &&
    !options.some((option) => option.value === custom);

  const choose = (next: string) => {
    onChange(next);
    setOpen(false);
  };

  return (
    <Popover
      modal
      open={open}
      onOpenChange={(next) => {
        setQuery("");
        setOpen(next);
      }}
    >
      <PopoverTrigger asChild>
        <button
          type="button"
          role="combobox"
          id={id}
          aria-label={ariaLabel}
          aria-describedby={ariaDescribedBy}
          aria-invalid={ariaInvalid}
          aria-expanded={open}
          disabled={disabled}
          className={cn(
            "flex h-9 w-full items-center justify-between gap-2 whitespace-nowrap rounded-md border border-input bg-transparent px-3 py-2 text-left text-sm shadow-sm ring-offset-background focus:outline-none focus:ring-1 focus:ring-ring disabled:cursor-not-allowed disabled:opacity-50",
            className,
          )}
        >
          <span className={cn("truncate", !value && "text-muted-foreground")}>
            {selected?.label ?? (value || placeholder)}
          </span>
          <CaretSortIcon className="size-4 shrink-0 opacity-50" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="nopan nowheel w-[max(var(--radix-popover-trigger-width),20rem)] max-w-[calc(100vw-2rem)] p-0"
      >
        <Command shouldFilter={false} defaultValue={value}>
          <CommandInput
            placeholder="Search models"
            aria-label="Search models"
            value={query}
            onValueChange={setQuery}
          />
          <CommandList>
            {matches.length === 0 && !showCustom ? (
              <CommandEmpty>{loading ? "Loading…" : emptyText}</CommandEmpty>
            ) : null}
            <CommandGroup>
              {matches.map((option) => (
                <CommandItem
                  key={option.value}
                  value={option.value}
                  onSelect={() => choose(option.value)}
                >
                  <CheckIcon
                    className={cn(
                      "mr-2 size-4 shrink-0",
                      option.value !== value && "invisible",
                    )}
                  />
                  <BadgeLabel
                    label={option.label}
                    badge={option.badge}
                    badgeVariant="warning"
                    className="min-w-0 [&>span:first-child]:truncate"
                  />
                </CommandItem>
              ))}
              {showCustom ? (
                <CommandItem
                  value={`custom:${custom}`}
                  onSelect={() => choose(custom)}
                >
                  <span className="ml-6 truncate">Use “{custom}”</span>
                </CommandItem>
              ) : null}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

export { ModelCombobox };
