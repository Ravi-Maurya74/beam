const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const size = b => !b ? "" : b > 1e9 ? (b / 1e9).toFixed(1) + " GB" : (b / 1e6).toFixed(0) + " MB";
let base, tab, data;

async function api(path, body) {
  const r = await fetch(base + path, body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

async function refreshStatus() {
  try {
    const s = await api("/api/state");
    const st = s.status || {};
    $("#status").innerHTML = st.connected ? `<span class="ok">● ${esc(st.device)}</span>` : `<span>Searching for TV…</span>`;
    const active = ["PLAYING", "PAUSED", "BUFFERING"].includes(st.state);
    $("#ctrl").style.display = active ? "flex" : "none";
    if (active) {
      $("#npTitle").textContent = st.title || "";
      $("#npState").textContent = st.state.toLowerCase();
      $("#pp").textContent = st.state === "PAUSED" ? "▶" : "❚❚";
    }
    if (st.error) $("#status").innerHTML += `<div class="bad">${esc(st.error)}</div>`;
    return true;
  } catch (e) {
    $("#status").innerHTML = `<span class="bad">Beam app isn't running on this Mac</span>`;
    return false;
  }
}

function render() {
  const items = data ? Object.values(data.items) : [];
  const vids = items.filter(i => i.kind !== "sub");
  const subs = items.filter(i => i.kind === "sub");
  if (!vids.length) {
    $("#list").innerHTML = `<div class="empty">No videos found yet. Press play on the video, then open this again.<br><br>Nothing still? Try “Find with yt-dlp”.</div>`;
    return;
  }
  // master playlists first, then big files
  vids.sort((a, b) => (b.label?.startsWith("All") ? 1 : 0) - (a.label?.startsWith("All") ? 1 : 0) || (b.size || 0) - (a.size || 0));
  $("#list").innerHTML = vids.map((v, n) => `
    <div class="item">
      <span class="badge ${v.kind === "file" ? "f" : ""}">${v.kind === "hls" ? "HLS" : v.kind === "dash" ? "DASH" : "FILE"}</span>
      <div class="grow"><div class="ell">${esc(v.label || decodeURIComponent(v.url.split("?")[0].split("/").pop()))}</div>
      <div class="sub ell">${esc([size(v.size), new URL(v.url).hostname].filter(Boolean).join(" · "))}</div></div>
      <button data-n="${n}">Cast</button>
    </div>`).join("") + (subs.length ? `<div class="empty">${subs.length} subtitle file(s) found – they'll be offered on the TV.</div>` : "");
  $("#list").onclick = async e => {
    const b = e.target.closest("[data-n]"); if (!b) return;
    const v = vids[+b.dataset.n];
    b.textContent = "…"; b.disabled = true;
    try {
      await api("/api/web/play", {
        url: v.url, kind: v.kind, contentType: v.contentType, headers: v.headers,
        subs: subs.map(s => ({ url: s.url, headers: s.headers, label: decodeURIComponent(s.url.split("?")[0].split("/").pop()) })),
        page_url: tab.url, page_title: tab.title, title: tab.title
      });
      b.textContent = "✓";
    } catch (err) { b.textContent = "Cast"; b.disabled = false; alert(err.message); }
    refreshStatus();
  };
}

$("#ctrl").onclick = e => {
  const b = e.target.closest("[data-a]"); if (!b) return;
  api("/api/control", { action: b.dataset.a, value: b.dataset.v ? +b.dataset.v : undefined }).then(refreshStatus).catch(err => alert(err.message));
};
$("#ytdlp").onclick = async () => {
  $("#ytdlp").textContent = "Searching…";
  try { const r = await api("/api/web/resolve", { url: tab.url }); $("#ytdlp").textContent = "✓ Casting"; }
  catch (e) { $("#ytdlp").textContent = "Find with yt-dlp"; alert(e.message); }
  refreshStatus();
};
$("#panel").onclick = () => chrome.tabs.create({ url: base.replace("127.0.0.1", "localhost") });

(async () => {
  const { port } = await chrome.storage.local.get("port");
  base = `http://127.0.0.1:${port || 8765}`;
  [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  data = await chrome.runtime.sendMessage({ type: "list", tabId: tab.id });
  render();
  refreshStatus();
  setInterval(refreshStatus, 2000);
})();
