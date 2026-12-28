import { PHONE_SWITCH_HIT_AREA } from "@/components/phone/phoneStyles";
import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import { RowActionsKebab, type RowActionItem } from "@/components/RowActions";
import {
  PhoneList,
  PhoneCard,
  PhoneCardIcon,
  PhoneListSkeleton,
  PhoneListMessage,
} from "@/components/phone/PhoneList";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from "@/components/ui/dialog";
import { useEffect, useState, type ReactNode } from "react";
import { zodResolver } from "@hookform/resolvers/zod";
import { useForm, Resolver } from "react-hook-form";
import * as z from "zod";
import {
  CheckIcon,
  Cross2Icon,
  CubeIcon,
  EyeClosedIcon,
  EyeOpenIcon,
  Pencil1Icon,
  PlusIcon,
  TrashIcon,
} from "@radix-ui/react-icons";
import { CustomLLM, CustomLLMConfig, CustomLLMProvider } from "@/api/types";
import { useCustomLLMs } from "@/hooks/useCustomLLMs";
import { AdminOnlyTooltip } from "@/components/AdminOnlyTooltip";
import { useHasCapability } from "@/store/PageSlots";
import { Button } from "@/components/ui/button";
import {
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { ModelCombobox } from "@/components/ModelCombobox";
import { useOpenRouterModels } from "@/hooks/useOpenRouterModels";
import {
  ExtraParamRow,
  buildExtraParameters,
  extraParamsToRows,
} from "@/components/customLLMExtraParams";

const switchItemClassName =
  "flex items-center gap-2 space-y-0 max-md:relative max-md:min-h-11 max-md:flex-row-reverse max-md:justify-between max-md:[&_label]:after:absolute max-md:[&_label]:after:inset-y-0 max-md:[&_label]:after:left-0 max-md:[&_label]:after:right-10";

const providerLabels: Record<CustomLLMProvider, string> = {
  openai_compatible: "OpenAI compatible",
  ollama: "Ollama",
  openrouter: "OpenRouter",
  gemini: "Gemini",
};

const optionalString = z.preprocess(
  (value) => (typeof value === "string" ? value.trim() || null : value),
  z.string().nullable().optional(),
);

const optionalNumber = (schema: z.ZodNumber) =>
  z.preprocess((value) => {
    if (value === "" || value === null || value === undefined) {
      return null;
    }
    return Number(value);
  }, schema.nullable().optional());

const configSchema = z
  .object({
    display_name: z.string().trim().min(1, "Name is required"),
    provider: z.enum(["openai_compatible", "ollama", "openrouter", "gemini"]),
    model_name: z.string().trim().min(1, "Model ID is required"),
    api_base: optionalString,
    api_key: optionalString,
    api_version: optionalString,
    supports_vision: z.boolean(),
    add_assistant_prefix: z.boolean(),
    max_completion_tokens: optionalNumber(
      z
        .number()
        .int("Max tokens must be a whole number")
        .min(1, "Max tokens must be at least 1")
        .max(1_000_000, "Max tokens must be 1,000,000 or less"),
    ),
    temperature: optionalNumber(
      z
        .number()
        .min(0, "Temperature must be at least 0")
        .max(2, "Temperature must be 2 or less"),
    ),
    reasoning_effort: optionalString,
  })
  .superRefine((value, ctx) => {
    if (value.provider === "openai_compatible" && !value.api_base) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["api_base"],
        message: "API base is required",
      });
    }
    if (
      (value.provider === "openrouter" || value.provider === "gemini") &&
      !value.api_key
    ) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["api_key"],
        message: "API key is required",
      });
    }
  });

const formSchema = z.object({ config: configSchema });

type FormData = z.infer<typeof formSchema>;

const providerDefaults: Record<CustomLLMProvider, Partial<CustomLLMConfig>> = {
  openai_compatible: {
    api_base: "",
    api_key: "",
    api_version: "",
    supports_vision: true,
    add_assistant_prefix: false,
  },
  ollama: {
    api_base: "http://localhost:11434",
    api_key: "",
    api_version: "",
    supports_vision: false,
    add_assistant_prefix: false,
  },
  openrouter: {
    api_base: "https://openrouter.ai/api/v1",
    api_key: "",
    api_version: "",
    supports_vision: true,
    add_assistant_prefix: false,
  },
  gemini: {
    api_base: "",
    api_key: "",
    api_version: "",
    supports_vision: true,
    add_assistant_prefix: false,
  },
};

