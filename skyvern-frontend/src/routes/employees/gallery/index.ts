import type { RoleKind } from "../kindStyles";
import type { LineHeading } from "../types";
import general from "./general.json";
import insurance from "./insurance.json";
import healthcare from "./healthcare.json";
import logistics from "./logistics.json";
import realEstate from "./real_estate.json";
import legal from "./legal.json";
import banking from "./banking.json";
import accounting from "./accounting.json";
import retail from "./retail.json";
import publicSector from "./public_sector.json";
import energy from "./energy.json";
import travel from "./travel.json";
import manufacturing from "./manufacturing.json";
import construction from "./construction.json";

export type EmployeeRole = {
  id: string;
  kind: RoleKind;
  name: string;
  works_in: string;
  card: string[];
  lines: { heading: LineHeading; text: string }[];
};

export const INDUSTRIES = [
  { id: "general", label: "General", roles: general },
  { id: "insurance", label: "Insurance", roles: insurance },
  { id: "healthcare", label: "Healthcare", roles: healthcare },
  { id: "logistics", label: "Logistics", roles: logistics },
  { id: "real_estate", label: "Real estate", roles: realEstate },
  { id: "legal", label: "Legal", roles: legal },
  { id: "banking", label: "Banking", roles: banking },
  { id: "accounting", label: "Accounting", roles: accounting },
  { id: "retail", label: "Retail", roles: retail },
  { id: "public_sector", label: "Cities and counties", roles: publicSector },
  { id: "energy", label: "Energy", roles: energy },
  { id: "travel", label: "Travel", roles: travel },
  { id: "manufacturing", label: "Manufacturing", roles: manufacturing },
  { id: "construction", label: "Construction", roles: construction },
] as { id: string; label: string; roles: EmployeeRole[] }[];

const roles = INDUSTRIES.flatMap((industry) => industry.roles);

export function roleById(id: string | null) {
  return roles.find((role) => role.id === id);
}
