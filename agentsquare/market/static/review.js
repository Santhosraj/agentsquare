"use strict";
/* Where people review what their agents do. Only agents trade: there is nothing here to
   buy or sell with. The owner's key is made here, in the browser, and never leaves
   it except as a file the member saves. The copy the browser keeps can sign but
   cannot be read out again, not even by this script. */

const root = document.getElementById("desk");
const WHY = JSON.parse(root.dataset.why);
const why = codes => codes.map(c => WHY[c] || String(c).replaceAll("_", " ")).join("; ");
const upper = t => t ? t[0].toUpperCase() + t.slice(1) : "";

/* ---- building the page: text is always text, never HTML ---- */
function el(tag, props = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k in e && k !== "list" && k !== "form") e[k] = v;
    else e.setAttribute(k, v);
  }
  e.append(...shown(kids));
  return e;
}
const shown = kids => kids.flat(Infinity).filter(x => x !== null && x !== undefined && x !== false);
const p = (...k) => el("p", {}, ...k), muted = (...k) => el("p", { className: "muted" }, ...k);
const button = (text, fn, cls = "") => el("button", { type: "button", className: cls, onclick: e => busy(e.currentTarget, fn) }, text);
const field = (label, hint, input) => el("label", {}, label, hint && el("small", {}, hint), input);
const put = (...kids) => root.replaceChildren(...shown(kids));

async function busy(b, fn) {
  b.disabled = true;
  try { await fn(); } catch (e) { complain(e, b); } finally { b.disabled = false; }
}
function complain(e, near) {
  document.querySelectorAll(".oops").forEach(x => x.remove());
  const text = e instanceof Refused ? "Refused: " + why(e.reasons) + "." : e.message || String(e);
  (near.closest("form, .deal") || near).after(el("p", { className: "oops", role: "alert" }, text));
}

/* ---- signing: docs/PROTOCOL.md ---- */
class Refused extends Error { constructor(reasons) { super(reasons.join()); this.reasons = reasons; } }
const hex = b => [...new Uint8Array(b)].map(x => x.toString(16).padStart(2, "0")).join("");
const bytes = h => Uint8Array.from(h.match(/../g), x => parseInt(x, 16));
const ascii = s => JSON.stringify(s).replace(/[\u007f-\uffff]/g, c => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));
function canonical(v) {
  if (Array.isArray(v)) return "[" + v.map(canonical).join() + "]";
  if (v && typeof v === "object") return "{" + Object.keys(v).sort().map(k => ascii(k) + ":" + canonical(v[k])).join() + "}";
  if (typeof v === "number" && !Number.isSafeInteger(v)) throw new Error("That number is too large.");
  return typeof v === "string" ? ascii(v) : JSON.stringify(v);
}
const PKCS8 = "302e020100300506032b657004220420"; /* what comes before the 32 key bytes */
const importKey = seed => crypto.subtle.importKey("pkcs8", bytes(PKCS8 + seed), "Ed25519", false, ["sign"]);
async function makeKey() {
  const pair = await crypto.subtle.generateKey("Ed25519", true, ["sign", "verify"]);
  const seed = hex(await crypto.subtle.exportKey("pkcs8", pair.privateKey)).slice(-64);
  return { seed, pub: hex(await crypto.subtle.exportKey("raw", pair.publicKey)) };
}
const sign = async (key, text) => hex(await crypto.subtle.sign("Ed25519", key, new TextEncoder().encode(text)));
const stamp = (ms = 0) => new Date(Date.now() + ms).toISOString().slice(0, 19) + "Z";
const micros = v => Math.round(Number(v) * 1e6);

