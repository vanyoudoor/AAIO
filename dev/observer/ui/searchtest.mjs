/* Search-only tests: they exercise search and nothing else.
 *
 * Run python3 dev/observer/ui/run.py; it prepares a throwaway environment.
 * The DOM stubs are not copied: the part of selftest.mjs (from `const rawFetch` up to `const O = ...`)
 * is cut out and run as-is, so the page objects are the same ones selftest uses.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

if (!process.argv[2]) throw Error("run via python3 dev/observer/ui/run.py");
const HERE = dirname(fileURLToPath(import.meta.url));
const ROOTDIR = join(HERE, "..", "..", "..");
const selft = readFileSync(join(HERE, "selftest.mjs"), "utf8");
const i0 = selft.indexOf("const rawFetch");
const i1 = selft.indexOf("const O = globalThis.__obs;");
if (i0 < 0 || i1 < 0) { console.error("cannot extract the stub code: selftest.mjs has changed"); process.exit(2); }
// the extracted part depends on these outer variables (defined further up in selftest); provide them here
const PRELUDE = `const ROOT = ${JSON.stringify(ROOTDIR)};\n`
              + `const PAGE = ${JSON.stringify(join(ROOTDIR, "observer", "ui", "page.html"))};\n`
              + `let BASE = (process.argv[2] || "http://127.0.0.1:8765").replace(/\\/$/, "");\n`;
new Function("readFileSync",
             PRELUDE + selft.slice(i0, i1) + "\nglobalThis.__T = { document, O: globalThis.__obs };\n"
            )(readFileSync);
const { document, O } = globalThis.__T;

/* The stub's document.querySelectorAll takes a single selector only, but the page's "instance name" scope uses
   "#tree .nm, #recent .nm". Add a minimal "comma groups + descendant chain" version here to match the browser. */
{
  const anchor = document.getElementById("tree");
  const root = (() => { let r = anchor; while (r && r.parentNode) r = r.parentNode; return r; })();
  const chain = (el, sel) => {                 // "a b": the element matches the last part, its ancestors match the earlier parts in order
    const parts = sel.trim().split(/\s+/).reverse();
    let node = el;
    for (const part of parts) {
      while (node && !node._match(part)) node = node.parentNode;
      if (!node) return false;
      node = node.parentNode;
    }
    return true;
  };
  document.querySelectorAll = (sel) => {
    const groups = String(sel).split(",").map((s) => s.trim()).filter(Boolean);
    const all = [];
    if (root) root._walk(all);
    return all.filter((e) => groups.some((g) => chain(e, g)));
  };
}

let pass = 0, fail = 0;
function t(name, cond, extra) {
  if (cond) { pass++; console.log("  ✓ " + name); }
  else { fail++; console.log("  ✗ " + name + (extra !== undefined ? " → " + extra : "")); }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const waitFor = async (cond, ms = 12000) => {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) { if (cond()) return true; await sleep(100); }
  return false;
};
const marksIn = (root) => root.querySelectorAll("mark");
const activeIn = (root) => marksIn(root).filter((m) => m.classList.contains("active"));
const tickNow = async () => { await O.tick(true); await sleep(150); };
const INST = process.argv[3] || "managerA";
const prevBtn = document.getElementById("prev"), nextBtn = document.getElementById("next");

console.log("backend " + (process.argv[2] || "(default)") + " · instance " + INST);

/* ── setup: select the instance and wait for its events and inbox (the disk reads in a tick may be slow) ── */
await O.select(INST);
const gotInbox = await waitFor(() => O.S.inbox !== null);
await waitFor(() => O.feedEl.querySelectorAll(".ev").length > 0);
console.log("event cards: " + O.feedEl.querySelectorAll(".ev").length + " · unread items: "
            + O.unreadListEl.querySelectorAll(".unread-item").length
            + " · inbox " + (gotInbox ? "loaded (" + (O.S.inbox.files || []).length + " files)"
                                     : "never arrived"));

console.log("\n[1] body text in the event stream (matches, jumps, buttons)");
O.searchEl.value = "registry";
O.highlightFeed();
const feedMarks = marksIn(O.feedEl).length;
t("'registry' is found in the event stream", feedMarks > 0, feedMarks + " matches");
t("the info line reports the match count", /\d+\/\d+/.test(O.infoEl.textContent), JSON.stringify(O.infoEl.textContent));
t("previous / next buttons are enabled", !prevBtn.disabled && !nextBtn.disabled);
t("exactly one match is active at first", activeIn(O.feedEl).length === 1, activeIn(O.feedEl).length);

