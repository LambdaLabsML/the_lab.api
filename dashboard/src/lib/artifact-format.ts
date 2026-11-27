const artifactDateFormatter = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });
const artifactTimeFormatter = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", hour12: false });

/** Format artifact timestamps without constructing Intl formatters per row. */
export function formatArtifactTime(iso: string | null): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return `${date.toLocaleDateString([], { month: "short", day: "numeric" })} ${date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false })}`;
  }
  return `${artifactDateFormatter.format(date)} ${artifactTimeFormatter.format(date)}`;
}
