"use client";

import { ChevronDown } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";

export type InlineOption<T extends string> = {
  value: T;
  label: string;
  /** One line under the label, so picking does not require knowing the names. */
  description: string;
};

type AgentInlinePickerProps<T extends string> = {
  /**
   * Names the control for assistive tech; the trigger shows only the value.
   *
   * No label here may be a PREFIX of another label on the same screen. Both
   * `getByLabel` in Playwright and `getByLabelText` in Testing Library match
   * on substring by default, so "Agent mode" alongside "Agent model" resolves
   * to two elements and every query against either one fails as ambiguous --
   * which is also what a screen-reader user hears. Hence "Agent edit mode".
   */
  ariaLabel: string;
  value: T;
  options: InlineOption<T>[];
  disabled: boolean;
  onChange: (value: T) => void;
};

/**
 * One compact inline control: the current value as plain muted text, plus a
 * chevron.
 *
 * Deliberately box-less. These sit under the composer where the textarea is
 * already a bordered box and the send button is already a filled one -- a
 * third and fourth bordered control on the same 200px row reads as a toolbar
 * and crowds out the thing the panel is for. Muted until hovered is the same
 * weight claude.ai gives them: present, not competing with the prompt.
 *
 * shadcn's `DropdownMenu` rather than a hand-rolled popover, for two reasons
 * it would cost real work to reproduce: it PORTALS, so a 224px menu is not
 * clipped by a sidebar that can be dragged down to 200px, and
 * `DropdownMenuRadioGroup` gives the checkmark on the active row for free --
 * with the indicator on the RIGHT in this build, which is why the rows below
 * only have to reserve their own left edge.
 *
 * Generic over the value so the model and the mode are the same component:
 * they differ in their option list and in nothing else, and a second copy is
 * where the two would drift apart.
 */
export function AgentInlinePicker<T extends string>({
  ariaLabel,
  value,
  options,
  disabled,
  onChange,
}: AgentInlinePickerProps<T>) {
  const current = options.find((option) => option.value === value);

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          size="xs"
          variant="ghost"
          aria-label={ariaLabel}
          disabled={disabled}
          className="h-auto min-w-0 gap-1 px-1 py-0.5 text-xs font-normal text-muted-foreground hover:bg-transparent hover:text-foreground"
        >
          {/* Truncates rather than wrapping: the row has to survive the
              sidebar's 200px minimum, not just its 260px default. */}
          <span className="truncate">{current?.label ?? value}</span>
          <ChevronDown className="size-3 shrink-0" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="w-56">
        <DropdownMenuRadioGroup
          value={value}
          onValueChange={(next) => onChange(next as T)}
        >
          {options.map((option) => (
            <DropdownMenuRadioItem
              key={option.value}
              value={option.value}
              className="flex-col items-start gap-0"
            >
              <span className="text-xs text-foreground">{option.label}</span>
              <span className="text-[0.65rem] text-muted-foreground">
                {option.description}
              </span>
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
