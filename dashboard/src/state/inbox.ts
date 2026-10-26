import { signal } from "@preact/signals";
import { useSetting } from "./settings";

export type InboxView = "for_you" | "mine" | "all" | "saved" | "replies" | "requests";
export const threadListWidth = useSetting<number>("threadListWidth", 32);
export const conversationAudience = useSetting<"all" | "me" | "users">("conversationAudience", "all");
export const conversationLayout = useSetting<'timeline' | 'replies'>('conversationLayout', 'replies');
export const inboxView = signal<InboxView>("mine");
export type InboxFilter = 'all' | 'unread' | 'waiting' | 'answered' | 'saved';
export const inboxFilter = signal<InboxFilter>('all');
export const threadReadThrough = useSetting('threadReadThrough', true);
export const threadPlaces = useSetting<Record<string, number>>('threadPlaces', {});
export const inboxUnreadCount = signal<number | null>(null);
export const savedConversations = useSetting<number[]>("savedConversations", []);
export const savedConversationFocus = useSetting<Record<string, number>>("savedConversationFocus", {});
export function toggleSavedConversation(id: number, messageId?: number) {
  const removing = savedConversations.value.includes(id);
  savedConversations.value = removing ? savedConversations.value.filter(value => value !== id) : [...savedConversations.value, id];
  const focus = { ...savedConversationFocus.value };
  if (removing) delete focus[String(id)];
  else if (messageId != null) focus[String(id)] = messageId;
  savedConversationFocus.value = focus;
}

export const inboxQuery = signal("");
export const inboxStatus = signal<"all" | "open" | "closed">("all");
export const inboxSender = signal("");
export const repliesUnreadOnly = useSetting("repliesUnreadOnly", true);
