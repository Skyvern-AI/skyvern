import { type FormEvent, useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ExternalLinkIcon } from "@radix-ui/react-icons";
import { getClient } from "@/api/AxiosClient";
import {
  GoogleOAuthClientConfigResponse,
  UpdateGoogleOAuthClientConfigRequest,
} from "@/api/types";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { useToast } from "@/components/ui/use-toast";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { buildGoogleOAuthRedirectUri } from "@/routes/integrations/googleOAuth";

const queryKey = ["googleOAuthClientConfig"];

function splitList(value: string): string[] {
  return value
    .split(/[\n,]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function joinList(values: string[] | undefined, fallback: string): string {
  return values && values.length > 0 ? values.join("\n") : fallback;
}

function apiErrorMessage(error: unknown, fallback: string): string {
  return (
    (error as { response?: { data?: { detail?: string } } })?.response?.data
      ?.detail ||
    (error as Error)?.message ||
    fallback
  );
}

type Props = {
  onSuccess?: () => void;
};

export function GoogleOAuthClientConfigForm({ onSuccess }: Props = {}) {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const callbackUrl = useMemo(() => buildGoogleOAuthRedirectUri(), []);
  const defaultAppOrigin =
    typeof window !== "undefined" ? window.location.origin : "";

  const [clientId, setClientId] = useState("");
  const [clientSecret, setClientSecret] = useState("");
  const [redirectUris, setRedirectUris] = useState(callbackUrl);
  const [appOrigins, setAppOrigins] = useState(defaultAppOrigin);
  const [checkingImpact, setCheckingImpact] = useState(false);
  const [pendingChange, setPendingChange] = useState<
    | {
        kind: "save";
        request: UpdateGoogleOAuthClientConfigRequest;
        count: number;
      }
    | { kind: "clear"; count: number }
    | null
  >(null);

  const { data, isLoading } = useQuery({
    queryKey,
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      return client
        .get("/google/oauth/config")
        .then((response) => response.data as GoogleOAuthClientConfigResponse);
    },
  });
  const config = data?.config;

  useEffect(() => {
    setClientId(config?.client_id ?? "");
    setClientSecret("");
    setRedirectUris(
      config?.configured
        ? (config.redirect_uris ?? []).join("\n")
        : joinList(config?.redirect_uris, callbackUrl),
    );
    setAppOrigins(
      config?.configured
        ? (config.app_origins ?? []).join("\n")
        : joinList(config?.app_origins, defaultAppOrigin),
    );
  }, [config, defaultAppOrigin, callbackUrl]);

  const saveMutation = useMutation({
    mutationFn: async (request: UpdateGoogleOAuthClientConfigRequest) => {
      const client = await getClient(credentialGetter);
      return client
        .put("/google/oauth/config", request)
        .then((response) => response.data as GoogleOAuthClientConfigResponse);
    },
    onSuccess: () => {
      setPendingChange(null);
      setClientSecret("");
      queryClient.invalidateQueries({ queryKey });
      toast({
        title: "Success",
        description: "Google OAuth configuration saved",
      });
      onSuccess?.();
    },
    onError: (error) => {
      setPendingChange(null);
      toast({
        title: "Error",
        description: apiErrorMessage(
          error,
          "Failed to save Google OAuth configuration",
        ),
        variant: "destructive",
      });
    },
  });

  const clearMutation = useMutation({
    mutationFn: async (confirmedAffectedCount: number) => {
      const client = await getClient(credentialGetter);
      return client.delete("/google/oauth/config", {
        params: { confirmed_affected_count: confirmedAffectedCount },
      });
    },
    onSuccess: () => {
      setPendingChange(null);
      queryClient.invalidateQueries({ queryKey });
      toast({
        title: "Success",
        description: "Google OAuth configuration cleared",
      });
    },
    onError: (error) => {
      setPendingChange(null);
      toast({
        title: "Error",
        description: apiErrorMessage(
          error,
          "Failed to clear Google OAuth configuration",
        ),
        variant: "destructive",
      });
    },
  });

  const isMutating =
    checkingImpact || saveMutation.isPending || clearMutation.isPending;
  const encryptionEnabled = config?.encryption_enabled ?? false;
  const canClear = config?.source === "organization";

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    const request = {
      client_id: clientId,
      client_secret: clientSecret || undefined,
      redirect_uris: splitList(redirectUris),
      app_origins: splitList(appOrigins),
    };
    setCheckingImpact(true);
    try {
      const client = await getClient(credentialGetter);
      const response = await client.get<{ affected_count: number }>(
        "/google/oauth/config/impact",
        { params: { client_id: clientId } },
      );
      setPendingChange({
        kind: "save",
        request,
        count: response.data.affected_count,
      });
    } catch (error) {
      toast({
        title: "Error",
        description: apiErrorMessage(
          error,
          "Failed to check affected accounts",
        ),
        variant: "destructive",
      });
    } finally {
      setCheckingImpact(false);
    }
  };

  const prepareClear = async () => {
    setCheckingImpact(true);
    try {
      const client = await getClient(credentialGetter);
      const response = await client.get<{ affected_count: number }>(
        "/google/oauth/config/impact",
        { params: { clear: true } },
      );
      setPendingChange({ kind: "clear", count: response.data.affected_count });
    } catch (error) {
      toast({
        title: "Error",
        description: apiErrorMessage(
          error,
          "Failed to check affected accounts",
        ),
        variant: "destructive",
      });
    } finally {
      setCheckingImpact(false);
    }
  };

  return (
    <form onSubmit={onSubmit} className="space-y-5">
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-4">
          <div>
            <h3 className="text-lg font-medium">Google OAuth</h3>
            <p className="text-sm text-muted-foreground">
              Configure the OAuth client used for Google Sheets, Gmail, Drive,
              and Calendar.
            </p>
          </div>
          <a
            href="https://console.cloud.google.com/apis/credentials"
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-2 text-sm text-blue-600 underline"
          >
            Google Cloud Console
            <ExternalLinkIcon className="h-3.5 w-3.5" />
          </a>
        </div>
        {!encryptionEnabled && (
          <div className="rounded-md border border-yellow-300 bg-yellow-50 px-3 py-2 text-sm text-yellow-900 dark:border-yellow-600/40 dark:bg-yellow-900/20 dark:text-yellow-200">
            Enable AES encryption before saving or connecting Google accounts.
          </div>
        )}
        <div className="rounded-md bg-muted px-3 py-2 text-sm">
          <div className="mb-1 text-muted-foreground">Callback URL</div>
          <Input readOnly value={callbackUrl} className="bg-background" />
        </div>
      </div>

      <div className="grid gap-4 md:grid-cols-2">
        <div className="space-y-2">
          <Label htmlFor="google-client-id">Client ID</Label>
          <Input
            id="google-client-id"
            value={clientId}
            onChange={(event) => setClientId(event.target.value)}
            disabled={isLoading || isMutating}
            placeholder="123.apps.googleusercontent.com"
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor="google-client-secret">Client Secret</Label>
          <Input
            id="google-client-secret"
            type="password"
            value={clientSecret}
            onChange={(event) => setClientSecret(event.target.value)}
            disabled={isLoading || isMutating}
            placeholder={
              config?.client_secret_configured &&
              config?.source === "organization"
                ? "Leave blank to keep existing secret"
                : "Client secret"
            }
          />
        </div>
      </div>

      <div className="grid gap-4 md:grid-cols-2">
        <div className="space-y-2">
          <Label htmlFor="google-redirect-uris">Redirect URIs</Label>
          <Textarea
            id="google-redirect-uris"
            value={redirectUris}
            onChange={(event) => setRedirectUris(event.target.value)}
            disabled={isLoading || isMutating}
            className="min-h-24"
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor="google-app-origins">App Origins</Label>
          <Textarea
            id="google-app-origins"
            value={appOrigins}
            onChange={(event) => setAppOrigins(event.target.value)}
            disabled={isLoading || isMutating}
            className="min-h-24"
          />
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <Button
          type="submit"
          disabled={isLoading || isMutating || !encryptionEnabled}
        >
          {saveMutation.isPending ? "Saving..." : "Save Configuration"}
        </Button>
        {canClear && (
          <Button
            type="button"
            variant="destructive"
            disabled={isLoading || isMutating}
            onClick={() => void prepareClear()}
          >
            Clear Configuration
          </Button>
        )}
        <span className="text-sm text-muted-foreground">
          Status:{" "}
          {config?.configured
            ? `Configured via ${config.source}`
            : "Not configured"}
        </span>
      </div>
      <ConfirmDialog
        open={pendingChange !== null}
        onOpenChange={(open) => {
          if (!open) setPendingChange(null);
        }}
        title={
          pendingChange?.kind === "clear"
            ? "Clear Google OAuth configuration?"
            : "Save Google OAuth configuration?"
        }
        description={`${pendingChange?.count ?? 0} connected account(s) will need to reconnect. ${pendingChange?.kind === "clear" ? "Google OAuth will fall back to environment configuration if available." : ""}`}
        reversible
        confirmLabel={
          pendingChange?.kind === "clear"
            ? "Clear configuration"
            : "Save configuration"
        }
        confirmVariant="default"
        isPending={saveMutation.isPending || clearMutation.isPending}
        onConfirm={() => {
          if (pendingChange?.kind === "save")
            saveMutation.mutate({
              ...pendingChange.request,
              confirmed_affected_count: pendingChange.count,
            });
          if (pendingChange?.kind === "clear")
            clearMutation.mutate(pendingChange.count);
        }}
      />
    </form>
  );
}