function emptyFormValues(provider: CustomLLMProvider = "openai_compatible") {
  return {
    config: {
      display_name: "",
      provider,
      model_name: "",
      api_base: providerDefaults[provider].api_base ?? "",
      api_key: providerDefaults[provider].api_key ?? "",
      api_version: providerDefaults[provider].api_version ?? "",
      supports_vision: providerDefaults[provider].supports_vision ?? true,
      add_assistant_prefix:
        providerDefaults[provider].add_assistant_prefix ?? false,
      max_completion_tokens: null,
      temperature: null,
      reasoning_effort: "",
    },
  };
}

function valuesForCustomLLM(customLLM: CustomLLM): FormData {
  return {
    config: {
      ...customLLM.config,
      api_base: customLLM.config.api_base ?? "",
      api_key: customLLM.config.api_key ?? "",
      api_version: customLLM.config.api_version ?? "",
      max_completion_tokens: customLLM.config.max_completion_tokens ?? null,
      temperature: customLLM.config.temperature ?? null,
      reasoning_effort: customLLM.config.reasoning_effort ?? "",
    },
  };
}

function requestFromValues(
  values: FormData,
  extraParameters: Record<string, unknown>,
): { config: CustomLLMConfig } {
  return {
    config: {
      ...values.config,
      api_base: values.config.api_base || null,
      api_key: values.config.api_key || null,
      api_version: values.config.api_version || null,
      max_completion_tokens: values.config.max_completion_tokens || null,
      temperature:
        values.config.temperature === undefined
          ? null
          : values.config.temperature,
      reasoning_effort: values.config.reasoning_effort || null,
      extra_parameters: extraParameters,
    },
  };
}

