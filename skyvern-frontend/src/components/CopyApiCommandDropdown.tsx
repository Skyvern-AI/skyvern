import { CopyIcon } from "@radix-ui/react-icons";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Button } from "@/components/ui/button";
import { copyApiCommand } from "@/components/copyApiCommand";
import { type ApiCommandOptions } from "@/util/apiCommands";

interface Props {
  getOptions: () => ApiCommandOptions;
}

function CopyApiCommandMenuItems({ getOptions }: Props) {
  const copyCommand = (kind: "cURL" | "PowerShell") =>
    copyApiCommand(kind, getOptions);

  return (
    <>
      <DropdownMenuItem onSelect={() => void copyCommand("cURL")}>
        Copy cURL (Unix/Linux/macOS)
      </DropdownMenuItem>
      <DropdownMenuItem onSelect={() => void copyCommand("PowerShell")}>
        Copy PowerShell (Windows)
      </DropdownMenuItem>
    </>
  );
}

function CopyApiCommandDropdown({ getOptions }: Props) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button type="button" variant="secondary">
          <CopyIcon className="mr-2 h-4 w-4" />
          Copy API Command
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent>
        <CopyApiCommandMenuItems getOptions={getOptions} />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

export { CopyApiCommandDropdown, CopyApiCommandMenuItems };
