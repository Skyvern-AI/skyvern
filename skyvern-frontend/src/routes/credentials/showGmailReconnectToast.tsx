import type { AccountToReconnect } from "@/api/types";
import { toast } from "@/components/ui/use-toast";
import {
  GmailReconnectButton,
  GmailReconnectDescription,
  GmailReconnectTitle,
} from "./GmailReconnect";

let closeShown: (() => void) | undefined;

export function closeGmailReconnectToast() {
  closeShown?.();
  closeShown = undefined;
}

export function showGmailReconnectToast(
  account: AccountToReconnect,
  restartTest: () => void,
) {
  const { dismiss } = toast({
    title: <GmailReconnectTitle account={account} />,
    description: <GmailReconnectDescription account={account} />,
    action: (
      <GmailReconnectButton
        account={account}
        inToast
        onConnected={() => {
          closeGmailReconnectToast();
          restartTest();
        }}
      />
    ),
    variant: "destructive",
    duration: Infinity,
  });
  closeShown = dismiss;
}
