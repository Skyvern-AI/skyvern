import { CopyIcon } from "@radix-ui/react-icons";
import type { RowActionItem } from "@/components/RowActions";
import { toast } from "@/components/ui/use-toast";
import { copyText } from "@/util/copyText";

export function copyRowAction(label: string, value: string) {
  return {
    kind: "item",
    label,
    icon: <CopyIcon className="mr-2 size-4" />,
    onSelect: async () => {
      const copied = await copyText(value);
      toast({
        title: copied ? "Copied to clipboard" : "Copy failed",
        variant: copied ? "success" : "destructive",
      });
    },
  } satisfies RowActionItem;
}
