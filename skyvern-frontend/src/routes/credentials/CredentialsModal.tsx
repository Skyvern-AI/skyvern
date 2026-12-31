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
import { CredentialFolderSelector } from "./CredentialFolderSelector";
import {
  MailboxReconnectButton,
  MailboxReconnectDescription,
  MailboxReconnectTitle,
} from "./MailboxReconnect";
import { closeLoginTestToast } from "./loginTestToast";
import type { CredentialFolder } from "./types/credentialFolderTypes";
import { useState, useEffect, useCallback, useRef } from "react";
import { Button } from "@/components/ui/button";
import {
  CreditCardCredentialContent,
  type CreditCardCredentialValues,
} from "./CreditCardCredentialContent";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  type AccountToReconnect,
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
  CaretSortIcon,
  CheckCircledIcon,
  CrossCircledIcon,
  ExternalLinkIcon,
  ReloadIcon,
} from "@radix-ui/react-icons";
import { useCredentialsQuery } from "@/routes/workflows/hooks/useCredentialsQuery";
import {
  CredentialWindow,
  MenuField,
  MenuOption,
  RoundButton,
  Setting,
} from "./credentialWindow/CredentialWindow";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { useBrowserProfileQuery } from "@/routes/browserProfiles/hooks/useBrowserProfileQuery";
import { useBrowserProfileUsageQuery } from "@/routes/browserProfiles/hooks/useBrowserProfileUsageQuery";
import { credentialAttachWarning } from "@/routes/workflows/components/browserProfileControlModel";
import { useInfiniteBrowserProfilesQuery } from "@/routes/workflows/hooks/useInfiniteBrowserProfilesQuery";
import {
  failureCause,
  formatFailureReason,
} from "@/routes/workflows/workflowRun/failureReasonFormat";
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
  BUILT_IN_METHODS,
  type CredentialAdditionalTwoFactorMethod,
  type CredentialAdditionalTwoFactorState,
  useCredentialAuthenticatorSupport,
} from "./CredentialAuthenticatorSupportContext";