console.log("\n[2] the unread entry (sent by the observer, still pending)");
O.searchEl.value = "unreadkeyword";
O.highlightFeed();
const un1 = marksIn(O.unreadListEl).length;
t("'unreadkeyword' is highlighted in the unread area", un1 > 0, un1 + " matches");
t("the info line reports the match count", /\d+\/\d+/.test(O.infoEl.textContent), JSON.stringify(O.infoEl.textContent));
console.log("      (the next three cover 'highlight flashes then vanishes, ↑↓ does nothing')");
await tickNow();                      // this tick fetches /inbox → renderInbox → renderUnread
const un2 = marksIn(O.unreadListEl).length;
t("after a tick the unread highlight is still there", un2 === un1, "before " + un1 + " → after " + un2);

const marksNow = O.feedEl.querySelectorAll("mark").length + O.unreadListEl.querySelectorAll("mark").length;
const beforeIdx = O.S.matchIndex;
if (!nextBtn.disabled) {
  nextBtn.dispatch("click");
  const act = activeIn(O.unreadListEl).length + activeIn(O.feedEl).length;
  t("'next' is clickable and exactly one match is active", act === 1,
    "marks on screen " + marksNow + " / active " + act
    + " / matchIndex " + beforeIdx + " → " + O.S.matchIndex);
} else {
  t("'next' is clickable and exactly one match is active", false, "the button is disabled");
}
t("button state matches the highlights on screen", (marksNow > 0) === !nextBtn.disabled,
  "mark " + marksNow + " / button disabled=" + nextBtn.disabled);

console.log("\n[3] with matches in both the event stream and unread, ↑↓ counts correctly");
O.searchEl.value = "the";
O.highlightFeed();
const nFeed = marksIn(O.feedEl).length, nUnread = marksIn(O.unreadListEl).length;
t("both sides have matches (setup)", nFeed > 0 && nUnread > 0, "body " + nFeed + " · unread " + nUnread);
await tickNow();
const nUnread2 = marksIn(O.unreadListEl).length;
t("after a tick the unread matches are still there", nUnread2 === nUnread, nUnread + " → " + nUnread2);
const idxBefore = O.S.matchIndex;
nextBtn.dispatch("click");
t("with several matches 'next' really advances", O.S.matchIndex === idxBefore + 1,
  "matchIndex " + idxBefore + " → " + O.S.matchIndex + " (of " + marksIn(O.feedEl).length + ")");

console.log("\n[4] search again / clear");
O.searchEl.value = "registry";
O.highlightFeed();
t("searching again highlights the event stream again", marksIn(O.feedEl).length > 0, marksIn(O.feedEl).length);
O.searchEl.value = "";
O.highlightFeed();
t("after clearing no marks remain on the page", document.querySelectorAll("mark").length === 0,
  document.querySelectorAll("mark").length + " left over");
t("after clearing the buttons are disabled", prevBtn.disabled && nextBtn.disabled);

console.log("\n[5] switching instances");
O.searchEl.value = "";
O.highlightFeed();
await O.select("workerA1");
await waitFor(() => O.feedEl.querySelectorAll(".ev").length > 0);
O.searchEl.value = "registry";
O.highlightFeed();
t("the same word is found in another instance", marksIn(O.feedEl).length > 0, marksIn(O.feedEl).length + " matches");
O.searchEl.value = "workerA1uniqueword";
O.highlightFeed();
t("workerA1's unique word is found in it", marksIn(O.feedEl).length > 0, marksIn(O.feedEl).length + " matches");
await O.select("managerC");            // an instance with no events at all
await sleep(1200);
O.searchEl.value = "registry";
O.highlightFeed();
t("an instance without events says 'no match' instead of crashing", /No match/.test(O.infoEl.textContent),
  JSON.stringify(O.infoEl.textContent));
t("with no match the buttons are disabled", prevBtn.disabled && nextBtn.disabled);