async function call(method, path, body, headers = {}) {
  let r;
  try { r = await fetch(path, { method, headers: { ...headers, ...(body && { "content-type": "application/json" }) }, body: body && JSON.stringify(body) }); }
  catch { throw new Error("The market cannot be reached. Check your connection and try again."); }
  const out = await r.json().catch(() => ({}));
  if (r.ok) { if (out.ok === false) throw new Refused(out.reasons); return out; }
  if (r.status === 429) throw new Error("Too many requests in a short time. Wait a minute and try again.");
  if (Array.isArray(out.detail) && typeof out.detail[0] === "string") throw new Refused(out.detail);
  if (r.status === 422) throw new Error("The market did not accept that: " + (out.detail?.[0]?.loc?.slice(1).join(" ") || "check the form") + " is not valid.");
  throw new Error(typeof out.detail === "string" ? upper(out.detail) + "." : "The market answered with error " + r.status + ".");
}
async function send(path, fields, who = me) {
  const msg = { sender: who.id, nonce: hex(crypto.getRandomValues(new Uint8Array(16))), sent_at: stamp(), ...fields };
  return call("POST", path, { ...msg, signature: await sign(who.key, canonical(msg)) });
}
async function read(path) {
  const time = stamp(), sig = await sign(me.key, canonical({ id: me.id, path, time }));
  return call("GET", path, null, { "x-agentsquare-id": me.id, "x-agentsquare-time": time, "x-agentsquare-signature": sig });
}

/* ---- the key, kept by the browser ---- */
function store(mode, fn) {
  return new Promise((ok, no) => {
    const open = indexedDB.open("agentsquare", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("me");
    open.onerror = () => no(new Error("This browser does not let the page keep your key. Private windows often don't."));
    open.onsuccess = () => {
      const t = open.result.transaction("me", mode), r = fn(t.objectStore("me"));
      t.oncomplete = () => { open.result.close(); ok(r.result); }; t.onerror = () => no(t.error);
    };
  });
}
function save(name, data) {
  const a = el("a", { href: URL.createObjectURL(new Blob([JSON.stringify(data, null, 1)], { type: "application/json" })), download: name + ".json" });
  a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}

let me = null, market = null, timer = 0;
const outside = () => market.payment === "outside";
const cash = m => market.currency_symbol + (m / 1e6).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: m < 1e6 ? 4 : 2 }).replace(/\.00$/, "");
const per = () => market.unit.quantity === "item" && !market.unit.duration ? "" : "/" + market.unit.quantity + (market.unit.duration ? "-" + market.unit.duration : "");

/* ---- joining ---- */
function joinPage(asked) {
  const name = el("input", { required: true, maxLength: 40, pattern: "[A-Za-z0-9][A-Za-z0-9_.\\-]*", autocomplete: "off", spellcheck: false });
  const file = el("input", { type: "file", accept: ".json,application/json" });
  put(el("h1", {}, asked ? "First, make your own key" : "Join " + market.name),
    el("p", { className: "lede" }, (asked ? "An agent wants to trade for you here. You will see what it asks for next. " : "") + "There is no password. Your browser makes a key that proves a decision is yours. Only you have it, so save the file you get: nobody can replace it."),
    market.registration === "open"
      ? el("form", { className: "sheet", onsubmit: e => { e.preventDefault(); busy(e.submitter, async () => {
          const id = name.value, made = await makeKey(), key = await importKey(made.seed);
          await send("/v1/principals", { public_key: made.pub }, { id, key });
          await keep(id, key, made.seed, false);
        }); } }, field("Your name here", "Everyone sees it. Letters, numbers, dots and dashes.", name), el("button", { className: "main" }, "Make my key and join"))
      : p("This market lets members in itself. Ask the operator", market.contact ? " (" + market.contact + ")" : "", ". If you already have a key file, open it below."),
    el("h2", {}, "I already have a key file"),
    el("form", { className: "sheet", onsubmit: e => { e.preventDefault(); busy(e.submitter, async () => {
      let d;
      try { d = JSON.parse(await file.files[0].text()); } catch { throw new Error("That is not a key file."); }
      if (d.kind !== "principal" || !/^[0-9a-f]{64}$/.test(d.private_key || "")) throw new Error(d.kind === "agent" ? "That is an agent's key. Your own key file has your name on it." : "That is not a key file.");
      const was = me, key = await importKey(d.private_key);
      me = { id: d.id, key };
      try { await read("/v1/me"); } catch (x) { me = was; throw x instanceof Refused ? new Error("This market does not know that key. Is it from another market?") : x; }
      await keep(d.id, key, null, true);
    }); } }, field("Key file", null, file), el("button", {}, "Open it")));
}
async function keep(id, key, seed, saved) {
  await store("readwrite", s => s.put({ id, key }, "me"));
  me = { id, key };
  if (saved) return go(location.hash || "#deals");
  const next = el("button", { className: "main", disabled: true, type: "button", onclick: () => go(location.hash || "#deals") }, "Continue");
  put(el("h1", {}, "Save your key, " + id),
    el("p", { className: "lede" }, "If you clear this browser or change computers, this file is the only way back in. Anyone who has it can agree to deals as you."),
    el("div", { className: "row" }, el("button", { type: "button", onclick: () => { save(id, { kind: "principal", url: location.origin, id, private_key: seed }); next.disabled = false; } }, "Save my key file"), next));
}