const PASSWORD_CREDENTIAL_INITIAL_VALUES = {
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

function credentialForUpdate(
  credential: CreateCredentialRequest["credential"],
  savedMethod?: PasswordCredential["totp_type"],
) {
  if (
    "totp_type" in credential &&
    credential.totp_type === savedMethod &&
    (savedMethod === "email" || savedMethod === "text")
  ) {
    const withoutSetupKey: Partial<PasswordCredential> = { ...credential };
    delete withoutSetupKey.totp;
    return withoutSetupKey;
  }
  return credential;
}

function createCreditCardCredentialInitialValues(): CreditCardCredentialValues {
  return {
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
    metadata: [],
  };
}

const SECRET_CREDENTIAL_INITIAL_VALUES = {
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

function formatIpSession(value: string, browserMemoryEnabled = false) {
  if (!browserMemoryEnabled) return `${value.slice(0, 3)}...${value.slice(-2)}`;
  return value.length > 10 ? `${value.slice(0, 10)}…` : value;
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
  allowFolderSelection?: boolean;
};

type CreatedLogin = {
  id: string;
  name: string;
  shouldTest: boolean;
  testUrl: string;
  userContext: string;
};

type ProxyPinPayload = {
  proxy_location: ProxyLocation | null;
  proxy_session_id?: string | null;
  rotate_proxy_session_id?: boolean;
};

const EMPTY_SAVE_INTENT = {
  shouldTestAfterSave: false,
  saveBrowserSessionIntent: false,
  testUrl: "",
  userContext: "",
  name: "",
};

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
  allowFolderSelection = false,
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
  const { additionalTwoFactorMethods = [], authenticatorApps } =
    useCredentialAuthenticatorSupport();

  const isEditMode = !!editingCredential;

  // Use controlled props if provided, otherwise fall back to URL-based state
  const isOpen = controlledIsOpen ?? urlIsOpen;
  const setIsOpen = controlledOnOpenChange ?? setUrlIsOpen;
  const type = overrideType ?? urlType;
  const isLogin = type === CredentialModalTypes.PASSWORD;
  const [credentialName, setCredentialName] = useState("");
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
  const [attempted, setAttempted] = useState(false);
  const [noPassword, setNoPassword] = useState(false);
  const [forwardingActionPending, setForwardingActionPending] = useState(false);
  // Inline authenticator setup error returned by the backend when it rejects a
  // decoded QR value or pasted key. Cleared whenever the user edits the key.
  const [authenticatorSaveError, setAuthenticatorSaveError] =
    useState<AuthenticatorSaveError | null>(null);
  const [confirmRemoval, setConfirmRemoval] = useState(false);
  const [targetFolder, setTargetFolder] = useState<CredentialFolder | null>(
    null,
  );
  const [savedInFolder, setSavedInFolder] = useState<
    (CreatedLogin & { folderTitle: string }) | null
  >(null);
  const folderTitle = targetFolder?.title ?? "";

  const handlePasswordCredentialChange = useCallback(
    (next: PasswordCredentialContentValues) => {
      setPasswordCredentialValues((prev) => {
        if (next.totp !== prev.totp || next.totp_type !== prev.totp_type) {
          setAuthenticatorSaveError(null);
          setAttempted(false);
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
  const canPickFolder = allowFolderSelection && isLogin && !isEditMode;
  const isPasskey =
    selectedAdditionalTwoFactorMethod?.requestType === "passkey";
  const requestFolder = canPickFolder && !isPasskey ? targetFolder : null;
  const twoFactorLabel = (method?: string) =>
    [...BUILT_IN_METHODS, ...additionalTwoFactorMethods].find(
      ({ value }) => value === method,
    )?.label ?? "Two Factor Authentication";
  const replacesTwoFactor = passwordCredentialValues.totp_type !== "none";
  const additionalStateChanged =
    selectedAdditionalTwoFactorMethod &&
    Object.entries(
      additionalTwoFactorStates[selectedAdditionalTwoFactorMethod.value] ?? {},
    ).some(
      ([key, value]) =>
        value !== selectedAdditionalTwoFactorMethod.initialState?.[key],
    );
  function hasValueChanges() {
    const saved = editingCredential?.credential;
    if (!saved) return false;
    if (isCreditCardCredential(saved)) {
      const { cardBrand, metadata, ...fields } = creditCardCredentialValues;
      return (
        cardBrand !== saved.brand ||
        Object.values(fields).some(Boolean) ||
        metadata.some(({ key, value }) => Boolean(key || value))
      );
    }
    if (isSecretCredential(saved)) {
      return (
        secretCredentialValues.secretValue !== "" ||
        secretCredentialValues.secretLabel !== (saved.secret_label ?? "")
      );
    }
    const login = passwordCredentialValues;
    return (
      login.username !== saved.username ||
      login.totp_type !== saved.totp_type ||
      login.totp_identifier !== (saved.totp_identifier ?? "") ||
      login.password !== "" ||
      login.totp !== "" ||
      noPassword ||
      Boolean(additionalStateChanged)
    );
  }
  const valuesEdited = hasValueChanges();
  const supportsInlineTest =
    selectedAdditionalTwoFactorMethod?.supportsInlineTest !== false;
  const reportCredentialSaveError = useCallback(
    (error: unknown, title = "Error"): string => {
      const authError = getAuthenticatorSaveError(error, authenticatorApps);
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
    [authenticatorApps, passwordCredentialValues.totp_type],
  );

  const browserMemoryEnabled = useFeatureFlag("browser_memory_v1") && isLogin;
  const [browserProfileId, setBrowserProfileId] = useState<string | null>(null);
  const [autoProfileDisabled, setAutoProfileDisabled] = useState(false);
  const [chosenSameIp, setChosenSameIp] = useState<boolean | null>(null);
  // The proxy session is the address itself, so the box follows it and not `pin_saved_session_ip`.
  const sameIp =
    chosenSameIp ??
    (isEditMode ? Boolean(editingCredential.proxy_session_id) : isLogin);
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
  const [extraSites, setExtraSites] = useState<string[]>([]);
  const [userContext, setUserContext] = useState("");
  const [rotateProxyPin, setRotateProxyPin] = useState(false);
  const [testStatus, setTestStatus] = useState<
    "idle" | "testing" | "completed" | "failed" | "profile_failed"
  >("idle");
  const [testFailureReason, setTestFailureReason] = useState<string | null>(
    null,
  );
  const [accountToReconnect, setAccountToReconnect] =
    useState<AccountToReconnect | null>(null);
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
    if (!sameIp) {
      return {
        proxy_location: null,
        proxy_session_id: null,
      };
    }
    return {
      proxy_location: PINNED_RESIDENTIAL_ISP_PROXY_LOCATION,
      ...(rotateProxyPin ? { rotate_proxy_session_id: true } : {}),
    };
  }, [sameIp, rotateProxyPin]);

  const hasProxyPinChanges = useCallback(() => {
    if (!editingCredential) {
      return sameIp;
    }
    const existingPinEnabled = Boolean(editingCredential.proxy_session_id);
    return sameIp !== existingPinEnabled || (sameIp && rotateProxyPin);
  }, [editingCredential, sameIp, rotateProxyPin]);

  // Captures save intent before mutation fires — testAndSave/testUrl may be
  // reset by the time onSuccess runs, so we snapshot them here.
  const saveIntentRef = useRef<{
    shouldTestAfterSave: boolean;
    saveBrowserSessionIntent: boolean;
    testUrl: string;
    userContext: string;
    name: string;
    additionalTwoFactorSaveBeforeUpdate?: boolean;
    additionalTwoFactor?: {
      selectedValue?: string;
      configuredValue?: string;
      states: Record<string, CredentialAdditionalTwoFactorState>;
    };
  }>(EMPTY_SAVE_INTENT);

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
    sameIp,
    rotateProxyPin,
  ]);

  const formInitializedRef = useRef(false);

  // Initialize the form once per modal open — guarded by a ref so a background
  // credentials refetch (e.g. the test-completion poll) can't re-run this and
  // wipe typed values or in-progress test state.
  useEffect(() => {
    if (!isOpen) {
      formInitializedRef.current = false;
      setChosenSameIp(null);
      return;
    }

    if (formInitializedRef.current) {
      return;
    }

    if (isEditMode) {
      formInitializedRef.current = true;
      reset();
      setCredentialName(editingCredential.name);
      const cred = editingCredential.credential;
      if (editingCredential.tested_url) {
        setTestUrl(editingCredential.tested_url);
      }
      setExtraSites(editingCredential.extra_site_urls ?? []);
      if (savedBrowserSessionIntent) {
        setTestAndSave(true);
      }
      setBrowserProfileId(editingCredential.browser_profile_id ?? null);
      setAutoProfileDisabled(editingCredential.auto_profile_disabled ?? false);
      setRunSequentially(editingCredential.run_sequentially ?? false);
      if (editingCredential.user_context) {
        setUserContext(editingCredential.user_context);
      }
      setRotateProxyPin(false);
      if (isPasswordCredential(cred)) {
        setPasswordCredentialValues({
          username: cred.username,
          password: "",
          totp: "",
          totp_type:
            cred.totp_type === "none"
              ? (defaultTotpType ?? "none")
              : cred.totp_type,
          totp_identifier: cred.totp_identifier ?? "",
        });
      } else if (isCreditCardCredential(cred)) {
        setCreditCardCredentialValues({
          ...createCreditCardCredentialInitialValues(),
          cardBrand: cred.brand,
        });
      } else if (isSecretCredential(cred)) {
        setSecretCredentialValues({
          secretLabel: cred.secret_label ?? "",
          secretValue: "",
        });
      }
      return;
    }

    formInitializedRef.current = true;
    if (isLogin) {
      if (defaultTotpType)
        setPasswordCredentialValues((previous) => ({
          ...previous,
          totp_type: defaultTotpType,
        }));
      if (defaultTestUrl) setTestUrl(defaultTestUrl);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- ref-guarded one-time init; reset and the setters are intentionally omitted so a background refetch can't re-run it
  }, [
    isOpen,
    isLogin,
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
    setCredentialName("");
    setNoPassword(false);
    setAuthenticatorSaveError(null);
    setConfirmRemoval(false);
    setTargetFolder(null);
    setSavedInFolder(null);
    setBrowserProfileId(null);
    setAutoProfileDisabled(false);
    setChosenSameIp(null);
    setRunSequentially(false);
    setTestAndSave(false);
    setTestUrl("");
    setExtraSites([]);
    setAttempted(false);
    setTestStatus("idle");
    setTestFailureReason(null);
    setAccountToReconnect(null);
    setTestCredentialId(null);
    setTestWorkflowRunId(null);
    testCredentialIdRef.current = null;
    testWorkflowRunIdRef.current = null;
    pollStartTimeRef.current = null;
    pollErrorCountRef.current = 0;
    pollCancelledRef.current = false;
    setUserContext("");
    setRotateProxyPin(false);
    saveIntentRef.current = EMPTY_SAVE_INTENT;
    if (pollIntervalRef.current) {
      clearTimeout(pollIntervalRef.current);
      pollIntervalRef.current = null;
    }
  }

  const pollTestStatus = useCallback(
    async (
      credentialId: string,
      workflowRunId: string,
      lastAccount?: AccountToReconnect | null,
    ) => {
      // Bail out if test was canceled/closed while this request was in-flight
      if (pollCancelledRef.current) return;

      // Check if we've exceeded the maximum polling duration
      if (
        pollStartTimeRef.current &&
        Date.now() - pollStartTimeRef.current > MAX_POLL_DURATION_MS
      ) {
        pollIntervalRef.current = null;
        setTestStatus("failed");
        if (lastAccount) {
          setAccountToReconnect(lastAccount);
        } else {
          setTestFailureReason(
            "The test timed out after 10 minutes. The login may be taking too long or requires manual interaction.",
          );
          toast({
            title: "Credential test timed out",
            description:
              "The test did not complete within 10 minutes. Please try again.",
            variant: "destructive",
          });
        }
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
          if (data.account_to_reconnect) {
            setAccountToReconnect(data.account_to_reconnect);
            return;
          }
          const reason =
            data.failure_reason ?? "The login test did not succeed";
          setTestFailureReason(failureCause(reason));
          const failedHost =
            (data.tested_url ? getHostname(data.tested_url) : null) ??
            (testUrl ? getHostname(testUrl) : null) ??
            testUrl;
          toast({
            title: failedHost
              ? `Unable to save browser session for ${failedHost}`
              : "Unable to save browser session",
            description: formatFailureReason(reason).headline,
            variant: "destructive",
          });
          return;
        }
        // Still running — schedule next poll
        pollIntervalRef.current = setTimeout(() => {
          pollTestStatus(
            credentialId,
            workflowRunId,
            data.account_to_reconnect,
          );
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
          pollTestStatus(credentialId, workflowRunId, lastAccount);
        }, 3000);
      }
    },
    [credentialGetter, queryClient, testUrl],
  );

  const startTest = useCallback(async () => {
    closeLoginTestToast();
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

  const finishCreate = ({
    id,
    name,
    shouldTest,
    testUrl,
    userContext,
  }: CreatedLogin) => {
    onCredentialCreated?.(id, name);
    reset();
    setIsOpen(false);

    if (shouldTest && onStartBackgroundTest) {
      onStartBackgroundTest(id, testUrl, userContext || undefined);
      toast({
        title: "Credential saved",
        description:
          "Testing browser profile in the background. You'll be notified when it's ready.",
        variant: "success",
      });
    } else if (shouldTest) {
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
  };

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
    onSuccess: async (data, request) => {
      if (request.folder_id && data.folder_id !== request.folder_id) {
        const removed = await cleanupTestCredential(data.credential_id).then(
          () => true,
          () => false,
        );
        queryClient.invalidateQueries({ queryKey: ["credentials"] });
        toast({
          title: `Login not saved in “${folderTitle}”`,
          description: removed
            ? "Pick another folder, or add it again."
            : `“${data.name}” was saved outside that folder and could not be removed. You can find it on the Credentials page.`,
          variant: "destructive",
        });
        return;
      }
      if (request.folder_id && testCredentialIdRef.current) {
        cleanupTestCredential(testCredentialIdRef.current).catch(() => {});
      }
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
      const login: CreatedLogin = {
        id: data.credential_id,
        name: data.name,
        shouldTest: shouldTestAfterSave,
        testUrl: capturedTestUrl,
        userContext: capturedUserContext,
      };
      const closedWhileSaving = saveIntentRef.current === EMPTY_SAVE_INTENT;
      if (request.folder_id && !closedWhileSaving) {
        setSavedInFolder({ ...login, folderTitle });
        return;
      }
      finishCreate(login);
    },
    onError: (error: AxiosError, request) => {
      reportCredentialSaveError(
        error,
        request.folder_id ? `Login not saved in “${folderTitle}”` : undefined,
      );
    },
    onSettled: (_data, _error, request) => {
      if (request.folder_id)
        queryClient.invalidateQueries({ queryKey: ["credential-folders"] });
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
        {
          ...request,
          credential: credentialForUpdate(
            request.credential,
            editingPasswordCredentialData?.totp_type,
          ),
        },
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
        // so gate both on the same condition — flag-off it omits the browser profile.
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
              // profile change made alongside credential values isn't lost.
              // PASSWORD-only, matching the picker UI and the bmPatch guard.
              ...(browserMemoryEnabled
                ? {
                    browser_profile_id: browserProfileId,
                    auto_profile_disabled: autoProfileDisabled,
                  }
                : {}),
            },
          );
        } catch {
          metadataSaved = false;
          toast({
            title: "Partial save",
            description: browserMemoryEnabled
              ? "Credential updated, but the login instructions, sequential settings, and browser profile could not be saved. Please try editing again."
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
  const extraSiteUrls = extraSites.map((url) => url.trim()).filter(Boolean);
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

  const handleSave = (removalConfirmed = false) => {
    setAttempted(true);
    const name =
      credentialName.trim() ||
      (isEditMode
        ? ""
        : generateDefaultCredentialName(
            (credentials ?? []).map(({ name }) => name),
          ));
    if (name === "") {
      toast({
        title: "Error",
        description: "Name is required",
        variant: "destructive",
      });
      return;
    }

    const proxyPinChanged = hasProxyPinChanges();
    const ipPayload =
      !isEditMode || proxyPinChanged
        ? {
            ...getProxyPinPayload(),
            ...(isLogin ? { pin_saved_session_ip: sameIp } : {}),
          }
        : {};

    const bmChanged =
      browserMemoryEnabled &&
      (browserProfileId !== (editingCredential?.browser_profile_id ?? null) ||
        autoProfileDisabled !==
          (editingCredential?.auto_profile_disabled ?? false));
    const bmPatch = browserMemoryEnabled
      ? {
          browser_profile_id: browserProfileId,
          auto_profile_disabled: autoProfileDisabled,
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

    if (isEditMode && editingCredential) {
      const instructions = trimmedOrNull(userContext);
      const instructionsChanged =
        isLogin &&
        !browserMemoryEnabled &&
        instructions !== null &&
        instructions !== trimmedOrNull(editingCredential.user_context ?? "");
      if (
        name === editingCredential.name &&
        !valuesEdited &&
        !proxyPinChanged &&
        !bmChanged &&
        !runSequentiallyChanged &&
        !saveBrowserSessionIntentChanged &&
        !extraSitesChanged &&
        !instructionsChanged &&
        !testUrlChanged
      ) {
        // Nothing was edited — close silently
        reset();
        setIsOpen(false);
        return;
      }
      if (!valuesEdited) {
        renameCredentialMutation.mutate({
          id: editingCredential.credential_id,
          name,
          ...(instructionsChanged ? { user_context: instructions } : {}),
          ...ipPayload,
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
      if (authenticatorKeyError || additionalTwoFactorError) {
        return;
      }
      const savedTotpType = editingPasswordCredentialData?.totp_type;
      if (
        !removalConfirmed &&
        savedTotpType &&
        savedTotpType !== "none" &&
        savedTotpType !== passwordCredentialValues.totp_type
      ) {
        setConfirmRemoval(true);
        return;
      }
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
        !requestFolder &&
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
          ...(browserMemoryEnabled
            ? { auto_profile_disabled: autoProfileDisabled }
            : {}),
          ...ipPayload,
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
      // A folder save removes it in onSuccess, because the server may refuse the folder.
      if (testCredentialId && !requestFolder) {
        const tempCredentialId = testCredentialId;
        cleanupTestCredential(tempCredentialId).catch(() => {
          // Best-effort cleanup
        });
      }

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
            ((isEditMode || requestFolder !== null) &&
              hasCompletedInlineTest)) &&
          testUrl.trim() !== "",
        saveBrowserSessionIntent: supportsInlineTest && testAndSave,
        testUrl: testUrl.trim(),
        userContext: userContext.trim(),
        name,
        additionalTwoFactorSaveBeforeUpdate:
          saveAdditionalTwoFactorBeforeUpdate,
        additionalTwoFactor:
          selectedAdditionalTwoFactorMethod ||
          configuredAdditionalTwoFactorMethod
            ? {
                selectedValue: selectedAdditionalTwoFactorMethod?.value,
                configuredValue: configuredAdditionalTwoFactorMethod?.value,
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
        ...(requestFolder ? { folder_id: requestFolder.folder_id } : {}),
        ...(vaultType === "custom" ? { vault_type: "custom" } : {}),
        ...ipPayload,
        ...(browserMemoryEnabled
          ? {
              browser_profile_id: browserProfileId,
              auto_profile_disabled: autoProfileDisabled,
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
      saveIntentRef.current = { ...EMPTY_SAVE_INTENT, name };
      activeMutation.mutate({
        name,
        credential_type: "credit_card",
        credential: credentialPayload,
        ...(vaultType === "custom" ? { vault_type: "custom" } : {}),
        ...ipPayload,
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

      saveIntentRef.current = { ...EMPTY_SAVE_INTENT, name };
      activeMutation.mutate({
        name,
        credential_type: "secret",
        credential: {
          secret_value: secretValue,
          secret_label: secretLabel === "" ? null : secretLabel,
        },
        ...(vaultType === "custom" ? { vault_type: "custom" } : {}),
        ...ipPayload,
      });
    }
  };

  const isTestInProgress = testStatus === "testing";
  const isTestComplete =
    testStatus === "completed" ||
    testStatus === "failed" ||
    testStatus === "profile_failed";
  const testRunLink = (label: string) =>
    testWorkflowRunId && (
      <a
        href={`/runs/${testWorkflowRunId}/overview`}
        target="_blank"
        rel="noopener noreferrer"
        className="cw-link inline-flex items-center gap-1"
      >
        <ExternalLinkIcon className="size-3" />
        {label}
      </a>
    );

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

  const validateLogin = isLogin && (!isEditMode || valuesEdited);
  const authenticatorKeyError = validateLogin
    ? getAuthenticatorKeyError(passwordCredentialValues)
    : null;
  const additionalTwoFactorError =
    validateLogin && selectedAdditionalTwoFactorMethod
      ? selectedAdditionalTwoFactorMethod.validate(
          additionalTwoFactorStates[selectedAdditionalTwoFactorMethod.value] ??
            selectedAdditionalTwoFactorMethod.initialState ??
            {},
          {
            isEditMode,
            configured:
              configuredAdditionalTwoFactorMethod?.value ===
              selectedAdditionalTwoFactorMethod.value,
          },
        )
      : null;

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

  const profileName =
    profileOptions.find(
      (profile) => profile.browser_profile_id === browserProfileId,
    )?.name ?? "Automatic";
  const saving = activeMutation.isPending || renameCredentialMutation.isPending;
  const settings = (
    <>
      {isLogin &&
        (browserMemoryEnabled ? (
          <>
            <Setting
              label="Stay signed in between runs"
              help="Skyvern keeps the cookies from a sign-in, so later runs can start signed in. When this is off, a linked browser profile stays linked but is not used or updated."
              checked={!autoProfileDisabled}
              onChange={(checked) => setAutoProfileDisabled(!checked)}
              status={
                isEditMode &&
                profileOptions.length > 0 && (
                  <MenuField
                    compact
                    label="Browser profile"
                    value={browserProfileId ?? AUTO_PROFILE_VALUE}
                    selected={`Profile: ${profileName}`}
                    onChange={(value) =>
                      setBrowserProfileId(
                        value === AUTO_PROFILE_VALUE ? null : value,
                      )
                    }
                  >
                    <MenuOption value={AUTO_PROFILE_VALUE} label="Automatic" />
                    {profileOptions.map((profile) => (
                      <MenuOption
                        key={profile.browser_profile_id}
                        value={profile.browser_profile_id}
                        label={profile.name}
                      />
                    ))}
                  </MenuField>
                )
              }
            />
            {isEditMode && browserProfileId && attachAgentCount > 0 && (
              <p className="cw-step">
                ⚠︎ {credentialAttachWarning(attachAgentCount)}
              </p>
            )}
          </>
        ) : (
          <>
            <Setting
              label="Stay signed in between runs"
              help="Skyvern signs in once to check this login and saves the session, so later runs can start signed in."
              checked={testAndSave}
              onChange={setTestAndSave}
              disabled={isTestInProgress || !supportsInlineTest}
            />
            {!supportsInlineTest && (
              <p className="cw-step">
                Inline login testing is not available for this two-factor
                method.
              </p>
            )}

            {isEditMode &&
              !valuesEdited &&
              supportsInlineTest &&
              testAndSave &&
              !editingCredential?.browser_profile_id &&
              testStatus === "idle" && (
                <p className="cw-step">
                  No session is saved yet. Skyvern saves one the next time this
                  login is tested — start a test with the retry button on this
                  credential in the list.
                </p>
              )}

            {supportsInlineTest && testAndSave && (
              <div className="cw-cell cw-instructions">
                <label htmlFor="user-context" className="cw-label">
                  Login instructions (optional)
                </label>
                {/* maxLength is intentionally lower than the backend's 1000-char limit (defense-in-depth) */}
                <textarea
                  id="user-context"
                  value={userContext}
                  onChange={(e) => setUserContext(e.target.value)}
                  placeholder='Describe the login flow, e.g. "Click the SSO button first"'
                  disabled={isTestInProgress}
                  rows={2}
                  maxLength={500}
                />
              </div>
            )}

            {supportsInlineTest && isTestInProgress && (
              <div className="cw-step">
                <div className="flex items-center gap-2">
                  <ReloadIcon className="size-4 animate-spin" />
                  <span>{TEST_STATUS_MESSAGES[testMessageIndex]}</span>
                </div>
                {testRunLink("Watch Skyvern test login live")}
              </div>
            )}
            {supportsInlineTest && testStatus === "completed" && (
              <div className="cw-step flex items-center gap-2">
                <CheckCircledIcon className="size-4" />
                <span>
                  {`Login test passed — saved browser session available for agents using ${getHostname(testUrl) ?? testUrl}`}
                </span>
              </div>
            )}
            {supportsInlineTest &&
              (testStatus === "profile_failed" || testStatus === "failed") &&
              (accountToReconnect ? (
                <div className="cw-step cw-error" role="alert">
                  <div className="flex items-center gap-2">
                    <CrossCircledIcon className="size-4 shrink-0" />
                    <MailboxReconnectTitle account={accountToReconnect} />
                  </div>
                  <p>
                    <MailboxReconnectDescription account={accountToReconnect} />
                  </p>
                  <MailboxReconnectButton
                    account={accountToReconnect}
                    onConnected={() => handleTest()}
                  />
                </div>
              ) : (
                <div className="cw-step cw-error" role="alert">
                  <div className="flex items-center gap-2">
                    <CrossCircledIcon className="size-4" />
                    <span>
                      {testStatus === "profile_failed"
                        ? "Browser profile was not saved"
                        : testUrl
                          ? `Unable to save browser session for ${getHostname(testUrl) ?? testUrl}`
                          : "Unable to save browser session"}
                    </span>
                  </div>
                  {testFailureReason && (
                    <p className="whitespace-pre-line">{testFailureReason}</p>
                  )}
                  {testRunLink("View login test")}
                </div>
              ))}
          </>
        ))}
      <Setting
        label="Keep the same IP address"
        help="This helps you stay signed in on websites that check for network changes."
        checked={sameIp}
        disabled={!browserMemoryEnabled && isTestInProgress}
        onChange={setChosenSameIp}
        status={
          sameIp &&
          editingCredential?.proxy_session_id &&
          (CredentialConsistentIp ? (
            <CredentialConsistentIp
              credentialId={editingCredential.credential_id}
              proxySessionId={editingCredential.proxy_session_id}
              rotationPending={rotateProxyPin}
              disabled={isTestInProgress}
              onRotate={() => setRotateProxyPin(true)}
            />
          ) : (
            <div className="cw-address">
              {rotateProxyPin
                ? "New address after you save"
                : `IP session ${formatIpSession(editingCredential.proxy_session_id, browserMemoryEnabled)}`}
              {!rotateProxyPin && (
                <RoundButton
                  label="Get a new address"
                  disabled={isTestInProgress}
                  onClick={() => setRotateProxyPin(true)}
                >
                  <ReloadIcon />
                </RoundButton>
              )}
            </div>
          ))
        }
      />
      {isEditMode && (
        <Setting
          label="One run at a time"
          checked={runSequentially}
          onChange={setRunSequentially}
          disabled={saving}
          help={
            isLogin
              ? "Other runs with this login wait their turn. Turn this on if a second sign-in ends the first. Runs started inside another agent fail instead of waiting."
              : "Other runs with this credential wait their turn. Runs started inside another agent fail instead of waiting."
          }
        />
      )}
      {hasCustomCredentialService && !isEditMode && (
        <Setting
          label="Store in Custom Credential Service"
          checked={vaultType === "custom"}
          disabled={isTestInProgress}
          onChange={(checked) => setVaultType(checked ? "custom" : "default")}
          help="Store this credential in your external credential service instead of the default Skyvern vault."
        />
      )}
    </>
  );

  const saveDisabled =
    (!isEditMode && !credentialName.trim() && !credentials) ||
    saving ||
    forwardingActionPending ||
    isTestInProgress ||
    (attempted && Boolean(additionalTwoFactorError));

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
          additionalTwoFactorStates={additionalTwoFactorStates}
          onAdditionalTwoFactorStateChange={(methodValue, next) =>
            setAdditionalTwoFactorStates((previous) => ({
              ...previous,
              [methodValue]: next,
            }))
          }
          additionalTwoFactorError={attempted ? additionalTwoFactorError : null}
          valuesEdited={valuesEdited}
          noPassword={noPassword}
          onNoPasswordChange={handleNoPasswordChange}
          extraSites={
            isEditMode && editingCredential.extra_site_urls != null
              ? extraSites
              : undefined
          }
          onExtraSitesChange={setExtraSites}
          connectedVaultSites={connectedVaultSites}
          onForwardingAddressChange={handleForwardingAddressChange}
          onForwardingActionPendingChange={setForwardingActionPending}
          onPasswordEnter={saveDisabled ? undefined : handleSave}
          totpError={attempted ? authenticatorKeyError : null}
          authenticatorSaveError={authenticatorSaveError}
        />
      );
    }
    if (type === CredentialModalTypes.CREDIT_CARD) {
      return (
        <CreditCardCredentialContent
          values={creditCardCredentialValues}
          onChange={setCreditCardCredentialValues}
          editMode={isEditMode}
          valuesEdited={valuesEdited}
        />
      );
    }
    return (
      <SecretCredentialContent
        values={secretCredentialValues}
        onChange={setSecretCredentialValues}
        valuesEdited={valuesEdited}
        editMode={isEditMode}
      />
    );
  })();

  const folderRow =
    canPickFolder &&
    (isPasskey ? (
      <p className="cw-step">
        Passkey logins can’t be saved in a folder.
        {targetFolder &&
          ` This login will be saved without “${targetFolder.title}”.`}
      </p>
    ) : (
      <CredentialFolderSelector
        currentFolderId={targetFolder?.folder_id ?? null}
        onFolderSelect={setTargetFolder}
        trigger={
          <button
            type="button"
            className="cw-cell cw-pick cw-wide"
            disabled={saving}
          >
            <span className="cw-label">Folder</span>
            <span>{targetFolder?.title ?? "No folder"}</span>
            <span className="cw-pick-icon">
              <CaretSortIcon width={18} height={18} />
            </span>
          </button>
        }
      />
    ));

  const handleTest = () => {
    setAttempted(true);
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
    setAccountToReconnect(null);
    setTestCredentialId(null);
    setTestWorkflowRunId(null);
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
    (!isEditMode || valuesEdited);

  // Whether the Test button should be enabled
  const canTest =
    showTestButton &&
    testUrl.trim() !== "" &&
    passwordCredentialValues.username.trim() !== "" &&
    !preservesStoredPassword &&
    !additionalTwoFactorError &&
    !isTestInProgress;

  const handleOpenChange = (open: boolean) => {
    if (!open && savedInFolder) {
      finishCreate(savedInFolder);
      return;
    }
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
  };

  return (
    <>
      <Dialog open={isOpen} onOpenChange={handleOpenChange}>
        <CredentialWindow
          type={type}
          edit={isEditMode}
          heading={heading}
          name={credentialName}
          onNameChange={setCredentialName}
          settings={settings}
          saving={saving}
          saveDisabled={saveDisabled}
          onSave={() => handleSave()}
          confirmation={savedInFolder}
          testButton={
            showTestButton && (
              <button
                type="button"
                className="cw-test"
                onClick={isTestInProgress ? cancelTest : handleTest}
                disabled={!isTestInProgress && !canTest}
              >
                {isTestInProgress
                  ? "Cancel Test"
                  : isTestComplete
                    ? "Retest"
                    : "Test"}
              </button>
            )
          }
        >
          {credentialContent}
          {folderRow}
        </CredentialWindow>
      </Dialog>
      <Dialog open={confirmRemoval} onOpenChange={setConfirmRemoval}>
        <DialogContent
          aria-describedby={undefined}
          onCloseAutoFocus={(e) => e.preventDefault()}
        >
          <DialogHeader>
            <DialogTitle>
              {replacesTwoFactor
                ? `Replace ${twoFactorLabel(editingPasswordCredentialData?.totp_type)} with ${twoFactorLabel(passwordCredentialValues.totp_type)}?`
                : "Remove Two Factor Authentication?"}
            </DialogTitle>
          </DialogHeader>
          <DialogFooter>
            <DialogClose asChild>
              <Button variant="secondary">Cancel</Button>
            </DialogClose>
            <Button
              variant="destructive"
              onClick={() => {
                setConfirmRemoval(false);
                handleSave(true);
              }}
            >
              {replacesTwoFactor ? "Replace" : "Remove"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

export { CredentialsModal };
