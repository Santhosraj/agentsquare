"use strict";
/* Draws one negotiation as a pull (pull.css). `set` moves what is already there,
   so prices glide. Text is only ever set as text. */
function pull(box) {
  const make = (cls, tag = "div") => { const e = document.createElement(tag); e.className = cls; return e; };
  const side = cls => { const s = make("side " + cls), w = make(""), price = make("", "b"), who = make("who", "span"); w.append(price, who); s.append(w); return { s, price, who }; };
  const B = side("b"), S = side("s"), warn = make("line"), wall = make("line wall"), say = make("say"), stamp = make("stamp"), big = make("", "strong"), small = make("", "span");
  for (const l of [warn, wall]) l.append(make("", "span"));
  stamp.append(big, small); box.classList.add("pull"); box.append(B.s, S.s, warn, wall, say, stamp);
  const place = (el, x, text) => {
    el.hidden = x === null;
    if (x === null) return;
    el.style.left = x + "%"; el.classList.toggle("flip", x > 62); el.firstChild.textContent = text;
  };
  return {
    /* o: lo, hi        the lowest and highest price that will be shown
          bid, ask      text and value: { v, t }, or null
          buyer, seller names under the prices
          warn, wall    { v, t } or null: ask the owner above, never above
          say           { who, t } or null;  stamp: { t, sub, plain } or null
          bounce        the buyer ran into its owner's limit */
    set(o) {
      const at = v => o.hi > o.lo ? 27 + (v - o.lo) / (o.hi - o.lo) * 46 : 50;
      const bx = o.bid ? at(o.bid.v) : 20, sx = o.ask ? at(o.ask.v) : 80;
      B.s.style.width = bx + "%"; S.s.style.width = 100 - sx + "%";
      B.price.textContent = o.bid ? o.bid.t : ""; S.price.textContent = o.ask ? o.ask.t : "";
      B.who.textContent = o.buyer; S.who.textContent = o.seller;
      place(warn, o.warn ? at(o.warn.v) : null, o.warn?.t); place(wall, o.wall ? at(o.wall.v) : null, o.wall?.t);
      /* labels of two lines that stand close together go to different sides */
      if (o.warn && o.wall) warn.classList.toggle("flip", at(o.wall.v) - at(o.warn.v) < 34);
      say.hidden = !o.say; if (o.say) { say.className = "say " + o.say.who; say.textContent = o.say.t; }
      stamp.hidden = !o.stamp; if (o.stamp) { stamp.classList.toggle("plain", !!o.stamp.plain); big.textContent = o.stamp.t; small.textContent = o.stamp.sub || ""; }
      if (o.bounce && o.wall && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
        const w = at(o.wall.v) + "%", back = bx + "%";
        B.s.animate([{ width: back, easing: "cubic-bezier(.5,0,1,.6)" }, { width: w, offset: .35, easing: "cubic-bezier(0,.5,.5,1)" }, { width: back }], { duration: 750 });
        wall.animate([{ transform: "none", offset: .34 }, { transform: "translateX(7px)", offset: .45 }, { transform: "none" }], { duration: 750 });
      }
    },
  };
}