console.log("\n[6] instance name: search only the sidebar tree, not 'Recent'");
O.S.scope = "instance";
O.searchEl.value = "manager";
O.highlightFeed();
const treeMarks = marksIn(O.treeEl).length;
const recentMarks = marksIn(O.recentListEl).length;
console.log("      (Recent now has " + O.recentListEl.querySelectorAll(".rrow").length + " rows)");
t("instance names in the tree are highlighted", treeMarks > 0, treeMarks + " matches");
t("no highlight in 'Recent'", recentMarks === 0, recentMarks + " matches");
await tickNow();
t("after a tick the tree highlights are still there", marksIn(O.treeEl).length === treeMarks,
  treeMarks + " → " + marksIn(O.treeEl).length + " matches");

console.log("\n[7] all conversations, full text (all-full)");
O.S.scope = "all-full";
O.searchEl.value = "workerA1uniqueword";           // only workerA1 has it
O.highlightFeed();
await sleep(2000);                              // this scope reads other instances' logs (async)
t("no match here → auto-switch to an instance with matches", O.S.selected === "workerA1", String(O.S.selected));
t("after switching the highlight lands", marksIn(O.feedEl).length > 0, marksIn(O.feedEl).length + " matches");

await O.select("managerA");                     // back to a word that also matches in this instance
await waitFor(() => O.feedEl.querySelectorAll(".ev").length > 0);
O.searchEl.value = "registry";                    // both managerA and workerA1 have it
O.highlightFeed();
const nLocal = marksIn(O.feedEl).length;
t("in all-conversation mode the current instance's matches are highlighted as usual", nLocal > 0, nLocal + " matches");
let switched = null;
for (let i = 0; i < nLocal + 3 && switched === null; i++) {
  nextBtn.dispatch("click");
  await sleep(400);                             // the cross-instance step is async (it first fetches every instance's counts)
  if (O.S.selected !== "managerA") switched = O.S.selected;
}
t("repeated 'next' crosses to another instance with matches", switched !== null, String(switched));
O.S.scope = "this-full";
O.searchEl.value = "";
O.highlightFeed();

console.log("\n[8] all-full: moving on from the last instance with matches");
await O.select("workerA1");
await waitFor(() => O.feedEl.querySelectorAll(".ev").length > 0);
O.S.scope = "all-full";
O.searchEl.value = "scan";                      // workerA1 has 1 match, managerA several
O.highlightFeed();
t("workerA1's own match is highlighted", marksIn(O.feedEl).length > 0, marksIn(O.feedEl).length + " matches");
t("before visiting other instances only the local count is reported",
  /^1\/1$/.test(O.infoEl.textContent) && O.S.allHitsKey !== "all-full\u0000scan", JSON.stringify(O.infoEl.textContent));
let jumped = null;
for (let i = 0; i < 4 && jumped === null; i++) {
  nextBtn.dispatch("click");
  await sleep(500);                             // crossing first fetches every instance's counts, async
  if (O.S.selected !== "workerA1") jumped = O.S.selected;
}
t("'next' reaches another instance (no longer stuck in place)", jumped !== null, String(jumped));
// crossing is async: after select it fetches the new log and re-highlights; wait for it to settle
const landed = await waitFor(() => marksIn(O.feedEl).length > 0, 20000);
t("the target really has matches", landed, marksIn(O.feedEl).length + " matches");
console.log("      info line: " + JSON.stringify(O.infoEl.textContent));
O.S.scope = "this-full";
O.searchEl.value = "";
O.highlightFeed();

console.log("\n[10] full-text search expands folded blocks with matches, restores them on clear");
await O.select("managerA");
await waitFor(() => O.feedEl.querySelectorAll(".ev").length > 0);
O.S.scope = "this-full";
const thought = O.feedEl.querySelector(".k-thinking");
t("thinking is folded before searching", thought?.classList.contains("collapsed"));
O.searchEl.value = "scan";
O.highlightFeed();
t("a match expands thinking; text and thinking get one mark each", thought && !thought.classList.contains("collapsed")
  && marksIn(thought).length === 1 && marksIn(O.feedEl).length === 2);
O.searchEl.value = "";
O.highlightFeed();
t("clearing the search folds it back", thought?.classList.contains("collapsed"));

