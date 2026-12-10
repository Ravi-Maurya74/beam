const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const size = b => !b || b < 1e6 ? "" : b > 1e9 ? (b / 1e9).toFixed(1) + " GB" : (b / 1e6).toFixed(0) + " MB";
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

const ago = ts => { if (!ts) return ""; const s = Math.round((Date.now() - ts) / 1000);
  return s < 60 ? "just now" : s < 3600 ? Math.round(s / 60) + " min ago" : Math.round(s / 3600) + " h ago"; };
const fname = u => decodeURIComponent(u.split("?")[0].split("/").pop() || u);

// One page's videos (with that page's subtitles), newest first
function pageHtml(page, pi) {
  const items = Object.values(page.items);
  const vids = items.filter(i => i.kind !== "sub")
    .sort((a, b) => (b.found || 0) - (a.found || 0) || (b.label?.startsWith("All") ? 1 : 0) - (a.label?.startsWith("All") ? 1 : 0));
  const subs = items.filter(i => i.kind === "sub");
  return vids.map((v, n) => `
    <div class="item">
      <span class="badge ${v.kind === "file" ? "f" : ""}">${v.kind === "hls" ? "HLS" : v.kind === "dash" ? "DASH" : "FILE"}</span>
      <div class="grow"><div class="ell">${esc(v.label || fname(v.url))}</div>
      <div class="sub ell">${esc([ago(v.found), size(v.size), new URL(v.url).hostname].filter(Boolean).join(" · "))}</div></div>
      <button data-p="${pi}" data-n="${n}">Cast</button>
    </div>`).join("") +
    (subs.length ? `<div class="empty" style="padding:6px 14px 10px">Subtitles on this page (sent with the video): ${subs.map(s => esc(fname(s.url))).join(", ")}</div>` : "");
}

let pages = [];
function render() {
  const cur = data && data.page;
  const earlier = (data && data.earlier) || [];
  pages = [cur, ...earlier].filter(Boolean);
  const curVids = cur ? Object.values(cur.items).filter(i => i.kind !== "sub").length : 0;
  let html = curVids ? pageHtml(cur, 0)
    : `<div class="empty">No videos found on this page yet. Press play on the video, then open this again.<br><br>Nothing still? Try “Find with yt-dlp”.</div>`;
  if (earlier.length) {
    html += `<details style="border-top:1px solid #2a313b"><summary class="sub" style="padding:10px 14px;cursor:pointer">Earlier pages in this tab (${earlier.length})</summary>` +
      earlier.map((p, i) => `<div class="sub ell" style="padding:8px 14px 0;color:#e9edf2">${esc(p.title || p.url)}</div>${pageHtml(p, cur ? i + 1 : i)}`).join("") +
      `</details>`;
  }
  $("#list").innerHTML = html;
  $("#list").onclick = async e => {
    const b = e.target.closest("[data-n]"); if (!b) return;
    const page = pages[+b.dataset.p];
    const items = Object.values(page.items);
    const vids = items.filter(i => i.kind !== "sub")
      .sort((a, b) => (b.found || 0) - (a.found || 0) || (b.label?.startsWith("All") ? 1 : 0) - (a.label?.startsWith("All") ? 1 : 0));
    const subs = items.filter(i => i.kind === "sub");
    const v = vids[+b.dataset.n];
    b.textContent = "…"; b.disabled = true;
    try {
      await api("/api/web/play", {
        url: v.url, kind: v.kind, contentType: v.contentType, headers: v.headers,
        subs: subs.map(s => ({ url: s.url, headers: s.headers, label: fname(s.url) })),
        page_url: page.url, page_title: page.title, title: page.title || tab.title, only_these_subs: true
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
  data = await chrome.runtime.sendMessage({ type: "list", tabId: tab.id, url: tab.url });
  render();
  renderMagnets();
  refreshStatus();
  setInterval(refreshStatus, 2000);
})();

// ---- magnet links on this page
async function renderMagnets() {
  let links = [];
  try {
    const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: () =>
      [...document.querySelectorAll('a[href^="magnet:"], a[href$=".torrent"]')].map(a => ({
        href: a.href,
        text: (a.textContent || a.title || "").trim() ||
              decodeURIComponent((a.href.match(/[?&]dn=([^&]+)/) || [])[1] || "").replace(/\+/g, " ") || "Torrent"
      })) });
    links = [...new Map((res.result || []).map(l => [l.href, l])).values()].slice(0, 30);
  } catch (e) { /* page we can't read (chrome:// etc.) */ }
  if (!links.length) { $("#magnets").innerHTML = ""; return; }
  $("#magnets").innerHTML = `<div class="sub" style="padding:10px 14px 0">Torrents on this page</div>` + links.map((l, n) => `
    <div class="item"><span class="badge f">${l.href.startsWith("magnet:") ? "MAGNET" : "TORRENT"}</span>
    <div class="grow ell">${esc(l.text)}</div><button data-m="${n}">Stream</button></div>`).join("");
  $("#magnets").onclick = async e => {
    const b = e.target.closest("[data-m]"); if (!b) return;
    b.textContent = "…"; b.disabled = true;
    const r = await chrome.runtime.sendMessage({ type: "torrent", source: links[+b.dataset.m].href });
    if (r && r.error) { alert(r.error); b.textContent = "Stream"; b.disabled = false; } else b.textContent = "✓";
  };
}
