import { ReloadIcon } from "@radix-ui/react-icons";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import type { CredentialApiResponse } from "@/api/types";
import { Button } from "@/components/ui/button";
import { CredentialsModal } from "@/routes/credentials/CredentialsModal";
import { CredentialModalTypes } from "@/routes/credentials/useCredentialModalState";
import { useHasCapability } from "@/store/PageSlots";
import { useRetryRun } from "../useRetryRun";

export function UpdateLogin({
  login,
  runOver,
}: {
  login: CredentialApiResponse;
  runOver: boolean;
}) {
  const canUpdate = useHasCapability("credential.update");
  const [searchParams] = useSearchParams();
  const rerun = useRetryRun();
  const [open, setOpen] = useState(false);
  const [saved, setSaved] = useState(false);
  if (
    !canUpdate ||
    searchParams.get("embed") === "true" ||
    login.credential_type !== "password" ||
    // These logins change in their own app.
    login.vault_type === "onepassword" ||
    login.vault_type === "bitwarden_connected"
  )
    return null;

  const retry = saved && runOver ? rerun?.retry : undefined;
  return (
    <div className="mt-4 flex shrink-0 flex-wrap items-center gap-3">
      <Button
        type="button"
        variant={retry ? "default" : "secondary"}
        size="sm"
        className="max-md:h-11"
        onClick={retry ?? (() => setOpen(true))}
      >
        {retry && <ReloadIcon className="mr-1.5 size-3.5" aria-hidden="true" />}
        {retry ? "Retry" : "Open saved login"}
      </Button>
      <p role="status" className="text-sm text-muted-foreground">
        {saved && "Login saved."}
      </p>
      {open && (
        <CredentialsModal
          isOpen
          onOpenChange={setOpen}
          editingCredential={login}
          overrideType={CredentialModalTypes.PASSWORD}
          onCredentialCreated={() => setSaved(true)}
        />
      )}
    </div>
  );
}