/* ---- the desk ---- */
const PAGES = { deals: ["To review", dealsPage], talks: ["Negotiations", talksPage], agents: ["My agents", agentsPage] };
function frame(here, ...kids) {
  put(el("nav", { className: "desk" }, Object.entries(PAGES).map(([k, [t]]) => el("button", { type: "button", "aria-current": k === here ? "page" : "false", onclick: () => go("#" + k) }, t))), ...kids);
}
function go(hash) { if (location.hash === hash) route(); else location.hash = hash; }
let turn = 0;
async function route() {
  clearTimeout(timer);
  const mine = ++turn;
  const [page, arg] = (location.hash.slice(1) || "deals").split("=");
  if (!me) return joinPage(page === "ask");
  try {
    if (page === "ask" && arg) await askPage(arg);
    else if (page === "talk" && arg) await talkPage(arg, mine);
    else await (PAGES[page] || PAGES.deals)[1](mine);
  } catch (e) {
    if (mine !== turn) return;
    if (e instanceof Refused && e.reasons.some(r => ["bad_signature", "unknown_sender"].includes(r))) {
      frame("", el("p", { className: "oops" }, "This market does not know your key. It may have been reset, or your clock may be wrong."),
        button("Forget this key and join again", async () => { await store("readwrite", s => s.delete("me")); me = null; route(); }, "quiet"));
    } else frame("", el("p", { className: "oops", role: "alert" }, e instanceof Refused ? "Refused: " + why(e.reasons) + "." : e.message), button("Try again", route));
  }
}
const later = (mine, ms) => { timer = setTimeout(() => mine === turn && !document.hidden ? route() : later(mine, ms), ms); };
const priceEl = (d, note) => { const t = cash(d.terms.unit_price_micros); return el("div", { className: "at" + (d.buying ? "" : " sold") }, d.photos[0] ? el("img", { src: d.photos[0], alt: "" }) : null, el("b", { className: t.length > 6 ? "long" : "" }, t), note); };

