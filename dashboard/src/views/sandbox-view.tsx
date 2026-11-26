import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import { getSandboxState, updateSandboxState } from "../state/api";
import type { SandboxCapabilities, SandboxFileBind, SandboxObservedEntry, SandboxState } from "../lib/types";
import { formatTime } from "../lib/format";
import { EmptyState } from "../components/ui";


function joinRules(lines: string[]): string {
  return lines.join("\n");
}

function splitRules(text: string): string[] {
  return text.split("\n");
}

function snapshot(
  enabled: boolean,
  allowText: string,
  denyText: string,
  rwText: string,
  roText: string,
): string {
  return JSON.stringify({ enabled, allowText, denyText, rwText, roText });
}

/** Sandbox-unavailable banner.
 *
 * "missing required binaries: rootlesskit, slirp4netns, bwrap" told people
 * nothing actionable, so this spells out what each program does, which package
 * ships it, and gives a copy-pasteable install command. Falls back to the raw
 * details string when talking to a server that predates those fields.
 */
function SandboxUnavailable({ capabilities }: { capabilities: SandboxCapabilities }) {
  const [copied, setCopied] = useState(false);
  const reqs = capabilities.requirements ?? [];
  const install = capabilities.install_command;

  const copy = () => {
    if (!install) return;
    navigator.clipboard?.writeText(install).then(
      () => { setCopied(true); setTimeout(() => setCopied(false), 1500); },
      () => {},
    );
  };

  // Older server (no structured fields) — show whatever it sent, preserving newlines.
  if (!reqs.length && !install) {
    return (
      <div class="sandbox-warning">
        <div class="sandbox-warning-head">Sandbox unavailable — experiments cannot run isolated.</div>
        {capabilities.details && <pre class="sandbox-warning-raw">{capabilities.details}</pre>}
      </div>
    );
  }

  return (
    <div class="sandbox-warning">
      <div class="sandbox-warning-head">
        {capabilities.summary || "Sandbox unavailable — experiments cannot run isolated."}
      </div>
      {reqs.length > 0 && (
        <>
          <div class="sandbox-warning-body">
            The sandbox isolates experiments using standard Linux tooling, so these must be
            installed on the host — The Lab cannot ship them:
          </div>
          <ul class="sandbox-warning-reqs">
            {reqs.map((r) => (
              <li key={r.binary}>
                <code>{r.binary}</code> — {r.purpose}
                {r.package !== r.binary && <span class="sandbox-warning-pkg"> (package: {r.package})</span>}
              </li>
            ))}
          </ul>
        </>
      )}
      {install && (
        <div class="sandbox-warning-install">
          <code>{install}</code>
          <button type="button" class="ui-btn ui-btn--outlined sandbox-warning-copy" onClick={copy}>
            {copied ? "copied" : "copy"}
          </button>
        </div>
      )}
      <div class="sandbox-warning-body">
        Then reload this page to re-check. To run without isolation, disable the sandbox above.
      </div>
      {capabilities.reason === "probe_failed" && capabilities.details && (
        <pre class="sandbox-warning-raw">{capabilities.details}</pre>
      )}
    </div>
  );
}