export function CustomLLMConfigForm({
  renderPhoneSection,
}: {
  renderPhoneSection?: (action: ReactNode, content: ReactNode) => ReactNode;
}) {
  const isPhone = useIsBelowMd();
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState<CustomLLM | null>(null);
  const [showApiKey, setShowApiKey] = useState(false);
  const [extraParams, setExtraParams] = useState<ExtraParamRow[]>([]);
  const [extraParamsError, setExtraParamsError] = useState<string | null>(null);
  const {
    customLLMs,
    isLoading,
    isError,
    createCustomLLM,
    updateCustomLLM,
    deleteCustomLLM,
    isCreating,
    isUpdating,
    isDeleting,
  } = useCustomLLMs();
  const canCreate = useHasCapability("custom_model.create");
  const canUpdate = useHasCapability("custom_model.update");
  const canDelete = useHasCapability("custom_model.delete");

  const form = useForm<FormData>({
    resolver: zodResolver(formSchema) as Resolver<FormData>,
    defaultValues: emptyFormValues(),
  });
  const provider = form.watch("config.provider");
  const apiKeyOptional =
    provider === "ollama" || provider === "openai_compatible";
  const openRouterModels = useOpenRouterModels({
    enabled: provider === "openrouter",
  });
  const isMutating = isCreating || isUpdating || isDeleting;
  const formControlsDisabled =
    isLoading || isMutating || !(editing ? canUpdate : canCreate);

  useEffect(() => {
    if (!editing) {
      return;
    }
    form.reset(valuesForCustomLLM(editing));
    setExtraParams(extraParamsToRows(editing.config.extra_parameters));
    setExtraParamsError(null);
  }, [editing, form]);

  const resetForm = () => {
    setCreating(false);
    setEditing(null);
    setShowApiKey(false);
    setExtraParams([]);
    setExtraParamsError(null);
    form.reset(emptyFormValues());
  };

  const addExtraParam = () =>
    setExtraParams((rows) => [...rows, { key: "", value: "" }]);

  const updateExtraParam = (
    index: number,
    field: keyof ExtraParamRow,
    value: string,
  ) =>
    setExtraParams((rows) =>
      rows.map((row, i) => (i === index ? { ...row, [field]: value } : row)),
    );

  const removeExtraParam = (index: number) =>
    setExtraParams((rows) => rows.filter((_, i) => i !== index));

  const onSubmit = (values: FormData) => {
    if (editing ? !canUpdate : !canCreate) {
      return;
    }
    const { params, error } = buildExtraParameters(extraParams);
    if (error) {
      setExtraParamsError(error);
      return;
    }
    setExtraParamsError(null);
    const request = requestFromValues(values, params);
    if (editing) {
      updateCustomLLM({ id: editing.id, request }, { onSuccess: resetForm });
      return;
    }
    createCustomLLM(request, { onSuccess: resetForm });
  };

  const onProviderChange = (nextProvider: CustomLLMProvider) => {
    form.setValue("config.provider", nextProvider);
    form.setValue(
      "config.api_base",
      providerDefaults[nextProvider].api_base ?? "",
    );
    form.setValue(
      "config.api_key",
      providerDefaults[nextProvider].api_key ?? "",
    );
    form.setValue(
      "config.api_version",
      providerDefaults[nextProvider].api_version ?? "",
    );
    form.setValue(
      "config.supports_vision",
      providerDefaults[nextProvider].supports_vision ?? true,
    );
    form.setValue(
      "config.add_assistant_prefix",
      providerDefaults[nextProvider].add_assistant_prefix ?? false,
    );
  };

  const modelForm = (
    <Form {...form}>
      <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-5">
        <div className="grid gap-4 md:grid-cols-2">
          <FormField
            control={form.control}
            name="config.display_name"
            render={({ field }) => (
              <FormItem>
                <FormLabel>Name</FormLabel>
                <FormControl>
                  <Input
                    {...field}
                    placeholder="Local Llama"
                    disabled={formControlsDisabled}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="config.provider"
            render={({ field }) => (
              <FormItem>
                <FormLabel>Provider</FormLabel>
                <Select
                  value={field.value}
                  onValueChange={(value) =>
                    onProviderChange(value as CustomLLMProvider)
                  }
                  disabled={formControlsDisabled}
                >
                  <FormControl>
                    <SelectTrigger>
                      <SelectValue placeholder="Provider" />
                    </SelectTrigger>
                  </FormControl>
                  <SelectContent>
                    {Object.entries(providerLabels).map(([value, label]) => (
                      <SelectItem key={value} value={value}>
                        {label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <FormMessage />
              </FormItem>
            )}
          />
        </div>

        <FormField
          control={form.control}
          name="config.model_name"
          render={({ field }) => (
            <FormItem>
              <FormLabel>Model ID</FormLabel>
              <FormControl>
                {provider === "openrouter" ? (
                  <ModelCombobox
                    value={field.value}
                    options={openRouterModels.models}
                    loading={openRouterModels.isLoading}
                    allowCustom
                    onChange={field.onChange}
                    aria-label="Model ID"
                    disabled={formControlsDisabled}
                  />
                ) : (
                  <Input
                    {...field}
                    placeholder={
                      provider === "ollama"
                        ? "llama3.1"
                        : provider === "gemini"
                          ? "gemini-3-flash-preview"
                          : "mistral"
                    }
                    disabled={formControlsDisabled}
                  />
                )}
              </FormControl>
              {provider === "openrouter" ? null : (
                <FormDescription>
                  {provider === "ollama"
                    ? "Use the Ollama model name. Prefixes like ollama_chat/ are accepted."
                    : "Use the provider model identifier without the LiteLLM prefix."}
                </FormDescription>
              )}
              <FormMessage />
            </FormItem>
          )}
        />

        <div className="grid gap-4 md:grid-cols-2">
          <FormField
            control={form.control}
            name="config.api_base"
            render={({ field }) => (
              <FormItem>
                <FormLabel>API Base</FormLabel>
                <FormControl>
                  <Input
                    {...field}
                    value={field.value ?? ""}
                    placeholder="https://api.example.com/v1"
                    disabled={formControlsDisabled}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="config.api_key"
            render={({ field }) => (
              <FormItem>
                <FormLabel>
                  API Key{apiKeyOptional ? " (optional)" : ""}
                </FormLabel>
                <div className="relative">
                  <FormControl>
                    <Input
                      {...field}
                      value={field.value ?? ""}
                      type={showApiKey ? "text" : "password"}
                      placeholder={apiKeyOptional ? "optional" : "sk-..."}
                      disabled={formControlsDisabled}
                    />
                  </FormControl>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    aria-label={showApiKey ? "Hide API key" : "Show API key"}
                    className="absolute right-0 top-0 h-full px-3 py-2 hover:bg-transparent"
                    onClick={() => setShowApiKey((value) => !value)}
                    disabled={formControlsDisabled}
                  >
                    {showApiKey ? (
                      <EyeClosedIcon className="h-4 w-4" />
                    ) : (
                      <EyeOpenIcon className="h-4 w-4" />
                    )}
                  </Button>
                </div>
                {provider === "openai_compatible" && (
                  <FormDescription>
                    Leave blank if your endpoint does not require an API key.
                  </FormDescription>
                )}
                <FormMessage />
              </FormItem>
            )}
          />
        </div>

        <div className="grid gap-4 md:grid-cols-3">
          {provider === "openai_compatible" && (
            <FormField
              control={form.control}
              name="config.api_version"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>API Version</FormLabel>
                  <FormControl>
                    <Input
                      {...field}
                      value={field.value ?? ""}
                      placeholder="optional"
                      disabled={formControlsDisabled}
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />
          )}

          <FormField
            control={form.control}
            name="config.max_completion_tokens"
            render={({ field }) => (
              <FormItem>
                <FormLabel>Max Tokens</FormLabel>
                <FormControl>
                  <Input
                    {...field}
                    value={field.value ?? ""}
                    type="number"
                    min={1}
                    placeholder="default"
                    disabled={formControlsDisabled}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="config.temperature"
            render={({ field }) => (
              <FormItem>
                <FormLabel>Temperature</FormLabel>
                <FormControl>
                  <Input
                    {...field}
                    value={field.value ?? ""}
                    type="number"
                    min={0}
                    max={2}
                    step="0.1"
                    placeholder="default"
                    disabled={formControlsDisabled}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="config.reasoning_effort"
            render={({ field }) => (
              <FormItem>
                <FormLabel>Reasoning Effort</FormLabel>
                <FormControl>
                  <Input
                    {...field}
                    value={field.value ?? ""}
                    placeholder="optional"
                    disabled={formControlsDisabled}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
        </div>

        <div className="flex flex-wrap gap-6 max-md:flex-col max-md:gap-1">
          <FormField
            control={form.control}
            name="config.supports_vision"
            render={({ field }) => (
              <FormItem className={switchItemClassName}>
                <FormControl>
                  <Switch
                    className={PHONE_SWITCH_HIT_AREA}
                    checked={field.value}
                    onCheckedChange={field.onChange}
                    disabled={formControlsDisabled}
                  />
                </FormControl>
                <FormLabel className="text-sm font-normal">
                  Supports vision
                </FormLabel>
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="config.add_assistant_prefix"
            render={({ field }) => (
              <FormItem className={switchItemClassName}>
                <FormControl>
                  <Switch
                    className={PHONE_SWITCH_HIT_AREA}
                    checked={field.value}
                    onCheckedChange={field.onChange}
                    disabled={formControlsDisabled}
                  />
                </FormControl>
                <FormLabel className="text-sm font-normal">
                  Assistant prefix
                </FormLabel>
              </FormItem>
            )}
          />
        </div>

        <div className="space-y-3 rounded-md border p-3">
          <div className="space-y-1">
            <div className="text-sm font-medium">Advanced parameters</div>
            <p className="text-xs text-muted-foreground">
              Provider-specific parameters passed through to the model (e.g.{" "}
              <code>service_tier</code>, <code>thinking</code>,{" "}
              <code>extra_headers</code>). Values are parsed as JSON when
              possible, otherwise sent as text.
            </p>
          </div>
          {extraParams.length > 0 && (
            <div className="space-y-2">
              {extraParams.map((row, index) => (
                <div
                  key={index}
                  className="flex flex-col gap-2 md:flex-row md:items-start"
                >
                  <Input
                    value={row.key}
                    placeholder="Parameter name"
                    className="md:w-1/3"
                    disabled={formControlsDisabled}
                    onChange={(event) =>
                      updateExtraParam(index, "key", event.target.value)
                    }
                  />
                  <Input
                    value={row.value}
                    placeholder='Value (e.g. flex or {"type":"enabled"})'
                    className="md:flex-1"
                    disabled={formControlsDisabled}
                    onChange={(event) =>
                      updateExtraParam(index, "value", event.target.value)
                    }
                  />
                  <Button
                    type="button"
                    variant="outline"
                    size="icon"
                    aria-label="Remove parameter"
                    disabled={formControlsDisabled}
                    onClick={() => removeExtraParam(index)}
                  >
                    <TrashIcon className="h-4 w-4" />
                  </Button>
                </div>
              ))}
            </div>
          )}
          {extraParamsError && (
            <p className="text-sm text-destructive">{extraParamsError}</p>
          )}
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={formControlsDisabled}
            onClick={addExtraParam}
          >
            <PlusIcon className="mr-2 h-4 w-4" />
            Add parameter
          </Button>
        </div>

        <div className="flex flex-wrap items-center gap-3 max-md:flex-col max-md:items-stretch max-md:[&_button]:h-11 max-md:[&_button]:w-full">
          <AdminOnlyTooltip allowed={editing ? canUpdate : canCreate}>
            <Button type="submit" disabled={formControlsDisabled}>
              {editing ? (
                <CheckIcon className="mr-2 h-4 w-4" />
              ) : (
                <PlusIcon className="mr-2 h-4 w-4" />
              )}
              {editing
                ? isUpdating
                  ? "Saving..."
                  : "Save Custom LLM"
                : isCreating
                  ? "Adding..."
                  : "Add Custom LLM"}
            </Button>
          </AdminOnlyTooltip>
          {editing && (
            <Button
              type="button"
              variant="outline"
              disabled={isLoading || isMutating}
              onClick={resetForm}
            >
              <Cross2Icon className="mr-2 h-4 w-4" />
              Cancel
            </Button>
          )}
        </div>
      </form>
    </Form>
  );
  if (isPhone) {
    const addModel = canCreate && (
      <Button className="h-11 gap-2" onClick={() => setCreating(true)}>
        <PlusIcon />
        Add model
      </Button>
    );
    const content = (
      <div className="space-y-3">
        {isLoading ? (
          <PhoneListSkeleton rows={2} />
        ) : isError ? (
          <PhoneListMessage>Could not load custom models.</PhoneListMessage>
        ) : !customLLMs.length ? (
          <PhoneListMessage>No custom models yet.</PhoneListMessage>
        ) : (
          <PhoneList>
            {customLLMs.map((model) => {
              const actions: RowActionItem[] = [];
              if (canUpdate) {
                actions.push({
                  kind: "item",
                  label: "Edit model",
                  icon: <Pencil1Icon className="mr-2.5" />,
                  disabled: isMutating,
                  onSelect: () => setEditing(model),
                });
              }
              if (canDelete) {
                actions.push({
                  kind: "item",
                  label: "Delete model",
                  icon: <TrashIcon className="mr-2.5" />,
                  destructive: true,
                  disabled: isMutating,
                  onSelect: () => deleteCustomLLM(model),
                });
              }
              return (
                <PhoneCard
                  key={model.id}
                  title={model.config.display_name}
                  leading={
                    <PhoneCardIcon>
                      <CubeIcon className="size-[18px]" />
                    </PhoneCardIcon>
                  }
                  trailing={
                    actions.length > 0 && (
                      <RowActionsKebab
                        ariaLabel={`Actions for ${model.config.display_name}`}
                        items={actions}
                      />
                    )
                  }
                >
                  <span className="[overflow-wrap:anywhere]">
                    {providerLabels[model.config.provider]} ·{" "}
                    {model.config.model_name}
                  </span>
                </PhoneCard>
              );
            })}
          </PhoneList>
        )}
        <Dialog
          open={creating || !!editing}
          onOpenChange={(open) => {
            if (!open && !isMutating) resetForm();
          }}
        >
          <DialogContent className="[&_.text-xs]:text-[13px] [&_button:not([role=switch])]:min-h-10 [&_input]:h-11">
            <DialogHeader>
              <DialogTitle>{editing ? "Edit model" : "Add model"}</DialogTitle>
              <DialogDescription>
                Configure the model your agents can use.
              </DialogDescription>
            </DialogHeader>
            {modelForm}
          </DialogContent>
        </Dialog>
      </div>
    );
    return renderPhoneSection ? (
      renderPhoneSection(addModel, content)
    ) : (
      <div className="space-y-3">
        {addModel}
        {content}
      </div>
    );
  }
  return (
    <div className="space-y-6">
      {customLLMs.length > 0 && (
        <div className="space-y-2">
          {customLLMs.map((customLLM) => (
            <div
              key={customLLM.id}
              className="flex flex-col gap-3 rounded-md border p-3 md:flex-row md:items-center md:justify-between"
            >
              <div className="min-w-0 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-medium">
                    {customLLM.config.display_name}
                  </span>
                  <span className="rounded border px-2 py-0.5 text-xs text-muted-foreground">
                    {providerLabels[customLLM.config.provider]}
                  </span>
                </div>
                <div className="break-all text-xs text-muted-foreground">
                  {customLLM.config.model_name}
                </div>
              </div>
              <div className="flex items-center gap-2">
                <AdminOnlyTooltip allowed={canUpdate}>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={isMutating || !canUpdate}
                    onClick={() => setEditing(customLLM)}
                  >
                    <Pencil1Icon className="mr-2 h-4 w-4" />
                    Edit
                  </Button>
                </AdminOnlyTooltip>
                <AdminOnlyTooltip allowed={canDelete}>
                  <Button
                    type="button"
                    size="sm"
                    variant="destructive"
                    disabled={isMutating || !canDelete}
                    onClick={() => {
                      if (canDelete) deleteCustomLLM(customLLM);
                    }}
                  >
                    <TrashIcon className="mr-2 h-4 w-4" />
                    Delete
                  </Button>
                </AdminOnlyTooltip>
              </div>
            </div>
          ))}
        </div>
      )}

      {modelForm}
    </div>
  );
}