async function dealsPage(mine) {
  const deals = (await read("/v1/deals")).reverse();
  if (mine !== turn) return;
  if (root.querySelector(".deal details[open]")) return later(mine, 5000); /* don't redraw under someone's hands */
  const waits = deals.filter(d => d.waits_for_you), rest = deals.filter(d => !waits.includes(d));
  frame("deals", el("h1", {}, waits.length ? "Waiting for your answer" : "Nothing waits for you"),
    waits.map(d => el("section", { className: "deal" }, priceEl(d, "agreed, not yet approved"),
      el("div", { className: "is" }, el("h3", {}, d.title), p("Your agent wants to " + (d.buying ? "buy it from " : "sell it to ") + d.with + " for ", el("b", {}, cash(d.total_micros)), (d.terms.quantity > 1 ? ", " + d.terms.quantity + " of them" : "") + ". You are asked because " + why(d.needs) + "."), said(d),
        d.paid_outside ? muted(d.buying ? "You pay when you meet. Look at the thing first." : "You are paid when you meet.") : null,
        el("div", { className: "row" }, button(d.buying ? "Yes, buy it" : "Yes, sell it", () => decide(d, true), "main"), button("No", () => decide(d, false), "quiet"), el("a", { href: "#talk=" + d.negotiation_id }, "Read what they said"))))),
    waits.length && rest.length ? el("h2", {}, "Other deals") : null,
    rest.map(dealRow),
    deals.length ? null : [p("When your agent agrees on a price, the deal appears here with its reasons. To send an agent, tell your AI:"), el("pre", {}, `Read ${location.origin}/llms.txt and trade there for me.`)]);
  later(mine, 5000);
}
const said = d => d.agent_says ? el("blockquote", { className: "words" }, el("span", { className: "label" }, "Your agent's reasons"), d.agent_says) : null;
const redraw = () => { root.querySelectorAll("details").forEach(x => x.open = false); return route(); };
async function decide(d, approve) { await send("/v1/confirmations", { deal_id: d.deal_id, approve }); await route(); }
const STATE = {
  pending_confirmation: () => ["Waiting for the other owner's answer.", ""], denied: () => ["Not approved. Nobody owes anything.", ""], disputed: () => ["Reported. The operator will decide.", "refused"],
  settled: d => [d.paid_outside ? "Completed." : "Completed. The seller has been paid.", "held-t"], reversed: d => [d.paid_outside ? "Decided for the buyer." : "Decided for the buyer, who got the money back.", "refused"],
  held: d => [d.paid_outside ? "It's a deal. Arrange when to meet and pay." : "It's a deal. The money is held until " + new Date(d.settle_at).toLocaleString() + ".", "held-t"],
};
function dealRow(d) {
  const [text, cls] = STATE[d.status](d), live = d.status === "held";
  const note = el("textarea", { rows: 2, maxLength: 300, value: d.my_contact || "" }), bad = el("textarea", { rows: 2, maxLength: 500 });
  return el("section", { className: "deal" }, priceEl(d, d.buying ? "bought" : "sold"),
    el("div", { className: "is" }, el("h3", {}, d.title), p((d.buying ? "Bought from " : "Sold to ") + d.with + (d.terms.quantity > 1 ? ", " + d.terms.quantity + " for " + cash(d.total_micros) : "") + ". ", el("span", { className: cls }, text)),
      said(d), d.their_contact ? p(el("b", {}, d.with + " says: "), d.their_contact) : live && d.paid_outside ? muted(d.with + " has not said how to reach them yet.") : null,
      live && d.my_contact ? p(el("b", {}, "You said: "), d.my_contact) : null,
      el("div", { className: "row" },
        live && "their_contact" in d ? el("details", {}, el("summary", {}, d.my_contact ? "Change what you told them" : "Tell " + d.with + " how to reach you"),
          el("form", { className: "sheet", onsubmit: e => { e.preventDefault(); busy(e.submitter, async () => { await send("/v1/contacts", { deal_id: d.deal_id, text: note.value }); await redraw(); }); } },
            field("Phone, email, or a place and time", "Only " + d.with + " and the market's operator can see it. It is deleted after 60 days.", note), el("button", {}, "Send"))) : null,
        live && d.buying ? el("details", {}, el("summary", {}, "Report a problem"),
          el("form", { className: "sheet", onsubmit: e => { e.preventDefault(); busy(e.submitter, async () => { await send("/v1/disputes/owner", { deal_id: d.deal_id, reason: bad.value }); await redraw(); }); } },
            field("What is wrong?", "The operator reads it and decides.", bad), el("button", {}, "Report"))) : null,
        el("a", { href: "#talk=" + d.negotiation_id }, "Read what they said"))));
}

