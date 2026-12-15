import {
  Dialog,
  DialogTitle,
  DialogContent,
  DialogHeader,
  DialogFooter,
  DialogClose,
} from "@/components/ui/dialog";
import {
  useCredentialModalState,
  CredentialModalTypes,
  type CredentialModalType,
} from "./useCredentialModalState";
import {
  PasswordCredentialContent,
  type PasswordCredentialContentValues,
} from "./PasswordCredentialContent";
import { SecretCredentialContent } from "./SecretCredentialContent";
import { useState, useEffect, useCallback, useRef } from "react";
import { Button } from "@/components/ui/button";
import {
  CreditCardCredentialContent,
  type CreditCardCredentialValues,
} from "./CreditCardCredentialContent";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  type CreateCredentialRequest,
  type CreditCardBillingAddress,
  type CreditCardCredential,
  type CredentialApiResponse,
  PINNED_RESIDENTIAL_ISP_PROXY_LOCATION,
  isPasswordCredential,
  isCreditCardCredential,
  isSecretCredential,
  type TestCredentialStatusResponse,
  type TestLoginResponse,
  type ProxyLocation,
  type PasswordCredential,
} from "@/api/types";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { toast } from "@/components/ui/use-toast";
import { AxiosError } from "axios";
import {
  CheckCircledIcon,
  CrossCircledIcon,
  ExclamationTriangleIcon,
  ExternalLinkIcon,
  ReloadIcon,
} from "@radix-ui/react-icons";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { useCredentialsQuery } from "@/routes/workflows/hooks/useCredentialsQuery";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Accordion,
  AccordionContent,
  AccordionItem,
  AccordionTrigger,
} from "@/components/ui/accordion";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { useBrowserProfileQuery } from "@/routes/browserProfiles/hooks/useBrowserProfileQuery";
import { useBrowserProfileUsageQuery } from "@/routes/browserProfiles/hooks/useBrowserProfileUsageQuery";
import { credentialAttachWarning } from "@/routes/workflows/components/browserProfileControlModel";
import { useInfiniteBrowserProfilesQuery } from "@/routes/workflows/hooks/useInfiniteBrowserProfilesQuery";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { HelpTooltip } from "@/components/HelpTooltip";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { getHostname } from "@/util/getHostname";
import { useCustomCredentialServiceConfig } from "@/hooks/useCustomCredentialServiceConfig";
import { useHasCapability, usePageSlots } from "@/store/PageSlots";
import { getAuthenticatorKeyError } from "./credentialTotpValidation";
import {
  getAuthenticatorSaveError,
  getCredentialErrorMessage,
  type AuthenticatorSaveError,
} from "./authenticatorSaveError";
import {
  type CredentialAdditionalTwoFactorMethod,
  type CredentialAdditionalTwoFactorState,
  useCredentialAuthenticatorSupport,
} from "./CredentialAuthenticatorSupportContext";

const PASSWORD_CREDENTIAL_INITIAL_VALUES = {
  name: "",
  username: "",
  password: "",
  totp: "",
  totp_type: "none",
  totp_identifier: "",
};
class AdditionalTwoFactorSaveError extends Error {
  readonly cause: unknown;

  constructor(cause: unknown) {
    super("The additional two-factor method could not be saved.");
    this.name = "AdditionalTwoFactorSaveError";
    this.cause = cause;
  }
}

type RunAdditionalTwoFactorSaveOptions = {
  throwOnError?: boolean;
};

function createAdditionalTwoFactorStates(
  methods: CredentialAdditionalTwoFactorMethod[],
): Record<string, CredentialAdditionalTwoFactorState> {
  return Object.fromEntries(
    methods.map((method) => [method.value, { ...method.initialState }]),
  );
}

function toPasswordCredentialTotpType(
  value: string,
  selectedAdditionalTwoFactorMethod?: CredentialAdditionalTwoFactorMethod,
): PasswordCredential["totp_type"] {
  if (selectedAdditionalTwoFactorMethod?.value === value) {
    return selectedAdditionalTwoFactorMethod.requestType;
  }

  switch (value) {
    case "authenticator":
    case "email":
    case "text":
    case "none":
      return value;
    default:
      return "none";
  }
}

function createCreditCardCredentialInitialValues(): CreditCardCredentialValues {
  return {
    name: "",
    cardNumber: "",
    cardExpirationDate: "",
    cardCode: "",
    cardBrand: "",
    cardHolderName: "",
    billingAddressLine1: "",
    billingAddressLine2: "",
    billingCity: "",
    billingState: "",
    billingStateCode: "",
    billingPostalCode: "",
    billingCountry: "",
    billingCountryCode: "",
    billingEmail: "",
    billingPhone: "",
    metadata: [{ key: "", value: "" }],
  };
}

const SECRET_CREDENTIAL_INITIAL_VALUES = {
  name: "",
  secretLabel: "",
  secretValue: "",
};

// Maximum polling duration: 10 minutes (matches the backend profile-creation budget)
const MAX_POLL_DURATION_MS = 10 * 60 * 1000;

// Progressive status messages during test — each advances once at a real interval
const TEST_STATUS_MESSAGES = [
  "Testing credential login...",
  "Entering credentials...",
  "Verifying login...",
  "This may take a moment...",
  "Still working...",
];
// Delays (ms) before advancing to the next message (last message stays forever)
const TEST_MESSAGE_DELAYS = [15_000, 30_000, 75_000, 60_000];

// Radix Select forbids an empty value, so "Automatic" (browser_profile_id = null) needs a sentinel.
const AUTO_PROFILE_VALUE = "__automatic__";

// Function to generate a unique credential name
function generateDefaultCredentialName(existingNames: string[]): string {
  const baseName = "credentials";

  // Check if "credentials" is available
  if (!existingNames.includes(baseName)) {
    return baseName;
  }

  // Find the next available number
  let counter = 1;
  while (existingNames.includes(`${baseName}_${counter}`)) {
    counter++;
  }

  return `${baseName}_${counter}`;
}

function trimmedOrNull(value: string) {
  const trimmed = value.trim();
  return trimmed === "" ? null : trimmed;
}

function buildBillingAddress(
  values: CreditCardCredentialValues,
): CreditCardBillingAddress | null {
  const billingAddress: CreditCardBillingAddress = {};

  const line1 = trimmedOrNull(values.billingAddressLine1);
  const line2 = trimmedOrNull(values.billingAddressLine2);
  const city = trimmedOrNull(values.billingCity);
  const state = trimmedOrNull(values.billingState);
  const stateCode = trimmedOrNull(values.billingStateCode);
  const postalCode = trimmedOrNull(values.billingPostalCode);
  const country = trimmedOrNull(values.billingCountry);
  const countryCode = trimmedOrNull(values.billingCountryCode);

  if (line1) billingAddress.line1 = line1;
  if (line2) billingAddress.line2 = line2;
  if (city) billingAddress.city = city;
  if (state) billingAddress.state = state;
  if (stateCode) billingAddress.state_code = stateCode;
  if (postalCode) billingAddress.postal_code = postalCode;
  if (country) billingAddress.country = country;
  if (countryCode) billingAddress.country_code = countryCode;

  return Object.keys(billingAddress).length > 0 ? billingAddress : null;
}

function buildMetadata(values: CreditCardCredentialValues) {
  const metadata: Record<string, string> = {};
  let hasIncompleteEntry = false;

  for (const entry of values.metadata) {
    const key = entry.key.trim();
    const value = entry.value.trim();
    if (!key && !value) {
      continue;
    }
    if (!key || !value) {
      hasIncompleteEntry = true;
      continue;
    }
    metadata[key] = value;
  }

  return {
    metadata: Object.keys(metadata).length > 0 ? metadata : null,
    hasIncompleteEntry,
  };
}

type Props = {
  onCredentialCreated?: (id: string, name?: string) => void;
  /** Optional controlled mode: pass isOpen and onOpenChange to control modal state locally */
  isOpen?: boolean;
  onOpenChange?: (open: boolean) => void;
  /** When provided, the modal opens in edit mode and pre-fills available fields */
  editingCredential?: CredentialApiResponse;
  /** Override the modal type (used in edit mode to set the correct form) */
  overrideType?: CredentialModalType;
  // Ember-only: seed the login URL so a quick-added credential carries a
  // tested_url and matches later hostname-keyed asks. Create mode only; leaving
  // it undefined (every non-Ember caller) keeps the field empty as before.
  defaultTestUrl?: string;
  defaultTotpType?: PasswordCredential["totp_type"];
  heading?: string;
  /** Called after a credential is saved with "Save browser session" checked to trigger an async test */
  onStartBackgroundTest?: (
    credentialId: string,
    url: string,
    userContext?: string,
  ) => void;
};

type ProxyPinPayload = {
  proxy_location: ProxyLocation | null;
  proxy_session_id?: string | null;
  rotate_proxy_session_id?: boolean;
};

function formatProxyIdentity(value?: string | null) {
  if (!value) {
    return null;
  }
  return `${value.slice(0, 3)}...${value.slice(-2)}`;
}

// The session id IS the sticky-network identity — no literal IP exists until
// connect — so surface a recognizable prefix rather than fabricate an address.
function formatSessionPrefix(value?: string | null) {
  if (!value) {
    return null;
  }
  return value.length > 10 ? `${value.slice(0, 10)}…` : value;
}

