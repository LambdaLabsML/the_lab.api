export type LabRef = { kind: "message"; id: number; thread?: number } | { kind: "thread"; id: number } | { kind: "idea"; id: number } | { kind: "experiment"; id: string };

export function parseLabRef(value: string): LabRef | null {
  let match = /^msg\/(?:(\d+)\/)?(\d+)$/i.exec(value);
  if (match) return Number(match[2]) > 0 && (!match[1] || Number(match[1]) > 0) ? { kind: "message", id: Number(match[2]), ...(match[1] ? { thread: Number(match[1]) } : {}) } : null;
  match = /^(thread|idea)\/(\d+)$/i.exec(value);
  if (match) return Number(match[2]) > 0 ? { kind: match[1].toLowerCase() as "thread" | "idea", id: Number(match[2]) } : null;
  match = /^exp\/(\d+\.\d+)$/i.exec(value);
  return match ? { kind: "experiment", id: match[1] } : null;
}

export function labRefPath(ref: LabRef): string {
  if (ref.kind === "message") return ref.thread ? `/messages/threads/${ref.thread}/messages/${ref.id}` : `/messages?message=${ref.id}`;
  if (ref.kind === "thread") return `/messages/threads/${ref.id}`;
  if (ref.kind === "idea") return `/overview/ideas/${ref.id}`;
  return `/overview/ideas/${ref.id.split(".")[0]}/experiments/${ref.id}`;
}
