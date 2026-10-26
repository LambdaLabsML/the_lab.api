/**
 * useLiveRefresh — event-driven data refresh with a slow reconcile fallback.
 *
 * Replaces the per-component `setInterval(refresh, 3–5s)` pattern: the
 * refresh now fires when a matching stream event arrives (debounced, so an
 * event burst costs one fetch), and the interval survives only as a slow
 * reconcile — `fallbackMs` while the event stream is healthy, `fallbackMs/6`
 * (min 3s) while it's down. Hidden tabs skip fallback ticks entirely.
 *
 *   useLiveRefresh(["queue_changed", "experiment_started"], load, 30_000);
 *
 * Pass `types: null` for fallback-only behaviour (no matching event exists).
 */
import { useContext, useEffect, useRef } from "preact/hooks";
import { SectionVisibility } from "../section-visibility";
import { subscribeWsEvents, wsConnected } from "../../state/ws";

const DEBOUNCE_MS = 300;

export function useLiveRefresh(
  types: string[] | null,
  refresh: () => unknown,
  fallbackMs = 30_000,
  acceptsEvent?: (event: { type: string; [key: string]: unknown }) => boolean,
): void {
  const visible = useContext(SectionVisibility);
  const latest = useRef({ refresh, acceptsEvent, visible });
  latest.current = { refresh, acceptsEvent, visible };
  const wasVisible = useRef(visible);
  useEffect(() => {
    const resumed = visible && !wasVisible.current;
    wasVisible.current = visible;
    if (resumed && !document.hidden) void latest.current.refresh();
  }, [visible]);
  useEffect(() => {
    let debounce: ReturnType<typeof setTimeout> | null = null;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let stopped = false;

    const fire = () => {
      if (document.hidden || !latest.current.visible) return;
      try { void latest.current.refresh(); } catch { /* guard */ }
    };

    const onEvent = types && types.length
      ? subscribeWsEvents((ev) => {
          if (!latest.current.visible || !types.includes(ev.type) || (latest.current.acceptsEvent && !latest.current.acceptsEvent(ev))) return;
          if (debounce !== null) return; // burst → one fetch
          debounce = setTimeout(() => {
            debounce = null;
            if (!stopped && !document.hidden) fire();
          }, DEBOUNCE_MS);
        })
      : null;

    const schedule = () => {
      const delay = wsConnected.value
        ? fallbackMs
        : Math.max(3_000, Math.floor(fallbackMs / 6));
      timer = setTimeout(() => {
        if (stopped) return;
        if (!document.hidden) fire();
        schedule();
      }, delay);
    };
    schedule();

    const onVisible = () => { if (!document.hidden) fire(); };
    document.addEventListener("visibilitychange", onVisible);

    return () => {
      stopped = true;
      if (debounce !== null) clearTimeout(debounce);
      if (timer !== null) clearTimeout(timer);
      onEvent?.();
      document.removeEventListener("visibilitychange", onVisible);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
}
