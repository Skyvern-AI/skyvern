import { useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { GmailCapabilityCheckboxes } from "@/routes/integrations/GmailCapabilities";
import { gmailScopeProfile, type GmailScopeProfile } from "@/util/googleScopes";

export function GmailConnectDialog({
  onClose,
  onContinue,
}: {
  onClose: () => void;
  onContinue: (profile: GmailScopeProfile) => void;
}) {
  const [capabilities, setCapabilities] = useState({ read: true, send: false });
  const profile = gmailScopeProfile(capabilities);
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle>Connect Gmail</DialogTitle>
        </DialogHeader>
        <GmailCapabilityCheckboxes
          value={capabilities}
          onChange={setCapabilities}
        />
        <DialogFooter>
          <Button type="button" variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button
            type="button"
            disabled={!profile}
            onClick={() => {
              if (profile) onContinue(profile);
            }}
          >
            Continue to Google
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
