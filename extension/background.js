// Beam extension: watches the network requests of each tab, picks out real videos
// (HLS/DASH playlists, MP4/WebM files, subtitle files) together with the headers the
// site used, and hands them to the Beam app on the Mac.

const VIDEO_EXT = /\.(m3u8|mpd|mp4|m4v|webm|mkv|mov)(\?|#|$)/i;
const SUB_EXT = /\.(vtt|srt)(\?|#|$)/i;
const SEGMENT = /\.(ts|m4s|aac|cmfv|cmfa|m4a|mp3)(\?|#|$)|\/(seg|segment|chunk|frag)[-_]?\d+/i;
const KEEP = ["referer", "origin", "cookie", "user-agent", "authorization"];
const MIN_FILE = 2 * 1024 * 1024; // ignore tiny clips (ads, previews, thumbnails)

// tabId -> { pages: { pageUrl: {url, title, ts, items: {url: item}, children: [urls]} }, current: pageUrl }
// Videos are filed under the page (URL) they were found on, so the popup can show
// just the current page's videos and subtitles.
let tabs = {};
const reqHeaders = new Map(); // requestId -> headers

chrome.storage.session.get("tabs2").then(r => { if (r.tabs2) tabs = { ...r.tabs2, ...tabs }; });
const save = () => chrome.storage.session.set({ tabs2: tabs }).catch(() => {});

async function beamBase() {
  const { port } = await chrome.storage.local.get("port");
  return `http://127.0.0.1:${port || 8765}`;
}

function kindOf(url, ct) {
  ct = (ct || "").toLowerCase();
  if (/mpegurl/.test(ct) || /\.m3u8(\?|#|$)/i.test(url)) return "hls";
  if (/dash\+xml/.test(ct) || /\.mpd(\?|#|$)/i.test(url)) return "dash";
  if (/text\/vtt|x-subrip/.test(ct) || SUB_EXT.test(url)) return "sub";
  if (/^video\/(mp4|webm|x-matroska|quicktime|x-m4v)/.test(ct) || VIDEO_EXT.test(url)) return "file";
  return null;
}

chrome.webRequest.onBeforeSendHeaders.addListener(d => {
  if (d.tabId < 0) return;
  const h = {};
  for (const x of d.requestHeaders || []) if (KEEP.includes(x.name.toLowerCase())) h[x.name] = x.value;
  if (!h.Referer && !h.referer && d.initiator) h.Referer = d.initiator + "/";
  reqHeaders.set(d.requestId, h);
  if (reqHeaders.size > 3000) reqHeaders.delete(reqHeaders.keys().next().value);
}, { urls: ["<all_urls>"], types: ["media", "xmlhttprequest", "other", "object"] }, ["requestHeaders", "extraHeaders"]);

chrome.webRequest.onHeadersReceived.addListener(d => {
  const headers = reqHeaders.get(d.requestId) || {};
  reqHeaders.delete(d.requestId);
  if (d.tabId < 0 || d.statusCode >= 400) return;
  const get = n => (d.responseHeaders || []).find(x => x.name.toLowerCase() === n)?.value || "";
  const ct = get("content-type");
  if (/^video\/(mp2t|iso\.segment)/i.test(ct)) return;
  const kind = kindOf(d.url, ct);
  if (!kind) return;
  if (kind === "file" && SEGMENT.test(d.url)) return;
  let size = +get("content-length") || 0;
  const cr = get("content-range").match(/\/(\d+)$/);
  if (cr) size = +cr[1];
  if (kind === "file" && size && size < MIN_FILE) return;
  addItem(d.tabId, { url: d.url, kind, contentType: ct, size, headers, found: Date.now() });
}, { urls: ["<all_urls>"], types: ["media", "xmlhttprequest", "other", "object"] }, ["responseHeaders"]);

function tabState(tabId) {
  return tabs[tabId] || (tabs[tabId] = { pages: {}, current: null });
}
function pageState(tabId, url, title) {
  const t = tabState(tabId);
  const p = t.pages[url] || (t.pages[url] = { url, title: title || "", ts: Date.now(), items: {}, children: [] });
  if (title) p.title = title;
  // keep only the last 6 pages per tab
  const urls = Object.keys(t.pages);
  if (urls.length > 6) {
    urls.sort((a, b) => t.pages[a].ts - t.pages[b].ts).slice(0, urls.length - 6).forEach(u => delete t.pages[u]);
  }
  return p;
}

async function sendToBeam(page, items, movedFrom) {
  try {
    await fetch(`${await beamBase()}/api/web/capture`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ page_url: page.url, page_title: page.title, items, moved_from: movedFrom || null })
    });
  } catch (e) { /* Beam not running – the popup says so */ }
}

async function addItem(tabId, item) {
  let tab;
  try { tab = await chrome.tabs.get(tabId); } catch (e) { return; }
  const key = item.url.split("#")[0];
  item.url = key;
  if (item.kind === "hls") {
    // label playlists and hide the per-quality ones that belong to a master playlist
    try {
      const text = await (await fetch(key, { credentials: "include" })).text();
      if (/#EXT-X-STREAM-INF/.test(text)) {
        item.label = "All qualities (master playlist)";
        item.kids = [...text.split("\n").map(l => l.trim()).filter(l => l && !l.startsWith("#")).map(l => new URL(l, key).href),
                     ...[...text.matchAll(/URI="([^"]+)"/g)].map(m => new URL(m[1], key).href)];
        const res = [...text.matchAll(/RESOLUTION=\d+x(\d+)/g)].map(m => +m[1]);
        if (res.length) item.label = `All qualities, up to ${Math.max(...res)}p`;
      } else if (/#EXT-X-TARGETDURATION/.test(text)) {
        item.label = "Single-quality playlist";
      }
    } catch (e) {}
  }
  // file it under the page the tab is on *now* (checked after the playlist fetch,
  // so a site that changes its URL right after starting the video is caught too)
  try { tab = await chrome.tabs.get(tabId); } catch (e) { return; }
  let url = tab.url;
  const ls = tabs[tabId] && tabs[tabId].lastSwitch;
  if (ls && ls.ok && url === ls.from && item.found >= ls.at - 2000) url = ls.to;  // started just before an in-page switch
  const page = pageState(tabId, url, url === tab.url ? tab.title : "");
  if (!tabs[tabId].lastSwitch || url === tab.url) tabs[tabId].current = tab.url;
  if (page.items[key] || page.children.includes(key)) return;
  if (item.kids) {
    page.children.push(...item.kids);
    for (const k of item.kids) delete page.items[k];
    delete item.kids;
  }
  page.items[key] = item;
  page.ts = Date.now();
  tabs[tabId].lastPage = url;
  updateBadge(tabId);
  save();
  sendToBeam(page, [item]);
}

function currentPage(tabId, url) {
  const t = tabs[tabId];
  return t && url ? t.pages[url] : null;
}

function updateBadge(tabId, url) {
  const t = tabs[tabId];
  const p = t ? t.pages[url || t.current] : null;
  const n = p ? Object.values(p.items).filter(i => i.kind !== "sub").length : 0;
  chrome.action.setBadgeText({ tabId, text: n ? String(n) : "" });
  chrome.action.setBadgeBackgroundColor({ tabId, color: "#2d7fd1" });
}

// In-page episode switches (history.pushState / replaceState): the site often starts the
// new video a moment *before* changing the URL, so move videos found in the last 2 s to
// the new page, as long as the old page keeps an older video of its own.
chrome.webNavigation.onHistoryStateUpdated.addListener(d => {
  if (d.frameId !== 0) return;
  const t = tabs[d.tabId];
  const from = t && (t.lastPage || t.current);  // tabs.onUpdated may already have moved `current`
  if (!t || !from || from === d.url) return;
  const prev = t.pages[from];
  if (prev) {
    const all = Object.values(prev.items);
    const fresh = all.filter(i => Date.now() - (i.found || 0) < 2000);
    const older = all.filter(i => i.kind !== "sub" && Date.now() - (i.found || 0) >= 2000);
    // also catches videos still being looked at when the URL changed (see addItem)
    t.lastSwitch = { from, to: d.url, at: Date.now(), ok: older.length > 0 };
    if (fresh.length && older.length) {
      const np = pageState(d.tabId, d.url, "");
      for (const i of fresh) { delete prev.items[i.url]; np.items[i.url] = i; }
      sendToBeam(np, fresh, prev.url);
    }
  }
  t.current = d.url;
  updateBadge(d.tabId, d.url);
  save();
});

chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
  const t = tabs[tabId];
  if (info.url && t) {
    t.current = info.url;
    updateBadge(tabId, info.url);
    save();
  }
  if (info.title && t && t.pages[tab.url]) {
    t.pages[tab.url].title = info.title;
    save();
  }
});
chrome.tabs.onRemoved.addListener(tabId => { delete tabs[tabId]; save(); });

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg.type === "list") {
    const t = tabs[msg.tabId];
    const page = currentPage(msg.tabId, msg.url);
    const earlier = t ? Object.values(t.pages).filter(p => p.url !== msg.url && Object.keys(p.items).length)
      .sort((a, b) => b.ts - a.ts) : [];
    reply({ page, earlier });
  }
  return false;
});

