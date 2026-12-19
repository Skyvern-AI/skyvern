import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import {
  PhoneList,
  PhoneCard,
  PhoneCardIcon,
} from "@/components/phone/PhoneList";
import {
  HeartIcon,
  GlobeIcon,
  FileTextIcon,
  BackpackIcon,
  CardStackIcon,
  PersonIcon,
  CubeIcon,
  EnvelopeClosedIcon,
  ReaderIcon,
  MagnifyingGlassIcon,
  ChevronRightIcon,
} from "@radix-ui/react-icons";
import { Link } from "react-router-dom";
import { usePageSlots } from "@/store/PageSlots";
import { useSeoRecipeAccess } from "./useSeoRecipeAccess";

const recipes = [
  {
    title: "Healthcare",
    icon: HeartIcon,
    description: "Automate work with healthcare websites.",
    to: "/recipes/healthcare",
  },
  {
    title: "Government",
    icon: GlobeIcon,
    description: "Navigate and complete tasks across government websites.",
    to: "/recipes/government",
  },
  {
    title: "Invoices",
    icon: FileTextIcon,
    description: "Collect and download invoices with agents.",
    to: "/recipes/invoices",
  },
  {
    title: "Insurance",
    icon: BackpackIcon,
    description: "Automate work with insurance websites.",
    to: "/recipes/insurance",
  },
  {
    title: "Purchasing",
    icon: CardStackIcon,
    description: "Make payments and complete purchasing workflows on the web.",
    to: "/recipes/purchasing",
  },
  {
    title: "CRM",
    icon: PersonIcon,
    description: "Navigate and update records across CRM systems.",
    to: "/recipes/crm",
  },
  {
    title: "Logistics",
    icon: CubeIcon,
    description: "Automate work with logistics websites.",
    to: "/recipes/logistics",
  },
  {
    title: "Contact Forms",
    icon: EnvelopeClosedIcon,
    description: "Submit contact forms across websites.",
    to: "/recipes/contact-forms",
  },
  {
    title: "Job Apps",
    icon: ReaderIcon,
    description: "Automate job applications with agents.",
    to: "/recipes/job-apps",
  },
  {
    title: "SEO",
    icon: MagnifyingGlassIcon,
    description: "Submit your product to web directories.",
    to: "/recipes/seo",
  },
];

function RecipesPage() {
  const seoAccess = useSeoRecipeAccess();
  const isPhone = useIsBelowMd();
  const { recipeCards = [] } = usePageSlots();
  const allRecipes: ReadonlyArray<{
    title: string;
    description: string;
    to: string;
    icon?: typeof ReaderIcon;
  }> = [...recipes, ...recipeCards];
  const visibleRecipes = allRecipes.filter(
    (recipe) => recipe.to !== "/recipes/seo" || seoAccess !== "denied",
  );
  return (
    <div className="space-y-8 max-md:space-y-4">
      <div>
        <h1 className="text-3xl font-semibold tracking-normal text-neutral-950 dark:text-neutral-50 max-md:text-2xl max-md:leading-[2.75rem]">
          Recipes
        </h1>
        <p className="mt-2 max-w-2xl text-sm leading-6 text-neutral-600 dark:text-neutral-400 max-md:mt-1 max-md:leading-5 max-md:text-muted-foreground dark:max-md:text-muted-foreground">
          Browse ready-made agent templates for common web automation workflows.
        </p>
      </div>
      {isPhone ? (
        <PhoneList>
          {visibleRecipes.map((recipe) => {
            const Icon = recipe.icon ?? ReaderIcon;
            return (
              <PhoneCard
                key={recipe.to}
                className="[&_a]:after:z-20"
                title={recipe.title}
                to={recipe.to}
                leading={
                  <PhoneCardIcon>
                    <Icon className="size-[18px]" />
                  </PhoneCardIcon>
                }
                trailing={
                  <ChevronRightIcon
                    aria-hidden
                    className="m-3 size-4 text-muted-foreground"
                  />
                }
              >
                {recipe.description}
              </PhoneCard>
            );
          })}
        </PhoneList>
      ) : (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {visibleRecipes.map((recipe) => (
            <Link
              key={recipe.to}
              to={recipe.to}
              className="group rounded-lg border border-neutral-200 bg-white p-4 transition-colors duration-100 hover:border-neutral-300 hover:bg-neutral-50 dark:border-white/[0.08] dark:bg-neutral-950 dark:hover:border-white/[0.16] dark:hover:bg-white/[0.03]"
            >
              <div className="text-sm font-semibold text-neutral-950 group-hover:text-neutral-900 dark:text-neutral-100 dark:group-hover:text-white">
                {recipe.title}
              </div>
              <div className="mt-2 text-sm leading-5 text-neutral-600 dark:text-neutral-400">
                {recipe.description}
              </div>
            </Link>
          ))}
        </div>
      )}
    </div>
  );
}

export { RecipesPage };
