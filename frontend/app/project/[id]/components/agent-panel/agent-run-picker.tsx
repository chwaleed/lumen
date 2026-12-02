"use client";

import { History } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { AgentTask } from "@/app/project/[id]/use-agent-hook";

type AgentRunPickerProps = {
  /** This project's runs, newest first. */
  tasks: AgentTask[];
  currentId: number | undefined;
  onSelect: (taskId: number) => void;
};

function when(value: string) {
  return new Date(value).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/**
 * Reach the runs before this one.
 *
 * A dropdown rather than a list: at ~260px the transcript is what the panel is
 * for, and history is something you go looking for once.
 */
export function AgentRunPicker({ tasks, currentId, onSelect }: AgentRunPickerProps) {
  if (tasks.length < 2) {
    return null;
  }

  const current = tasks.find((task) => task.id === currentId);

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button size="xs" variant="ghost" className="w-full justify-start text-muted-foreground">
          <History className="size-3" />
          <span className="truncate">
            {current ? when(current.created_at) : "Previous runs"}
          </span>
          <span className="ml-auto shrink-0">{tasks.length}</span>
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="max-h-64 w-64 overflow-y-auto">
        {tasks.map((task) => (
          <DropdownMenuItem
            key={task.id}
            data-agent-run={task.id}
            className="flex-col items-start gap-0"
            onSelect={() => onSelect(task.id)}
          >
            <span className="w-full truncate text-xs text-foreground">{task.prompt}</span>
            <span className="text-[0.65rem] text-muted-foreground">
              {when(task.created_at)} · {task.status.replace("_", " ")}
            </span>
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