export function SandboxView() {
  const [loaded, setLoaded] = useState(false);
  const [enabled, setEnabled] = useState(true);
  const [hasDisablePassword, setHasDisablePassword] = useState(false);
  const [allowText, setAllowText] = useState("");
  const [denyText, setDenyText] = useState("");
  const [rwText, setRwText] = useState("");
  const [roText, setRoText] = useState("");
  const [builtinAllow, setBuiltinAllow] = useState<string[]>([]);
  const [builtinRw, setBuiltinRw] = useState<string[]>([]);
  const [builtinRo, setBuiltinRo] = useState<string[]>([]);
  const [builtinFileBinds, setBuiltinFileBinds] = useState<SandboxFileBind[]>([]);
  const [observed, setObserved] = useState<SandboxObservedEntry[]>([]);
  const [capabilities, setCapabilities] = useState<SandboxCapabilities | null>(null);
  const [saveState, setSaveState] = useState<"idle" | "saving" | "saved" | "error">("idle");
  const [error, setError] = useState<string | null>(null);
  const [savedSnapshot, setSavedSnapshot] = useState("");
  // Inline toggle form state
  const [togglePw, setTogglePw] = useState("");
  const [editingPassword, setEditingPassword] = useState(false);
  const [newPassword, setNewPassword] = useState("");
  const [toggleError, setToggleError] = useState<string | null>(null);
  const [toggleBusy, setToggleBusy] = useState(false);
  const togglePwRef = useRef<HTMLInputElement>(null);

  function applyState(state: SandboxState, overwriteDraft = true) {
    setBuiltinAllow(state.builtin_allowlist || []);
    setBuiltinRw(state.builtin_file_rw || []);
    setBuiltinRo(state.builtin_file_ro || []);
    setBuiltinFileBinds(state.builtin_file_binds || []);
    setObserved(state.observed || []);
    setCapabilities(state.capabilities || null);
    setHasDisablePassword(state.has_disable_password || false);
    if (overwriteDraft) {
      setEnabled(state.enabled);
      setAllowText(joinRules(state.allowlist || []));
      setDenyText(joinRules(state.denylist || []));
      setRwText(joinRules(state.file_rw || []));
      setRoText(joinRules(state.file_ro || []));
      setSavedSnapshot(snapshot(
        state.enabled,
        joinRules(state.allowlist || []),
        joinRules(state.denylist || []),
        joinRules(state.file_rw || []),
        joinRules(state.file_ro || []),
      ));
    }
  }

  const enabledRef = useRef(enabled);
  const allowTextRef = useRef(allowText);
  const denyTextRef = useRef(denyText);
  const rwTextRef = useRef(rwText);
  const roTextRef = useRef(roText);
  const savedSnapshotRef = useRef(savedSnapshot);
  enabledRef.current = enabled;
  allowTextRef.current = allowText;
  denyTextRef.current = denyText;
  rwTextRef.current = rwText;
  roTextRef.current = roText;
  savedSnapshotRef.current = savedSnapshot;

  useEffect(() => {
    let cancelled = false;

    async function loadInitial() {
      try {
        const state = await getSandboxState();
        if (cancelled) return;
        applyState(state, true);
        setLoaded(true);
        setError(null);
      } catch (err) {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : String(err));
      }
    }

    loadInitial();

    const interval = window.setInterval(async () => {
      try {
        const state = await getSandboxState();
        if (cancelled) return;
        const dirty = snapshot(
          enabledRef.current,
          allowTextRef.current,
          denyTextRef.current,
          rwTextRef.current,
          roTextRef.current,
        ) !== savedSnapshotRef.current;
        applyState(state, !dirty);
      } catch {
        // keep last good state
      }
    }, 5000);

    return () => {
      cancelled = true;
      window.clearInterval(interval);
    };
  }, []);

  const currentSnapshot = useMemo(
    () => snapshot(enabled, allowText, denyText, rwText, roText),
    [enabled, allowText, denyText, rwText, roText],
  );
  const savingRules = hasDisablePassword && currentSnapshot !== savedSnapshot;

  useEffect(() => {
    if (!loaded || hasDisablePassword || currentSnapshot === savedSnapshot) return;
    const timer = window.setTimeout(async () => {
      setSaveState("saving");
      setError(null);
      try {
        const state = await updateSandboxState({
          enabled,
          allowlist: splitRules(allowText),
          denylist: splitRules(denyText),
          file_rw: splitRules(rwText),
          file_ro: splitRules(roText),
        });
        applyState(state, false);
        setSavedSnapshot(currentSnapshot);
        setSaveState("saved");
        window.setTimeout(() => setSaveState((prev) => (prev === "saved" ? "idle" : prev)), 1500);
      } catch (err) {
        setSaveState("error");
        setError(err instanceof Error ? err.message : String(err));
      }
    }, 500);
    return () => window.clearTimeout(timer);
  }, [loaded, hasDisablePassword, currentSnapshot, savedSnapshot, enabled, allowText, denyText, rwText, roText]);

  async function savePolicy(e: Event, nextEnabled: boolean) {
    e.preventDefault();
    setToggleBusy(true);
    setToggleError(null);
    try {
      const state = await updateSandboxState({
        enabled: nextEnabled,
        allowlist: splitRules(allowText),
        denylist: splitRules(denyText),
        file_rw: splitRules(rwText),
        file_ro: splitRules(roText),
        disable_password: togglePw || undefined,
        new_disable_password: editingPassword ? newPassword : undefined,
      });
      applyState(state, false);
      setEnabled(nextEnabled);
      setSavedSnapshot(snapshot(nextEnabled, allowText, denyText, rwText, roText));
      setSaveState("saved");
      window.setTimeout(() => setSaveState((p) => (p === "saved" ? "idle" : p)), 1500);
      setTogglePw("");
      setNewPassword("");
      setEditingPassword(false);
    } catch (err) {
      setToggleError(err instanceof Error ? err.message : String(err));
      togglePwRef.current?.focus();
    } finally {
      setToggleBusy(false);
    }
  }

  return (
    <div id="sandbox-container">
      <div class="sandbox-header">
        <div class="sandbox-header-title">
          <span class="ui-eyebrow">Sandbox</span>
          <p>
            Default-deny outbound network policy plus explicit file
            bind-mounts for experiment runs and `the-lab-agent` launches.
            Built-in rules stay applied; user rules apply live to new sessions.
          </p>
        </div>
        <div class="sandbox-status-wrap">
          <form class="sandbox-toggle-form" onSubmit={(e) => savePolicy(e, editingPassword || savingRules ? enabled : !enabled)}>
            <span class={`ui-badge ${enabled ? "ui-badge--good" : "ui-badge--neutral"} sandbox-status-badge`}>
              {enabled ? "On" : "Off"}
            </span>
            {(hasDisablePassword || (!enabled && !editingPassword)) && <input
              ref={togglePwRef}
              type="password"
              class="sandbox-toggle-pw"
              aria-label="Sandbox policy password"
              placeholder={hasDisablePassword ? "Sandbox password" : "Set sandbox password"}
              autoComplete={hasDisablePassword ? "current-password" : "new-password"}
              value={togglePw}
              onInput={(e) => { setTogglePw((e.target as HTMLInputElement).value); setToggleError(null); }}
              disabled={toggleBusy}
            />}
            {editingPassword && <input type="password" class="sandbox-toggle-pw"
              aria-label="New sandbox password" placeholder="New sandbox password" autoComplete="new-password"
              value={newPassword} required disabled={toggleBusy}
              onInput={(e) => setNewPassword((e.target as HTMLInputElement).value)} />}
            <button
              type="submit"
              class={`ui-btn ui-btn--outlined sandbox-toggle-btn ${enabled ? "sandbox-toggle-btn-off" : "sandbox-toggle-btn-on"}`}
              disabled={toggleBusy || ((hasDisablePassword || (!enabled && !editingPassword)) && !togglePw) || (editingPassword && !newPassword)}
            >
              {toggleBusy ? "…" : editingPassword ? "Save password" : savingRules ? "Save rules" : enabled ? "Disable" : "Enable"}
            </button>
            <button type="button" class="ui-btn ui-btn--outlined" disabled={toggleBusy} onClick={() => {
              setNewPassword("");
              setTogglePw("");
              setToggleError(null);
              setEditingPassword(!editingPassword);
            }}>{editingPassword ? "Cancel" : hasDisablePassword ? "Change password" : "Set password"}</button>
          </form>
          {toggleError && <div class="sandbox-toggle-error">{toggleError}</div>}
          <div class={`sandbox-save sandbox-save-${saveState}`}>{saveState === "idle" ? "synced" : saveState}</div>
        </div>
      </div>

      {capabilities && !capabilities.available && (
        <SandboxUnavailable capabilities={capabilities} />
      )}
      {error && <div class="sandbox-error">{error}</div>}

      <h3 class="sandbox-section-title ui-eyebrow">Network Access</h3>
      <div class="sandbox-grid">
        <section class="sandbox-panel">
          <div class="sandbox-panel-title ui-eyebrow">Allowlist</div>
          <div class="sandbox-panel-subtitle">One host or glob per line. Example: `*.example.com`</div>
          <textarea
            value={allowText}
            onInput={(e) => setAllowText((e.target as HTMLTextAreaElement).value)}
            placeholder={"packages.internal.example.com\n*.corp.example"}
          />
        </section>

        <section class="sandbox-panel">
          <div class="sandbox-panel-title ui-eyebrow">Denylist</div>
          <div class="sandbox-panel-subtitle">Deny rules win over built-in and user allow rules.</div>
          <textarea
            value={denyText}
            onInput={(e) => setDenyText((e.target as HTMLTextAreaElement).value)}
            placeholder={"github.com\n*.social.example"}
          />
        </section>
      </div>

      <section class="sandbox-panel builtin-panel">
        <div class="sandbox-panel-title ui-eyebrow">Built-in Installer Allowlist</div>
        <div class="sandbox-panel-subtitle">Derived from pip/uv configuration and apt sources.</div>
        <div class="sandbox-chip-list">
          {builtinAllow.map((rule) => (
            <span class="ui-badge ui-badge--concluded sandbox-chip" key={rule}>{rule}</span>
          ))}
          {builtinAllow.length === 0 && <span class="sandbox-empty">No installer hosts detected.</span>}
        </div>
      </section>

      <h3 class="sandbox-section-title ui-eyebrow">File Access</h3>
      <p class="sandbox-section-note">
        Absolute paths, one per line. Anything not listed (and not in the
        built-in system set) is <em>invisible</em> to the sandboxed process.
        RW paths can be modified; RO paths are read-only. Note: writes
        happen as the sandbox's mapped sub-UID, so RW paths must allow
        writes from "others" (<code>chmod o+w</code>) or be owned by that UID.
      </p>
      <div class="sandbox-grid">
        <section class="sandbox-panel">
          <div class="sandbox-panel-title ui-eyebrow">Read-Write Paths</div>
          <div class="sandbox-panel-subtitle">Bind-mounted read-write.</div>
          <textarea
            value={rwText}
            onInput={(e) => setRwText((e.target as HTMLTextAreaElement).value)}
            placeholder={"/data/experiments\n/home/ubuntu/scratch"}
          />
        </section>

        <section class="sandbox-panel">
          <div class="sandbox-panel-title ui-eyebrow">Read-Only Paths</div>
          <div class="sandbox-panel-subtitle">Bind-mounted read-only.</div>
          <textarea
            value={roText}
            onInput={(e) => setRoText((e.target as HTMLTextAreaElement).value)}
            placeholder={"/opt/models\n/home/ubuntu/reference"}
          />
        </section>
      </div>

      <section class="sandbox-panel builtin-panel">
        <div class="sandbox-panel-title ui-eyebrow">Built-in File Binds</div>
        <div class="sandbox-panel-subtitle">
          Always applied: system libraries (read-only), repo &amp; agent credentials (read-write).
        </div>
        <div class="sandbox-chip-list">
          {builtinRw.map((path) => (
            <span class="ui-badge ui-badge--good sandbox-chip sandbox-chip-rw" key={`rw-${path}`} title="read-write">{path}</span>
          ))}
          {builtinRo.map((path) => (
            <span class="ui-badge ui-badge--neutral sandbox-chip sandbox-chip-ro" key={`ro-${path}`} title="read-only">{path}</span>
          ))}
          {builtinFileBinds.map((bind) => (
            <span
              class={`ui-badge ${bind.mode === "ro" ? "ui-badge--neutral" : "ui-badge--good"} sandbox-chip sandbox-chip-${bind.mode}`}
              key={`sys-${bind.path}`}
              title={bind.mode === "ro" ? "system (read-only)" : "system (read-write)"}
            >
              {bind.path}
            </span>
          ))}
          {builtinRw.length === 0 && builtinRo.length === 0 && builtinFileBinds.length === 0 && (
            <span class="sandbox-empty">No built-in binds detected.</span>
          )}
        </div>
      </section>

      <section class="sandbox-panel observed-panel">
        <div class="sandbox-panel-title ui-eyebrow">Observed Network Accesses</div>
        <div class="sandbox-panel-subtitle">Gray list of requested destinations, aggregated from the live access log.</div>
        <div class="sandbox-table-wrap">
          <table class="sandbox-table">
            <thead>
              <tr>
                <th>Host</th>
                <th>Kind</th>
                <th>Attempts</th>
                <th>Allowed</th>
                <th>Blocked</th>
                <th>Last Seen</th>
                <th>Reason</th>
              </tr>
            </thead>
            <tbody>
              {observed.map((row) => (
                <tr key={`${row.host}:${row.port}:${row.kind}`}>
                  <td>
                    <div class="sandbox-host">{row.host}</div>
                    <div class="sandbox-meta">
                      port {row.port}
                      {row.ips.length > 0 && ` · ${row.ips.join(", ")}`}
                    </div>
                  </td>
                  <td>
                    <div>{row.kind}</div>
                    {row.labels.length > 0 && <div class="sandbox-meta">{row.labels.join(", ")}</div>}
                  </td>
                  <td>{row.attempts}</td>
                  <td>{row.allowed}</td>
                  <td>{row.blocked}</td>
                  <td>{formatTime(row.last_seen || "")}</td>
                  <td>{row.top_reason}</td>
                </tr>
              ))}
              {observed.length === 0 && (
                <tr>
                  <td colSpan={7} class="sandbox-empty-cell">
                    <EmptyState icon="⌗" title="No accesses logged yet" />
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}