console.log("\n[9] pressing ↑↓ repeatedly while other instances are being counted");
await O.select("workerA1");
await waitFor(() => O.feedEl.querySelectorAll(".ev").length > 0);
O.S.scope = "all-full";
O.searchEl.value = "scan";
O.highlightFeed();
for (let i = 0; i < 5; i++) nextBtn.dispatch("click");   // rapid presses, no pause
await waitFor(() => O.S.selected !== "workerA1", 10000);  // wait for counting and the step to finish
t("after rapid presses it still reaches another instance (no deadlock)", O.S.selected !== "workerA1", String(O.S.selected));
t("after rapid presses only one match is active", activeIn(O.feedEl).length <= 1, activeIn(O.feedEl).length);
O.S.scope = "this-full";
O.searchEl.value = "";
O.highlightFeed();

console.log("\n[11] narrow screen: an instance-name search reveals the covered sidebar");
globalThis.matchMedia = () => ({ matches: true });      // pretend to be a narrow screen
O.S.sideFolded = true;                                  // the sidebar is covered
O.S.scope = "instance";
O.searchEl.value = "manager";
O.highlightFeed();
t("matches in the sidebar → the sidebar is revealed", O.S.sideFolded === false, "sideFolded=" + O.S.sideFolded);
O.S.sideFolded = true;
O.searchEl.value = "zzz-no-such-name";
O.highlightFeed();
t("no match → do not reveal it for nothing", O.S.sideFolded === true, "sideFolded=" + O.S.sideFolded);
delete globalThis.matchMedia;                           // back to a wide screen
O.S.sideFolded = true;
O.searchEl.value = "manager";
O.highlightFeed();
t("on wide screens the sidebar belongs to the user; search leaves it alone", O.S.sideFolded === true, "sideFolded=" + O.S.sideFolded);
O.S.sideFolded = false;
O.S.scope = "this-full";
O.searchEl.value = "";
O.highlightFeed();

console.log("\n[12] bottom info line: highlights sit on the numbers");
await O.select("managerA");
await waitFor(() => O.S.tree.length > 0);
await tickNow();
{
  const hls = O.infoLineEl.querySelectorAll(".hl").map((el) => el.textContent);
  console.log("      info line: " + JSON.stringify(O.infoLineEl.textContent));
  console.log("      highlighted parts: " + JSON.stringify(hls));
  t("the first highlight is the minute count (not the 'ago' text)", /^[\d>]/.test(hls[0] || ""), JSON.stringify(hls[0]));
  t("the 'm ago' words are still there (not highlighted)", /m ago/.test(O.infoLineEl.textContent),
    JSON.stringify(O.infoLineEl.textContent));
  t("the tokens number is still highlighted", hls.some((x) => /^[\d>]/.test(x)) && hls.length >= 2, JSON.stringify(hls));
}

console.log("\n[13] a leading '[seq] time' in body text: stripped only for certain block kinds");
await O.select("fmtA");
await waitFor(() => O.feedEl.querySelectorAll(".ev").length > 0);
await sleep(300);
{
  const texts = [...O.feedEl.querySelectorAll(".blk-text")].map((el) => el.textContent);
  const body = texts.find((t) => t.includes("34:56:78"));
  t("body text starting with '[12] 34:56:78' is kept as-is (not eaten)", !!body,
    body ? JSON.stringify(body.slice(0, 46)) : "that entry was not even rendered");
  // also check the side that must be stripped: the wake line should hold only its text (assistant_message head blocks are not rendered at all)
  const said = (O.feedEl.querySelector(".wake-said") || {}).textContent || "";
  t("the wake prefix is still stripped (text only, no '[16] 15:28:08')",
    said.length > 0 && !/^\[\d+\]\s*\d{1,2}:\d{2}:\d{2}/.test(said),
    JSON.stringify(said.slice(0, 34)));
}

console.log("\n[14] an instance that has not spoken yet: context should not show a misleading 1.2k");
await O.select("managerC");                       // an instance with no events at all
await waitFor(() => O.S.context && O.S.context.instance === "managerC");
await tickNow();
{
  const info = O.infoLineEl.textContent;
  console.log("      info line: " + JSON.stringify(info));
  t("context shows 0 (no events yet)", /context\s*0/.test(info), JSON.stringify(info));
  t("the backend breakdown is still there (system prompt char count still available)",
    !!(O.S.context && O.S.context.parts && O.S.context.parts.system.chars > 0),
    JSON.stringify(O.S.context && O.S.context.parts && O.S.context.parts.system));
}

console.log("\n" + (fail ? "✗ " : "✓ ") + pass + " passed / " + fail + " failed");
process.exit(fail ? 1 : 0);
