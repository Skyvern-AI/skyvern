import theo from "@/assets/employees/theo.jpg";
import ines from "@/assets/employees/ines.jpg";
import omar from "@/assets/employees/omar.jpg";
import june from "@/assets/employees/june.jpg";
import felix from "@/assets/employees/felix.jpg";
import nina from "@/assets/employees/nina.jpg";
import type { Employee } from "./types";

export type Person = { key: string; name: string; image: string };

// None of these people exist. The pictures were made for this app with OpenAI's
// image generation, whose terms assign them to us.
export const PEOPLE: Person[] = [
  { key: "theo", name: "Theo", image: theo },
  { key: "ines", name: "Ines", image: ines },
  { key: "omar", name: "Omar", image: omar },
  { key: "june", name: "June", image: june },
  { key: "felix", name: "Felix", image: felix },
  { key: "nina", name: "Nina", image: nina },
];

function firstAvailable(people: Person[], employees: Employee[]) {
  return people.find(
    (person) =>
      !employees.some((employee) => employee.picture_key === person.key),
  );
}

export function personForNewEmployee(employees: Employee[]): Person {
  return (
    firstAvailable(PEOPLE, employees) ??
    PEOPLE[employees.length % PEOPLE.length]!
  );
}

export function nextPerson(shownKey: string, others: Employee[]): Person {
  const shown = PEOPLE.findIndex((person) => person.key === shownKey);
  const candidates = [
    ...PEOPLE.slice(shown + 1),
    ...PEOPLE.slice(0, Math.max(0, shown)),
  ];
  return firstAvailable(candidates, others) ?? candidates[0]!;
}
