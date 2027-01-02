import {
  forwardRef,
  type ComponentPropsWithoutRef,
  type ElementRef,
} from "react";

import { DrawerContent } from "@/components/ui/drawer";
import { cn } from "@/util/utils";

const PhoneSheetContent = forwardRef<
  ElementRef<typeof DrawerContent>,
  ComponentPropsWithoutRef<typeof DrawerContent>
>(function PhoneSheetContent({ className, children, ...props }, ref) {
  return (
    <DrawerContent
      ref={ref}
      className={cn(
        "inset-x-0 mt-0 rounded-t-2xl border-x-0 border-b-0",
        className,
      )}
      {...props}
    >
      <div
        aria-hidden
        className="mx-auto mt-2.5 h-1 w-9 shrink-0 rounded-full bg-muted-foreground/40"
      />
      {children}
    </DrawerContent>
  );
});

export { PhoneSheetContent };