// ---- magnet / .torrent links: right-click → "Stream on TV with Beam"
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({ id: "beam-torrent", title: "Stream on TV with Beam", contexts: ["link"],
    targetUrlPatterns: ["magnet:*", "*://*/*.torrent", "*://*/*.torrent?*"] });
});
async function sendTorrent(source) {
  const base = await beamBase();
  const r = await fetch(`${base}/api/torrent/add`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ source }) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || "Beam refused the link");
  // open (or focus) the Beam panel on the Torrents tab so a file can be picked
  const url = base.replace("127.0.0.1", "localhost") + "/#torrents";
  const [existing] = await chrome.tabs.query({ url: base.replace("127.0.0.1", "localhost") + "/*" });
  if (existing) { await chrome.tabs.update(existing.id, { active: true, url }); await chrome.tabs.reload(existing.id); }
  else await chrome.tabs.create({ url });
}
chrome.contextMenus.onClicked.addListener(info => {
  if (info.menuItemId === "beam-torrent") sendTorrent(info.linkUrl).catch(e => console.warn("Beam:", e.message));
});
chrome.runtime.onMessage.addListener((msg, _s, reply) => {
  if (msg.type === "torrent") { sendTorrent(msg.source).then(() => reply({ ok: true }), e => reply({ error: e.message })); return true; }
  return false;
});