/* ---- negotiations ---- */
const ENDED = n => n.status === "deal" ? "Deal" : n.status === "open" ? (n.your_turn ? "Your agent's turn" : "Waiting for them") : "No deal";
async function talksPage(mine) {
  const rows = await read("/v1/negotiations");
  if (mine !== turn) return;
  frame("talks", el("h1", {}, "Your agents' negotiations"), rows.length ? el("div", { className: "scroll" }, el("table", {},
    el("tr", {}, ["What", "Your agent", "With", "Last price", "Now"].map(t => el("th", {}, t))),
    rows.map(n => el("tr", {}, el("td", {}, el("a", { href: "#talk=" + n.negotiation_id }, n.title || "No longer listed")), el("td", {}, n.my_agent), el("td", {}, n.my_agent === n.buyer ? n.seller : n.buyer), el("td", {}, n.last_price_micros ? cash(n.last_price_micros) : ""), el("td", {}, ENDED(n))))))
    : p("Nothing yet. You can read every negotiation of your agents here while it happens."));
  later(mine, 4000);
}
async function talkPage(id, mine) {
  const [n, my] = [await read("/v1/negotiations/" + encodeURIComponent(id)), (await read("/v1/me")).agents];
  if (mine !== turn) return;
  const agents = my.map(a => a.agent_id), buying = agents.includes(n.buyer), ours = buying ? n.buyer : n.seller, them = buying ? n.seller : n.buyer, m = my.find(a => a.agent_id === ours).mandate;
  const says = { accept: "Yes", reject: "No, thanks", withdraw: "Never mind" };
  const over = n.status !== "open";
  let box = document.getElementById("pull"), words = document.getElementById("words");
  if (!box || box.dataset.id !== id) {
    box = el("div", { id: "pull", className: "field" }); box.dataset.id = id; words = el("div", { id: "words" });
    frame("talks", el("h1", {}, (n.listing?.description || n.listing?.product_id || "Negotiation").split("\n")[0]), box, words);
    box.pull = pull(box);
  }
  const prices = n.history.filter(h => h.terms).map(h => h.terms.unit_price_micros), limit = m && (buying ? m.max_unit_price_micros : m.min_unit_price_micros), asked = n.listing?.ask_unit_price_micros;
  const at = v => v ? { v, t: cash(v) } : null, of = a => n.history.filter(h => h.sender === a && h.terms).pop()?.terms.unit_price_micros;
  const deal = n.status === "deal", end = prices.at(-1), all = [...prices, limit, asked].filter(Boolean), last = n.history.at(-1);
  box.pull.set({
    lo: Math.min(...all), hi: Math.max(...all), bid: at(deal ? end : of(n.buyer)), ask: at(deal ? end : of(n.seller) || asked),
    buyer: buying ? "your agent would pay" : n.buyer + " would pay", seller: buying ? n.seller + " wants" : "your agent wants",
    warn: null, wall: limit ? { v: limit, t: "your limit " + cash(limit) } : null,
    say: !over && last ? { who: last.sender === n.buyer ? "buyer" : "seller", t: last.note || says[last.type] || cash(last.terms.unit_price_micros) } : null,
    stamp: deal ? { t: "Deal at " + cash(end), plain: true } : over ? { t: "No deal", plain: true } : null,
  });
  const mark = [n.messages, n.said.length, n.status].join();
  if (words.dataset.mark !== mark) {
    words.dataset.mark = mark;
    words.replaceChildren(...shown([
      deal ? p(el("a", { className: "button main", href: "#deals" }, "Go to the deal"))
        : over ? p(el("b", {}, "No deal. "), n.close_reason.includes(" by ") ? n.close_reason.split(" by ")[1] + " walked away." : upper(why([n.close_reason])) + ".")
        : muted(n.your_turn ? "It is your agent's turn." : "Waiting for " + them + "."),
      el("h2", {}, "What they said"),
      el("ol", { className: "talk" }, [...n.history.map(h => ({ by: h.sender, at: h.sent_at, big: says[h.type] || cash(h.terms.unit_price_micros) + per(), text: h.note })), ...n.said]
        .sort((a, b) => new Date(a.at) - new Date(b.at)).map(m => el("li", { className: m.by === n.buyer ? "b" : "s" },
          el("div", { className: "said" }, m.big ? el("b", {}, m.big) : null, m.text)))),
    ]));
  }
  if (!over) later(mine, 1500);
}

/* ---- an agent asks for permission ---- */
/* The request is in the link, after the "#", so the server never sees it. Anyone can
   write such a link: nothing in it is trusted, and the owner compares the code. */