function CredentialsModal({
  onCredentialCreated,
  isOpen: controlledIsOpen,
  onOpenChange: controlledOnOpenChange,
  editingCredential,
  overrideType,
  defaultTestUrl,
  defaultTotpType,
  heading,
  onStartBackgroundTest,
}: Props) {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const {
    isOpen: urlIsOpen,
    type: urlType,
    setIsOpen: setUrlIsOpen,
  } = useCredentialModalState();
  const { isConfigured: hasCustomCredentialService } =
    useCustomCredentialServiceConfig();
  const canDeleteCredentials = useHasCapability("credential.delete");
  const { permissions, credentialConsistentIp: CredentialConsistentIp } =
    usePageSlots();
  const useTemporaryCredentialCleanup =
    permissions?.status === "ready" && !canDeleteCredentials;
  const retryTemporaryCleanupAfterForbidden =
    permissions?.status === "loading" || permissions?.status === "error";
  const cleanupTestCredential = useCallback(
    async (credentialId: string) => {
      const client = await getClient(credentialGetter);
      try {
        await client.delete(
          `/credentials/${credentialId}${useTemporaryCredentialCleanup ? "/temporary" : ""}`,
        );
      } catch (error) {
        let cleanupError = error;
        if (
          retryTemporaryCleanupAfterForbidden &&
          error instanceof AxiosError &&
          error.response?.status === 403
        ) {
          try {
            await client.delete(`/credentials/${credentialId}/temporary`);
            return;
          } catch (fallbackError) {
            cleanupError = fallbackError;
          }
        }
        if (
          cleanupError instanceof AxiosError &&
          cleanupError.response?.status === 404
        ) {
          console.warn(
            "Credential cleanup returned 404; it may already be gone or no longer be eligible for cleanup.",
          );
        }
        throw cleanupError;
      }
    },
    [
      credentialGetter,
      retryTemporaryCleanupAfterForbidden,
      useTemporaryCredentialCleanup,
    ],
  );
  const [vaultType, setVaultType] = useState<"default" | "custom">("default");
  const { additionalTwoFactorMethods = [] } =
    useCredentialAuthenticatorSupport();

  const isEditMode = !!editingCredential;

  // Use controlled props if provided, otherwise fall back to URL-based state
  const isOpen = controlledIsOpen ?? urlIsOpen;
  const setIsOpen = controlledOnOpenChange ?? setUrlIsOpen;
  const type = overrideType ?? urlType;
  const { data: credentials } = useCredentialsQuery({
    page_size: 100,
  });
  const [passwordCredentialValues, setPasswordCredentialValues] = useState(
    PASSWORD_CREDENTIAL_INITIAL_VALUES,
  );
  const [additionalTwoFactorStates, setAdditionalTwoFactorStates] = useState(
    () => createAdditionalTwoFactorStates(additionalTwoFactorMethods),
  );
  const [creditCardCredentialValues, setCreditCardCredentialValues] = useState(
    createCreditCardCredentialInitialValues,
  );
  const [secretCredentialValues, setSecretCredentialValues] = useState(
    SECRET_CREDENTIAL_INITIAL_VALUES,
  );
  const [editingGroups, setEditingGroups] = useState({
    name: false,
    values: false,
  });
  const [noPassword, setNoPassword] = useState(false);
  const [forwardingActionPending, setForwardingActionPending] = useState(false);
  // Inline authenticator setup error returned by the backend when it rejects a
  // decoded QR value or pasted key. Cleared whenever the user edits the key.
  const [authenticatorSaveError, setAuthenticatorSaveError] =
    useState<AuthenticatorSaveError | null>(null);
  // In-app confirmation shown before a save that would remove/replace a saved 2FA
  // method. The ref lets the Remove button re-enter handleSave past this gate.
  const [removalConfirmationMessage, setRemovalConfirmationMessage] = useState<
    string | null
  >(null);
  const removalConfirmedRef = useRef(false);

  const handlePasswordCredentialChange = useCallback(
    (next: PasswordCredentialContentValues) => {
      setPasswordCredentialValues((prev) => {
        if (next.totp !== prev.totp || next.totp_type !== prev.totp_type) {
          setAuthenticatorSaveError(null);
        }
        if (next.password !== "") {
          setNoPassword(false);
        }
        return next;
      });
    },
    [],
  );

  const handleForwardingAddressChange = useCallback((identifier: string) => {
    setPasswordCredentialValues((prev) => ({
      ...prev,
      totp_type: "email",
      totp_identifier: identifier,
    }));
  }, []);

  const handleNoPasswordChange = useCallback((checked: boolean) => {
    setNoPassword(checked);
    if (checked) {
      setPasswordCredentialValues((prev) => ({ ...prev, password: "" }));
    }
  }, []);

  // Edit mode never prefills the stored password, so a blank field means "keep what is stored" and
  // the payload omits password entirely; only the no-password checkbox sends "" to blank it.
  const preservesStoredPassword =
    isEditMode &&
    !noPassword &&
    passwordCredentialValues.password.trim() === "";

  const editingPasswordCredentialData =
    editingCredential && isPasswordCredential(editingCredential.credential)
      ? editingCredential.credential
      : undefined;
  const configuredAdditionalTwoFactorMethod = editingPasswordCredentialData
    ? additionalTwoFactorMethods.find(
        ({ value }) => value === editingPasswordCredentialData.totp_type,
      )
    : undefined;
  const selectedAdditionalTwoFactorMethod = additionalTwoFactorMethods.find(
    ({ value, gate }) =>
      value === passwordCredentialValues.totp_type &&
      !(gate?.locked && value !== configuredAdditionalTwoFactorMethod?.value),
  );
  const supportsInlineTest =
    selectedAdditionalTwoFactorMethod?.supportsInlineTest !== false;
  const configuredAdditionalTwoFactorFlagEnabled = useFeatureFlag(
    configuredAdditionalTwoFactorMethod?.flagName ?? "",
  );
  const selectedAdditionalTwoFactorFlagEnabled = useFeatureFlag(
    selectedAdditionalTwoFactorMethod?.flagName ?? "",
  );
  const configuredAdditionalTwoFactorMethodEnabled =
    !configuredAdditionalTwoFactorMethod?.flagName ||
    configuredAdditionalTwoFactorFlagEnabled === true;
  const selectedAdditionalTwoFactorMethodEnabled =
    !selectedAdditionalTwoFactorMethod?.flagName ||
    selectedAdditionalTwoFactorFlagEnabled === true;

  const reportCredentialSaveError = useCallback(
    (error: unknown, title = "Error"): string => {
      const authError = getAuthenticatorSaveError(error);
      if (authError && passwordCredentialValues.totp_type === "authenticator") {
        setAuthenticatorSaveError(authError);
      }
      const description =
        authError?.message ??
        getCredentialErrorMessage(error) ??
        (error instanceof Error
          ? error.message
          : "An unexpected error occurred");
      const isEnterpriseUpgrade =
        authError?.code === "enterprise_required" &&
        passwordCredentialValues.totp_type === "authenticator";
      if (!isEnterpriseUpgrade) {
        toast({ title, description, variant: "destructive" });
      }
      return description;
    },
    [passwordCredentialValues.totp_type],
  );

  const handleEnableEditName = useCallback(() => {
    setEditingGroups((prev) => ({ ...prev, name: true }));
  }, []);

  const handleEnableEditValues = useCallback(() => {
    setEditingGroups((prev) => ({ ...prev, values: true }));
  }, []);

  const browserMemoryEnabled = useFeatureFlag("browser_memory_v1");
  // Quick-win: optional browser profile + per-credential IP pin (flag-on).
  const [browserProfileId, setBrowserProfileId] = useState<string | null>(null);
  const [autoProfileDisabled, setAutoProfileDisabled] = useState(false);
  const [editedPinIp, setPinIp] = useState(false);
  const [newCredentialPinIp, setNewCredentialPinIp] = useState<boolean | null>(
    null,
  );
  const pinIp = isEditMode
    ? editedPinIp
    : type === CredentialModalTypes.PASSWORD &&
      Boolean(browserMemoryEnabled) &&
      (newCredentialPinIp ?? true);
  const [runSequentially, setRunSequentially] = useState(false);
  // The inline profile Select has no scroll pagination, so pull a large first
  // page (unowned profiles are a small subset).
  const { data: plainProfilesPages } = useInfiniteBrowserProfilesQuery({
    managed: false,
    page_size: 100,
    enabled: browserMemoryEnabled && isEditMode,
  });
  const { data: attachedProfile } = useBrowserProfileQuery(
    browserProfileId ?? undefined,
    {
      enabled: browserMemoryEnabled && isEditMode && Boolean(browserProfileId),
    },
  );
  // F7: warn when attaching a profile agents already pick — the credential
  // becomes its only writer and their runs stop saving into it.
  const { data: attachUsage } = useBrowserProfileUsageQuery(
    browserProfileId ?? undefined,
    {
      enabled: browserMemoryEnabled && isEditMode && Boolean(browserProfileId),
    },
  );
  const attachAgentCount = attachUsage?.workflows?.length ?? 0;
  // Test & Save Browser Profile state
  const [testAndSave, setTestAndSave] = useState(false);
  // An already-saved profile ticks the box even without the intent flag, so both
  // form initialization and change detection must read it from here; comparing
  // the checkbox against the raw flag would make every bare Update on such a
  // credential issue a no-op PATCH.
  const savedBrowserSessionIntent = Boolean(
    editingCredential?.save_browser_session_intent ||
    editingCredential?.browser_profile_id,
  );
  const [testUrl, setTestUrl] = useState("");
  // One URL per line; each adds a site this login signs in on.
  const [extraSitesText, setExtraSitesText] = useState("");
  const [userContext, setUserContext] = useState("");
  const [editedPinResidentialIspProxy, setPinResidentialIspProxy] =
    useState(false);
  const pinResidentialIspProxy = isEditMode
    ? editedPinResidentialIspProxy
    : (!browserMemoryEnabled || type !== CredentialModalTypes.PASSWORD) &&
      (newCredentialPinIp ?? type === CredentialModalTypes.PASSWORD);
  const [rotateProxyPin, setRotateProxyPin] = useState(false);
  const existingProxyIdentity = formatProxyIdentity(
    editingCredential?.proxy_session_id,
  );
  const existingSessionPrefix = formatSessionPrefix(
    editingCredential?.proxy_session_id,
  );
  const [testStatus, setTestStatus] = useState<
    "idle" | "testing" | "completed" | "failed" | "profile_failed"
  >("idle");
  const [testFailureReason, setTestFailureReason] = useState<string | null>(
    null,
  );
  // The temporary credential ID and workflow run ID created by the test-login endpoint
  const [testCredentialId, setTestCredentialId] = useState<string | null>(null);
  // Workflow run ID used to render the "watch live" link — must be state so the
  // link appears immediately after the POST returns (refs don't trigger re-renders).
  const [testWorkflowRunId, setTestWorkflowRunId] = useState<string | null>(
    null,
  );
  // Refs mirror state so cancelTest/close always have the latest IDs regardless
  // of React's async render cycle (e.g. cancel during the startTest HTTP call).
  const testCredentialIdRef = useRef<string | null>(null);
  const testWorkflowRunIdRef = useRef<string | null>(null);
  const pollIntervalRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pollStartTimeRef = useRef<number | null>(null);
  const pollErrorCountRef = useRef(0);
  // Guards against in-flight poll responses updating state after cancel/close
  const pollCancelledRef = useRef(false);

  const getProxyPinPayload = useCallback((): ProxyPinPayload => {
    if (!pinResidentialIspProxy) {
      return {
        proxy_location: null,
        proxy_session_id: null,
      };
    }
    return {
      proxy_location: PINNED_RESIDENTIAL_ISP_PROXY_LOCATION,
      ...(rotateProxyPin ? { rotate_proxy_session_id: true } : {}),
    };
  }, [pinResidentialIspProxy, rotateProxyPin]);

  const hasProxyPinChanges = useCallback(() => {
    if (!editingCredential) {
      return pinResidentialIspProxy;
    }
    const existingPinEnabled = Boolean(editingCredential.proxy_session_id);
    return (
      pinResidentialIspProxy !== existingPinEnabled ||
      (pinResidentialIspProxy && rotateProxyPin)
    );
  }, [editingCredential, pinResidentialIspProxy, rotateProxyPin]);

  // Captures save intent before mutation fires — testAndSave/testUrl may be
  // reset by the time onSuccess runs, so we snapshot them here.
  const saveIntentRef = useRef<{
    shouldTestAfterSave: boolean;
    saveBrowserSessionIntent: boolean;
    testUrl: string;
    userContext: string;
    name: string;
    proxyLocation: ProxyLocation | null;
    proxySessionId?: string | null;
    proxyPinChanged: boolean;
    additionalTwoFactorSaveBeforeUpdate?: boolean;
    additionalTwoFactor?: {
      selectedValue?: string;
      configuredValue?: string;
      enabledValues: Record<string, boolean>;
      states: Record<string, CredentialAdditionalTwoFactorState>;
    };
  }>({
    shouldTestAfterSave: false,
    saveBrowserSessionIntent: false,
    testUrl: "",
    userContext: "",
    name: "",
    proxyLocation: null,
    proxySessionId: null,
    proxyPinChanged: false,
  });

  const runAdditionalTwoFactorSave = useCallback(
    async (
      credentialId: string,
      options: RunAdditionalTwoFactorSaveOptions = {},
    ): Promise<boolean> => {
      const snapshot = saveIntentRef.current.additionalTwoFactor;
      if (!snapshot) {
        return true;
      }

      const affectedValues = [
        ...(snapshot.configuredValue ? [snapshot.configuredValue] : []),
        ...(snapshot.selectedValue !== snapshot.configuredValue &&
        snapshot.selectedValue
          ? [snapshot.selectedValue]
          : []),
      ];

      try {
        for (const value of affectedValues) {
          const method = additionalTwoFactorMethods.find(
            (candidate) => candidate.value === value,
          );
          if (!method) {
            continue;
          }
          await method.onSaved({
            credentialId,
            state: snapshot.states[value] ?? method.initialState ?? {},
            wasSelected: snapshot.selectedValue === value,
            previouslyConfigured: snapshot.configuredValue === value,
            enabled: snapshot.enabledValues[value] ?? true,
            credentialGetter,
          });
        }
        return true;
      } catch (error) {
        if (options.throwOnError) {
          throw error;
        }
        reportCredentialSaveError(error, "Partial save");
        return false;
      }
    },
    [additionalTwoFactorMethods, credentialGetter, reportCredentialSaveError],
  );

  // Cleanup polling on unmount
  useEffect(() => {
    return () => {
      if (pollIntervalRef.current) {
        clearTimeout(pollIntervalRef.current);
      }
    };
  }, []);

  // Invalidate a completed test when credential fields change — the saved
  // temp credential no longer matches the form, so the user must re-test.
  // Also clean up the orphaned temp credential on the backend.
  useEffect(() => {
    if (testStatus === "completed" || testStatus === "profile_failed") {
      const staleCredId = testCredentialIdRef.current;
      if (staleCredId) {
        cleanupTestCredential(staleCredId).catch(() => {
          // Best-effort cleanup
        });
      }
      setTestStatus("idle");
      setTestCredentialId(null);
      testCredentialIdRef.current = null;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- permission changes update the route, not credential identity; only login changes invalidate a completed test
  }, [
    passwordCredentialValues.username,
    passwordCredentialValues.password,
    passwordCredentialValues.totp,
    passwordCredentialValues.totp_type,
    passwordCredentialValues.totp_identifier,
    testUrl,
    pinResidentialIspProxy,
    rotateProxyPin,
  ]);

  const formInitializedRef = useRef(false);

  // Initialize the form once per modal open — guarded by a ref so a background
  // credentials refetch (e.g. the test-completion poll) can't re-run this and
  // wipe typed values or in-progress test state.
  useEffect(() => {
    if (!isOpen) {
      formInitializedRef.current = false;
      setNewCredentialPinIp(null);
      return;
    }

    if (formInitializedRef.current) {
      return;
    }

    if (isEditMode) {
      formInitializedRef.current = true;
      reset();
      const cred = editingCredential.credential;
      if (editingCredential.tested_url) {
        setTestUrl(editingCredential.tested_url);
      }
      setExtraSitesText((editingCredential.extra_site_urls ?? []).join("\n"));
      if (savedBrowserSessionIntent) {
        setTestAndSave(true);
      }
      setBrowserProfileId(editingCredential.browser_profile_id ?? null);
      setAutoProfileDisabled(editingCredential.auto_profile_disabled ?? false);
      setPinIp(editingCredential.pin_saved_session_ip ?? false);
      setRunSequentially(editingCredential.run_sequentially ?? false);
      if (editingCredential.user_context) {
        setUserContext(editingCredential.user_context);
      }
      setPinResidentialIspProxy(Boolean(editingCredential.proxy_session_id));
      setRotateProxyPin(false);
      if (isPasswordCredential(cred)) {
        setPasswordCredentialValues({
          name: editingCredential.name,
          username: cred.username,
          password: "",
          totp: "",
          totp_type:
            cred.totp_type === "none"
              ? (defaultTotpType ?? "none")
              : cred.totp_type,
          totp_identifier: cred.totp_identifier ?? "",
        });
        // A preselected method has no saved key to mask, so open the values for entry.
        if (cred.totp_type === "none" && defaultTotpType) {
          setEditingGroups((prev) => ({ ...prev, values: true }));
        }
      } else if (isCreditCardCredential(cred)) {
        setCreditCardCredentialValues({
          ...createCreditCardCredentialInitialValues(),
          name: editingCredential.name,
          cardNumber: "",
          cardExpirationDate: "",
          cardCode: "",
          cardBrand: cred.brand,
          cardHolderName: "",
        });
      } else if (isSecretCredential(cred)) {
        setSecretCredentialValues({
          name: editingCredential.name,
          secretLabel: cred.secret_label ?? "",
          secretValue: "",
        });
      }
      return;
    }

    if (credentials) {
      formInitializedRef.current = true;
      const existingNames = credentials.map((c) => c.name);
      const defaultName = generateDefaultCredentialName(existingNames);

      setPasswordCredentialValues((prev) => ({
        ...prev,
        name: defaultName,
        totp_type: defaultTotpType ?? prev.totp_type,
      }));
      setCreditCardCredentialValues((prev) => ({
        ...prev,
        name: defaultName,
      }));
      setSecretCredentialValues((prev) => ({
        ...prev,
        name: defaultName,
      }));
      if (defaultTestUrl) {
        setTestUrl(defaultTestUrl);
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- ref-guarded one-time init; reset and the setters are intentionally omitted so a background refetch can't re-run it
  }, [
    isOpen,
    credentials,
    isEditMode,
    editingCredential,
    defaultTestUrl,
    defaultTotpType,
  ]);

  function reset() {
    setVaultType("default");
    setPasswordCredentialValues(PASSWORD_CREDENTIAL_INITIAL_VALUES);
    setAdditionalTwoFactorStates(
      createAdditionalTwoFactorStates(additionalTwoFactorMethods),
    );
    setCreditCardCredentialValues(createCreditCardCredentialInitialValues());
    setSecretCredentialValues(SECRET_CREDENTIAL_INITIAL_VALUES);
    setEditingGroups({ name: false, values: false });
    setNoPassword(false);
    setAuthenticatorSaveError(null);
    setRemovalConfirmationMessage(null);
    removalConfirmedRef.current = false;
    setBrowserProfileId(null);
    setAutoProfileDisabled(false);
    setPinIp(false);
    setNewCredentialPinIp(null);
    setRunSequentially(false);
    setTestAndSave(false);
    setTestUrl("");
    setExtraSitesText("");
    setTestStatus("idle");
    setTestFailureReason(null);
    setTestCredentialId(null);
    setTestWorkflowRunId(null);
    testCredentialIdRef.current = null;
    testWorkflowRunIdRef.current = null;
    pollStartTimeRef.current = null;
    pollErrorCountRef.current = 0;
    pollCancelledRef.current = false;
    setUserContext("");
    setPinResidentialIspProxy(false);
    setRotateProxyPin(false);
    saveIntentRef.current = {
      shouldTestAfterSave: false,
      saveBrowserSessionIntent: false,
      testUrl: "",
      userContext: "",
      name: "",
      proxyLocation: null,
      proxySessionId: null,
      proxyPinChanged: false,
    };
    if (pollIntervalRef.current) {
      clearTimeout(pollIntervalRef.current);
      pollIntervalRef.current = null;
    }
  }

  const pollTestStatus = useCallback(
    async (credentialId: string, workflowRunId: string) => {
      // Bail out if test was canceled/closed while this request was in-flight
      if (pollCancelledRef.current) return;

      // Check if we've exceeded the maximum polling duration
      if (
        pollStartTimeRef.current &&
        Date.now() - pollStartTimeRef.current > MAX_POLL_DURATION_MS
      ) {
        pollIntervalRef.current = null;
        setTestStatus("failed");
        setTestFailureReason(
          "The test timed out after 10 minutes. The login may be taking too long or requires manual interaction.",
        );
        toast({
          title: "Credential test timed out",
          description:
            "The test did not complete within 10 minutes. Please try again.",
          variant: "destructive",
        });
        // Cancel the backend workflow run so it stops consuming resources
        getClient(credentialGetter, "sans-api-v1")
          .then((client) =>
            client.post(
              `/credentials/${credentialId}/test/${workflowRunId}/cancel`,
            ),
          )
          .catch(() => {
            // Best-effort — backend timeout will eventually clean up
          });
        return;
      }

      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        const response = await client.get<TestCredentialStatusResponse>(
          `/credentials/${credentialId}/test/${workflowRunId}`,
        );
        const data = response.data;
        // Check again after await — cancel may have happened while request was in-flight
        if (pollCancelledRef.current) return;
        pollErrorCountRef.current = 0; // Reset on successful poll

        if (data.status === "completed") {
          pollIntervalRef.current = null;
          queryClient.invalidateQueries({ queryKey: ["credentials"] });

          // Check if login succeeded but browser profile failed to save
          if (data.browser_profile_failure_reason && !data.browser_profile_id) {
            setTestStatus("profile_failed");
            setTestFailureReason(data.browser_profile_failure_reason);
            toast({
              title: "Browser profile was not saved",
              description: data.browser_profile_failure_reason,
              variant: "destructive",
            });
            return;
          }

          setTestStatus("completed");
          const profileHost = data.tested_url
            ? getHostname(data.tested_url)
            : null;
          toast({
            title: "Credential test passed",
            description: data.browser_profile_id
              ? profileHost
                ? `Login successful! Saved browser session enabled for ${profileHost}`
                : "Login successful! Saved browser session enabled."
              : "Login successful!",
            variant: "success",
          });
          return;
        } else if (
          data.status === "failed" ||
          data.status === "terminated" ||
          data.status === "timed_out" ||
          data.status === "canceled"
        ) {
          pollIntervalRef.current = null;
          setTestStatus("failed");
          setTestFailureReason(data.failure_reason ?? "Unknown error");
          const failedHost =
            (data.tested_url ? getHostname(data.tested_url) : null) ??
            (testUrl ? getHostname(testUrl) : null) ??
            testUrl;
          toast({
            title: failedHost
              ? `Unable to save browser session for ${failedHost}`
              : "Unable to save browser session",
            description:
              data.failure_reason ?? "The login test did not succeed",
            variant: "destructive",
          });
          return;
        }
        // Still running — schedule next poll
        pollIntervalRef.current = setTimeout(() => {
          pollTestStatus(credentialId, workflowRunId);
        }, 3000);
      } catch {
        pollErrorCountRef.current++;
        if (pollErrorCountRef.current >= 10) {
          pollIntervalRef.current = null;
          setTestStatus("failed");
          setTestFailureReason(
            "Network error — please check your connection and try again.",
          );
          toast({
            title: "Connection lost",
            description:
              "Unable to reach the server after multiple attempts. Please check your connection.",
            variant: "destructive",
          });
          return;
        }
        // Network error — retry after delay
        pollIntervalRef.current = setTimeout(() => {
          pollTestStatus(credentialId, workflowRunId);
        }, 3000);
      }
    },
    [credentialGetter, queryClient, testUrl],
  );

  const startTest = useCallback(async () => {
    setAuthenticatorSaveError(null);
    try {
      const client = await getClient(credentialGetter, "sans-api-v1");
      const proxyPinPayload = getProxyPinPayload();
      const response = await client.post<TestLoginResponse>(
        `/credentials/test-login`,
        {
          url: testUrl.trim(),
          username: passwordCredentialValues.username.trim(),
          password: passwordCredentialValues.password.trim(),
          totp: passwordCredentialValues.totp.trim() || null,
          totp_type: toPasswordCredentialTotpType(
            passwordCredentialValues.totp_type,
            selectedAdditionalTwoFactorMethod,
          ),
          totp_identifier:
            passwordCredentialValues.totp_identifier.trim() || null,
          user_context: userContext.trim() || null,
          ...proxyPinPayload,
        },
      );
      const data = response.data;
      testCredentialIdRef.current = data.credential_id;
      testWorkflowRunIdRef.current = data.workflow_run_id;

      // If the user canceled while the POST was in-flight, clean up immediately
      if (pollCancelledRef.current) {
        getClient(credentialGetter, "sans-api-v1")
          .then((c) =>
            c.post(
              `/credentials/${data.credential_id}/test/${data.workflow_run_id}/cancel`,
            ),
          )
          .catch(() => {});
        testCredentialIdRef.current = null;
        testWorkflowRunIdRef.current = null;
        return;
      }

      setTestCredentialId(data.credential_id);
      setTestWorkflowRunId(data.workflow_run_id);
      setTestStatus("testing");
      pollStartTimeRef.current = Date.now();

      // Start first poll after 3 seconds
      pollIntervalRef.current = setTimeout(() => {
        pollTestStatus(data.credential_id, data.workflow_run_id);
      }, 3000);
    } catch (error) {
      setTestStatus("failed");
      const description = reportCredentialSaveError(
        error,
        "Failed to start credential test",
      );
      setTestFailureReason(description);
    }
  }, [
    credentialGetter,
    testUrl,
    passwordCredentialValues,
    selectedAdditionalTwoFactorMethod,
    userContext,
    pollTestStatus,
    getProxyPinPayload,
    reportCredentialSaveError,
  ]);

  const createCredentialMutation = useMutation({
    mutationFn: async (request: CreateCredentialRequest) => {
      const isPasskeySetup =
        "totp_type" in request.credential &&
        request.credential.totp_type === "passkey";
      const client = await getClient(
        credentialGetter,
        isPasskeySetup ? "sans-api-v1" : "v1",
      );
      const response = await client.post(
        isPasskeySetup ? "/credentials/passkey/setup" : "/credentials",
        request,
      );
      return response.data;
    },
    onSuccess: async (data) => {
      const {
        shouldTestAfterSave,
        saveBrowserSessionIntent,
        testUrl: capturedTestUrl,
        userContext: capturedUserContext,
      } = saveIntentRef.current;

      // Save metadata (tested_url, user_context, save_browser_session_intent) on the credential via PATCH
      if (capturedTestUrl || capturedUserContext || saveBrowserSessionIntent) {
        try {
          const client = await getClient(credentialGetter, "sans-api-v1");
          await client.patch(`/credentials/${data.credential_id}`, {
            name: data.name,
            ...(capturedTestUrl && { tested_url: capturedTestUrl }),
            user_context: capturedUserContext?.trim() || null,
            save_browser_session_intent: saveBrowserSessionIntent,
          });
        } catch {
          // Best-effort — credential was created, URL is just metadata
        }
      }
      const additionalTwoFactorSaved = await runAdditionalTwoFactorSave(
        data.credential_id,
      );

      if (!additionalTwoFactorSaved) {
        // The 2FA type is already persisted; roll the credential back rather than strand a passkey with no material.
        let rollbackSucceeded = true;
        try {
          await cleanupTestCredential(data.credential_id);
        } catch {
          rollbackSucceeded = false;
        }
        if (rollbackSucceeded) {
          reset();
          setIsOpen(false);
        } else {
          toast({
            title: "Couldn't finish saving the credential",
            description:
              "The additional two-factor method couldn't be saved and the incomplete credential couldn't be removed automatically. Please delete it from the credentials list and try again.",
            variant: "destructive",
          });
        }
        return;
      }

      queryClient.invalidateQueries({
        queryKey: ["credentials"],
      });
      onCredentialCreated?.(data.credential_id, data.name);
      reset();
      setIsOpen(false);

      if (shouldTestAfterSave && onStartBackgroundTest) {
        onStartBackgroundTest(
          data.credential_id,
          capturedTestUrl,
          capturedUserContext || undefined,
        );
        toast({
          title: "Credential saved",
          description:
            "Testing browser profile in the background. You'll be notified when it's ready.",
          variant: "success",
        });
      } else if (shouldTestAfterSave) {
        // Background test hook not available in this context (e.g. workflow editor)
        toast({
          title: "Credential saved",
          description:
            "To set up a browser profile, test this credential from the Credentials page.",
          variant: "success",
        });
      } else {
        toast({
          title: "Credential created",
          description: "Your credential has been created successfully",
          variant: "success",
        });
      }
    },
    onError: (error: AxiosError) => {
      reportCredentialSaveError(error);
    },
  });

  const updateCredentialMutation = useMutation({
    mutationFn: async (request: CreateCredentialRequest) => {
      const credentialId = editingCredential?.credential_id;
      if (
        saveIntentRef.current.additionalTwoFactorSaveBeforeUpdate &&
        credentialId
      ) {
        try {
          await runAdditionalTwoFactorSave(credentialId, {
            throwOnError: true,
          });
        } catch (error) {
          throw new AdditionalTwoFactorSaveError(error);
        }
      }

      const client = await getClient(credentialGetter, "sans-api-v1");
      const response = await client.post(
        `/credentials/${credentialId}/update`,
        request,
      );
      return response.data;
    },
    onSuccess: async () => {
      const {
        shouldTestAfterSave,
        saveBrowserSessionIntent,
        testUrl: capturedTestUrl,
        userContext: capturedUserContext,
        name: capturedName,
      } = saveIntentRef.current;

      // Persist metadata (tested_url, user_context, save_browser_session_intent) via PATCH
      let metadataSaved = true;
      if (editingCredential?.credential_id) {
        // The partial-save copy below must name exactly the fields in this PATCH,
        // so gate both on the same condition — flag-off it omits browser/IP.
        const includesBrowserMemoryFields =
          browserMemoryEnabled && type === CredentialModalTypes.PASSWORD;
        try {
          const client = await getClient(credentialGetter, "sans-api-v1");
          await client.patch(
            `/credentials/${editingCredential.credential_id}`,
            {
              name: capturedName || editingCredential.name,
              ...(capturedTestUrl && {
                tested_url: capturedTestUrl,
                expected_site_urls: expectedSiteUrls,
              }),
              user_context: capturedUserContext?.trim() || null,
              save_browser_session_intent: saveBrowserSessionIntent,
              run_sequentially: runSequentially,
              ...extraSitesPatch,
              // The /update vault path drops these; persist them here so a
              // profile/IP change made alongside credential values isn't lost.
              // PASSWORD-only, matching the picker UI and the bmPatch guard.
              ...(includesBrowserMemoryFields
                ? {
                    browser_profile_id: browserProfileId,
                    auto_profile_disabled: autoProfileDisabled,
                    pin_saved_session_ip: pinIp,
                  }
                : {}),
            },
          );
        } catch {
          metadataSaved = false;
          toast({
            title: "Partial save",
            description: includesBrowserMemoryFields
              ? "Credential updated, but the login instructions, sequential settings, browser profile, and IP settings could not be saved. Please try editing again."
              : "Credential updated, but login instructions and sequential settings could not be saved. Please try editing again.",
            variant: "destructive",
          });
        }
      }

      const additionalTwoFactorSaved =
        !saveIntentRef.current.additionalTwoFactorSaveBeforeUpdate &&
        editingCredential?.credential_id
          ? await runAdditionalTwoFactorSave(editingCredential.credential_id)
          : true;
      queryClient.invalidateQueries({
        queryKey: ["credentials"],
      });

      // The additional 2FA save owns the passkey material; if it failed, keep the modal open so the
      // entered material stays available for correction instead of leaving a passkey type with no key.
      if (!additionalTwoFactorSaved) {
        return;
      }

      if (editingCredential) {
        onCredentialCreated?.(
          editingCredential.credential_id,
          capturedName || editingCredential.name,
        );
      }
      reset();
      setIsOpen(false);

      // A destructive "Partial save" toast already surfaced; don't contradict it with a success toast.
      if (!metadataSaved) {
        return;
      }

      if (
        shouldTestAfterSave &&
        capturedTestUrl &&
        editingCredential?.credential_id &&
        onStartBackgroundTest
      ) {
        onStartBackgroundTest(
          editingCredential.credential_id,
          capturedTestUrl,
          capturedUserContext || undefined,
        );
        toast({
          title: "Credential updated",
          description:
            "Testing login and saving browser session in the background…",
          variant: "success",
        });
      } else {
        toast({
          title: "Credential updated",
          description: "Your credential has been updated successfully",
          variant: "success",
        });
      }
    },
    onError: (error: unknown) => {
      reportCredentialSaveError(
        error instanceof AdditionalTwoFactorSaveError ? error.cause : error,
      );
    },
  });

  // Connected vaults keep a login's sites in the vault item, and the server refuses extra sites when it names any.
  const connectedVaultSites =
    editingCredential?.vault_type === "onepassword" ||
    editingCredential?.vault_type === "bitwarden_connected";
  // The server refuses a sites edit made from a stale copy, so it is sent with the sites it started from.
  const extraSiteUrls = extraSitesText
    .split("\n")
    .map((url) => url.trim())
    .filter(Boolean);
  const extraSitesChanged =
    isEditMode &&
    extraSiteUrls.join("\n") !==
      (editingCredential?.extra_site_urls ?? []).join("\n");
  // The sites this copy was loaded with: a save that changes them is refused if Ember moved them meanwhile.
  const expectedSiteUrls = [
    ...new Set(
      [
        editingCredential?.tested_url,
        ...(editingCredential?.extra_site_urls ?? []),
      ].filter((url): url is string => Boolean(url)),
    ),
  ];
  const extraSitesPatch = extraSitesChanged
    ? { extra_site_urls: extraSiteUrls, expected_site_urls: expectedSiteUrls }
    : {};

  const renameCredentialMutation = useMutation({
    mutationFn: async ({
      id,
      name,
      tested_url,
      extra_site_urls,
      expected_site_urls,
      user_context,
      save_browser_session_intent,
      proxy_location,
      proxy_session_id,
      rotate_proxy_session_id,
      browser_profile_id,
      auto_profile_disabled,
      pin_saved_session_ip,
      run_sequentially,
    }: {
      id: string;
      name: string;
      tested_url?: string;
      extra_site_urls?: string[];
      expected_site_urls?: string[];
      user_context?: string | null;
      save_browser_session_intent?: boolean;
      proxy_location?: ProxyLocation | null;
      proxy_session_id?: string | null;
      rotate_proxy_session_id?: boolean;
      browser_profile_id?: string | null;
      auto_profile_disabled?: boolean;
      pin_saved_session_ip?: boolean;
      run_sequentially?: boolean;
    }) => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      const body: Record<
        string,
        string | string[] | boolean | ProxyLocation | null
      > = {
        name,
      };
      if (tested_url) {
        body.tested_url = tested_url;
      }
      if (extra_site_urls !== undefined) {
        body.extra_site_urls = extra_site_urls;
      }
      if (expected_site_urls !== undefined) {
        body.expected_site_urls = expected_site_urls;
      }
      if (user_context !== undefined) {
        body.user_context = user_context;
      }
      if (save_browser_session_intent !== undefined) {
        body.save_browser_session_intent = save_browser_session_intent;
      }
      if (proxy_location !== undefined) {
        body.proxy_location = proxy_location;
      }
      if (proxy_session_id !== undefined) {
        body.proxy_session_id = proxy_session_id;
      }
      if (rotate_proxy_session_id !== undefined) {
        body.rotate_proxy_session_id = rotate_proxy_session_id;
      }
      if (browser_profile_id !== undefined) {
        body.browser_profile_id = browser_profile_id;
      }
      if (auto_profile_disabled !== undefined) {
        body.auto_profile_disabled = auto_profile_disabled;
      }
      if (pin_saved_session_ip !== undefined) {
        body.pin_saved_session_ip = pin_saved_session_ip;
      }
      if (run_sequentially !== undefined) {
        body.run_sequentially = run_sequentially;
      }
      const response = await client.patch<CredentialApiResponse>(
        `/credentials/${id}`,
        body,
      );
      return response.data;
    },
    onSuccess: (data) => {
      queryClient.invalidateQueries({
        queryKey: ["credentials"],
      });
      onCredentialCreated?.(data.credential_id, data.name);
      reset();
      setIsOpen(false);
      toast({
        title: "Credential saved",
        description: "Your credential has been saved successfully",
        variant: "success",
      });
    },
    onError: (error: AxiosError) => {
      reportCredentialSaveError(error);
    },
  });

  const activeMutation = isEditMode
    ? updateCredentialMutation
    : createCredentialMutation;

  const handleSave = () => {
    const name =
      type === CredentialModalTypes.PASSWORD
        ? passwordCredentialValues.name.trim()
        : type === CredentialModalTypes.CREDIT_CARD
          ? creditCardCredentialValues.name.trim()
          : secretCredentialValues.name.trim();
    if (name === "") {
      toast({
        title: "Error",
        description: "Name is required",
        variant: "destructive",
      });
      return;
    }

    const proxyPinPayload = getProxyPinPayload();
    const proxyPinChanged = hasProxyPinChanges();
    const credentialSaveProxyPinPayload =
      !isEditMode || proxyPinChanged ? proxyPinPayload : {};

    // Only PASSWORD credentials expose the browser-memory UI; card/secret must
    // not carry these fields (they use proxy-session pinning instead).
    const browserMemoryFields =
      browserMemoryEnabled && type === CredentialModalTypes.PASSWORD;
    // Browser-memory fields (flag-on) count as edits even when secrets aren't
    // touched, so a profile-only change persists via the PATCH path instead of
    // being dropped as a rename-only save.
    const bmChanged =
      browserMemoryFields &&
      (browserProfileId !== (editingCredential?.browser_profile_id ?? null) ||
        autoProfileDisabled !==
          (editingCredential?.auto_profile_disabled ?? false) ||
        pinIp !== (editingCredential?.pin_saved_session_ip ?? false));
    const bmPatch = browserMemoryFields
      ? {
          browser_profile_id: browserProfileId,
          auto_profile_disabled: autoProfileDisabled,
          pin_saved_session_ip: pinIp,
        }
      : {};

    const runSequentiallyChanged =
      isEditMode &&
      runSequentially !== (editingCredential?.run_sequentially ?? false);

    // The save-session checkbox is togglable without touching the secrets, so it
    // has to count as an edit on its own — otherwise a checkbox-only save closed
    // the modal without sending anything.
    const saveBrowserSessionIntentChanged =
      isEditMode &&
      supportsInlineTest &&
      testAndSave !== savedBrowserSessionIntent;

    const trimmedTestUrl = testUrl.trim();
    const testUrlChanged =
      isEditMode &&
      trimmedTestUrl !== "" &&
      trimmedTestUrl !== (editingCredential?.tested_url ?? "");

    // In edit mode, use editingGroups to determine what changed (type-agnostic)
    if (isEditMode && editingCredential) {
      if (
        !editingGroups.name &&
        !editingGroups.values &&
        !proxyPinChanged &&
        !bmChanged &&
        !runSequentiallyChanged &&
        !saveBrowserSessionIntentChanged &&
        !extraSitesChanged &&
        !testUrlChanged
      ) {
        // Nothing was edited — close silently
        reset();
        setIsOpen(false);
        return;
      }
      if (!editingGroups.values) {
        renameCredentialMutation.mutate({
          id: editingCredential.credential_id,
          name,
          ...(proxyPinChanged ? proxyPinPayload : {}),
          ...bmPatch,
          ...(runSequentiallyChanged
            ? { run_sequentially: runSequentially }
            : {}),
          ...(saveBrowserSessionIntentChanged
            ? { save_browser_session_intent: testAndSave }
            : {}),
          ...(testUrlChanged
            ? {
                tested_url: trimmedTestUrl,
                expected_site_urls: expectedSiteUrls,
              }
            : {}),
          ...extraSitesPatch,
        });
        return;
      }
    }

    if (type === CredentialModalTypes.PASSWORD) {
      const username = passwordCredentialValues.username.trim();
      const password = passwordCredentialValues.password.trim();
      const totp = passwordCredentialValues.totp.trim();
      const totpIdentifier = passwordCredentialValues.totp_identifier.trim();

      if (username === "") {
        toast({
          title: "Error",
          description: "Username is required",
          variant: "destructive",
        });
        return;
      }
      if (authenticatorKeyError) {
        return;
      }
      if (additionalTwoFactorError) {
        toast({
          title: "Error",
          description: additionalTwoFactorError,
          variant: "destructive",
        });
        return;
      }
      // Confirm before removing or replacing any saved 2FA method
      // (authenticator/email/text/passkey).
      const savedTotpType = editingPasswordCredentialData?.totp_type;
      const removalConfirmation =
        isEditMode &&
        savedTotpType &&
        savedTotpType !== "none" &&
        savedTotpType !== passwordCredentialValues.totp_type
          ? (configuredAdditionalTwoFactorMethod?.removalConfirmation ?? "")
          : null;
      if (removalConfirmation !== null && !removalConfirmedRef.current) {
        setRemovalConfirmationMessage(removalConfirmation);
        return;
      }
      removalConfirmedRef.current = false;
      setAuthenticatorSaveError(null);

      const hasCompletedInlineTest =
        supportsInlineTest &&
        testAndSave &&
        testStatus === "completed" &&
        !!testCredentialId;

      // Create mode: the temp credential created by the inline test already holds
      // the entered secret and the saved browser profile, so rename it in place
      // instead of creating a duplicate.
      if (
        !isEditMode &&
        hasCompletedInlineTest &&
        testCredentialId &&
        !selectedAdditionalTwoFactorMethod
      ) {
        const url = testUrl.trim();
        const ctx = userContext.trim();
        renameCredentialMutation.mutate({
          id: testCredentialId,
          name,
          tested_url: url || undefined,
          user_context: ctx || null,
          save_browser_session_intent: true,
          ...proxyPinPayload,
        });
        return;
      }

      // Any remaining temp credential is an orphan we're not reusing — either
      // we're in edit mode (the real credential gets updated below instead),
      // or "Save browser session" got unchecked after a completed test. Key
      // this on testCredentialId alone, not hasCompletedInlineTest: the
      // checkbox is togglable post-test with no side effect on testStatus, so
      // gating on testAndSave here silently leaked the temp credential (and
      // the secret it holds) whenever the box was unchecked before saving.
      if (testCredentialId) {
        const tempCredentialId = testCredentialId;
        cleanupTestCredential(tempCredentialId).catch(() => {
          // Best-effort cleanup
        });
      }

      // Capture intent before mutation — state will be reset in onSuccess
      // In edit mode, only trigger a background test if the user actually changed
      // credentials, user_context, or URL — not just because the checkbox was pre-checked.
      const hasEditModeChanges =
        !isEditMode ||
        editingGroups.values ||
        userContext.trim() !== (editingCredential?.user_context ?? "") ||
        testUrl.trim() !== (editingCredential?.tested_url ?? "");
      const saveAdditionalTwoFactorBeforeUpdate =
        isEditMode &&
        Boolean(editingCredential?.credential_id) &&
        selectedAdditionalTwoFactorMethod?.saveBeforeCredentialUpdate === true;
      const createPendingPasskey =
        !isEditMode &&
        selectedAdditionalTwoFactorMethod?.requestType === "passkey";
      saveIntentRef.current = {
        shouldTestAfterSave:
          supportsInlineTest &&
          !browserMemoryEnabled &&
          testAndSave &&
          (testStatus !== "completed" ||
            (isEditMode && hasCompletedInlineTest)) &&
          testUrl.trim() !== "" &&
          hasEditModeChanges,
        saveBrowserSessionIntent: supportsInlineTest && testAndSave,
        testUrl: testUrl.trim(),
        userContext: userContext.trim(),
        name,
        proxyLocation: proxyPinPayload.proxy_location,
        proxySessionId: proxyPinPayload.proxy_session_id,
        proxyPinChanged,
        additionalTwoFactorSaveBeforeUpdate:
          saveAdditionalTwoFactorBeforeUpdate,
        additionalTwoFactor:
          selectedAdditionalTwoFactorMethod ||
          configuredAdditionalTwoFactorMethod
            ? {
                selectedValue: selectedAdditionalTwoFactorMethod?.value,
                configuredValue: configuredAdditionalTwoFactorMethod?.value,
                enabledValues: {
                  ...(selectedAdditionalTwoFactorMethod
                    ? {
                        [selectedAdditionalTwoFactorMethod.value]:
                          selectedAdditionalTwoFactorMethodEnabled,
                      }
                    : {}),
                  ...(configuredAdditionalTwoFactorMethod
                    ? {
                        [configuredAdditionalTwoFactorMethod.value]:
                          configuredAdditionalTwoFactorMethodEnabled,
                      }
                    : {}),
                },
                states: Object.fromEntries(
                  Object.entries(additionalTwoFactorStates).map(
                    ([value, state]) => [value, { ...state }],
                  ),
                ),
              }
            : undefined,
      };

      activeMutation.mutate({
        name,
        credential_type: "password",
        credential: {
          username,
          ...(preservesStoredPassword ? {} : { password }),
          totp: selectedAdditionalTwoFactorMethod || totp === "" ? null : totp,
          // Create passkeys through the dedicated setup route; other methods
          // that attach after an edit stage "none" until their material is saved.
          totp_type: createPendingPasskey
            ? selectedAdditionalTwoFactorMethod.requestType
            : selectedAdditionalTwoFactorMethod &&
                selectedAdditionalTwoFactorMethod.value !==
                  configuredAdditionalTwoFactorMethod?.value
              ? saveAdditionalTwoFactorBeforeUpdate
                ? selectedAdditionalTwoFactorMethod.requestType
                : "none"
              : toPasswordCredentialTotpType(
                  passwordCredentialValues.totp_type,
                  selectedAdditionalTwoFactorMethod,
                ),
          totp_identifier: totpIdentifier === "" ? null : totpIdentifier,
        },
        ...(vaultType === "custom" ? { vault_type: "custom" } : {}),
        ...credentialSaveProxyPinPayload,
        ...(browserMemoryEnabled
          ? {
              browser_profile_id: browserProfileId,
              auto_profile_disabled: autoProfileDisabled,
              pin_saved_session_ip: pinIp,
            }
          : {}),
      });
    } else if (type === CredentialModalTypes.CREDIT_CARD) {
      const cardNumber = creditCardCredentialValues.cardNumber.trim();
      const cardCode = creditCardCredentialValues.cardCode.trim();
      const cardExpirationDate =
        creditCardCredentialValues.cardExpirationDate.trim();
      const cardBrand = creditCardCredentialValues.cardBrand.trim();
      const cardHolderName = creditCardCredentialValues.cardHolderName.trim();

      if (
        cardNumber === "" ||
        cardCode === "" ||
        cardExpirationDate === "" ||
        cardBrand === "" ||
        cardHolderName === ""
      ) {
        toast({
          title: "Error",
          description: "All credit card fields are required",
          variant: "destructive",
        });
        return;
      }

      const cardExpirationDateParts = cardExpirationDate.split("/");
      if (cardExpirationDateParts.length !== 2) {
        toast({
          title: "Error",
          description: "Invalid card expiration date",
          variant: "destructive",
        });
        return;
      }
      const cardExpirationMonth = cardExpirationDateParts[0];
      const cardExpirationYear = cardExpirationDateParts[1];
      if (!cardExpirationMonth || !cardExpirationYear) {
        toast({
          title: "Error",
          description: "Invalid card expiration date",
          variant: "destructive",
        });
        return;
      }
      // remove all spaces from the card number
      const number = creditCardCredentialValues.cardNumber.replace(/\s/g, "");
      const billingAddress = buildBillingAddress(creditCardCredentialValues);
      const billingEmail = trimmedOrNull(
        creditCardCredentialValues.billingEmail,
      );
      const billingPhone = trimmedOrNull(
        creditCardCredentialValues.billingPhone,
      );
      const { metadata, hasIncompleteEntry } = buildMetadata(
        creditCardCredentialValues,
      );
      if (hasIncompleteEntry) {
        toast({
          title: "Error",
          description: "Metadata rows need both a key and a value",
          variant: "destructive",
        });
        return;
      }
      const credentialPayload: CreditCardCredential = {
        card_number: number,
        card_cvv: cardCode,
        card_exp_month: cardExpirationMonth,
        card_exp_year: cardExpirationYear,
        card_brand: cardBrand,
        card_holder_name: cardHolderName,
        ...(billingAddress ? { billing_address: billingAddress } : {}),
        ...(billingEmail ? { billing_email: billingEmail } : {}),
        ...(billingPhone ? { billing_phone: billingPhone } : {}),
        ...(metadata ? { metadata } : {}),
      };
      saveIntentRef.current = {
        shouldTestAfterSave: false,
        saveBrowserSessionIntent: false,
        testUrl: "",
        userContext: "",
        name,
        proxyLocation: proxyPinPayload.proxy_location,
        proxySessionId: proxyPinPayload.proxy_session_id,
        proxyPinChanged,
      };
      activeMutation.mutate({
        name,
        credential_type: "credit_card",
        credential: credentialPayload,
        ...(vaultType === "custom" ? { vault_type: "custom" } : {}),
        ...credentialSaveProxyPinPayload,
      });
    } else if (type === CredentialModalTypes.SECRET) {
      const secretValue = secretCredentialValues.secretValue.trim();
      const secretLabel = secretCredentialValues.secretLabel.trim();

      if (secretValue === "") {
        toast({
          title: "Error",
          description: "Secret value is required",
          variant: "destructive",
        });
        return;
      }

      saveIntentRef.current = {
        shouldTestAfterSave: false,
        saveBrowserSessionIntent: false,
        testUrl: "",
        userContext: "",
        name,
        proxyLocation: proxyPinPayload.proxy_location,
        proxySessionId: proxyPinPayload.proxy_session_id,
        proxyPinChanged,
      };
      activeMutation.mutate({
        name,
        credential_type: "secret",
        credential: {
          secret_value: secretValue,
          secret_label: secretLabel === "" ? null : secretLabel,
        },
        ...(vaultType === "custom" ? { vault_type: "custom" } : {}),
        ...credentialSaveProxyPinPayload,
      });
    }
  };

  const isTestInProgress = testStatus === "testing";
  const isTestComplete =
    testStatus === "completed" ||
    testStatus === "failed" ||
    testStatus === "profile_failed";

  const [testMessageIndex, setTestMessageIndex] = useState(0);
  useEffect(() => {
    if (!isTestInProgress) {
      setTestMessageIndex(0);
      return;
    }
    // If we're at the last message, stay there
    if (testMessageIndex >= TEST_STATUS_MESSAGES.length - 1) {
      return;
    }
    const timeout = setTimeout(() => {
      setTestMessageIndex((i) => i + 1);
    }, TEST_MESSAGE_DELAYS[testMessageIndex] ?? 60_000);
    return () => clearTimeout(timeout);
  }, [isTestInProgress, testMessageIndex]);

  const customVaultCheckbox =
    hasCustomCredentialService && !isEditMode ? (
      <div className="flex items-center gap-3">
        <Checkbox
          id="use-custom-vault"
          checked={vaultType === "custom"}
          onCheckedChange={(checked) =>
            setVaultType(checked === true ? "custom" : "default")
          }
          disabled={isTestInProgress}
        />
        <Label
          htmlFor="use-custom-vault"
          className="cursor-pointer text-sm font-medium"
        >
          Store in Custom Credential Service
        </Label>
        <HelpTooltip content="Store this credential in your external credential service instead of the default Skyvern vault." />
      </div>
    ) : undefined;

  const shouldValidateAuthenticatorKey =
    type === CredentialModalTypes.PASSWORD &&
    (!isEditMode || editingGroups.values);
  const authenticatorKeyError = shouldValidateAuthenticatorKey
    ? getAuthenticatorKeyError(passwordCredentialValues)
    : null;
  const shouldValidateAdditionalTwoFactor =
    type === CredentialModalTypes.PASSWORD &&
    (!isEditMode || editingGroups.values);
  const additionalTwoFactorError =
    shouldValidateAdditionalTwoFactor && selectedAdditionalTwoFactorMethod
      ? selectedAdditionalTwoFactorMethod.validate(
          additionalTwoFactorStates[selectedAdditionalTwoFactorMethod.value] ??
            selectedAdditionalTwoFactorMethod.initialState ??
            {},
          {
            isEditMode,
            configured:
              configuredAdditionalTwoFactorMethod?.value ===
              selectedAdditionalTwoFactorMethod.value,
            enabled: selectedAdditionalTwoFactorMethodEnabled,
          },
        )
      : null;

  const showProxyIdentity = pinResidentialIspProxy && existingProxyIdentity;
  const renderConsistentIp = (disabled = false) =>
    CredentialConsistentIp && editingCredential?.proxy_session_id ? (
      <CredentialConsistentIp
        credentialId={editingCredential.credential_id}
        proxySessionId={editingCredential.proxy_session_id}
        rotationPending={rotateProxyPin}
        disabled={disabled || rotateProxyPin}
        onRotate={() => setRotateProxyPin(true)}
      />
    ) : null;

  const proxyPinContent = (
    <div className="space-y-3 border-t border-slate-700 pt-4">
      <div className="flex items-start gap-3">
        <Checkbox
          id="pin-residential-isp-proxy"
          checked={pinResidentialIspProxy}
          onCheckedChange={(checked) =>
            isEditMode
              ? setPinResidentialIspProxy(checked === true)
              : setNewCredentialPinIp(checked === true)
          }
          disabled={isTestInProgress}
          className="mt-0.5"
        />
        <div
          className={
            CredentialConsistentIp && showProxyIdentity
              ? "min-w-0 flex-1 space-y-3"
              : "space-y-1"
          }
        >
          <div className="flex items-center gap-2">
            <Label
              htmlFor="pin-residential-isp-proxy"
              className="cursor-pointer text-sm font-medium"
            >
              Use a consistent IP address
            </Label>
            <HelpTooltip content="Routes this credential through the same residential IP each time to reduce account security prompts caused by changing IPs." />
          </div>
          {showProxyIdentity &&
            (renderConsistentIp(isTestInProgress) ?? (
              <div className="space-y-2">
                <p className="text-xs text-slate-300">
                  Consistent IP active: identity {existingProxyIdentity}
                </p>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    onClick={() => setRotateProxyPin(true)}
                    disabled={isTestInProgress || rotateProxyPin}
                  >
                    Rotate IP identity
                  </Button>
                  {rotateProxyPin && (
                    <span className="text-xs text-slate-300">
                      A new IP identity will be created when you save.
                    </span>
                  )}
                </div>
              </div>
            ))}
          {pinResidentialIspProxy && !existingProxyIdentity && (
            <p className="text-xs text-slate-300">
              Skyvern will create an IP identity for this credential when you
              save.
            </p>
          )}
        </div>
      </div>
    </div>
  );

  const plainProfiles = (
    plainProfilesPages?.pages.flatMap((p) => p) ?? []
  ).filter((p) => !p.deleted_at && !p.is_managed && !p.linked_credential_name);
  // The attached profile becomes credential-linked once saved, so it drops out
  // of the plain list — surface it explicitly so the Select shows the real pick.
  const profileOptions =
    attachedProfile &&
    !plainProfiles.some(
      (p) => p.browser_profile_id === attachedProfile.browser_profile_id,
    )
      ? [attachedProfile, ...plainProfiles]
      : plainProfiles;

  const browserProfileModalSection = (
    <div className="space-y-3">
      {!isEditMode && (
        <p className="text-xs text-muted-foreground">
          Skyvern saves this login’s browser state after the first sign-in and
          keeps it fresh automatically. You can opt out in Advanced below.
        </p>
      )}
      {isEditMode && (
        <div className="space-y-1.5">
          <Label className="text-sm font-medium">Browser profile</Label>
          <Select
            value={browserProfileId ?? AUTO_PROFILE_VALUE}
            onValueChange={(value) =>
              setBrowserProfileId(value === AUTO_PROFILE_VALUE ? null : value)
            }
          >
            <SelectTrigger>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={AUTO_PROFILE_VALUE}>
                Automatic (created at first sign-in)
              </SelectItem>
              {profileOptions.map((p) => (
                <SelectItem
                  key={p.browser_profile_id}
                  value={p.browser_profile_id}
                >
                  {p.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {browserProfileId && attachAgentCount > 0 && (
            <p className="text-xs text-amber-500">
              ⚠︎ {credentialAttachWarning(attachAgentCount)}
            </p>
          )}
        </div>
      )}
      <Accordion type="single" collapsible>
        <AccordionItem value="advanced" className="border-b-0">
          <AccordionTrigger className="py-2">Advanced</AccordionTrigger>
          <AccordionContent className="space-y-3">
            <label className="flex cursor-pointer items-center gap-2 text-sm">
              <Checkbox
                checked={pinIp}
                onCheckedChange={(checked) =>
                  isEditMode
                    ? setPinIp(checked === true)
                    : setNewCredentialPinIp(checked === true)
                }
              />
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span
                      tabIndex={0}
                      className="rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      Keep the same IP for this credential
                    </span>
                  </TooltipTrigger>
                  <TooltipContent className="max-w-[260px]">
                    Sign-ins with this credential use one dedicated IP, so the
                    saved session stays valid on sites that check for network
                    changes.
                  </TooltipContent>
                </Tooltip>
              </TooltipProvider>
            </label>
            {pinIp && existingSessionPrefix && (
              <div className="ml-6 space-y-2">
                {renderConsistentIp() ?? (
                  <>
                    <div className="flex items-center gap-2">
                      <p className="text-xs text-muted-foreground">
                        IP session:{" "}
                        <span className="font-mono text-foreground">
                          {existingSessionPrefix}
                        </span>
                      </p>
                      <HelpTooltip content="This credential reuses one saved network identity so logins stay valid. Rotate to force a fresh one on the next sign-in." />
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        onClick={() => setRotateProxyPin(true)}
                        disabled={rotateProxyPin}
                      >
                        Rotate
                      </Button>
                      {rotateProxyPin && (
                        <span className="text-xs text-muted-foreground">
                          A new IP session is created when you save.
                        </span>
                      )}
                    </div>
                  </>
                )}
              </div>
            )}
            <label className="flex cursor-pointer items-center gap-2 text-sm">
              <Checkbox
                id="auto-profile-disabled"
                checked={autoProfileDisabled}
                onCheckedChange={(checked) =>
                  setAutoProfileDisabled(checked === true)
                }
              />
              <span>
                Don't automatically save or reuse a browser profile for this
                credential
              </span>
            </label>
            <p className="ml-6 text-xs text-muted-foreground">
              A profile already linked to this credential stays linked — it just
              stops being used or updated automatically.
            </p>
          </AccordionContent>
        </AccordionItem>
      </Accordion>
    </div>
  );

  const saveDisabled =
    activeMutation.isPending ||
    renameCredentialMutation.isPending ||
    forwardingActionPending ||
    isTestInProgress ||
    Boolean(additionalTwoFactorError);

  const credentialContent = (() => {
    if (type === CredentialModalTypes.PASSWORD) {
      return (
        <PasswordCredentialContent
          credentialId={editingCredential?.credential_id}
          savedTotpType={editingPasswordCredentialData?.totp_type ?? "none"}
          values={passwordCredentialValues}
          hasTotp={editingPasswordCredentialData?.has_totp}
          onChange={handlePasswordCredentialChange}
          url={testUrl}
          onUrlChange={setTestUrl}
          urlRequired={supportsInlineTest && testAndSave}
          urlDisabled={isTestInProgress}
          editMode={isEditMode}
          configuredAdditionalTwoFactorMethod={
            configuredAdditionalTwoFactorMethod?.value
          }
          additionalTwoFactorStates={additionalTwoFactorStates}
          onAdditionalTwoFactorStateChange={(methodValue, next) =>
            setAdditionalTwoFactorStates((previous) => ({
              ...previous,
              [methodValue]: next,
            }))
          }
          additionalTwoFactorError={additionalTwoFactorError}
          editingGroups={editingGroups}
          onEnableEditName={handleEnableEditName}
          onEnableEditValues={handleEnableEditValues}
          onForwardingAddressChange={handleForwardingAddressChange}
          onForwardingActionPendingChange={setForwardingActionPending}
          onPasswordEnter={saveDisabled ? undefined : handleSave}
          totpError={authenticatorKeyError}
          authenticatorSaveError={authenticatorSaveError}
          beforeCredentialFields={customVaultCheckbox}
          afterPassword={
            <>
              {isEditMode && editingGroups.values && (
                <label className="flex cursor-pointer items-center gap-2 text-sm">
                  <Checkbox
                    checked={noPassword}
                    onCheckedChange={(checked) =>
                      handleNoPasswordChange(checked === true)
                    }
                  />
                  <span>This login has no password</span>
                </label>
              )}
              {browserMemoryEnabled ? browserProfileModalSection : null}
            </>
          }
          afterUrl={
            <>
              {/* A backend that predates extra sites returns no list and drops them on save. */}
              {isEditMode && editingCredential?.extra_site_urls != null ? (
                <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:gap-12">
                  <div className="shrink-0 sm:w-40">
                    <Label htmlFor="extra-site-urls">Also signs in on</Label>
                  </div>
                  <div className="w-full space-y-1">
                    <Textarea
                      id="extra-site-urls"
                      value={extraSitesText}
                      onChange={(event) =>
                        setExtraSitesText(event.target.value)
                      }
                      placeholder="https://example.org/login (one per line)"
                      rows={2}
                      disabled={isTestInProgress || connectedVaultSites}
                    />
                    {connectedVaultSites ? (
                      <p className="text-xs text-muted-foreground">
                        This login's sites come from its connected vault. Add
                        sites there.
                      </p>
                    ) : null}
                  </div>
                </div>
              ) : null}
              {browserMemoryEnabled ? null : (
                <div className="space-y-3">
                  <div className="flex items-center gap-3">
                    <Checkbox
                      id="test-and-save"
                      checked={testAndSave}
                      onCheckedChange={(checked) =>
                        setTestAndSave(checked === true)
                      }
                      disabled={isTestInProgress || !supportsInlineTest}
                    />
                    <Label
                      htmlFor="test-and-save"
                      className="cursor-pointer text-sm font-medium"
                    >
                      Save browser session for future logins
                    </Label>
                    <HelpTooltip content="Skyvern will log in using your credentials, verify success, and save the browser session. Future agent runs will skip the login form entirely because the saved session is already authenticated." />
                  </div>

                  {!supportsInlineTest && (
                    <p className="pl-7 text-sm text-muted-foreground">
                      Inline login testing is not available for this two-factor
                      method.
                    </p>
                  )}

                  {/* Ticking the box only records the preference; the session comes
                  from a login test, which this path doesn't run. */}
                  {isEditMode &&
                    !editingGroups.values &&
                    supportsInlineTest &&
                    testAndSave &&
                    !editingCredential?.browser_profile_id &&
                    testStatus === "idle" && (
                      <p className="pl-7 text-sm text-muted-foreground">
                        No session is saved yet. Skyvern saves one the next time
                        this login is tested — start a test with the retry
                        button on this credential in the list.
                      </p>
                    )}

                  {supportsInlineTest && testAndSave && (
                    <div className="space-y-1 pl-7">
                      <Label
                        htmlFor="user-context"
                        className="text-xs text-muted-foreground"
                      >
                        Login instructions (optional)
                      </Label>
                      {/* maxLength is intentionally lower than the backend's 1000-char limit (defense-in-depth) */}
                      <Textarea
                        id="user-context"
                        value={userContext}
                        onChange={(e) => setUserContext(e.target.value)}
                        placeholder='Describe the login flow, e.g. "Click the SSO button first, then enter Google credentials"'
                        disabled={isTestInProgress}
                        className="min-h-[60px] resize-y"
                        rows={2}
                        maxLength={500}
                      />
                    </div>
                  )}

                  {supportsInlineTest && isTestInProgress && (
                    <div className="space-y-1 pl-7">
                      <div className="flex items-center gap-2 text-sm text-muted-foreground">
                        <ReloadIcon className="size-4 animate-spin" />
                        <span>{TEST_STATUS_MESSAGES[testMessageIndex]}</span>
                      </div>
                      {testWorkflowRunId && (
                        <a
                          href={`/runs/${testWorkflowRunId}/overview`}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="flex items-center gap-1 text-xs text-blue-400 hover:text-blue-300"
                        >
                          <ExternalLinkIcon className="size-3" />
                          Watch Skyvern test login live
                        </a>
                      )}
                    </div>
                  )}
                  {supportsInlineTest && testStatus === "completed" && (
                    <div className="flex items-center gap-2 pl-7 text-sm text-green-400">
                      <CheckCircledIcon className="size-4" />
                      <span>
                        {`Login test passed — saved browser session available for agents using ${getHostname(testUrl) ?? testUrl}`}
                      </span>
                    </div>
                  )}
                  {supportsInlineTest && testStatus === "profile_failed" && (
                    <div className="space-y-1 pl-7">
                      <div className="flex items-center gap-2 text-sm text-destructive">
                        <CrossCircledIcon className="size-4" />
                        <span>Browser profile was not saved</span>
                      </div>
                      {testFailureReason && (
                        <p className="text-xs text-destructive/70">
                          {testFailureReason}
                        </p>
                      )}
                    </div>
                  )}
                  {supportsInlineTest && testStatus === "failed" && (
                    <div className="space-y-1 pl-7">
                      <div className="flex items-center gap-2 text-sm text-destructive">
                        <CrossCircledIcon className="size-4" />
                        <span>
                          {testUrl
                            ? `Unable to save browser session for ${getHostname(testUrl) ?? testUrl}`
                            : "Unable to save browser session"}
                        </span>
                      </div>
                      {testFailureReason && (
                        <p className="text-xs text-destructive/70">
                          {testFailureReason}
                        </p>
                      )}
                    </div>
                  )}
                </div>
              )}
            </>
          }
        />
      );
    }
    if (type === CredentialModalTypes.CREDIT_CARD) {
      return (
        <CreditCardCredentialContent
          values={creditCardCredentialValues}
          onChange={setCreditCardCredentialValues}
          beforeCredentialFields={customVaultCheckbox}
          editMode={isEditMode}
          editingGroups={editingGroups}
          onEnableEditName={handleEnableEditName}
          onEnableEditValues={handleEnableEditValues}
        />
      );
    }
    return (
      <SecretCredentialContent
        values={secretCredentialValues}
        onChange={setSecretCredentialValues}
        beforeCredentialFields={customVaultCheckbox}
        editMode={isEditMode}
        editingGroups={editingGroups}
        onEnableEditName={handleEnableEditName}
        onEnableEditValues={handleEnableEditValues}
      />
    );
  })();

  const handleTest = () => {
    if (testUrl.trim() === "") {
      toast({
        title: "Error",
        description: "Login URL is required to test credentials",
        variant: "destructive",
      });
      return;
    }
    if (
      !testUrl.trim().startsWith("http://") &&
      !testUrl.trim().startsWith("https://")
    ) {
      toast({
        title: "Error",
        description: "Login URL must start with http:// or https://",
        variant: "destructive",
      });
      return;
    }

    const username = passwordCredentialValues.username.trim();
    if (username === "") {
      toast({
        title: "Error",
        description: "Username is required to test",
        variant: "destructive",
      });
      return;
    }
    if (preservesStoredPassword) {
      toast({
        title: "Error",
        description:
          'Enter the password, or check "This login has no password", to run a test',
        variant: "destructive",
      });
      return;
    }
    if (authenticatorKeyError) {
      return;
    }
    if (additionalTwoFactorError) {
      return;
    }

    // Set testing state immediately to avoid button flash
    pollCancelledRef.current = false;
    setTestStatus("testing");
    setTestFailureReason(null);
    setTestCredentialId(null);
    startTest();
  };

  const cancelTest = useCallback(async () => {
    // Stop polling and prevent in-flight responses from updating state
    pollCancelledRef.current = true;
    if (pollIntervalRef.current) {
      clearTimeout(pollIntervalRef.current);
      pollIntervalRef.current = null;
    }
    setTestStatus("idle");
    setTestFailureReason(null);
    pollStartTimeRef.current = null;

    // Use refs for IDs — state may be stale if cancel fires during startTest HTTP call
    const credId = testCredentialIdRef.current;
    const wrId = testWorkflowRunIdRef.current;
    if (credId && wrId) {
      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        await client.post(`/credentials/${credId}/test/${wrId}/cancel`);
      } catch {
        // Best-effort — backend background task will clean up regardless
      }
    }

    testCredentialIdRef.current = null;
    testWorkflowRunIdRef.current = null;
    setTestCredentialId(null);
    setTestWorkflowRunId(null);
    toast({
      title: "Test canceled",
      description: "The credential test has been canceled.",
    });
  }, [credentialGetter]);

  // Whether the Test button should be shown. Gated off under browser memory —
  // the flag-on UI has no test-login flow, so legacy test state (restored from an
  // existing credential) must not resurface the button or run a background test.
  const showTestButton =
    !browserMemoryEnabled &&
    testAndSave &&
    supportsInlineTest &&
    type === CredentialModalTypes.PASSWORD &&
    (!isEditMode || editingGroups.values);

  // Whether the Test button should be enabled
  const canTest =
    showTestButton &&
    testUrl.trim() !== "" &&
    passwordCredentialValues.username.trim() !== "" &&
    !preservesStoredPassword &&
    !authenticatorKeyError &&
    !additionalTwoFactorError &&
    !isTestInProgress;

  return (
    <>
      <Dialog
        open={isOpen}
        onOpenChange={(open) => {
          if (!open) {
            // Prevent in-flight poll responses from updating state after close
            pollCancelledRef.current = true;
            // Cancel any in-progress test before closing — use refs for latest IDs
            const credId = testCredentialIdRef.current;
            const wrId = testWorkflowRunIdRef.current;
            if (isTestInProgress && credId && wrId) {
              getClient(credentialGetter, "sans-api-v1")
                .then((client) =>
                  client.post(`/credentials/${credId}/test/${wrId}/cancel`),
                )
                .catch(() => {
                  // Best-effort cleanup
                });
            } else if (credId && !isTestInProgress) {
              // Test completed but user closed without saving — delete orphaned temp credential
              cleanupTestCredential(credId).catch(() => {});
            }
            testCredentialIdRef.current = null;
            testWorkflowRunIdRef.current = null;
            if (pollIntervalRef.current) {
              clearTimeout(pollIntervalRef.current);
              pollIntervalRef.current = null;
            }
            reset();
          }
          setIsOpen(open);
        }}
      >
        <DialogContent
          // The demo-login guide draws its popover and overlay outside the dialog; clicking them must not dismiss it.
          onInteractOutside={(event) => {
            if (
              (event.target as Element | null)?.closest(
                ".driver-popover, .driver-overlay",
              )
            ) {
              event.preventDefault();
            }
          }}
          className="ph-no-capture max-h-[90vh] w-[calc(100vw-2rem)] max-w-[700px] overflow-y-auto [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-thumb]:border-2 [&::-webkit-scrollbar-thumb]:border-slate-100 [&::-webkit-scrollbar-thumb]:bg-slate-300 dark:[&::-webkit-scrollbar-thumb]:border-slate-800 dark:[&::-webkit-scrollbar-thumb]:bg-slate-600 [&::-webkit-scrollbar-track]:bg-slate-100 dark:[&::-webkit-scrollbar-track]:bg-slate-800 [&::-webkit-scrollbar]:w-2"
        >
          <DialogHeader>
            <DialogTitle className="font-bold">
              {isEditMode ? "Edit Credential" : (heading ?? "Add Credential")}
            </DialogTitle>
          </DialogHeader>
          {isEditMode && editingGroups.values && (
            <Alert variant="warning">
              <ExclamationTriangleIcon className="size-4" />
              <AlertDescription>
                For security, saved values are never retrieved. Leave the
                password blank to keep the saved one; every other field,
                including 2FA settings, must be re-entered.
              </AlertDescription>
            </Alert>
          )}
          {credentialContent}
          {isEditMode && (
            <div className="space-y-1">
              <label className="flex cursor-pointer items-center gap-2 text-sm">
                <Checkbox
                  checked={runSequentially}
                  onCheckedChange={(checked) =>
                    setRunSequentially(checked === true)
                  }
                  disabled={
                    activeMutation.isPending ||
                    renameCredentialMutation.isPending
                  }
                />
                <span>Run workflows sequentially for this credential</span>
              </label>
              <p className="ml-6 text-xs text-muted-foreground">
                Serializes new workflow runs that share this credential so at
                most one runs at a time. Runs created before this is enabled are
                not serialized, and scheduled or sync-triggered runs are not yet
                supported and fail closed.
              </p>
            </div>
          )}
          {/* The browser-memory IP checkbox only replaces this for PASSWORD
            credentials; card/secret keep the proxy-pin UI under the flag. */}
          {(!browserMemoryEnabled || type !== CredentialModalTypes.PASSWORD) &&
            proxyPinContent}

          <DialogFooter>
            <div className="flex w-full items-center justify-end gap-2">
              {showTestButton &&
                (isTestInProgress ? (
                  <Button variant="destructive" onClick={cancelTest}>
                    Cancel Test
                  </Button>
                ) : (
                  <Button
                    variant="secondary"
                    onClick={handleTest}
                    disabled={!canTest}
                  >
                    {isTestComplete ? "Retest" : "Test"}
                  </Button>
                ))}
              <Button
                onClick={handleSave}
                disabled={saveDisabled}
                data-tour="credential-save"
              >
                {activeMutation.isPending ||
                renameCredentialMutation.isPending ? (
                  <ReloadIcon className="mr-2 size-4 animate-spin" />
                ) : null}
                {isEditMode ? "Update" : "Save"}
              </Button>
            </div>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <Dialog
        open={removalConfirmationMessage !== null}
        onOpenChange={(open) => {
          if (!open) {
            setRemovalConfirmationMessage(null);
          }
        }}
      >
        <DialogContent
          aria-describedby={undefined}
          onCloseAutoFocus={(e) => e.preventDefault()}
        >
          <DialogHeader>
            <DialogTitle>Remove two-factor authentication?</DialogTitle>
          </DialogHeader>
          {removalConfirmationMessage ? (
            <div className="text-sm text-slate-400">
              {removalConfirmationMessage}
            </div>
          ) : null}
          <DialogFooter>
            <DialogClose asChild>
              <Button variant="secondary">Cancel</Button>
            </DialogClose>
            <Button
              variant="destructive"
              onClick={() => {
                setRemovalConfirmationMessage(null);
                removalConfirmedRef.current = true;
                handleSave();
              }}
            >
              Remove
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

export { CredentialsModal };
