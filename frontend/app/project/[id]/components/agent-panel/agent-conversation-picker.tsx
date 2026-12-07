"use client";

import { History } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { AgentConversation } from "@/app/project/[id]/use-agent-hook";

type AgentConversationPickerProps = {
  /** This project's threads, most recently used first. */
  conversations: AgentConversation[];
  currentId: number | null;
  /** True while a run still holds the slot: moving off it would hide its diff. */
  disabled: boolean;
  onSelect: (conversationId: number) => void;
};

function when(value: string) {
  return new Date(value).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** A thread with no first message yet, which is what an empty title means. */
function label(conversation: AgentConversation) {
  return conversation.title ?? "Untitled chat";
}

/**
 * Reopen a thread and carry on from it.
 *
 * A dropdown rather than a list down the side: at ~260px the transcript is what
 * the panel is for, and recents is something you go looking for once. The order
 * is the server's -- by last use, so the thread you were actually in is first.
 */
export function AgentConversationPicker({
  conversations,
  currentId,
  disabled,
  onSelect,
}: AgentConversationPickerProps) {
  if (conversations.length === 0) {
    return null;
  }

  const current = conversations.find((row) => row.id === currentId);

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          size="xs"
          variant="ghost"
          disabled={disabled}
          className="min-w-0 flex-1 justify-start text-muted-foreground"
        >
          <History className="size-3 shrink-0" />
          <span className="truncate">{current ? label(current) : "Recent chats"}</span>
          <span className="ml-auto shrink-0">{conversations.length}</span>
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="max-h-64 w-64 overflow-y-auto">
        {conversations.map((conversation) => (
          <DropdownMenuItem
            key={conversation.id}
            data-agent-conversation={conversation.id}
            className="flex-col items-start gap-0"
            onSelect={() => onSelect(conversation.id)}
          >
            <span className="w-full truncate text-xs text-foreground">{label(conversation)}</span>
            <span className="text-[0.65rem] text-muted-foreground">
              {when(conversation.updated_at)}
            </span>
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