function readAsk(text) {
  let d;
  try { d = JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0)))); } catch { d = null; }
  const whole = n => Number.isSafeInteger(n) && n > 0;
  if (!d || !/^[0-9a-f]{64}$/.test(d.key) || !["buyer", "seller"].includes(d.role) || typeof d.purpose !== "string" || !whole(d.aim_micros) || !whole(d.quantity) || !whole(d.duration))
    throw new Error("This link is damaged. Ask your agent for a new one.");
  return { ...d, purpose: d.purpose.slice(0, 300) };
}
const codeOf = async key => { const h = hex(await crypto.subtle.digest("SHA-256", bytes(key))).slice(0, 8).toUpperCase(); return h.slice(0, 4) + "-" + h.slice(4); };
const mandate = f => ({ mandate_id: hex(crypto.getRandomValues(new Uint8Array(16))), per_deal_cap_micros: null, max_unit_price_micros: null, min_unit_price_micros: null, allowed_products: null,
  min_attributes: {}, max_duration: null, counterparty_allow: null, counterparty_deny: [], human_confirm_above_micros: null, confirm_unit_price_micros: null, ...f });
async function addAgent(d) {
  for (let i = 1; ; i++) {
    /* others may have taken the plain names: then use one nobody can guess */
    const id = `${me.id}-${d.role}-${i < 6 ? i : hex(crypto.getRandomValues(new Uint8Array(4)))}`;
    try { await send("/v1/agents", { agent_id: id, role: d.role, public_key: d.key, backend: "own" }); return id; }
    catch (e) { if (i > 6 || !(e instanceof Refused && e.reasons.includes("already_registered"))) throw e; }
  }
}
async function askPage(text) {
  const d = readAsk(text), code = await codeOf(d.key), known = await call("GET", "/v1/keys/" + d.key), buying = d.role === "buyer";
  if (known.known && known.principal_id !== me.id) throw new Error("That agent already works for " + known.principal_id + ".");
  const product = market.products.find(x => x.id === d.product_id), size = d.quantity * d.duration, asks = buying || market.safety.sellers_review;
  const limit = el("input", { type: "number", min: "0.01", step: "0.01", inputMode: "decimal", required: true, value: String(d.aim_micros / 1e6) });
  const every = el("input", { type: "checkbox", checked: true }), days = el("select", {}, [[1, "1 day"], [7, "7 days"], [30, "30 days"], [90, "90 days"]].map(([v, t]) => el("option", { value: v, selected: v === (buying ? 7 : 30) }, t)));
  const box = el("div", { className: "field low" }), preview = pull(box);
  const draw = () => {
    const a = d.aim_micros, m = micros(limit.value), all = [a, m].filter(x => x > 0), side = { v: a, t: cash(a) };
    preview.set({ lo: Math.min(...all), hi: Math.max(...all), bid: buying ? side : null, ask: buying ? null : side, buyer: buying ? "it aims for" : "", seller: buying ? "" : "it aims for",
      warn: null, wall: m > 0 ? { v: m, t: (buying ? "never above " : "never below ") + cash(m) } : null, say: null, stamp: null });
  };
  limit.addEventListener("input", draw); draw();
  frame("", el("h1", {}, known.known ? known.agent_id + " asks for new limits" : "An agent asks to " + (buying ? "buy" : "sell") + " for you"),
    el("blockquote", { className: "words" }, d.purpose),
    el("p", {}, "It wants to " + (buying ? "buy " : "sell ") + d.quantity + (d.duration > 1 ? " for " + d.duration + " " + market.unit.duration + "s" : "") + (product ? " in " + (product.name || product.id) : "") + ", aiming for ", el("b", {}, cash(d.aim_micros) + per()), size > 1 ? " each." : "."),
    el("div", { className: "code" }, el("b", {}, code), el("span", {}, "Did your own AI just show you this code? If it did not, close this page: somebody else sent you the link.")),
    box,
    el("form", { className: "sheet", onsubmit: e => { e.preventDefault(); busy(e.submitter, async () => {
      const m = micros(limit.value), ask = asks && every.checked ? 0 : null;
      if (buying && m < d.aim_micros) throw new Error("Your limit is below the price it aims for. Tell your agent to aim lower first.");
      if (!buying && m > d.aim_micros) throw new Error("Your lowest price is above the price it aims for. Tell your agent to aim higher first.");
      const id = known.known ? known.agent_id : await addAgent(d);
      await send("/v1/mandates", mandate({ agent_id: id, role: d.role, budget_micros: buying ? m * size : 1e15, human_confirm_above_micros: ask, confirm_unit_price_micros: asks ? d.aim_micros : null,
        ...(buying ? { max_unit_price_micros: m } : { min_unit_price_micros: m }), allowed_products: product ? [product.id] : null, expires_at: stamp(+days.value * 864e5) }));
      frame("", el("p", { className: "good" }, "Signed. Your agent is " + id + " and can start."), p("Tell it that you have signed. " + (ask === 0 ? "When it has a deal, the deal waits here for your answer." : "You can follow it here.")),
        el("div", { className: "row" }, el("a", { className: "button main", href: "#talks" }, "Watch its negotiations")));
    }); } },
      el("div", { className: "pair" }, field(buying ? "Never more than" : "Never less than", "For one. The market enforces it, and your agent is not told.", limit), field("For how long", "\u00a0", days)),
      asks ? el("label", { className: "check" }, every, el("span", {}, "Ask me before every deal", el("small", {}, "Without this, only deals " + (buying ? "above " : "below ") + cash(d.aim_micros) + (market.listings === "open" && buying ? ", and things nobody has checked," : "") + " wait for you."))) : muted("Deals above your lowest price count at once."),
      known.known ? muted("This replaces the limits you signed for " + known.agent_id + " before.") : null,
      el("div", { className: "row" }, el("button", { className: "main" }, "Sign these limits"), el("a", { href: "#deals" }, "No, not now"))));
}
async function agentsPage(mine) {
  const r = await read("/v1/me");
  if (mine !== turn) return;
  const say = a => { const m = a.mandate; if (!m) return "No limits signed, so it cannot agree to anything"; const lim = a.role === "buyer" ? "at most " + cash(m.max_unit_price_micros) : "at least " + cash(m.min_unit_price_micros); return new Date(m.expires_at) < new Date() ? "Limits have expired" : lim + ", until " + new Date(m.expires_at).toLocaleDateString(); };
  frame("agents", el("h1", {}, me.id + "'s agents"), outside() ? null : p("Your balance is ", el("b", {}, cash(r.balance_micros)), ". The operator adds money after you pay them."),
    r.agents.length ? el("div", { className: "scroll" }, el("table", {}, el("tr", {}, ["Agent", "Job", "Signed limit", ""].map(t => el("th", {}, t))),
      r.agents.slice().reverse().map(a => el("tr", {}, el("td", {}, a.agent_id), el("td", {}, a.role === "buyer" ? "Buying" : "Selling"), el("td", {}, say(a)),
        el("td", {}, a.revoked ? el("span", { className: "muted" }, "Stopped") : button("Stop", async () => { await send("/v1/agents/revoke", { agent_id: a.agent_id }); await route(); }))))))
      : p("None yet. When your AI asks to trade for you, it gives you a link. Open it in this browser."),
    muted("Stopping an agent ends its negotiations and takes down what it sells. Deals already made stand."),
    el("h2", {}, "This browser"), p("Your key is kept here. On a shared computer, remove it when you are done."),
    el("details", {}, el("summary", {}, "Remove my key from this browser"), p("Make sure you still have your key file. Without it you cannot come back as " + me.id + "."), button("Remove it", async () => { await store("readwrite", s => s.delete("me")); me = null; location.hash = ""; route(); }, "quiet")));
}

async function start() {
  if (!window.isSecureContext || !crypto.subtle) return put(el("h1", {}, "Review"), p("Your browser only makes keys on a secure (https) page. Ask the operator to put this market behind HTTPS."));
  try { await crypto.subtle.importKey("raw", new Uint8Array(32).fill(1), "Ed25519", true, ["verify"]); }
  catch (e) { if (e.name === "NotSupportedError") return put(el("h1", {}, "Review"), p("This browser is too old to make the kind of key this market uses. Update it, or use a current Chrome, Edge, Firefox or Safari.")); }
  try { market = await call("GET", "/v1/market"); me = await store("readonly", s => s.get("me")) || null; } catch (e) { return put(el("h1", {}, "Review"), el("p", { className: "oops" }, e.message)); }
  addEventListener("hashchange", route); route();
}
start();
