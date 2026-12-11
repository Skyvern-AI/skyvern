import { toast } from "@/components/ui/use-toast";
import {
  describeCopiedCommand,
  generateApiCommands,
  type ApiCommandOptions,
} from "@/util/apiCommands";
import { copyText } from "@/util/copyText";

export async function copyApiCommand(
  kind: "cURL" | "PowerShell",
  getOptions: () => ApiCommandOptions,
) {
  const { curl, powershell } = generateApiCommands(getOptions());
  const copied = await copyText(kind === "cURL" ? curl : powershell);
  toast(
    copied
      ? {
          variant: "success",
          title: "Copied to Clipboard",
          description: describeCopiedCommand(kind),
        }
      : {
          variant: "destructive",
          title: "Copy failed",
          description: `Could not copy the ${kind} command. Check your browser's clipboard permissions.`,
        },
  );
}
