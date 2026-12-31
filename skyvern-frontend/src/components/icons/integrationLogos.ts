import { createElement, type ComponentType } from "react";
import {
  ArchiveIcon,
  EnvelopeClosedIcon,
  FileTextIcon,
  Link2Icon,
} from "@radix-ui/react-icons";
import { GoogleSheetsIcon } from "@/components/icons/GoogleSheetsIcon";
import { GmailIcon } from "@/components/icons/GmailIcon";
import { OutlookIcon } from "@/components/icons/OutlookIcon";
import { RobotIcon } from "@/components/icons/RobotIcon";
import { GoogleDocsIcon } from "@/components/icons/GoogleDocsIcon";
import { GoogleDriveIcon } from "@/components/icons/GoogleDriveIcon";
import { GoogleCalendarIcon } from "@/components/icons/GoogleCalendarIcon";
import { NotionIcon } from "@/components/icons/NotionIcon";
import { N8nIcon } from "@/components/icons/N8nIcon";
import { ZapierIcon } from "@/components/icons/ZapierIcon";
import { MakeIcon } from "@/components/icons/MakeIcon";
import { WorkatoIcon } from "@/components/icons/WorkatoIcon";
import { KeyIcon } from "@/components/icons/KeyIcon";
import { MessageIcon } from "@/components/icons/MessageIcon";
import { OnePasswordIcon } from "@/components/icons/OnePasswordIcon";
import { BitwardenIcon } from "@/components/icons/BitwardenIcon";
import { AzureKeyVaultIcon } from "@/components/icons/AzureKeyVaultIcon";
import { OneDriveIcon } from "@/components/icons/OneDriveIcon";
import { PowerBIIcon } from "@/components/icons/PowerBIIcon";

type IntegrationLogo = ComponentType<{ className?: string }>;

const INTEGRATION_LOGOS: Readonly<Record<string, IntegrationLogo>> = {
  google_sheets: GoogleSheetsIcon,
  gmail: GmailIcon,
  outlook: OutlookIcon,
  robot: RobotIcon,
  google_docs: GoogleDocsIcon,
  google_drive: GoogleDriveIcon,
  google_calendar: GoogleCalendarIcon,
  notion: NotionIcon,
  n8n: N8nIcon,
  zapier: ZapierIcon,
  make: MakeIcon,
  workato: WorkatoIcon,
  key: KeyIcon,
  message: MessageIcon,
  envelope: EnvelopeClosedIcon,
  onepassword: OnePasswordIcon,
  bitwarden: BitwardenIcon,
  azure_key_vault: AzureKeyVaultIcon,
  powerbi: PowerBIIcon,
  onedrive: OneDriveIcon,
  webhook: Link2Icon,
  fax: FileTextIcon,
  sftp: ArchiveIcon,
};

const FILE_LOGOS: Record<string, IntegrationLogo> = {};

export function registerIntegrationLogoFiles(
  urls: Readonly<Record<string, string>>,
): void {
  for (const [key, src] of Object.entries(urls)) {
    if (key in INTEGRATION_LOGOS || key in FILE_LOGOS) continue;
    FILE_LOGOS[key] = function FileLogo({ className }: { className?: string }) {
      return createElement("img", { src, alt: "", className });
    };
  }
}

export function integrationLogo(
  key: string | undefined,
): IntegrationLogo | undefined {
  return key ? (INTEGRATION_LOGOS[key] ?? FILE_LOGOS[key]) : undefined;
}
