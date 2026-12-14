/* selftest.mjs: runs page.html's script in a minimal DOM, without a browser.
 *
 * It does three things:
 *   1. parses page.html and stands in for the browser with a few dozen lines of hand-written DOM stubs;
 *   2. intercepts fetch: by default it hits the real backend (besides `--page`, a running backend is needed),
 *      and swaps in scripted tree / events / preview responses when needed (generating, session change, instance 404);
 *   3. asserts one by one: tree rendering, increments, preview shown then removed, search highlight, send success/failure, instance gone,
 *      plus the sidebar's recent list / fold and expand / working dir, and the bottom budget input and stop.
 *
 * Run python3 dev/observer/ui/run.py; it prepares a throwaway environment.
 * This sends messages and changes the test registry; never point it at a real environment.
 */
import { existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const HERE = dirname(fileURLToPath(import.meta.url));
/* Repo root: walk up to the dir containing instance/init.py, so this also works from a release's dev/. */
const ROOT = (() => {
  let p = HERE;
  for (;;) {
    if (existsSync(join(p, "instance", "init.py"))) return p;
    const up = dirname(p);
    if (up === p) return HERE;
    p = up;
  }
})();
const PAGE = join(ROOT, "observer", "ui", "page.html");
if (!process.argv[2]) throw Error("run via python3 dev/observer/ui/run.py");
let BASE = process.argv[2].replace(/\/$/, "");
const rawFetch = globalThis.fetch;
const realFetch = (u, opts = {}) => rawFetch(String(u).startsWith("http") ? String(u) : BASE + u,
                                             { ...opts, signal: AbortSignal.timeout(8000) });

/* ── minimal DOM ──────────────────────────────────────────────── */

const ids = new Map();

class ClassList {
  constructor(el) { this.el = el; }
  _set() { return new Set(String(this.el.className || "").split(/\s+/).filter(Boolean)); }
  _write(s) { this.el.className = [...s].join(" "); }
  add(...c) { const s = this._set(); c.forEach(x => s.add(x)); this._write(s); }
  remove(...c) { const s = this._set(); c.forEach(x => s.delete(x)); this._write(s); }
  contains(c) { return this._set().has(c); }
  toggle(c, force) {
    const s = this._set(), on = force === undefined ? !s.has(c) : !!force;
    on ? s.add(c) : s.delete(c); this._write(s); return on;
  }
}

class TextNode {
  constructor(t) { this.nodeType = 3; this.nodeName = "#text"; this.parentNode = null; this.data = String(t); }
  get textContent() { return this.data; }
  set textContent(v) { this.data = String(v); }
  get nodeValue() { return this.data; }
  set nodeValue(v) { this.data = String(v); }
}

class Element {
  constructor(tag) {
    this.nodeType = 1; this.tagName = String(tag).toUpperCase(); this.childNodes = [];
    this.parentNode = null; this.className = ""; this.dataset = {}; this.style = {};
    this.attrs = {}; this.hidden = false; this.disabled = false; this.value = "";
    this.scrollTop = 0; this.scrollHeight = 0; this.clientHeight = 0;
    this.classList = new ClassList(this); this._listeners = {};
  }
  set id(v) { this.attrs.id = String(v); ids.set(String(v), this); }
  get id() { return this.attrs.id || ""; }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  get nodeName() { return this.tagName; }
  get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n.tagName === "BODY"; }
  appendChild(n) {
    if (n.nodeType === 11) { for (const c of [...n.childNodes]) this.appendChild(c); return n; }   // fragment: move its children
    if (n.parentNode) n.parentNode.removeChild(n);
    n.parentNode = this; this.childNodes.push(n); return n;
  }
  append(...ns) { for (const n of ns) this.appendChild(typeof n === "string" ? new TextNode(n) : n); }
  /* Search highlight wraps text nodes only (no element rebuild): needs replaceChild (the new node may be a fragment) and normalize */
  replaceChild(n, old) {
    const i = this.childNodes.indexOf(old);
    if (i < 0) return old;
    const add = n.nodeType === 11 ? [...n.childNodes] : [n];
    for (const c of add) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; }
    const j = this.childNodes.indexOf(old);
    this.childNodes.splice(j, 1, ...add);
    old.parentNode = null;
    return old;
  }
  normalize() {
    const out = [];
    for (const c of this.childNodes) {
      if (c.nodeType === 3) {
        if (c.data === "") { c.parentNode = null; continue; }
        const prev = out[out.length - 1];
        if (prev && prev.nodeType === 3) { prev.data += c.data; c.parentNode = null; continue; }
      } else if (c.normalize) c.normalize();
      out.push(c);
    }
    this.childNodes = out;
  }
  closest(sel) { for (let n = this; n && n.nodeType === 1; n = n.parentNode) if (n.matches(sel)) return n; return null; }
  removeChild(n) {
    const i = this.childNodes.indexOf(n);
    if (i >= 0) this.childNodes.splice(i, 1);
    n.parentNode = null; return n;
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  get textContent() { return this.childNodes.map(n => n.textContent).join(""); }
  set textContent(v) {
    for (const c of this.childNodes) c.parentNode = null;
    this.childNodes = [];
    if (v !== "") this.appendChild(new TextNode(v));
  }
  setAttribute(k, v) { if (k === "class") this.className = String(v); else this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(t, fn) { (this._listeners[t] ||= []).push(fn); }
  dispatch(t, ev) {
    const e = { type: t, target: this,
                preventDefault() {}, stopPropagation() {}, ...(ev || {}) };
    for (const fn of (this._listeners[t] || [])) fn.call(this, e);
    return e;
  }
  scrollIntoView() {}
  focus() {}
  /* Layout stub: in a real browser these numbers come from layout. Default: "not touching the screen edge";
     to test "flip when it sticks out of the screen" (narrow toolbar on the left), set `el._rect = {left: -50}`. */
  getBoundingClientRect() {
    return this._rect || {left: 100, top: 0, right: 258, bottom: 0, width: 158, height: 0};
  }
  /* One compound selector:`div.a.b` / `#id` / `.a[data-x="1"]` / `[data-z]` */
  _compound(sel) {
    const re = /^([a-zA-Z][\w-]*)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:=["']?([^"'\]]*)["']?)?\]/g;
    let m, used = 0;
    while ((m = re.exec(sel))) {
      if (m.index !== used) return false;
      used = re.lastIndex;
      if (m[1] && this.tagName !== m[1].toUpperCase()) return false;
      if (m[2] && this.id !== m[2]) return false;
      if (m[3] && !this.classList.contains(m[3])) return false;
      if (m[4]) {
        const k = m[4], v = k.startsWith("data-")
          ? this.dataset[k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())]
          : this.attrs[k];
        if (v === undefined || v === null) return false;
        if (m[5] !== undefined && String(v) !== m[5]) return false;
      }
    }
    return used === sel.length;
  }
  matches(sel) { return this._match(sel); }
  _match(sel) {
    return sel.split(",").some(one => {                       // comma: any one matches
      const parts = one.trim().split(/\s+/);                  // space: descendant
      if (!this._compound(parts[parts.length - 1])) return false;
      let k = parts.length - 2;
      for (let n = this.parentNode; n && k >= 0; n = n.parentNode) {
        if (n.nodeType === 1 && n._compound(parts[k])) k--;
      }
      return k < 0;
    });
  }
  _walk(out) { for (const c of this.children) { out.push(c); c._walk(out); } }
  querySelectorAll(sel) { const all = []; this._walk(all); return all.filter(e => e._match(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const docListeners = {};
const document = {
  hidden: false,
  createElement: (t) => new Element(t),
  createTextNode: (t) => new TextNode(t),
  createDocumentFragment() { const f = new Element("#document-fragment"); f.nodeType = 11; return f; },
  /* SHOW_TEXT only: collect everything first, in document order (the page also collects before changing) */
  createTreeWalker(root) {
    const list = [];
    const walk = (n) => { for (const c of n.childNodes) { if (c.nodeType === 3) list.push(c); else walk(c); } };
    walk(root);
    let i = 0;
    return { nextNode: () => list[i++] || null };
  },
  getElementById: (id) => ids.get(id) || null,
  // the page listens for click / keydown / visibilitychange on document; the stub keeps them so tests can fire them
  addEventListener(t, fn) { (docListeners[t] ||= []).push(fn); },
  dispatch(t, ev) { for (const fn of (docListeners[t] || [])) fn(ev || {}); },
  querySelectorAll(sel) { return body.querySelectorAll(sel); },
};

/* ── parse the <body> of page.html (simplified, good enough) ─────────────── */

const VOID = new Set(["meta", "link", "br", "hr", "img", "input", "source", "area", "base", "col"]);

function parseHTML(src) {
  const root = new Element("body");
  const stack = [root];
  const top = () => stack[stack.length - 1];
  let i = 0;
  while (i < src.length) {
    const lt = src.indexOf("<", i);
    if (lt < 0) break;
    if (lt > i) top().appendChild(new TextNode(src.slice(i, lt)));
    if (src.startsWith("<!--", lt)) { i = src.indexOf("-->", lt); i = i < 0 ? src.length : i + 3; continue; }
    if (src.startsWith("<!", lt)) { i = src.indexOf(">", lt) + 1; continue; }
    const gt = src.indexOf(">", lt);
    if (gt < 0) break;
    const raw = src.slice(lt + 1, gt);
    if (raw.startsWith("/")) {
      const name = raw.slice(1).trim().toLowerCase();
      for (let k = stack.length - 1; k > 0; k--) {
        if (stack[k].tagName.toLowerCase() === name) { stack.length = k; break; }
      }
      i = gt + 1; continue;
    }
    const m = /^([a-zA-Z0-9-]+)/.exec(raw);
    if (!m) { i = gt + 1; continue; }
    const name = m[1].toLowerCase();
    const el = new Element(name);
    const attrRe = /([a-zA-Z_:][-a-zA-Z0-9_:.]*)(?:\s*=\s*"([^"]*)")?/g;
    let a;
    while ((a = attrRe.exec(raw.slice(name.length)))) {
      const k = a[1].toLowerCase(), v = a[2] === undefined ? "" : a[2];
      if (k === "class") el.className = v;
      else if (k === "id") el.id = v;
      else if (k === "hidden") el.hidden = true;
      else if (k === "disabled") el.disabled = true;
      else el.attrs[k] = v;
    }
    top().appendChild(el);
    if (name === "script" || name === "style") {
      const close = src.indexOf("</" + name, gt + 1);
      const end = close < 0 ? src.length : src.indexOf(">", close) + 1;
      el.appendChild(new TextNode(src.slice(gt + 1, close < 0 ? src.length : close)));
      i = end; continue;
    }
    if (!VOID.has(name) && !raw.endsWith("/")) stack.push(el);
    i = gt + 1;
  }
  return root;
}

const html = readFileSync(PAGE, "utf8");
const body = parseHTML(html.slice(html.indexOf("<body")));
const script = html.slice(html.lastIndexOf("<script>") + 8, html.lastIndexOf("</script>"));

/* ── fetch stub: real backend by default, scripts take priority ───────────────────── */

const mk = (code, payload) => new Response(JSON.stringify(payload), {
  status: code, headers: { "Content-Type": "application/json; charset=utf-8" },
});

let previewReply = null;      // {kind, lines}: when non-null, preview always returns it
let eventsHook = null;        // async (url, opts) => {code, body} | null
let treeHook = null;
let inboxHook = null;

const TRACE = !!process.env.TRACE;
let sendCalls = 0;                           // how many times the page hit /send (used by [21] to count key presses)
let freshCalls = 0;                          // how many times the page hit /fresh (used by the confirm dialog section)
const sandboxFetch = async (url, opts = {}) => {
  const u = String(url);
  if (u.endsWith("/send")) sendCalls++;
  if (u.endsWith("/fresh")) freshCalls++;
  if (TRACE) console.log("   → " + u);
  let res;
  try {
    if (u.endsWith("/inbox") && inboxHook) {
      res = await inboxHook();
    } else if (u.includes("/preview") && previewReply) {
      const r = typeof previewReply === "function" ? await previewReply(u, opts) : previewReply;
      res = mk(200, r);
    } else if (u.includes("/events") && eventsHook) {
      const r = await eventsHook(u, opts);
      res = r ? mk(r.code, r.body) : await realFetch(BASE + u, opts);
    } else if (u.includes("/api/tree") && treeHook) {
      const r = await treeHook(u, opts);
      res = r ? mk(r.code, r.body) : await realFetch(BASE + u, opts);
    } else {
      res = await realFetch(BASE + u, opts);
    }
  } catch (e) {
    res = mk(500, { ok: false, error: String(e) });
  }
  if (TRACE) console.log("   ← " + res.status + " " + u);
  return res;
};

/* ── run the script ────────────────────────────────────────────────── */

let intervalFn = null;
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

const EXPORT = "\n;globalThis.__obs = { S, tick, select, doSend, renderInbox, highlightFeed, gotoMatch, updateInfo,"
             + " clearFeed, applyFold, renderRegistries,"
             + " feedEl, treeEl, pvEl, pvTitleEl, pvBodyEl, inputEl, searchEl, infoEl,"
             + " infoLineEl, budgetEl, budgetBoxEl, stopEl, scopeBtn, scopeMenuEl,"
             + " toastEl, connEl, foldBtn, menuEl, pauseBtn,"
             + " recentEl, recentListEl,"
             + " filePopEl, filePopNameEl, filePopBodyEl, scrimEl,"
             + " confirmPopEl, confirmTextEl, confirmOkEl, confirmCancelEl,"
             + " inboxHeadEl, inboxListEl, unreadEl, unreadTitleEl, unreadListEl, infoPopEl, fpMdBtn };";

globalThis.window = { addEventListener() {} };
globalThis.innerWidth = 1280; globalThis.innerHeight = 800;   // needed to position cards (the stub has no window)
const factory = new Function(
  "document", "fetch", "setInterval", "clearInterval", "setTimeout", "clearTimeout", "console",
  script + EXPORT,
);
factory(document, sandboxFetch,
        (fn) => { intervalFn = fn; return 1; }, () => {},
        setTimeout, clearTimeout, console);

const O = globalThis.__obs;

/* ── assertions ──────────────────────────────────────────────────── */

let pass = 0, fail = 0;
function t(name, cond, extra) {
  if (cond) { pass++; console.log("  ✓ " + name); }
  else { fail++; console.log("  ✗ " + name + (extra !== undefined ? " → " + extra : "")); }
}

const feedText = () => O.feedEl.textContent;
const evCount = () => O.feedEl.querySelectorAll(".ev").length;

async function realJSON(path) {
  const res = await realFetch(path);
  return { code: res.status, body: await res.json() };
}

/* tick has a busy guard: if the previous tick has not returned, the next one is skipped (by design).
   So wait until it is idle, run one tick, then wait for it to finish. */
async function settle(ms = 20000) {
  const t0 = Date.now();
  while (O.S.busy && Date.now() - t0 < ms) await sleep(25);
  await sleep(30);
}
async function tickNow() { await settle(); await O.tick(); await settle(); }

/* Wait until a condition holds (at most ms milliseconds). For assertions that wait for a callback after sending;
   a fixed sleep would eventually flake on a slow machine. */
async function waitFor(fn, ms = 3000) {
  const t0 = Date.now();
  while (!fn() && Date.now() - t0 < ms) await sleep(20);
}

/* ── go ──────────────────────────────────────────────────── */

console.log("selftest · page=" + PAGE + " · backend=" + BASE);

console.log("\n[1] parsing and startup");
const needIds = ["tree", "feed", "home", "conn", "count", "search",
                 "matchinfo", "prev", "next", "follow", "foldall", "foldmenu", "preview",
                 "preview-title", "preview-body", "unread", "unread-title", "unread-list",
                 "inbox-head", "inbox-list", "filepop", "filepop-name", "filepop-body",
                 "filepop-close", "text", "send", "toast",
                 "recent", "recent-list", "info", "budget", "budgetbox", "stop",
                 "scopebtn", "scopemenu", "root-scan", "side-toggle", "main"];
t("all " + needIds.length + " elements in page.html are claimed by the script",
  needIds.every(id => document.getElementById(id)),
  needIds.filter(id => !document.getElementById(id)).join(","));

await settle();
const treeRes = await realJSON("/api/tree");
const shown = treeRes.body.instances;
t("the tree renders every instance the backend returned", O.treeEl.querySelectorAll(".row").length === shown.length,
  O.treeEl.querySelectorAll(".row").length + " vs " + shown.length);
t("indent follows depth (no margin at top level, margin for children)",
  O.treeEl.querySelectorAll(".row")[0].style.marginLeft === "0px"
  && (shown.some(i => i.depth > 0)
      ? O.treeEl.querySelectorAll(".row").some(r => r.style.marginLeft !== "0px") : true));
t("instance cards keep a text status, including idle and running", O.treeEl.querySelectorAll(".row").every(r => r.querySelector(".stext").textContent.length > 0));
t("the first instance is selected by default", O.S.selected === shown[0].name, O.S.selected);
t("every row shows `inbox n` (0 included)",
  O.treeEl.querySelectorAll(".badge").filter(b => /^\d+$/.test(b.textContent)).length === shown.length,
  O.treeEl.querySelectorAll(".badge").filter(b => /^\d+$/.test(b.textContent)).length + " vs " + shown.length);
t("the info line shows that instance's figures", /tokens/.test(O.infoLineEl.textContent)
  && (shown[0].session ? O.infoLineEl.textContent.includes(shown[0].session.slice(0, 7)) : true),
  O.infoLineEl.textContent);

console.log("\n[2] event stream and incremental fetch (blocks)");
/* Tool results are paired into tool units and get no card of their own; count them by the same rule here.
   The pairing key is the id (the result's `tool_use_id` = the call's `call_id`), not arrival order. */
function countCardless(events) {
  let open = [], cardless = 0;
  for (const e of events) {
    if (e.type === "assistant_message") open = open.filter(Boolean);   // id-less calls (old data) of the previous batch never get theirs; calls with ids keep waiting
    let shown = 0, absorbed = 0;
    for (const b of (e.blocks || [])) {
      if (b.kind === "head" && e.type === "assistant_message") continue;
      if (b.kind === "tool_use") { open.push(b.call_id || null); shown++; continue; }
      if (b.kind === "tool_result") {
        const at = b.tool_use_id ? open.indexOf(b.tool_use_id)
                                 : open.indexOf(null);         // only old data without ids falls back to order
        if (at >= 0) { open.splice(at, 1); absorbed++; continue; }
      }
      shown++;
    }
    if (!shown && absorbed) cardless++;
  }
  return cardless;
}
const evRes = await realJSON("/api/instance/" + encodeURIComponent(shown[0].name) + "/events?after=0");
if (evRes.body.events.length) {
  const cardless = countCardless(evRes.body.events);
  t("events are rendered one by one (results paired into tool units get no card)",
    evCount() === evRes.body.events.length - cardless,
    evCount() + " vs " + evRes.body.events.length + "−" + cardless);
  // whether this round has tool calls decides if this part can be checked (.s5 history may have none)
  const evCalls = evRes.body.events.reduce((n, e) =>
    n + (e.blocks || []).filter(b => b.kind === "tool_use").length, 0);
  const units = O.feedEl.querySelectorAll(".tool-unit").filter(u => !u.classList.contains("orphan"));
  if (evCalls) {
    t("tool calls form units, with the command inside", units.length === evCalls
      && units.every(u => u.querySelector(".k-tool_use")),
      units.length + " units / " + evCalls + " calls in events");
    const allRes = O.feedEl.querySelectorAll(".k-tool_result");
    const inUnit = O.feedEl.querySelectorAll(".tool-unit")
                    .reduce((n, u) => n + u.querySelectorAll(".k-tool_result").length, 0);
    t("all tool results sit inside tool units, none outside",
      allRes.length === inUnit && allRes.length > 0,
      allRes.length + " results, in units: " + inUnit);
  } else {
    t("(no tool calls for this instance this round; skipping tool unit checks)", true);
  }
  const firstBlk = (evRes.body.events[0].blocks || [])[0];
  const stripped = String(firstBlk && firstBlk.text || "")
                     .replace(/^\[\d+\]\s*\d{1,2}:\d{2}:\d{2}\s*/, "")
                     .replace(/^(?:wake|唤醒)[\s\u3000]*/, "");   // legacy (pre-English) input
  t("blocks appear verbatim (timestamp moved to the right column, repeated wake label removed)",
    !!firstBlk && feedText().includes(stripped), JSON.stringify(stripped));
  const shownBlocks = evRes.body.events.reduce((n, e) =>
    n + (e.blocks || []).filter(b => {
      if (e.type === "user_message") return b.kind !== "head" && b.kind !== "file";
      if (e.type === "assistant_message" && b.kind === "head") return false;
      return true;
    }).length, 0);
  t("blocks render per event.blocks (head stays out of the body; a wake keeps only file names, no file blocks)",
    O.feedEl.querySelectorAll(".blk").length === shownBlocks,
    O.feedEl.querySelectorAll(".blk").length + " vs " + shownBlocks);
  const bodyText = O.feedEl.querySelectorAll(".ev-body").map(e => e.textContent).join("\n");
  t("the body column has no '[seq] timestamp'", !/\[\d+\]\s*\d\d:\d\d:\d\d/.test(bodyText), bodyText.slice(0, 80));
  const cards = O.feedEl.querySelectorAll(".ev");
  const wakes = O.feedEl.querySelectorAll(".ev-wake");
  const metas = O.feedEl.querySelectorAll(".ev-meta");
  t("every regular card has a right column with #seq + time",
    metas.length === cards.length - wakes.length && metas.length > 0
    && metas.every(m => /#\d+/.test(m.textContent) && /\d\d:\d\d:\d\d/.test(m.textContent)),
    metas.length + " vs " + (cards.length - wakes.length));
  t("wake events are drawn as dividers, metadata on the middle line",
    wakes.length === evRes.body.events.filter(e => e.type === "user_message").length
    && (wakes.length === 0
        || (wakes[0].querySelector(".wake-label").textContent === "Wake"
            && /#\d+/.test(wakes[0].querySelector(".wake-meta").textContent)
            && wakes[0].classList.contains("collapsed"))),
    wakes.length);
  t("the after cursor advanced to last_seq", O.S.after === evRes.body.last_seq, O.S.after);
  const before = evCount();
  await tickNow();
  t("no re-render when there are no new events", evCount() === before, evCount());
} else {
  t("(this instance has no events; skipping render checks)", true);
}

console.log("\n[3] preview: shown → removed");
previewReply = { instance: O.S.selected, kind: "stream", blocks: [
  { kind: "thinking", text: "(thinking) I am pondering", folded: "[thought 1 line]", fold: false,
    chars: 12, lines: 1, streaming: true },
  { kind: "text", text: "streaming words…", folded: "[text 1 line]", fold: false,
    chars: 5, lines: 1, streaming: true },
] };
await tickNow();
t("the preview shows when kind is non-null", O.pvEl.hidden === false);
t("the preview has a label distinct from the event stream", /Generating|Tool/.test(O.pvTitleEl.textContent), O.pvTitleEl.textContent);
t("preview blocks are rendered", O.pvBodyEl.textContent.includes("streaming words…")
  && O.pvBodyEl.textContent.includes("I am pondering"), O.pvBodyEl.textContent);
previewReply = { instance: O.S.selected, kind: null, blocks: [] };
await tickNow();
t("the preview hides once kind turns null", O.pvEl.hidden === true);
previewReply = null;

console.log("\n[4] search: highlight and jump only");
// pick a word from text **actually on screen** (.s5 data gets rewritten by real runs; a hard-coded word would stop matching)
const visible = O.feedEl.querySelectorAll(".blk-text").map(e => e.textContent).join(" ");
O.searchEl.value = visible.toLowerCase().includes("inbox")
  ? "inbox" : ((visible.match(/\S/) || [""])[0]);
O.highlightFeed();
const marks = O.feedEl.querySelectorAll("mark");
t("a word that is on screen is found (" + JSON.stringify(O.searchEl.value) + ")",
  !!O.searchEl.value && marks.length > 0, marks.length);
t("shows the match count", /\d+\/\d+/.test(O.infoEl.textContent), O.infoEl.textContent);
const activeMarks = () => O.feedEl.querySelectorAll("mark").filter(m => m.classList.contains("active"));
if (marks.length > 1) {
  O.gotoMatch(1);
  t("after a jump the current match is active", O.feedEl.querySelectorAll("mark")[1].classList.contains("active"));
  t("a jump makes only one match active", activeMarks().length === 1, activeMarks().length);
}
O.searchEl.value = "";
O.highlightFeed();
t("clearing the search removes every mark", O.feedEl.querySelectorAll("mark").length === 0);

console.log("\n[4b] all-conversation search: ↑↓ across instances");
/* Usually only the first instance has a conversation; others may be empty. Pick a word really on A's screen and script
   a conversation containing it for another instance B, so "next from A's last match" must cross to B. */
const instA = O.S.selected;
const instB = (O.S.tree.find(i => i.name !== instA) || {}).name;
const aText = [...O.feedEl.querySelectorAll(".blk-text")].map(e => e.textContent).join(" ");
const probe = /inbox/.test(aText) ? "inbox" : ((aText.match(/[A-Za-z0-9_\u4e00-\u9fa5]{2,}/) || ["probe"])[0]);
eventsHook = async (u) => {
  if (instB && u.includes("/instance/" + encodeURIComponent(instB) + "/")) {
    return { code: 200, body: {
      session: "cross-b-0000000000000000000000000000", last_seq: 1,
      events: [{ type: "assistant_message", seq: 1, ts: Math.floor(Date.now() / 1000),
                 blocks: [{ kind: "text", text: probe + " and " + probe }] }],
    } };
  }
  return null;                                  // other instances use the real backend
};
O.S.scope = "all-full";
O.searchEl.value = probe;
O.highlightFeed();
await sleep(300);
const kA = O.feedEl.querySelectorAll("mark").length;
t("all-conversation search counts the current instance's matches", kA > 0, kA);
t("no other instance logs are read before ↑↓ is pressed (fetched on demand)",
  !O.S.allHitsKey, JSON.stringify(O.S.allHitsKey));
O.gotoMatch(kA);                                 // past A's end: only now fetch the whole tree and switch to B
await sleep(900);
t("other instances count toward all-conversation (B: " + instB + ")",
  O.S.allHits.some(h => h.name === instB && h.count === 2),
  JSON.stringify(O.S.allHits));
t("next from A's last match → switches to B", O.S.selected === instB, O.S.selected);
const marksB = O.feedEl.querySelectorAll("mark");
t("lands on B's first match", marksB.length === 2 && marksB[0].classList.contains("active"),
  marksB.length + " matches / active=" + [...marksB].findIndex(m => m.classList.contains("active")));
t("the info line says which instance this is", /instance \d+\/\d+/.test(O.infoEl.textContent), O.infoEl.textContent);
O.gotoMatch(-1);                                 // back from B's first match: should return to A's last
await sleep(700);
t("previous from B's first match → back to A", O.S.selected === instA, O.S.selected);
t("back on A at its last match", O.feedEl.querySelectorAll("mark").length === kA && O.S.matchIndex === kA - 1,
  O.feedEl.querySelectorAll("mark").length + " matches / idx=" + O.S.matchIndex);
eventsHook = null;
O.searchEl.value = "";
O.S.scope = "this-full";
O.highlightFeed();

console.log("\n[5] session changed → clear and redraw");
const beforeText = feedText();
eventsHook = async (u, opts) => {
  const real = await realFetch(BASE + u, opts);
  const payload = await real.json();
  payload.session = "deadbeefdeadbeefdeadbeefdeadbeef";
  eventsHook = null;                       // only once
  return { code: 200, body: payload };
};
const prevN = O.S.after, prevTs = O.S.lastTs;   // previous conversation: how many events, when last active
O.S.session = "0123456789abcdef0123456789abcdef";
await tickNow();
t("the toast says 'new conversation'", /new conversation/.test(O.toastEl.textContent), O.toastEl.textContent);
const pad2 = (n) => String(n).padStart(2, "0");
const clockOf = (ts) => { const d = new Date(ts * 1000);
  return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds()); };
t("the toast tells how many events the previous conversation had",
  prevN ? O.toastEl.textContent.includes("Previous conversation: " + prevN + " events")
        : O.toastEl.textContent.includes("Previous conversation was empty"),
  "previous: " + prevN + " events / " + O.toastEl.textContent);
t("the toast tells when the previous conversation was last active",
  !prevTs || O.toastEl.textContent.includes(clockOf(prevTs)),
  "prevTs=" + prevTs + " / " + O.toastEl.textContent);
const after = await realJSON("/api/instance/" + encodeURIComponent(O.S.selected) + "/events?after=0");
t("after redraw all events are there (absorbed result events are not cards)",
  evCount() === after.body.events.length - countCardless(after.body.events)
  || after.body.events.length === 0,
  evCount() + " vs " + after.body.events.length);
t("after redraw the session matches the backend's current value", O.S.session === after.body.session, O.S.session);
void beforeText;

console.log("\n[6] send: success / empty text rejected");
const target = O.S.tree.find(i => i.name === "managerA") ? "managerA" : O.S.selected;
const inboxDir = join(O.S.tree.find(i => i.name === target).path, "inbox");
const beforeFiles = new Set(readdirSync(inboxDir));
O.select(target);
await settle();
// this send only tests delivery to inbox: selftest starts the backend with AAIO_TEST_NO_POKE=1 so the instance is not woken (it would move the file away)
O.inputEl.value = "a line from selftest";
await O.doSend();
await settle();
const newFiles = readdirSync(inboxDir).filter(f => !beforeFiles.has(f));
t("the toast reports success after sending", /Sent to/.test(O.toastEl.textContent), O.toastEl.textContent);
t("the input is cleared", O.inputEl.value === "");
t("the instance's inbox/ really has one more file", newFiles.length === 1, newFiles.join(","));
const cached = newFiles[0] ? readFileSync(join(inboxDir, newFiles[0]), "utf8") : "";
t("the file has to/from/budget headers + body", cached.includes("to: " + target)
  && cached.includes("a line from selftest"), cached.split("\n").slice(0, 4).join(" / "));

O.inputEl.value = "   ";
await O.doSend();
t("empty text is rejected by the front end, error shown", /Empty message/.test(O.toastEl.textContent), O.toastEl.textContent);
t("on failure the input is kept (not cleared)", O.inputEl.value === "   ", JSON.stringify(O.inputEl.value));
O.inputEl.value = "";

console.log("\n[7] instance disappears mid-poll (404)");
O.select(target);
await settle();
const name = O.S.selected;
eventsHook = async () => ({ code: 404, body: { ok: false, error: "no instance named " + name + " in the tree" } });
await tickNow();
t("tells the user the instance is gone", /no longer available/.test(feedText() + O.toastEl.textContent), feedText().slice(0, 60));
t("back to the list (nothing selected)", O.S.selected === null, O.S.selected);
t("the input is disabled too", O.inputEl.disabled === true);
eventsHook = null;
await settle();
t("after a tree refresh the list is there and stays unselected until the user clicks",
  O.treeEl.querySelectorAll(".row").length > 0 && O.S.selected === null, O.S.selected);
O.select(O.S.tree[0].name);
await settle();
t("one click selects it again", O.S.selected === O.S.tree[0].name, O.S.selected);

console.log("\n[8] an empty tree does not crash");
treeHook = async () => ({ code: 200, body: { home: "/nowhere", instances: [] } });
O.S.selected = null; O.S.userCleared = true;
await tickNow();
t("says the tree has no instances", /No instances yet/.test(O.treeEl.textContent), O.treeEl.textContent);
t("and suggests recruiting first", /recruit/.test(O.treeEl.textContent));
t("the info line falls back to 'nothing selected'", /Select an instance/.test(O.infoLineEl.textContent), O.infoLineEl.textContent);
treeHook = null;

console.log("\n[9] switching instances: in-flight responses must not land on the new view");
// race window = from "name taken (workerA1's events request sent)" to "response back".
// so wait for the hook to confirm the request is out, then switch; no sleep-based guessing.
let sawA1 = false;
eventsHook = async (u, opts) => {
  if (u.includes("/workerA1/events")) { sawA1 = true; await sleep(900); }
  return null;                               // just slow; the content is real
};
O.S.userCleared = false;
O.select("workerA1");
for (let i = 0; i < 100 && !sawA1; i++) await sleep(50);   // wait until workerA1's request is really sent
t("(workerA1's events request is sent)", sawA1);
O.select("managerB");                        // switch away while the response is in flight
await sleep(2500);                           // wait for all responses to land
t("managerB is selected", O.S.selected === "managerB", O.S.selected);
t("workerA1's events did not land on managerB's view", evCount() === 0, evCount() + " events");
t("the view shows 'no events yet'", /No events yet/.test(feedText()), feedText().slice(0, 70));
eventsHook = null;

console.log("\n[9b] same window: previews do not cross over; switching back and forth ends on the last one");
// (a) switch away while workerA1's preview is in flight; the preview must not show the old instance's content
let sawA1Pv = false;
previewReply = async (u) => {
  if (u.includes("/workerA1/preview")) {
    sawA1Pv = true;
    await sleep(900);
    return { instance: "workerA1", kind: "stream", lines: ["workerA1 preview, must not appear"] };
  }
  return { kind: null, lines: [] };
};
O.select("workerA1");
for (let i = 0; i < 100 && !sawA1Pv; i++) await sleep(50);
t("(workerA1's preview request is sent)", sawA1Pv);
O.select("managerB");
await sleep(2000);
t("the old instance's preview did not appear", O.pvEl.hidden === true, JSON.stringify(O.pvBodyEl.textContent.slice(0, 40)));
t("the preview has none of the old instance's content", !O.pvBodyEl.textContent.includes("must not appear"));
previewReply = null;

// (b) quick back and forth: A → B → A must end on A, showing A's own events
O.select("managerB");
await sleep(60);
O.select("workerA1");
await settle(8000);
const a1 = await realJSON("/api/instance/workerA1/events?after=0");
t("after switching back and forth it ends on the last one (workerA1)", O.S.selected === "workerA1", O.S.selected);
const a1Cardless = countCardless(a1.body.events);   // events paired into tool units get no card
t("shows workerA1's own events", evCount() === a1.body.events.length - a1Cardless,
  evCount() + " vs " + a1.body.events.length + "−" + a1Cardless);
t("the after cursor is its own last_seq too", O.S.after === a1.body.last_seq, O.S.after);

console.log("\n[11] wake divider / event cards / fold menu");
O.select(target);
await settle();
O.clearFeed("(test: clear first)");
O.S.after = 0;
const keepSession = O.S.session;
const shot = { instance: target, session: keepSession, session_status: "active", last_seq: 4,
  events: [
    { seq: 1, ts: 1760000000, type: "user_message", blocks: [
      { kind: "head", text: "[1] 12:34:56 唤醒  inbox has 2 files: a.md, b.md.",   // legacy (pre-English) input
        folded: "[1] 12:34:56 唤醒  inbox has 2 files: a.md, b.md.", fold: false, chars: 40, lines: 1 },   // legacy (pre-English) input
      { kind: "file", text: "  ── a.md(from user · budget 6)──\n    please look at X",
        folded: "[file a.md 1 line]", fold: false, chars: 40, lines: 2,
        name: "a.md", source: "draft", from: "user", budget: 6 },
      { kind: "file", text: "  ── b.md(from user · budget 6)──\n    and a second thing",
        folded: "[file b.md 1 line]", fold: false, chars: 36, lines: 2,
        name: "b.md", source: "draft", from: "user", budget: 6 },
    ] },
    { seq: 2, ts: 1760000005, type: "assistant_message", blocks: [
      { kind: "head", text: "[2] 12:35:05 model", folded: "[2] 12:35:05 model",
        fold: false, chars: 18, lines: 1 },
      { kind: "thinking", text: "(thinking deepseek) let me see what is going on",
        folded: "[thought 1 line]", fold: true, chars: 30, lines: 1, provider: "deepseek" },
      { kind: "text", text: "I will read both files first.", folded: "[text 1 line]", fold: false,
        chars: 12, lines: 1 },
      { kind: "tool_use", text: "  → bash  read the first\n  {\"command\": \"cat a.md\"}",
        folded: "[bash] read the first", fold: true, chars: 40, lines: 2,
        name: "bash", call_id: "call_1", description: "read the first" },
      { kind: "tool_use", text: "  → bash  read the second\n  {\"command\": \"cat b.md\"}",
        folded: "[bash] read the second", fold: true, chars: 40, lines: 2,
        name: "bash", call_id: "call_2", description: "read the second" },
    ] },
    { seq: 3, ts: 1760000008, type: "tool_result", blocks: [
      { kind: "tool_result", text: "[3] 12:35:08 result ✓ contents of b.md",
        folded: "[result 1 line]", fold: true, chars: 22, lines: 1,
        tool_use_id: "call_2", is_error: false, exit: 0 },
    ] },
    { seq: 4, ts: 1760000009, type: "tool_result", blocks: [
      { kind: "tool_result", text: "[4] 12:35:09 result ✓ contents of a.md",
        folded: "[result 1 line]", fold: true, chars: 22, lines: 1,
        tool_use_id: "call_1", is_error: false, exit: 0 },
    ] },
  ] };
// script: after=0 returns the four events above; later increments are empty (so fake events do not pile up every second)
eventsHook = async (u) => {
  const m = /after=(\d+)/.exec(u);
  if (m && Number(m[1]) > 0) {
    return { code: 200, body: { instance: target, session: keepSession, last_seq: 4, events: [] } };
  }
  return { code: 200, body: shot };
};
await tickNow();
const cardEls = O.feedEl.querySelectorAll(".ev");
t("both result events are paired into units, no cards of their own", cardEls.length === 2, cardEls.length);
const wakeEl = cardEls[0], asstEv = cardEls[1];

// wake: a divider; expanded it lists only file names
t("the wake is drawn as a divider (not a card)", wakeEl.classList.contains("ev-wake"), wakeEl.className);
t("the wake is folded by default", wakeEl.classList.contains("collapsed"));
t("the divider shows 'Wake' + #seq + time in the middle",
  wakeEl.querySelector(".wake-label").textContent === "Wake"
  && /#1/.test(wakeEl.querySelector(".wake-meta").textContent)
  && /\d\d:\d\d:\d\d/.test(wakeEl.querySelector(".wake-meta").textContent),
  wakeEl.querySelector(".wake-line").textContent);
t("the wake has no right column", !wakeEl.querySelector(".ev-meta"));
const wakeLine = wakeEl.querySelector(".wake-line");
wakeLine.dispatch("click");
const fileBtns = wakeEl.querySelectorAll(".wake-file");
t("expanded it lists file names, not contents",
  !wakeEl.classList.contains("collapsed") && fileBtns.length === 2
  && fileBtns[0].textContent.includes("a.md") && !wakeEl.textContent.includes("please look at X"),
  wakeEl.querySelector(".wake-files").textContent);
t("file names carry source and budget",
  /From user/.test(fileBtns[0].textContent) && /budget 6/.test(fileBtns[0].textContent),
  fileBtns[0].textContent);
t("the first expanded line is what the model received (legacy wake prefix stripped)",
  wakeEl.querySelector(".wake-said").textContent.startsWith("inbox has 2 files"),
  wakeEl.querySelector(".wake-said").textContent);

// file contents: clicking a file name opens the overlay
t("the overlay is closed by default", O.filePopEl.hidden === true);
fileBtns[0].dispatch("click");
t("clicking a file name opens the overlay at once, showing 'Loading…' first",
  O.filePopEl.hidden === false && O.filePopNameEl.textContent === "a.md"
  && O.filePopBodyEl.textContent === "Loading…",
  O.filePopBodyEl.textContent.slice(0, 40));
await waitFor(() => O.filePopBodyEl.textContent !== "Loading…");   // wait for it to fetch the original from /file
t("if the original cannot be fetched (a.md is scripted) it says 'Content unavailable'",
  O.filePopBodyEl.textContent === "Content unavailable", JSON.stringify(O.filePopBodyEl.textContent));
O.filePopEl.dispatch("click");
t("clicking inside the overlay does not close it", O.filePopEl.hidden === false);
O.filePopEl.querySelector("#filepop-close").dispatch("click");
t("clicking × closes the overlay", O.filePopEl.hidden === true);
wakeLine.dispatch("click");
t("another click folds it back into a line", wakeEl.classList.contains("collapsed"));

// tools: a call and its result form one unit
const units = O.feedEl.querySelectorAll(".tool-unit");
t("each of the two tools forms a unit", units.length === 2, units.length);
t("tools are folded by default to one line '[tool name] description'",
  units[0].classList.contains("collapsed")
  && units[0].querySelector(".tu-name").textContent === "[bash] read the first",
  units[0].querySelector(".tu-name").textContent);
t("results pair into their own unit by id (they arrive in reverse call order and still do not cross)",
  units[0].querySelectorAll(".k-tool_result").length === 1
  && units[0].textContent.includes("contents of a.md")
  && units[1].textContent.includes("contents of b.md"),
  units[0].textContent.slice(0, 50) + " | " + units[1].textContent.slice(0, 50));
t("a unit with its result is marked ✓", units[0].querySelector(".tu-state").textContent === "✓",
  units[0].querySelector(".tu-state").textContent);
units[0].querySelector(".tu-head").dispatch("click");
t("expanded, it splits into command and result blocks",
  !units[0].classList.contains("collapsed")
  && units[0].querySelector(".k-tool_use").textContent.includes("cat a.md")
  && units[0].querySelector(".k-tool_result").textContent.includes("contents of a.md"),
  units[0].textContent.slice(0, 60));
units[0].querySelector(".tu-head").dispatch("click");
t("another click folds it back to one line", units[0].classList.contains("collapsed"));

// assistant card: body left / metadata right; the body does not fold
t("the assistant 'model' head takes no line of its own (thinking + text + two command/result pairs)",
  asstEv.querySelectorAll(".blk").length === 6, asstEv.querySelectorAll(".blk").length);
t("the body column has no '[2] 12:35:05'",
  !/\[\d+\]/.test(asstEv.querySelector(".ev-body").textContent),
  asstEv.querySelector(".ev-body").textContent);
t("the right column is #2 + time", asstEv.querySelector(".ev-seq").textContent === "#2"
  && /\d\d:\d\d:\d\d/.test(asstEv.querySelector(".ev-time").textContent),
  asstEv.querySelector(".ev-meta").textContent);
const textBlk = asstEv.querySelector(".k-text");
t("body text does not fold (neither canfold nor foldable)",
  !textBlk.classList.contains("canfold") && !textBlk.classList.contains("foldable"),
  textBlk.className);
t("body text shows verbatim", asstEv.textContent.includes("I will read both files first."));

// thinking block: clicking it still folds it
const thinkBlk = asstEv.querySelector(".k-thinking");
const thinkTxt = thinkBlk.querySelector(".blk-text");
t("thinking is folded by default per the backend's fold:true",
  thinkBlk.classList.contains("foldable") && thinkBlk.classList.contains("collapsed"),
  thinkBlk.className);
t("folded, it shows the backend's folded line", thinkTxt.textContent === "[thought 1 line]", thinkTxt.textContent);
thinkBlk.dispatch("click");
t("clicking the thinking block itself expands it", !thinkBlk.classList.contains("collapsed")
  && thinkTxt.textContent.includes("let me see what is going on"), thinkTxt.textContent);
thinkBlk.dispatch("click");

// fold menu: just three items
const itemOf = (kind) => O.menuEl.querySelectorAll(".mi").find(i => i.dataset.kind === kind);
t("the fold menu is closed by default", O.menuEl.hidden === true);
O.foldBtn.dispatch("click");
t("clicking 'Fold ▾' opens the submenu", O.menuEl.hidden === false);
const menuItems = O.menuEl.querySelectorAll(".mi").filter(i => i.dataset.kind);
t("only three fold kinds: thinking / tool / wake (text and files do not fold)",
  menuItems.map(i => i.dataset.kind).join(",") === "thinking,tool,wake",
  menuItems.map(i => i.dataset.kind).join(","));
t("the menu also has a 'Markdown' toggle (how body text is shown)",
  O.menuEl.querySelectorAll(".mi").some(i => !i.dataset.kind && /Markdown/.test(i.textContent)));
t("'Thinking' is marked folded in the menu", /Folded/.test(itemOf("thinking").textContent), itemOf("thinking").textContent);
itemOf("thinking").dispatch("click");
t("turning off 'Thinking' → shown thinking blocks expand",
  !thinkBlk.classList.contains("collapsed") && /Open/.test(itemOf("thinking").textContent),
  itemOf("thinking").textContent);
itemOf("thinking").dispatch("click");
t("turning it back on → thinking blocks fold again", thinkBlk.classList.contains("collapsed"));
t("'Tools' is marked folded in the menu", /Folded/.test(itemOf("tool").textContent), itemOf("tool").textContent);
itemOf("tool").dispatch("click");
t("turning off 'Tools' → both units expand",
  !units[0].classList.contains("collapsed") && !units[1].classList.contains("collapsed"));
itemOf("tool").dispatch("click");
t("back on → both fold again",
  units[0].classList.contains("collapsed") && units[1].classList.contains("collapsed"));
O.foldBtn.dispatch("click");
t("clicking the button again closes the menu", O.menuEl.hidden === true);

// narrow screen: the toolbar starts at the left, so buttons like "filter / fold" sit left and a menu with the default `right:0` sticks out on the left
// (this is what the user reported). The stub sets the rect to "sticking out"; the button should flip it to left-aligned.
O.menuEl._rect = {left: -120, top: 0, right: 38, bottom: 0, width: 158, height: 0};
O.foldBtn.dispatch("click");
t("a fold menu sticking out of the screen flips (left-aligned)",
  O.menuEl.style.left === "0" && O.menuEl.style.right === "auto", JSON.stringify(O.menuEl.style));
O.foldBtn.dispatch("click");
O.menuEl._rect = undefined;                 // wide screen: leave it alone
O.foldBtn.dispatch("click");
t("if it does not stick out it keeps the default (right-aligned)",
  !O.menuEl.style.left && !O.menuEl.style.right, JSON.stringify(O.menuEl.style));
O.foldBtn.dispatch("click");

// the search scope menu ("this conversation, full / text only") works the same: it sits after the search box, further left on narrow screens.
O.scopeMenuEl._rect = {left: -120, top: 0, right: 38, bottom: 0, width: 158, height: 0};
O.scopeBtn.dispatch("click");
t("the search scope menu also flips when sticking out",
  O.scopeMenuEl.hidden === false && O.scopeMenuEl.style.left === "0",
  JSON.stringify(O.scopeMenuEl.style));
O.scopeMenuEl.dispatch("click");            // a click inside the menu is not an outside click
t("clicking inside the menu keeps it open", O.scopeMenuEl.hidden === false);
document.dispatch("click");
t("clicking elsewhere closes it", O.scopeMenuEl.hidden === true);
O.scopeMenuEl._rect = undefined;

// unrecognized result id: not forced onto a nearby tool, it gets its own card
console.log("\n[11b] a result whose tool_use_id matches no call");
const orphan = {
  instance: target, session: keepSession, session_status: "active", last_seq: 91,
  events: [
    { seq: 90, ts: 1760000010, type: "assistant_message", blocks: [
      { kind: "head", text: "[90] 12:36:10 model", folded: "[90] 12:36:10 model",
        fold: false, chars: 18, lines: 1 },
      { kind: "tool_use", text: "  → bash  check only this one\n  {\"command\": \"ls\"}",
        folded: "[bash] check only this one", fold: true, chars: 30, lines: 2,
        name: "bash", call_id: "call_7", description: "check only this one" },
    ] },
    { seq: 91, ts: 1760000011, type: "tool_result", blocks: [
      { kind: "tool_result", text: "[91] 12:36:11 result ✓ result of a call elsewhere",
        folded: "[result 1 line]", fold: true, chars: 24, lines: 1,
        tool_use_id: "call_8", is_error: false, exit: 0 },
    ] },
  ] };
eventsHook = async (u) => {
  const m = /after=(\d+)/.exec(u);
  if (m && Number(m[1]) > 0) {
    return { code: 200, body: { instance: target, session: keepSession, last_seq: 91, events: [] } };
  }
  return { code: 200, body: orphan };
};
O.S.session = keepSession;
O.S.after = 0;
O.clearFeed();
await tickNow();
const orphanCards = O.feedEl.querySelectorAll(".ev");
const loneUnit = O.feedEl.querySelector(".tool-unit");
const orphanUnit = O.feedEl.querySelector(".tool-unit.orphan");
t("a result with an unknown id is not absorbed and gets its own card", orphanCards.length === 2, orphanCards.length);
t("the nearby tool does not get someone else's result",
  !!loneUnit && loneUnit.querySelectorAll(".k-tool_result").length === 0
  && !loneUnit.textContent.includes("result of a call elsewhere"),
  loneUnit ? loneUnit.textContent.slice(0, 60) : "(no tool unit)");
t("the unrecognized result shows on its own in the stream", O.feedEl.textContent.includes("result of a call elsewhere"));
t("…as a folded unit of its own (a large output does not spread across the stream)",
  !!orphanUnit && orphanUnit.classList.contains("collapsed") && orphanUnit !== loneUnit
  && orphanUnit.textContent.includes("result of a call elsewhere")
  && orphanUnit.querySelector(".tu-state").textContent === "✓",
  orphanUnit ? orphanUnit.className : "(no orphan unit)");

// late result: official codex keeps a slow command running while the model goes on; claude splits parallel calls into
// one assistant_message each. The result must still find its call across later assistant_messages.
console.log("\n[11c] a result that arrives after later assistant_messages");
const lateShot = {
  instance: target, session: keepSession, session_status: "active", last_seq: 84,
  events: [
    { seq: 80, ts: 1760000020, type: "assistant_message", blocks: [
      { kind: "tool_use", text: "  → shell  slow build", folded: "[shell] slow build", fold: true,
        chars: 20, lines: 1, name: "shell", call_id: "slow_1" } ] },
    { seq: 81, ts: 1760000021, type: "assistant_message", blocks: [
      { kind: "tool_use", text: "  → shell  quick look", folded: "[shell] quick look", fold: true,
        chars: 20, lines: 1, name: "shell", call_id: "quick_2" } ] },
    { seq: 82, ts: 1760000022, type: "tool_result", blocks: [
      { kind: "tool_result", text: "result ✓ quick output", folded: "[result 1 line]", fold: true,
        chars: 20, lines: 1, tool_use_id: "quick_2", name: "shell", is_error: false } ] },
    { seq: 83, ts: 1760000030, type: "assistant_message", blocks: [
      { kind: "text", text: "still waiting for the build", folded: "[text 1 line]", fold: false, chars: 20, lines: 1 } ] },
    { seq: 84, ts: 1760000040, type: "tool_result", blocks: [
      { kind: "tool_result", text: "result ✓ BIG BUILD LOG", folded: "[result 1 line]", fold: true,
        chars: 20, lines: 1, tool_use_id: "slow_1", name: "shell", is_error: false } ] },
  ] };
eventsHook = async (u) => {
  const m = /after=(\d+)/.exec(u);
  if (m && Number(m[1]) > 0) return { code: 200, body: { instance: target, session: keepSession, last_seq: 84, events: [] } };
  return { code: 200, body: lateShot };
};
O.S.session = keepSession;
O.S.after = 0;
O.clearFeed();
await tickNow();
const lateUnits = O.feedEl.querySelectorAll(".tool-unit");
t("both late and on-time results are absorbed (3 assistant cards, no result cards, no orphans)",
  O.feedEl.querySelectorAll(".ev").length === 3 && !O.feedEl.querySelector(".tool-unit.orphan"),
  O.feedEl.querySelectorAll(".ev").length);
t("the late result lands in its own call's unit",
  lateUnits.length === 2 && lateUnits[0].textContent.includes("BIG BUILD LOG")
  && !lateUnits[1].textContent.includes("BIG BUILD LOG") && lateUnits[1].textContent.includes("quick output"),
  lateUnits.map(u => u.textContent.slice(0, 40)).join(" | "));
t("the late unit says when its result arrived",
  lateUnits[0].classList.contains("late") && /#84/.test(lateUnits[0].querySelector(".tu-state").title)
  && !lateUnits[1].classList.contains("late"),
  lateUnits[0].querySelector(".tu-state").title);

// back to real data: the user's "Tools: folded" also applies to newly rendered real units
eventsHook = null;
O.S.session = keepSession;
O.S.after = 0;
O.clearFeed();
await tickNow();
t("without the script, real events are fetched again", evCount() > 0, evCount());
const realUnits = O.feedEl.querySelectorAll(".tool-unit");
if (realUnits.length) {
  t("the user's 'Tools: folded' applies to freshly rendered real units",
    realUnits.every(u => u.classList.contains("collapsed")), realUnits.length + " units");
} else {
  t("(no tool calls in the real events this round; skipped)", true);
}

console.log("\n[12] inbox panel: what is left on disk");
O.select(target);
await settle();
const ibxRes = await realJSON("/api/instance/" + encodeURIComponent(target) + "/inbox");
await tickNow();
const ibxEls = O.inboxListEl.querySelectorAll(".ibx");
t("the inbox panel lists every file the backend returned", ibxEls.length === ibxRes.body.files.length,
  ibxEls.length + " vs " + ibxRes.body.files.length);
t("the heading shows count / read_count",
  O.inboxHeadEl.textContent.includes("inbox " + ibxRes.body.count), O.inboxHeadEl.textContent);
if (ibxEls.length) {
  const f0 = ibxRes.body.files[0];
  document.dispatch("click");                       // close any overlay that may be open
  t("the overlay is closed by default", O.filePopEl.hidden === true, String(O.filePopEl.hidden));
  // pick one **sent by the observer itself** (it has a draft, so it surely has headers) to view the full original
  const fU = ibxRes.body.files.find(f => f.kind === "user") || f0;
  const node = ibxEls[ibxRes.body.files.indexOf(fU)] || ibxEls[0];
  node.dispatch("click");
  t("clicking an entry → the overlay opens at once ('Loading…' first)",
    O.filePopEl.hidden === false && O.filePopBodyEl.textContent === "Loading…",
    JSON.stringify(O.filePopBodyEl.textContent));
  t("the overlay title is the file name", O.filePopNameEl.textContent === fU.name, O.filePopNameEl.textContent);
  await sleep(300);                                 // wait for the full original from /file
  const fileRes = await realJSON("/api/instance/" + encodeURIComponent(target)
                                 + "/file?name=" + encodeURIComponent(fU.name));
  if (fileRes.body.text) {
    // inbox messages are .md: rendered as Markdown by default, headers (to/from/budget) in a separate grey block; "Raw" shows the exact original
    const hdr = O.filePopBodyEl.querySelector(".fp-hdr");
    t("inbox messages render as Markdown, headers in a separate block",
      !!hdr && /(^|\n)to: /.test(hdr.textContent) && O.fpMdBtn.hidden === false,
      hdr ? JSON.stringify(hdr.textContent.slice(0, 60)) : "(no .fp-hdr)");
    O.fpMdBtn.dispatch("click");
    t("the fetched text is the full original (headers kept, not truncated)",
      O.filePopBodyEl.textContent === fileRes.body.text,
      JSON.stringify(O.filePopBodyEl.textContent.slice(0, 60)));
    t("all three headers are in the original: to: / from: / budget:",
      /(^|\n)to: /.test(O.filePopBodyEl.textContent)
        && /(^|\n)from: /.test(O.filePopBodyEl.textContent)
        && /(^|\n)budget: /.test(O.filePopBodyEl.textContent),
      JSON.stringify(String(O.filePopBodyEl.textContent).split("\n").slice(0, 4).join(" ⏎ ")));
  } else {
    t("(this file's original is no longer on disk; skipping original checks)", true);
  }
  t("status comes from the backend's state",
    O.inboxListEl.textContent.includes(f0.state === "read_pending" ? "Read" : "Unread"));
} else {
  t("(this instance's inbox is empty; skipping entry checks)", true);
}

console.log("\n[13] context usage");
const ctxRes = await realJSON("/api/instance/" + encodeURIComponent(target) + "/context");
await tickNow();
t("the info line includes context",
  /context /.test(O.infoLineEl.textContent), O.infoLineEl.textContent);
{
  const infoBtn = key => [...O.infoLineEl.querySelectorAll(".ibtn")].find(b => b.dataset.info === key);
  const ctxBtn = () => infoBtn("context");
  const detail = ctxBtn().title;
  t("the context hover breakdown has three parts + an estimate", /system.*tools.*events/.test(detail) && /Approx/.test(detail), detail);
  t("activity time no longer inherits the token breakdown", !/chars|tokens/.test(infoBtn("active").title) && !O.infoLineEl.title);
  t("the session hint shows the working dir", infoBtn("session").title.includes("Workspace:"));
  const row = O.S.tree.find(x => x.name === O.S.selected);
  const keepState = row.state, keepCtx = O.S.context;
  const fake = (expired) => ({ ...(ctxRes.body || {}), instance: O.S.selected, events: 3,
                               ttl_minutes: 17, last_event_ts: Date.now()/1000 - 120, estimate_tokens: 52400, expired });
  const show = (expired, state) => {
    row.state = state; O.S.context = fake(expired); O.S.infoSig = null; O.updateInfo();
    return ctxBtn() ? ctxBtn().textContent : "";
  };
  t("not expired: context shows the estimate as usual", show(false, "idle") === "context 52.4k", show(false, "idle"));
  t("activity time shows the threshold and time left per the instance TTL", /17 min.*inactivity/.test(infoBtn("active").title)
    && /15 min left/.test(infoBtn("active").title), infoBtn("active").title);
  t("expired and not running: context shows 0", show(true, "idle") === "context 0", show(true, "idle"));
  t("when expired the hover says 'new conversation on next wake-up'", /next wake-up/.test(infoBtn("active").title) && !/min left/.test(infoBtn("active").title), infoBtn("active").title);
  t("expired but this turn is running: shown as before", show(true, "request") === "context 52.4k", show(true, "request"));
  t("while running it promises no forced stop or countdown", /not be interrupted/.test(infoBtn("active").title) && !/min left/.test(infoBtn("active").title));
  row.state = keepState; O.S.context = keepCtx; O.S.infoSig = null; O.updateInfo();
}

console.log("\n[14] unread area: sent messages whose body is not yet read");
O.select(target);
await settle();
// this section needs a message that is delivered with its body not yet read. selftest runs with AAIO_TEST_NO_POKE=1 so the instance is not woken;
// otherwise it would log the message within a second and the unread entry would vanish, which is not what this section checks.
O.inputEl.value = "selftest unread echo";
await O.doSend();
t("a just-sent message echoes at once (no waiting for the poll)",
  O.unreadEl.hidden === false && O.unreadListEl.textContent.includes("selftest unread echo"),
  O.unreadListEl.textContent);
t("marked as the one we just sent", O.unreadListEl.querySelectorAll(".unread-item.mine").length === 1);
await tickNow();
const ibxNow = await realJSON("/api/instance/" + encodeURIComponent(target) + "/inbox");
const filesNow = ibxNow.body.files || [];
const mineUnread = filesNow.filter(f => f.state === "unread" && f.kind === "user");
const rows = O.unreadListEl.querySelectorAll(".unread-item");
t("the unread area lists only messages sent by the observer whose body is not yet read",
  rows.length === mineUnread.length, rows.length + " vs " + mineUnread.length);
t("the just-sent one is there (body visible)", O.unreadListEl.textContent.includes("selftest unread echo"),
  O.unreadListEl.textContent.slice(0, 60));
const unreadNames = O.unreadListEl.querySelectorAll(".unread-name").map(e => e.textContent);
t("each entry appears once in the unread area (the optimistic echo does not duplicate the backend list)",
  unreadNames.filter((n, i) => unreadNames.indexOf(n) !== i).length === 0,
  unreadNames.join(" | "));
const others = filesNow.filter(f => f.state === "unread" && f.kind !== "user");
if (others.length) {
  t("unread from elsewhere (" + others[0].kind + ") is not repeated under the event stream, only in the sidebar inbox panel",
    !O.unreadListEl.textContent.includes(others[0].name)
    && O.inboxListEl.textContent.includes(others[0].name), others[0].name);
} else {
  t("(this instance has no unread from elsewhere; skipped)", true);
}

{
  const snapshot = O.S.inbox;
  const f = mineUnread.find(f => f.text.includes("selftest unread echo"));
  for (const in_log of [true, false]) {
    for (const state of ["unread", "read_pending"]) {
      O.renderInbox({ count: 1, files: [{ ...f, state, in_log }] });
      const waiting = state === "unread";
      t("both places agree on pending, " + state + " / in_log=" + in_log,
        O.unreadEl.hidden === !waiting &&
        O.inboxListEl.querySelector(".ibx-state").textContent === (waiting ? "Unread" : "Read"));
    }
  }
  O.renderInbox({ count: 0, files: [] });
  t("after archiving both places clear together", O.unreadEl.hidden && !O.inboxListEl.querySelector(".ibx"));
  O.renderInbox(snapshot);
}

// hold back an /inbox response from before sending, send two in a row, then release the stale response.
{
  await settle();
  let release;
  const old = O.S.inbox;
  inboxHook = () => new Promise(resolve => { release = () => resolve(mk(200, old)); });
  const staleTick = O.tick(true);
  await waitFor(() => release);
  inboxHook = null;
  for (const text of ["burst one", "burst two"]) {
    O.inputEl.value = text;
    await O.doSend();
  }
  const both = () => ["burst one", "burst two"].every(text => O.unreadListEl.textContent.includes(text))
    && O.inboxListEl.querySelectorAll(".ibx").length === old.files.length + 2;
  t("two quick sends both echo in both places", both());
  release();
  await staleTick;
  t("a late stale snapshot does not remove new messages", both());
  await settle();
  t("still consistent once a fresh snapshot takes over", both());
}

console.log("\n[15] sidebar / bottom: recent / fold and expand / working dir / budget and stop");

// bottom: budget is an input (default 6, no upper limit); only integers >= 0, invalid input blocks sending
const typeBudget = (v) => { O.budgetEl.value = v; O.budgetEl.dispatch("input"); };
t("the budget input defaults to 6", O.budgetEl.value === "6" && O.S.budget === 6, O.budgetEl.value);
typeBudget("0");
t("0 → S.budget is 0 (notify only)", O.S.budget === 0 && !O.budgetBoxEl.classList.contains("bad"), String(O.S.budget));
typeBudget("250");
t("no upper limit: 250 is accepted", O.S.budget === 250 && !O.budgetBoxEl.classList.contains("bad"), String(O.S.budget));
for (const bad of ["-1", "2.5", "abc", "", "1e3", " "]) {
  typeBudget(bad);
  t("'" + bad + "' → invalid, box marked red", O.S.budget === null && O.budgetBoxEl.classList.contains("bad"),
    String(O.S.budget));
}
{
  const sent = [];
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (init && init.method === "POST" && /\/send$/.test(String(url))) sent.push(String(url));
    return realFetch(url, init);
  };
  O.inputEl.value = "this must not be sent";
  typeBudget("-3");
  await O.doSend();
  globalThis.fetch = realFetch;
  t("invalid budget: sending refused, no request made", sent.length === 0, String(sent.length));
  t("says what to enter", /non-negative integer/.test(O.toastEl.textContent), O.toastEl.textContent);
  t("the typed text is kept", O.inputEl.value === "this must not be sent", O.inputEl.value);
  O.inputEl.value = "";
}
typeBudget("6");
t("back to 6", O.S.budget === 6 && !O.budgetBoxEl.classList.contains("bad"), String(O.S.budget));
t("the stop button exists", !!O.stopEl, O.stopEl ? "yes" : "no");

// info line items are buttons; only context is wired to "new conversation", the rest are placeholders
await tickNow();
{
  const ibtns = () => O.infoLineEl.querySelectorAll(".ibtn");
  const btnOf = (k) => ibtns().find(b => b.dataset.info === k);
  // in a real browser a click **bubbles to document** (which has "click outside closes overlays"); the stub's dispatch does not bubble,
  // so fire it by hand. Missing this once let document close the confirm dialog right after it opened, so in practice it never showed.
  const clickInfo = (btn) => {
    let stopped = false;
    O.infoLineEl.dispatch("click", { target: btn, stopPropagation() { stopped = true; } });
    if (!stopped) document.dispatch("click");
  };
  t("every info line item is a button", ibtns().length >= 3, ibtns().length);
  t("context is one of them (always shown)", !!btnOf("context"), ibtns().map(b => b.textContent).join(" / "));
  const before = freshCalls;
  t("before clicking: the confirm dialog is closed", O.confirmPopEl.hidden === true);
  clickInfo(btnOf("context"));
  t("clicking context opens the 'start a new conversation?' dialog (not closed by document)",
    O.confirmPopEl.hidden === false && /Start a new conversation/.test(O.confirmTextEl.textContent),
    O.confirmTextEl.textContent + " / hidden=" + O.confirmPopEl.hidden);
  document.dispatch("click");
  t("clicking outside closes the open confirm dialog", O.confirmPopEl.hidden === true);
  clickInfo(btnOf("context"));
  O.confirmCancelEl.dispatch("click");
  t("cancel: dialog closes, no new conversation", O.confirmPopEl.hidden === true && freshCalls === before, String(freshCalls));
  clickInfo(btnOf("context"));
  O.confirmOkEl.dispatch("click");
  await sleep(300);
  t("confirm: a new conversation is really requested", freshCalls === before + 1, String(freshCalls));
  clickInfo(btnOf("tokens"));
  for (let k = 0; k < 30 && /Loading quota/.test(O.infoPopEl.textContent); k++) await sleep(100);   // quota is fetched asynchronously
  t("clicking tokens opens the quota card (no confirm dialog)",
    O.infoPopEl.hidden === false && O.confirmPopEl.hidden === true && /Session total/.test(O.infoPopEl.textContent),
    O.infoPopEl.textContent.slice(0, 80));
  t("the quota part either has numbers or quietly says 'unavailable' (no error)",
    /Quota unavailable|Reset:|Snapshot:/.test(O.infoPopEl.textContent), O.infoPopEl.textContent.slice(-80));
  document.dispatch("click");
  t("clicking outside closes the card", O.infoPopEl.hidden === true);
  clickInfo(btnOf("session"));
  t("clicking another info button (session): no action (placeholder)", O.confirmPopEl.hidden === true && O.infoPopEl.hidden === true);
  O.foldBtn.dispatch("click");
  O.scopeBtn.dispatch("click");
  t("opening scope menu closes an already-open fold menu (no stacking)",
    O.scopeMenuEl.hidden === false && O.menuEl.hidden === true);
  const prevSel = O.S.selected;
  const otherSel = (O.S.tree.find(i => i.name !== prevSel) || {}).name;
  if (otherSel) {
    O.select(otherSel);
    t("switching instances closes open menus/popups", O.scopeMenuEl.hidden === true);
    O.select(prevSel);
    await O.tick();
  }
}

const rowOf = (n) => O.treeEl.querySelectorAll(".row").find(r => r.dataset.name === n);

// working dir: only the dir name is shown, full path in the hover title; every deployed instance has one (conversation or not)
const baseName = (p) => String(p || "").replace(/[\/\\]+$/, "").split(/[\/\\]/).pop();
const deployed = O.S.tree.filter(i => i.workspace);
t("every deployed instance has a working dir (with or without a conversation, even in unknown state)",
  deployed.length === O.S.tree.length && deployed.length > 0,
  deployed.length + "/" + O.S.tree.length + " have one");
t("the backend gives the deploy dir, not the instance dir .aaio",
  deployed.every(i => !/\/\.aaio\/?$/.test(i.workspace)),
  (deployed.find(i => /\/\.aaio\/?$/.test(i.workspace)) || {}).workspace || "(all fine)");
if (deployed.length) {
  const one = deployed[0];
  const cwd = rowOf(one.name).querySelector(".cwd");
  t("the instance row shows only the dir name (not the whole path)",
    !!cwd && cwd.hidden === false && cwd.textContent === baseName(one.workspace)
      && cwd.textContent.indexOf("/") < 0,
    cwd ? JSON.stringify(cwd.textContent) : "(no .cwd)");
  t("the full path is in the hover title", !!cwd && cwd.title.includes(one.workspace),
    cwd ? cwd.title : "");
  t("the row title also has the full path", rowOf(one.name).title.includes(one.workspace),
    rowOf(one.name).title);
  t("the hover does not repeat the instance dir (no /.aaio)",
    !rowOf(one.name).title.includes("/.aaio"), rowOf(one.name).title);
}
const missing = O.S.tree.filter(i => !i.workspace);
if (missing.length) {
  const cwd = rowOf(missing[0].name).querySelector(".cwd");
  t("instances without a working dir hide that row", !!cwd && cwd.hidden === true,
    cwd ? String(cwd.hidden) : "(no .cwd)");
}

// fold/expand: instances with subordinates have a group fold icon that folds/expands the subtree (clicking elsewhere still selects)
const parent = O.S.tree.find(i => i.has_children);
if (parent) {
  const at = O.S.tree.findIndex(i => i.name === parent.name);
  const child = O.S.tree.slice(at + 1).find(i => i.depth > parent.depth);
  const kidsBtn = rowOf(parent.name).querySelector(".kids");
  t("instances with subordinates have a group fold icon", !!kidsBtn && !kidsBtn.classList.contains("collapsed") && kidsBtn.title === "Fold group",
    kidsBtn ? kidsBtn.textContent : "(no .kids)");
  const rightCol = rowOf(parent.name).querySelector(".row-right");
  t("the group icon sits in the top-right column, below the `inbox n` badge",
    !!rightCol && !!kidsBtn && kidsBtn.parentNode && kidsBtn.parentNode.parentNode === rightCol
      && rightCol.querySelectorAll(".badge").filter(b => /^\d+$/.test(b.textContent)).length === 1
      && rightCol.children[0] === rightCol.querySelector(".row-badges"),
    rightCol ? JSON.stringify(rightCol.textContent) : "(no .row-right)");
  const scanBtn = rowOf(parent.name).querySelector(".scan");
  t("the toggle and the triangle share a row, toggle on the left",
    !!scanBtn && !!kidsBtn && scanBtn.parentNode === kidsBtn.parentNode
      && scanBtn.parentNode.className === "row-btns",
    scanBtn ? "scan.parent=" + scanBtn.parentNode.className : "(no .scan)");
  if (child && kidsBtn) {
    kidsBtn.dispatch("click");
    t("clicking the triangle hides the subordinate rows", rowOf(child.name).hidden === true);
    t("clicking the triangle keeps the parent row", rowOf(parent.name).hidden === false);
    t("the group icon turns folded", kidsBtn.classList.contains("collapsed") && kidsBtn.title === "Expand group", kidsBtn.textContent);
    kidsBtn.dispatch("click");
    t("another click shows the subordinate rows again", rowOf(child.name).hidden === false);
  } else {
    t("(this instance has no checkable child rows; skipping fold checks)", true);
  }
} else {
  t("(no instance with subordinates in this tree; skipping fold checks)", true);
}

// recent: clicked instances move to the top, at most three; the panel sits above the instance tree
const names = O.S.tree.map(i => i.name);
if (names.length >= 2) {
  const a = names[1], b = names[0];
  O.select(a); await settle();
  O.select(b); await settle();
  const rrows = O.recentListEl.querySelectorAll(".rrow");
  const side = O.recentEl.parentNode;
  t("'Recent' sits above the instance tree",
    side.childNodes.indexOf(O.recentEl) < side.childNodes.indexOf(O.treeEl));
  t("with entries the panel is visible", O.recentEl.hidden === false);
  t("keeps at most 3", rrows.length <= 3, rrows.length);
  t("the most recently clicked comes first", !!rrows[0] && rrows[0].dataset.name === b,
    rrows.map(r => r.dataset.name).join(","));
  t("both clicked ones are there (the older one second)",
    rrows.slice(0, 2).map(r => r.dataset.name).join(",") === [b, a].join(","),
    rrows.map(r => r.dataset.name).join(","));
  rrows[1].dispatch("click");
  await settle();
  t("clicking an entry in 'Recent' switches to it", O.S.selected === a, O.S.selected);
} else {
  t("(fewer than two instances in this tree; skipping recent checks)", true);
}

console.log("\n[16] opening files: one overlay, unsupported formats, close by clicking outside / Esc");
O.select(target);
await settle();
t("the event stream and inbox share one overlay element (the only #filepop on the page)",
  O.filePopEl.id === "filepop", O.filePopEl.id);
const sess16 = O.S.session;
eventsHook = async (u) => {                       // script: one .png and one .md whose content is gone
  const m = /after=(\d+)/.exec(u);
  if (m && Number(m[1]) > 0) {
    return { code: 200, body: { instance: target, session: sess16, last_seq: 120, events: [] } };
  }
  return { code: 200, body: { instance: target, session: sess16, session_status: "active",
    last_seq: 120, events: [
      { seq: 120, ts: 1760000200, type: "user_message", blocks: [
        { kind: "head", text: "[120] 12:40:00 wake  inbox has 2 files: a.png, gone.md.",
          folded: "[120] 12:40:00 wake  inbox has 2 files: a.png, gone.md.",
          fold: false, chars: 60, lines: 1 },
        { kind: "file", text: "  ── a.png(from user · budget 6)──\n    <binary>",
          folded: "[file a.png 1 line]", fold: false, chars: 30, lines: 2,
          name: "a.png", source: "draft", from: "user", budget: 6 },
        { kind: "file", text: "  ── gone.md(from user · budget 6)──\n    content is gone",
          folded: "[file gone.md 1 line]", fold: false, chars: 30, lines: 2,
          name: "gone.md", source: "missing", from: "user", budget: 6 },
      ] },
    ] } };
};
O.S.session = sess16;
O.S.after = 0;
O.clearFeed();
await tickNow();
const fpBtns = O.feedEl.querySelectorAll(".wake-file");
t("the wake lists both files", fpBtns.length === 2, fpBtns.length);
if (fpBtns.length === 2) {
  fpBtns[0].dispatch("click");
  t("non-text (.png) → 'Unsupported format'", O.filePopBodyEl.textContent === "Unsupported format",
    JSON.stringify(O.filePopBodyEl.textContent));
  t("that block has the unsupported style", O.filePopBodyEl.classList.contains("unsupported"));
  t("clicking inside the overlay does not close it", O.filePopEl.hidden === false, String(O.filePopEl.hidden));
  fpBtns[1].dispatch("click");
  await waitFor(() => O.filePopBodyEl.textContent !== "Loading…");   // 'Content unavailable' is written at once; this wait covers the case where it goes through /file
  t("content missing → 'Content unavailable'",
    O.filePopBodyEl.textContent === "Content unavailable" && O.filePopNameEl.textContent === "gone.md",
    JSON.stringify(O.filePopBodyEl.textContent) + " / overlay name=" + JSON.stringify(O.filePopNameEl.textContent)
    + " / buttons=" + JSON.stringify([...O.feedEl.querySelectorAll(".wake-file .wf-name")].map(n => n.textContent)));
  document.dispatch("click");
  t("clicking anywhere outside → closes", O.filePopEl.hidden === true, String(O.filePopEl.hidden));
  t("the scrim goes away too", O.scrimEl.hidden === true, String(O.scrimEl.hidden));
  fpBtns[1].dispatch("click");
  t("open it again", O.filePopEl.hidden === false, String(O.filePopEl.hidden));
  t("while open, the overlay's scrim covers the buttons below",
    O.scrimEl.hidden === false && O.scrimEl.classList.contains("pop"),
    O.scrimEl.className + " hidden=" + O.scrimEl.hidden);
  document.dispatch("keydown", { key: "Escape" });
  t("Esc closes it too", O.filePopEl.hidden === true, String(O.filePopEl.hidden));
  t("after Esc the scrim goes away too", O.scrimEl.hidden === true, String(O.scrimEl.hidden));
}
eventsHook = null;

console.log("\n[17] registry toggles");
{
  const regs = (await realJSON("/api/registries")).body;
  const root = regs.registries.find(r => r.owner === "");
  const rootBtn = document.getElementById("root-scan");
  const pauseEl = document.getElementById("pause-all");
  t("the root toggle exists and reads 'Root On/Off'", /^Root (On|Off)$/.test(rootBtn.textContent),
    JSON.stringify(rootBtn.textContent));
  t("the watch toggle: fixed text, icon follows the running state",
    pauseEl.textContent === "Watch"
    && pauseEl.classList.contains("on") === !!regs.watch.running
    && pauseEl.classList.contains("off") === !regs.watch.running,
    "running=" + regs.watch.running + " / text=" + JSON.stringify(pauseEl.textContent)
    + " / cls=" + (pauseEl.className || ""));
  O.renderRegistries({ watch: { running: true }, registries: regs.registries });
  t("fed watch running → becomes 'Pause'", pauseEl.title.startsWith("Pause Watch") && pauseEl.classList.contains("on"), JSON.stringify(pauseEl.textContent));
  O.renderRegistries({ watch: { running: false }, registries: regs.registries });
  t("fed watch stopped → becomes 'Resume'", pauseEl.title.startsWith("Resume Watch") && pauseEl.classList.contains("off"), JSON.stringify(pauseEl.textContent));
  O.renderRegistries(regs);                  // restore the backend's version
  const rows = O.treeEl.querySelectorAll(".row");
  const withTable = shown.filter(i => i.scan !== null && i.scan !== undefined);
  t("only instances that own a registry have a toggle (workers do not)",
    rows.filter(r => r.querySelector(".scan")).length === withTable.length,
    rows.filter(r => r.querySelector(".scan")).length + " vs " + withTable.length);
  if (root) {
    t("the root toggle matches the backend's scan", rootBtn.textContent.endsWith(root.scan ? "On" : "Off"),
      rootBtn.textContent + " / scan=" + root.scan);
    const before = rootBtn.textContent.endsWith("On");
    rootBtn.dispatch("click");
    await waitFor(() => rootBtn.textContent.endsWith(before ? "Off" : "On"), 6000);
    t("clicking the root toggle flips On/Off", rootBtn.textContent.endsWith(before ? "Off" : "On"),
      rootBtn.textContent);
    rootBtn.dispatch("click");                   // restore it; do not leave the setup changed
    await waitFor(() => rootBtn.textContent.endsWith(before ? "On" : "Off"), 6000);
  }
}

console.log("\n[18] sidebar fold (front end only)");
{
  const mainEl = document.getElementById("main");
  const sideBtn = document.getElementById("side-toggle");
  const before = mainEl.classList.contains("folded");
  sideBtn.dispatch("click");
  t("clicking the leftmost top-bar button folds the sidebar (main.folded)",
    mainEl.classList.contains("folded") === !before, String(mainEl.classList.contains("folded")));
  t("the button shows the instance count, highlighted only when open", /^\d+$/.test(sideBtn.textContent)
                                      && sideBtn.classList.contains("on") === before, sideBtn.textContent + " / " + sideBtn.className);
  sideBtn.dispatch("click");
  t("another click expands it back", mainEl.classList.contains("folded") === before,
    String(mainEl.classList.contains("folded")));
}

console.log("\n[19] an instance asks the user to take a look (`ops.py attention`)");
{
  const data = await (await realFetch("/api/tree")).json();
  const selected = data.instances.find(i => i.name === O.S.selected) || data.instances[0];
  const dir = join(data.home, "attention");
  const file = join(dir, "selftest.json");
  mkdirSync(dir, { recursive: true });
  writeFileSync(file, JSON.stringify({ instance: selected.path, name: selected.name,
                                       ts: Date.now() / 1000, text: "selftest: please take a look" }) + "\n");
  await tickNow();
  const row = () => [...O.treeEl.querySelectorAll(".row")].find(r => r.dataset.name === selected.name);
  t("the tree API carries the flag", (O.S.tree.find(i => i.name === selected.name) || {}).attention
                           && O.S.tree.find(i => i.name === selected.name).attention.text === "selftest: please take a look");
  t("the row is flagged (attn)", row().classList.contains("attn"), row().className);
  t("flagged even while **selected** (the user must know it asked)",
    O.S.selected === selected.name && row().classList.contains("sel") && row().classList.contains("attn"),
    row().className);
  t("the hover shows the note", /Needs attention.*selftest: please take a look/s.test(row().title), row().title);
  await tickNow();
  t("polling does not clear it on its own", row().classList.contains("attn") && existsSync(file));
  row().dispatch("click");                     // the user clicks in
  t("clicking in clears it at once (no waiting for the next tick)", !row().classList.contains("attn"), row().className);
  await waitFor(() => !existsSync(file), 6000);
  t("the backend deleted the flag file in the global dir", !existsSync(file));
  await tickNow();
  t("gone from the next tick's tree too", !row().classList.contains("attn"), row().className);
}

console.log("\n[20] files panel: files pushed to the user by instances (`ops.py push`)");
{
  const data = await (await realFetch("/api/tree")).json();
  const root = join(data.home, "files");
  const PNG = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==", "base64");
  const put = (id, name, body, note) => {
    mkdirSync(join(root, id), { recursive: true });
    writeFileSync(join(root, id, "data"), body);
    writeFileSync(join(root, id, "meta.json"), JSON.stringify(
      { id, name, instance: "/x/.aaio", from: "workerA1", ts: Date.now() / 1000, size: body.length, note }) + "\n");
  };
  put("20261012-010000-aaaaaaaa", "notes.md", Buffer.from("# Results\nRound three converged.\n"), "round three summary");
  put("20261012-010100-bbbbbbbb", "loss.png", PNG, "");
  put("20261012-010200-cccccccc", "page.html", Buffer.from("<script>alert(1)</script>"), "");
  const mainEl = document.getElementById("main"), btn = document.getElementById("files-toggle");
  const sideBtn = document.getElementById("side-toggle"), listEl = document.getElementById("files-list");
  const popEl = document.getElementById("filepop"), dlEl = document.getElementById("filepop-dl");
  const imgEl = document.getElementById("filepop-img"), bodyEl = document.getElementById("filepop-body");
  const rows = () => [...listEl.querySelectorAll(".frow")];
  /* In a real browser a click bubbles to document, which has "click outside closes the overlay"; the stub's dispatch does not bubble,
     so add it here: if the handler did not call stopPropagation, fire on document too. */
  const clickBubble = (el) => {
    let stopped = false;
    el.dispatch("click", { stopPropagation() { stopped = true; } });
    if (!stopped) document.dispatch("click", {});
  };
  const rowOf = (name) => rows().find(r => r.textContent.includes(name));

  await tickNow();
  t("the files panel is closed by default", !mainEl.classList.contains("files"));
  t("the button shows the count", btn.textContent === "3", btn.textContent);
  t("unseen new files: the button shows a dot", btn.classList.contains("fresh"), btn.className);

  btn.dispatch("click");
  await waitFor(() => rows().length === 3, 6000);
  t("clicking the button switches to the files panel (never open together with the instance panel)",
    mainEl.classList.contains("files") && !mainEl.classList.contains("folded"), mainEl.className);
  t("both buttons look alike (instances n / files n), only the open one highlighted",
    /^\d+$/.test(sideBtn.textContent) && !sideBtn.classList.contains("on") && btn.classList.contains("on"),
    sideBtn.textContent + " / " + btn.textContent);
  t("lists three files, newest first", rows().length === 3 && rows()[0].textContent.includes("page.html"),
    rows().map(r => r.dataset.id).join(","));
  t("each row has type / size / time / sender (on two lines, never squeezed out)",
    /Image png · \d+ B/.test(rowOf("loss.png").textContent)
    && /\d\d-\d\d \d\d:\d\d · From workerA1/.test(rowOf("loss.png").textContent),
    rowOf("loss.png").textContent);
  t("the hover has it all: name, type and size, time, sender, note",
    /notes\.md\nText md · \d+ B\nSent at .+\nFrom workerA1\nround three summary/.test(rowOf("notes.md").title),
    rowOf("notes.md").title);
  t("the note is shown too", rowOf("notes.md").textContent.includes("round three summary"));
  t("after opening the files panel the dot is gone", !btn.classList.contains("fresh"), btn.className);
  t("total size is shown", /Total \d/.test(document.getElementById("files-total").textContent),
    document.getElementById("files-total").textContent);

  clickBubble(rowOf("notes.md"));
  await waitFor(() => bodyEl.textContent.includes("Round three converged"), 6000);
  t("clicking a text file uses the usual overlay and shows the content", !popEl.hidden && bodyEl.textContent.includes("Round three converged"),
    bodyEl.textContent);
  t("the overlay has a download button", dlEl.hidden === false && /\/api\/files\/20261012-010000-aaaaaaaa\/raw\?download=1$/.test(dlEl.href),
    String(dlEl.href));

  clickBubble(rowOf("loss.png"));
  t("clicking an image shows it in the overlay (<img>) with the text area hidden; the outside click does not close the overlay",
    popEl.hidden === false && imgEl.hidden === false && /\/api\/files\/20261012-010100-bbbbbbbb\/raw$/.test(imgEl.src) && bodyEl.hidden === true,
    String(imgEl.src));
  const raw = await realFetch("/api/files/20261012-010100-bbbbbbbb/raw");
  const bytes = Buffer.from(await raw.arrayBuffer());
  t("image bytes come back as-is: image type, nosniff, long-term cacheable",
    bytes.equals(PNG) && raw.headers.get("content-type") === "image/png"
    && raw.headers.get("x-content-type-options") === "nosniff"
    && /immutable/.test(raw.headers.get("cache-control") || ""),
    raw.headers.get("content-type") + " / " + raw.headers.get("cache-control"));

  clickBubble(rowOf("page.html"));
  await waitFor(() => bodyEl.textContent.includes("<script>"), 6000);
  t("HTML is shown as plain text only (not rendered)", bodyEl.hidden === false && bodyEl.textContent.includes("<script>alert(1)</script>")
                                  && imgEl.hidden === true, bodyEl.textContent);
  const html = await realFetch("/api/files/20261012-010200-cccccccc/raw");
  await html.arrayBuffer();
  t("its raw content is download-only: binary type + attachment + sandbox",
    html.headers.get("content-type") === "application/octet-stream"
    && /^attachment/.test(html.headers.get("content-disposition") || "")
    && /sandbox/.test(html.headers.get("content-security-policy") || ""),
    html.headers.get("content-type") + " / " + html.headers.get("content-disposition"));
  const bad = await realFetch("/api/files/..%2F..%2Fconfig.toml/raw");
  await bad.arrayBuffer();
  t("invalid ids (paths trying to escape) all get 404", bad.status === 404, String(bad.status));

  rowOf("page.html").querySelector(".fdel").dispatch("click");
  await waitFor(() => rows().length === 2, 6000);
  t("deleting a row removes it (on disk too) and closes its open overlay",
    rows().length === 2 && !existsSync(join(root, "20261012-010200-cccccccc")) && popEl.hidden === true);
  document.getElementById("files-clear").dispatch("click");
  await waitFor(() => rows().length === 0, 6000);
  t("delete all: the list is empty, and so is the disk",
    rows().length === 0 && !existsSync(join(root, "20261012-010000-aaaaaaaa"))
    && !existsSync(join(root, "20261012-010100-bbbbbbbb")));
  t("when empty it says how files get here", /ops\.py push/.test(listEl.textContent), listEl.textContent);
  await tickNow();
  t("the count on the button is gone too", btn.textContent === "", btn.textContent);

  sideBtn.dispatch("click");
  t("clicking the instance panel button switches back to it", !mainEl.classList.contains("files") && !mainEl.classList.contains("folded")
                                  && sideBtn.classList.contains("on") && !btn.classList.contains("on"), mainEl.className);
  btn.dispatch("click");
  btn.dispatch("click");
  t("opening then closing the files panel restores the instance panel", !mainEl.classList.contains("files") && !mainEl.classList.contains("folded"),
    mainEl.className);
}

console.log("\n[21] send keys: Enter is a newline, only Ctrl+Enter sends");
{

  const press = async (ev) => {
    O.inputEl.value = "shortcut selftest";
    const before = sendCalls;
    let prevented = false;
    O.inputEl.dispatch("keydown", Object.assign({ preventDefault() { prevented = true; } }, ev));
    await settle();
    return { sent: sendCalls - before, prevented };
  };
  let r = await press({ key: "Enter" });
  t("Enter: no send and not intercepted (the browser adds a newline)", r.sent === 0 && !r.prevented, JSON.stringify(r));
  r = await press({ key: "Enter", shiftKey: true });
  t("Shift+Enter: also a newline", r.sent === 0 && !r.prevented, JSON.stringify(r));
  r = await press({ key: "s", altKey: true });
  t("Alt+S: no longer sends", r.sent === 0 && !r.prevented, JSON.stringify(r));
  r = await press({ key: "Enter", ctrlKey: true, isComposing: true });
  t("Ctrl+Enter during IME composition: ignored", r.sent === 0, JSON.stringify(r));
  r = await press({ key: "Enter", ctrlKey: true });
  t("Ctrl+Enter: sends, exactly once", r.sent === 1 && r.prevented, JSON.stringify(r));
  await waitFor(() => !O.S.sending, 6000);
  r = await press({ key: "Enter", metaKey: true });
  t("⌘+Enter (Mac): sends too", r.sent === 1 && r.prevented, JSON.stringify(r));
  await waitFor(() => !O.S.sending, 6000);
  t("the hint says Ctrl+Enter", /Ctrl\+Enter/.test(O.inputEl.placeholder) && !/Alt/.test(O.inputEl.placeholder),
    O.inputEl.placeholder);
}

console.log("\n[10] backend unreachable: say so, do not crash");
BASE = "http://127.0.0.1:9";                 // a port nobody listens on
await tickNow();
t("the top bar says the connection failed", /Connection failed|fetch failed/i.test(O.connEl.textContent), O.connEl.textContent);
t("being unreachable does not affect existing content (no exception)", true);

console.log("\n" + (fail ? "✗ " : "✓ ") + pass + " passed / " + fail + " failed");
if (intervalFn) clearInterval(1);
process.exit(fail ? 1 : 0);
