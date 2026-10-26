import { useEffect, useState } from "preact/hooks";
import { listExperimentFiles, previewExperimentFile, type ArtifactEntry } from "../state/api";
import { Lightbox } from "./lightbox";
import { renderMarkdown } from "./detail-panel";
import type { Experiment } from "../lib/types";

const TEXT = new Set(["md", "markdown", "txt", "log", "json", "jsonl", "csv", "tsv", "yaml", "yml", "toml", "py", "sh", "js", "ts", "tsx", "jsx", "css", "scss", "ini", "cfg", "out", "err", "progress", "diff", "patch"]);
const IMAGES = new Set(["png", "jpg", "jpeg", "gif", "webp", "svg", "avif"]);
const join = (dir: string, name: string) => dir ? `${dir}/${name}` : name;

export function ExperimentFiles({ experiment, onClose }: { experiment: Experiment; onClose: () => void }) {
  const ref = String(experiment.label || experiment.id);
  const [folder, setFolder] = useState("");
  const [file, setFile] = useState("");
  const [listing, setListing] = useState<Awaited<ReturnType<typeof listExperimentFiles>> | null>(null);
  const [preview, setPreview] = useState<{ text: string; truncated: boolean } | null>(null);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const extension = file.split(".").pop()?.toLowerCase() || "";
  useEffect(() => {
    const controller = new AbortController();
    setListing(null); setError("");
    listExperimentFiles(ref, folder, controller.signal).then(value => { if (!controller.signal.aborted) setListing(value); }).catch(e => {
      if (!controller.signal.aborted) setError(e.message);
    });
    return () => controller.abort();
  }, [ref, folder, revision]);
  useEffect(() => {
    setPreview(null); setError("");
    if (!file || !TEXT.has(extension)) return;
    const controller = new AbortController();
    previewExperimentFile(ref, join(folder, file), controller.signal).then(value => { if (!controller.signal.aborted) setPreview(value); }).catch(e => {
      if (!controller.signal.aborted) setError(e.message);
    });
    return () => controller.abort();
  }, [ref, folder, file, revision]);
  function choose(entry: ArtifactEntry) {
    if (entry.external) return;
    if (entry.kind === "dir") { setFile(""); setFolder(join(folder, entry.name)); }
    else setFile(entry.name);
  }
  const path = listing ? join(join(listing.base, folder), file) : "";
  const url = `/api/v1/files/${path.split("/").map(encodeURIComponent).join("/")}`;
  return <Lightbox title={`Files — exp/${ref}`} onClose={onClose} bodyClass="experiment-file-body">
    <div class="experiment-file-toolbar">
      <button class="ui-btn" disabled={!folder && !file} onClick={() => { if (file) setFile(""); else setFolder(folder.split("/").slice(0, -1).join("/")); }}>{file ? "File list" : "↑ Parent"}</button>
      <select aria-label="Experiment file" value={file} disabled={!listing} onChange={e => { const entry = listing?.entries.find(item => item.name === e.currentTarget.value); if (entry) choose(entry); else setFile(""); }}>
        <option value="">Browse {folder ? `${folder}/` : "experiment folder"}</option>
        {listing?.entries.map(entry => <option key={entry.name} value={entry.name} disabled={entry.external}>{entry.kind === "dir" ? "▸ " : ""}{entry.name}</option>)}
      </select>
      <button class="ui-btn" aria-label="Refresh experiment files" onClick={() => setRevision(value => value + 1)}>↻</button>
      {file && listing && <a class="ui-btn" href={url} download={file}>Download</a>}
    </div>
    {error && <p class="experiment-file-notice" role="alert">{error}</p>}
    {!listing && !error && <p class="experiment-file-notice" role="status">Loading files…</p>}
    {listing && !file && <div class="experiment-file-list">
      {listing.entries.map(entry => <button key={entry.name} class="ui-btn" disabled={entry.external} title={entry.external ? "Outside this experiment's published files" : entry.name} onClick={() => choose(entry)}><span>{entry.kind === "dir" ? "▸ " : ""}{entry.name}</span><small>{entry.size == null ? "" : entry.size < 1024 ? `${entry.size} B` : `${(entry.size / 1024).toFixed(1)} kB`}</small></button>)}
      {!listing.entries.length && <p>No files in this folder.</p>}
      {listing.truncated && <p>Showing the first {listing.entries.length} entries.</p>}
    </div>}
    {listing && file && <div class="experiment-file-preview">
      {preview?.truncated && <p class="experiment-file-notice">Showing the first 512 kB. Download to read the full file.</p>}
      {TEXT.has(extension) ? preview ? (extension === "md" || extension === "markdown" ? <div class="output-rendered" dangerouslySetInnerHTML={{ __html: renderMarkdown(preview.text, join(listing.base, folder)) }} /> : <pre>{preview.text}</pre>) : !error && <p role="status">Loading file…</p>
        : IMAGES.has(extension) ? <img src={url} alt={file} />
        : ["html", "htm", "pdf"].includes(extension) ? <iframe title={file} src={url} sandbox="allow-scripts allow-downloads" />
        : ["mp4", "webm"].includes(extension) ? <video src={url} controls />
        : ["mp3", "wav", "ogg"].includes(extension) ? <audio src={url} controls />
        : <p>No preview for this file type. Use Download to open it.</p>}
    </div>}
  </Lightbox>;
}
