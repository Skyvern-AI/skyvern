import { EyeOpenIcon } from "@radix-ui/react-icons";

import { Button } from "@/components/ui/button";
import { fileKey, useRunViewStore } from "@/store/RunViewStore";

/** Opens what a step wrote into its file where no "Show file" does it. */
export function ShowValues({ blockId }: { blockId: string }) {
  const openFile = useRunViewStore((s) => s.openFile);
  return (
    <Button
      size="sm"
      variant="secondary"
      onClick={() => openFile(fileKey(blockId, 0))}
      className="h-7 w-fit shrink-0 gap-1.5 px-2 max-md:h-10 max-md:px-3"
    >
      <EyeOpenIcon className="size-3.5" />
      Show values
    </Button>
  );
}
