import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import { PHONE_FILTER_ROW } from "@/components/phone/phoneStyles";
import { Button } from "@/components/ui/button";
import { cn } from "@/util/utils";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useDebounce } from "use-debounce";

import { BrowserIcon } from "@/components/icons/BrowserIcon";
import { TableSearchInput } from "@/components/TableSearchInput";

import { BrowserProfilesList } from "./BrowserProfilesList";
import { CreateBrowserProfileButton } from "./CreateBrowserProfileButton";
import { useBackgroundBrowserProfileCreate } from "./hooks/useBackgroundBrowserProfileCreate";

const profileFilters = [
  { value: "all", label: "All" },
  { value: "user", label: "User profiles" },
  { value: "managed", label: "Auto-managed" },
] as const;

const subHeaderText =
  "Saved browser state — cookies, logins, and settings — that agents launch a fresh browser from. Cheap to store and reusable in parallel, so one saved login can fan out across many concurrent runs.";

function BrowserProfilesPage() {
  const isPhone = useIsBelowMd();
  const [searchParams, setSearchParams] = useSearchParams();
  const [search, setSearch] = useState("");
  const [debouncedSearch] = useDebounce(search, 250);
  const [profileType, setProfileType] = useState<"all" | "user" | "managed">(
    "all",
  );
  const managed = profileType === "all" ? undefined : profileType === "managed";

  function resetToFirstPage() {
    const params = new URLSearchParams(searchParams);
    params.set("page", "1");
    setSearchParams(params, { replace: true });
  }

  // Mounted for its side effects: rehydrates an in-progress create from
  // sessionStorage so the toast still fires if the user navigates here from
  // the session page mid-create or reloads the tab.
  useBackgroundBrowserProfileCreate();

  return (
    <div className="space-y-6 max-md:relative max-md:space-y-4">
      <div className="space-y-2">
        <div className="flex items-center gap-2 max-md:min-h-11 max-md:pr-28">
          {!isPhone && <BrowserIcon className="size-6" />}
          <h1 className="text-2xl max-md:font-semibold">Browser Profiles</h1>
        </div>
        <p className="text-sm leading-6 text-muted-foreground max-md:leading-5">
          {isPhone
            ? "Reuse logins and settings across agent runs."
            : subHeaderText}
        </p>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-4 gap-y-2 max-md:[&>button]:absolute max-md:[&>button]:right-0 max-md:[&>button]:top-0 max-md:[&>button]:h-11">
        <div className="flex flex-wrap items-center gap-2 max-md:w-full">
          <TableSearchInput
            value={search}
            onChange={(value) => {
              setSearch(value);
              resetToFirstPage();
            }}
            placeholder="Search browser profiles..."
            className="w-48 max-md:w-full lg:w-72"
          />
          {isPhone ? (
            <div
              className={cn("flex gap-2", PHONE_FILTER_ROW)}
              role="group"
              aria-label="Filter browser profiles by type"
            >
              {profileFilters.map(({ value, label }) => (
                <Button
                  key={value}
                  variant={profileType === value ? "secondary" : "outline"}
                  aria-pressed={profileType === value}
                  onClick={() => {
                    setProfileType(value);
                    resetToFirstPage();
                  }}
                >
                  {label}
                </Button>
              ))}
            </div>
          ) : (
            <select
              aria-label="Filter browser profiles by type"
              className="h-9 rounded-md border border-input bg-background px-2 text-sm"
              value={profileType}
              onChange={(e) => {
                setProfileType(e.target.value as "all" | "user" | "managed");
                resetToFirstPage();
              }}
            >
              {profileFilters.map(({ value, label }) => (
                <option value={value} key={value}>
                  {label}
                </option>
              ))}
            </select>
          )}
        </div>
        <CreateBrowserProfileButton label={isPhone ? "Create" : undefined} />
      </div>
      <BrowserProfilesList searchKey={debouncedSearch} managed={managed} />
    </div>
  );
}

export { BrowserProfilesPage };
