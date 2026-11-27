import { useEffect, useState } from "react";

type Clip = { n: number; title: string; score: number; reason: string; duration: number };
type Job = { id: string; status: "queued" | "running" | "done" | "error"; progress: number; stage: string; clips: Clip[]; error: string | null };
type Keys = { gemini: string; groq: string };

const API = import.meta.env.VITE_API_URL ?? "";
const LS = "viralcut.keys";
const field = "h-12 w-full rounded-xl border border-white/10 bg-black/40 px-3 text-sm outline-none focus:border-violet-400";

export default function App() {
  const [url, setUrl] = useState("");
  const [mode, setMode] = useState<"podcast" | "gaming">("podcast");
  const [language, setLanguage] = useState("auto");
  const [count, setCount] = useState(6);
  const [rights, setRights] = useState(false);
  const [keys, setKeys] = useState<Keys>(() => {
    try { return JSON.parse(localStorage.getItem(LS) ?? "") as Keys; } catch { return { gemini: "", groq: "" }; }
  });
  const [showKeys, setShowKeys] = useState(false);
  const [jobId, setJobId] = useState<string | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<Clip | null>(null);
  const [source, setSource] = useState<"link" | "file">("link");
  const [file, setFile] = useState<File | null>(null);
  const [upPct, setUpPct] = useState(0);

  useEffect(() => { localStorage.setItem(LS, JSON.stringify(keys)); }, [keys]);

  useEffect(() => {
    fetch(`${API}/api/health`).then(r => r.json()).then(h => { if (!h.server_keys) setShowKeys(true); })
      .catch(() => setError("Cannot reach the backend. Start it on port 8000."));
  }, []);

  useEffect(() => {
    if (!jobId) return;
    let stop = false, fails = 0;
    const tick = async () => {
      try {
        const r = await fetch(`${API}/api/jobs/${jobId}`);
        if (!r.ok) throw new Error((await r.json()).detail ?? "Request failed");
        const j: Job = await r.json();
        if (stop) return;
        setJob(j);
        if (j.status === "done" || j.status === "error") { setBusy(false); return; }
        fails = 0;
      } catch (e) {
        if (stop) return;
        if (!(e instanceof TypeError) || ++fails >= 5) { setError((e as Error).message); setBusy(false); return; }
      }
      if (!stop) setTimeout(tick, 2000);
    };
    tick();
    return () => { stop = true; };
  }, [jobId]);

  function upload(keyHeaders: Record<string, string>) {
    return new Promise<{ id?: string }>((resolve, reject) => {
      const fd = new FormData();
      fd.append("file", file as File);
      fd.append("mode", mode); fd.append("language", language);
      fd.append("clips", String(count)); fd.append("rights_confirmed", String(rights));
      const x = new XMLHttpRequest();
      x.open("POST", `${API}/api/jobs/upload`);
      Object.entries(keyHeaders).forEach(([k, v]) => x.setRequestHeader(k, v));
      x.upload.onprogress = e => { if (e.lengthComputable) setUpPct(Math.round((100 * e.loaded) / e.total)); };
      x.onerror = () => reject(new Error("Upload failed. Check your connection."));
      x.onload = () => {
        let d: { id?: string; detail?: unknown } = {};
        try { d = JSON.parse(x.responseText); } catch { /* non-JSON error page */ }
        if (x.status < 300) resolve(d);
        else reject(new Error(typeof d.detail === "string" ? d.detail : `Upload failed (${x.status}).`));
      };
      x.send(fd);
    });
  }

  async function start() {
    setUpPct(0); setError(null); setJob(null); setJobId(null); setBusy(true);
    try {
      const keyHeaders: Record<string, string> = {
        ...(keys.gemini ? { "X-Gemini-Key": keys.gemini } : {}),
        ...(keys.groq ? { "X-Groq-Key": keys.groq } : {}),
      };
      let d: { id?: string; detail?: unknown } = {};
      if (source === "link") {
        const r = await fetch(`${API}/api/jobs`, {
          method: "POST", headers: { "Content-Type": "application/json", ...keyHeaders },
          body: JSON.stringify({ url, mode, language, clips: count, rights_confirmed: rights }),
        });
        d = await r.json();
        if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Check the URL and settings.");
      } else {
        d = await upload(keyHeaders);
      }
      setJobId(d.id ?? null);
    } catch (e) { setError((e as Error).message); setBusy(false); }
  }

  const clipSrc = (n: number, dl = false) => `${API}/api/jobs/${jobId}/clips/${n}${dl ? "?download=true" : ""}`;
  const clips = job?.clips ?? [];
  const working = job && (job.status === "queued" || job.status === "running");
  const shown = working ? { stage: job.stage, pct: job.progress }
    : busy && !job && source === "file" ? { stage: "Uploading video", pct: upPct } : null;

  return (
    <div className="min-h-screen bg-[#0a0a10] text-zinc-100">
      <div className="pointer-events-none fixed inset-0 bg-[radial-gradient(70%_45%_at_50%_0%,rgba(124,92,255,.28),transparent)]" />
      <main className="relative mx-auto max-w-5xl px-4 pb-24 pt-10 sm:pt-20">
        <header className="mx-auto max-w-2xl text-center">
          <p className="text-sm font-medium text-violet-300">ViralCut AI</p>
          <h1 className="mt-3 text-4xl font-extrabold leading-[1.1] tracking-tight sm:text-6xl">Turn Any Long Video Into Viral Shorts</h1>
          <p className="mt-4 text-zinc-400">Paste a YouTube link. AI picks the best moments, crops them to 9:16 and burns in animated captions.</p>
        </header>

        <section className="mt-8 rounded-2xl border border-white/10 bg-white/[.04] p-3 backdrop-blur sm:p-4">
          <div className="mb-3 grid grid-cols-2 gap-2">
            {(["link", "file"] as const).map(s => (
              <button key={s} onClick={() => setSource(s)}
                className={`h-11 rounded-xl border text-sm font-medium ${source === s ? "border-violet-400 bg-violet-500/20" : "border-white/10 bg-black/30 text-zinc-400"}`}>
                {s === "link" ? "YouTube link" : "Upload video"}
              </button>
            ))}
          </div>
          <div className="flex flex-col gap-3 sm:flex-row">
            {source === "link" ? (
              <input value={url} onChange={e => setUrl(e.target.value)} inputMode="url" autoCapitalize="off"
                placeholder="https://youtube.com/watch?v=..." className="h-14 flex-1 rounded-xl border border-white/10 bg-black/40 px-4 text-base outline-none focus:border-violet-400" />
            ) : (
              <label className="flex h-14 flex-1 cursor-pointer items-center truncate rounded-xl border border-dashed border-white/20 bg-black/40 px-4 text-base text-zinc-300">
                <input type="file" accept="video/*" className="hidden" onChange={e => setFile(e.target.files?.[0] ?? null)} />
                <span className="truncate">{file ? file.name : "Tap to choose a video from your phone"}</span>
              </label>
            )}
            <button disabled={(source === "link" ? !url.trim() : !file) || !rights || busy} onClick={start}
              className="h-14 rounded-xl bg-gradient-to-r from-violet-500 to-fuchsia-500 px-8 font-semibold shadow-lg shadow-violet-500/20 disabled:opacity-40">
              {busy ? "Working..." : "Generate Clips"}
            </button>
          </div>

          <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-4">
            {(["podcast", "gaming"] as const).map(m => (
              <button key={m} onClick={() => setMode(m)}
                className={`h-12 rounded-xl border text-sm font-medium ${mode === m ? "border-violet-400 bg-violet-500/20" : "border-white/10 bg-black/30 text-zinc-400"}`}>
                {m === "podcast" ? "Podcast mode" : "Gaming mode"}
              </button>
            ))}
            <select value={language} onChange={e => setLanguage(e.target.value)} className={field} aria-label="Caption language">
              <option value="auto">Auto-detect language</option><option value="en">English</option>
              <option value="hi">Hindi (Devanagari)</option><option value="hinglish">Hinglish</option>
            </select>
            <select value={count} onChange={e => setCount(+e.target.value)} className={field} aria-label="Number of clips">
              {[5, 6, 7, 8, 9, 10].map(n => <option key={n} value={n}>{n} clips</option>)}
            </select>
          </div>

          {source === "link" && <p className="mt-3 text-xs text-zinc-500">On hosted servers YouTube often blocks downloads. If the link fails, use Upload video.</p>}
          <label className="mt-3 flex items-start gap-3 text-sm text-zinc-400">
            <input type="checkbox" checked={rights} onChange={e => setRights(e.target.checked)} className="mt-1 h-4 w-4 accent-violet-500" />
            I own this video or have permission to reuse it.
          </label>

          <button onClick={() => setShowKeys(!showKeys)} className="mt-3 text-sm text-violet-300 underline-offset-4 hover:underline">
            {showKeys ? "Hide API keys" : "Use my own API keys"}
          </button>
          {showKeys && (
            <div className="mt-2 grid gap-2 sm:grid-cols-2">
              <input type="password" autoComplete="off" value={keys.gemini} onChange={e => setKeys({ ...keys, gemini: e.target.value })} placeholder="Gemini API key" className={field} />
              <input type="password" autoComplete="off" value={keys.groq} onChange={e => setKeys({ ...keys, groq: e.target.value })} placeholder="Groq API key" className={field} />
              <p className="text-xs text-zinc-500 sm:col-span-2">Keys are kept in this browser and sent only to your ViralCut backend with each request. They are never shown back.</p>
            </div>
          )}
        </section>

        {error && <p role="alert" className="mt-4 rounded-xl border border-red-500/30 bg-red-500/10 p-4 text-sm text-red-200">{error}</p>}
        {job?.status === "error" && <p role="alert" className="mt-4 rounded-xl border border-red-500/30 bg-red-500/10 p-4 text-sm text-red-200">{job.error}</p>}

        {shown && (
          <div className="mt-6 rounded-2xl border border-white/10 bg-white/[.04] p-4">
            <div className="flex justify-between text-sm"><span>{shown.stage}</span><span className="text-zinc-400">{shown.pct}%</span></div>
            <div className="mt-3 h-2 overflow-hidden rounded-full bg-white/10">
              <div className="h-full rounded-full bg-gradient-to-r from-violet-500 to-fuchsia-500 transition-all duration-500" style={{ width: `${shown.pct}%` }} />
            </div>
            <p className="mt-3 text-xs text-zinc-500">Long videos can take several minutes. Free Gemini and Groq tiers have rate limits.</p>
          </div>
        )}

        {clips.length > 0 && (
          <section className="mt-10">
            <div className="flex items-center justify-between">
              <h2 className="text-xl font-bold">Your clips ({clips.length})</h2>
              {job?.status === "done" && (
                <a href={`${API}/api/jobs/${jobId}/zip`} className="rounded-lg bg-white px-4 py-2 text-sm font-semibold text-black">Download ZIP</a>
              )}
            </div>
            <div className="mt-4 grid grid-cols-2 gap-3 md:grid-cols-3 lg:grid-cols-5">
              {clips.map(c => (
                <article key={c.n} className="overflow-hidden rounded-xl border border-white/10 bg-white/[.04]">
                  <button onClick={() => setPreview(c)} className="relative block w-full" aria-label={`Preview ${c.title}`}>
                    <video src={`${clipSrc(c.n)}#t=0.1`} preload="metadata" muted playsInline className="aspect-[9/16] w-full bg-black object-cover" />
                    <span className="absolute right-2 top-2 rounded-md bg-black/70 px-2 py-0.5 text-xs">{c.score}</span>
                  </button>
                  <div className="p-3">
                    <h3 className="line-clamp-2 text-sm font-semibold">{c.title}</h3>
                    <p className="mt-1 text-xs text-zinc-500">{c.duration}s</p>
                    <a href={clipSrc(c.n, true)} className="mt-2 block rounded-lg bg-white/10 py-2 text-center text-sm font-medium">Download</a>
                  </div>
                </article>
              ))}
            </div>
          </section>
        )}
      </main>

      {preview && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/85 p-4" onClick={() => setPreview(null)}>
          <div className="w-full max-w-sm" onClick={e => e.stopPropagation()}>
            <video src={clipSrc(preview.n)} controls autoPlay loop playsInline className="max-h-[75vh] w-full rounded-2xl bg-black" />
            <p className="mt-3 text-sm font-semibold">{preview.title}</p>
            <p className="mt-1 text-xs text-zinc-400">{preview.reason}</p>
            <div className="mt-3 flex gap-2">
              <a href={clipSrc(preview.n, true)} className="flex-1 rounded-lg bg-white py-3 text-center text-sm font-semibold text-black">Download</a>
              <button onClick={() => setPreview(null)} className="flex-1 rounded-lg bg-white/10 py-3 text-sm font-medium">Close</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
