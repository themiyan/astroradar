"use strict";
/* AstroRadar front end. Plain JavaScript, no build step, no external requests
   except the figures a paper's workspace loads from arXiv.
   Everything that comes from a paper (titles, abstracts, answers) is inserted
   as text, never as HTML. */
(() => {
  const $app = document.getElementById("app");
  const SVG_NS = "http://www.w3.org/2000/svg";
  const R = 440;
  const SIGNALS = [
    ["save", "Save", "S"],
    ["later", "Later", "L"],
    ["known", "Known", "K"],
    ["drop", "Not for me", "X"],
  ];
  const LABEL = { must: "Must-read", disc: "Discovery", skim: "Skim", archive: "Archived", none: "Not screened" };
  const RANK = { must: 0, disc: 1, skim: 2, none: 3, archive: 4 };
  const BAND = { must: [0.1, 0.31], skim: [0.38, 0.63], disc: [0.72, 0.93], archive: [0.69, 0.98], none: [0.69, 0.98] };
  const SIZE = { must: 10, skim: 6.5, disc: 8, archive: 3.2, none: 4 };
  const PROMINENT = new Set(["must", "skim", "disc"]);
  const STARTERS = [
    "What is new here, in three points?",
    "What are the main caveats and assumptions?",
    "Which results are measurements, which are limits, and which depend on a model?",
    "What could I compare this with or follow up?",
  ];

  const S = {
    status: null, days: [], date: null, papers: [], byId: new Map(), order: [], layout: null,
    view: "radar", sel: null, filter: "all", query: "", expand: false,
    triage: { queue: [], done: [], all: false },
    paperId: null, paper: null, paperErr: null, textBusy: false,
    chats: new Map(), draft: "", asking: false, askErr: null,
    light: null, help: false, error: null, loading: true,
  };

  // ---------- small helpers ----------
  function make(el, props, kids) {
    for (const [k, v] of Object.entries(props || {})) {
      if (v == null || v === false) continue;
      if (k === "class") el.setAttribute("class", v);
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "value") el.value = v;
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid == null || kid === false) continue;
      el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }
  const h = (tag, props, ...kids) => make(document.createElement(tag), props, kids);
  const s = (tag, props, ...kids) => make(document.createElementNS(SVG_NS, tag), props, kids);

  async function api(path, body) {
    const options = body
      ? { method: "POST", headers: { "Content-Type": "application/json", "X-AstroRadar": "1" }, body: JSON.stringify(body) }
      : {};
    const response = await fetch(path, options);
    if (!response.ok) {
      let detail = response.statusText;
      try { detail = (await response.json()).detail || detail; } catch (_) { /* keep the status text */ }
      throw new Error(typeof detail === "string" ? detail : "The request failed.");
    }
    return response.json();
  }

  // A number in [0, 1) from an identifier. Neighbouring arXiv ids must land far
  // apart, hence the final mixing steps.
  function hash(text, seed) {
    let x = (2166136261 ^ seed) >>> 0;
    for (let i = 0; i < text.length; i++) { x ^= text.charCodeAt(i); x = Math.imul(x, 16777619); }
    x ^= x >>> 16; x = Math.imul(x, 0x85ebca6b);
    x ^= x >>> 13; x = Math.imul(x, 0xc2b2ae35);
    x ^= x >>> 16;
    return (x >>> 0) / 4294967296;
  }

  // Light display of the TeX that arXiv titles and abstracts carry: $z\sim15$
  // becomes z∼15. Anything it does not fully understand is shown as written.
  const TEX = {
    alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ε", varepsilon: "ε", zeta: "ζ", eta: "η", theta: "θ",
    kappa: "κ", lambda: "λ", mu: "μ", nu: "ν", xi: "ξ", pi: "π", rho: "ρ", sigma: "σ", tau: "τ", phi: "φ", varphi: "φ",
    chi: "χ", psi: "ψ", omega: "ω", Gamma: "Γ", Delta: "Δ", Theta: "Θ", Lambda: "Λ", Sigma: "Σ", Phi: "Φ", Psi: "Ψ",
    Omega: "Ω", sim: "∼", simeq: "≃", approx: "≈", pm: "±", mp: "∓", times: "×", cdot: "·", leq: "≤", le: "≤",
    geq: "≥", ge: "≥", lesssim: "≲", gtrsim: "≳", ll: "≪", gg: "≫", neq: "≠", ne: "≠", propto: "∝", infty: "∞",
    odot: "⊙", star: "⋆", ast: "∗", rightarrow: "→", to: "→", deg: "°", circ: "∘", ell: "ℓ", prime: "′", AA: "Å",
    arcsec: "″", arcmin: "′", farcs: "″.", farcm: "′.", fdg: "°.", micron: "μm", langle: "⟨", rangle: "⟩", sqrt: "√", log: "log", ln: "ln", exp: "exp", max: "max",
    min: "min", sin: "sin", cos: "cos", lt: "<", gt: ">", nabla: "∇", partial: "∂", equiv: "≡", dots: "…", ldots: "…",
  };
  function mathNodes(raw) {
    let m = raw.replace(/\\(left|right|displaystyle)(?![a-zA-Z])/g, "").replace(/\\[,;:! ]/g, " ").replace(/~/g, " ")
      .replace(/\\(rm|mathrm|text|textrm|textit|mathit|mathbf|it|bf|mathcal|boldsymbol|mathsf|textsc|tt)(?![a-zA-Z])\s*/g, "")
      .replace(/\\([%&#_$])/g, "$1");
    let unknown = false;
    m = m.replace(/\\([a-zA-Z]+)\s?/g, (_, name) => { const known = Object.hasOwn(TEX, name); if (!known) unknown = true; return known ? TEX[name] : ""; });
    if (unknown || m.includes("\\")) return null;
    m = m.replace(/-/g, "−");
    const nodes = [];
    const script = /([\^_])(\{[^{}]*\}|[^{}\s])/g;
    let last = 0;
    const plain = (t) => t.replace(/[{}]/g, "");
    for (const hit of m.matchAll(script)) {
      if (hit.index > last) nodes.push(plain(m.slice(last, hit.index)));
      nodes.push(h(hit[1] === "^" ? "sup" : "sub", null, plain(hit[2]).trim()));
      last = hit.index + hit[0].length;
    }
    if (last < m.length) nodes.push(plain(m.slice(last)));
    return nodes;
  }
  function tex(source) {
    const text = (source || "").replace(/\\(texttt|textit|textbf|textsc|textrm|emph)\{([^{}]*)\}/g, "$2").replace(/\\([%&])/g, "$1");
    const out = [];
    let last = 0;
    for (const hit of text.matchAll(/\$([^$]{1,240})\$/g)) {
      const nodes = mathNodes(hit[1]);
      if (!nodes) continue;
      if (hit.index > last) out.push(text.slice(last, hit.index));
      out.push(...nodes);
      last = hit.index + hit[0].length;
    }
    if (last < text.length) out.push(text.slice(last));
    return out;
  }
  const flat = (text) => tex(text).map((x) => (typeof x === "string" ? x : x.textContent)).join("");
  const arxivImage = (src) => typeof src === "string" && src.startsWith("https://arxiv.org/");
  function kind(p) {
    if (!p.tier) return "none";
    if (p.tier === "must_read") return "must";
    if (p.discovery) return "disc";
    return p.tier === "skim" ? "skim" : "archive";
  }
  function byline(p) {
    const n = p.n_authors || p.authors.length;
    if (!n) return "";
    return n <= 3 ? p.authors.slice(0, 3).join(", ") : `${p.authors[0]} et al. (${n} authors)`;
  }
  const absUrl = (p) => `https://arxiv.org/abs/${p.id}`;
  const htmlUrl = (p) => `https://arxiv.org/html/${p.id}v${p.version}`;
  const pdfUrl = (p) => `https://arxiv.org/pdf/${p.id}v${p.version}`;
  const money = (x) => (x < 0.01 && x > 0 ? "<$0.01" : `$${x.toFixed(2)}`);
  function niceDate(iso) {
    const d = new Date(`${iso}T12:00:00`);
    return d.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short", year: "numeric" });
  }
  function counts() {
    const c = { must: 0, disc: 0, skim: 0, archive: 0, none: 0, saved: 0 };
    for (const p of S.papers) { c[kind(p)]++; if (p.feedback === "save") c.saved++; }
    return c;
  }

  // ---------- data ----------
  async function boot() {
    try {
      [S.status, S.days] = await Promise.all([api("/api/status"), api("/api/days")]);
      if (!S.days.length) throw new Error("Nothing is stored yet. Run `astroradar run` first.");
      readRoute();
      await loadDay(S.days[0].date);
      if (S.view === "paper" && S.paperId) loadPaper(S.paperId);
    } catch (e) { S.error = e.message; S.loading = false; render(); }
  }

  async function loadDay(date) {
    S.loading = true; render();
    try {
      const day = await api(`/api/day/${date}`);
      S.date = day.date;
      S.papers = day.papers;
      S.byId = new Map(day.papers.map((p) => [p.id, p]));
      S.order = day.papers.map((p, i) => [RANK[kind(p)], i, p.id]).sort((a, b) => a[0] - b[0] || a[1] - b[1]).map((x) => x[2]);
      S.layout = layout(S.papers);
      S.sel = S.order[0] || null;
      S.expand = false;
      resetTriage();
      S.error = null;
    } catch (e) { S.error = e.message; }
    S.loading = false; render();
  }

  async function refreshStatus() {
    try { S.status = await api("/api/status"); } catch (_) { /* the old figures stay */ }
  }

  async function setFeedback(id, signal) {
    const p = S.byId.get(id);
    try {
      const out = await api("/api/feedback", { arxiv_id: id, signal });
      if (p) p.feedback = out.feedback;
      if (S.paper && S.paper.id === id) S.paper.feedback = out.feedback;
      S.error = null;
    } catch (e) { S.error = `That was not saved. ${e.message}`; }
    render();
  }
  function toggle(id, signal) {
    const p = S.byId.get(id) || S.paper;
    return setFeedback(id, p && p.feedback === signal ? "clear" : signal);
  }

  // ---------- routing ----------
  function readRoute() {
    const [, view, ...rest] = location.hash.split("/");
    if (view === "paper" && rest.length) { S.view = "paper"; S.paperId = decodeURIComponent(rest.join("/")); }
    else if (["radar", "triage", "list"].includes(view)) S.view = view;
    else S.view = "radar";
  }
  function go(view, id) {
    location.hash = view === "paper" ? `#/paper/${id}` : `#/${view}`;
  }
  window.addEventListener("hashchange", () => {
    const before = S.paperId;
    readRoute();
    if (S.view === "paper" && (S.paperId !== before || !S.paper)) loadPaper(S.paperId);
    if (S.view === "triage") resetTriage();
    window.scrollTo(0, 0);
    render();
  });

  // ---------- radar ----------
  // Sectors are the day's main arXiv categories. A busier category gets a wider
  // sector, so the papers that matter are not crowded into a thin wedge.
  function sectorsOf(papers) {
    const tally = new Map();
    for (const p of papers) tally.set(p.primary, (tally.get(p.primary) || 0) + 1);
    const ranked = [...tally.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    const keys = ranked.slice(0, 7).map((x) => x[0]).sort();
    const rest = ranked.slice(7).reduce((sum, x) => sum + x[1], 0);
    const prefixes = keys.map((k) => k.split(".")[0]);
    const shared = prefixes.filter((x) => x === prefixes[0]).length >= Math.max(2, keys.length - 1) ? `${prefixes[0]}.` : "";
    const list = keys.map((k) => ({ key: k, n: tally.get(k), label: shared && k.startsWith(shared) ? k.slice(shared.length) : k }));
    if (rest) list.push({ key: "other", n: rest, label: "other" });
    const floor = (0.45 * papers.length) / Math.max(1, list.length);
    const weights = list.map((x) => Math.max(x.n, floor));
    const total = weights.reduce((a, b) => a + b, 0) || 1;
    let angle = -Math.PI / 2 - (Math.PI * weights[0]) / total;
    list.forEach((sector, i) => {
      sector.width = (2 * Math.PI * weights[i]) / total;
      sector.start = angle;
      angle += sector.width;
    });
    return { list, index: new Map(list.map((x, i) => [x.key, i])) };
  }

  // Where each paper sits. The ring is its tier and the sector its category;
  // the position inside that cell is fixed by the arXiv id, so a paper stays
  // put between visits. The larger marks are moved until they do not overlap.
  function layout(papers) {
    const sectors = sectorsOf(papers);
    const pos = new Map();
    const placed = [];
    const ordered = [...papers].sort((a, b) => RANK[kind(a)] - RANK[kind(b)] || (a.id < b.id ? -1 : 1));
    for (const p of ordered) {
      const k = kind(p);
      const sector = sectors.list[sectors.index.has(p.primary) ? sectors.index.get(p.primary) : sectors.index.get("other") || 0];
      const [lo, hi] = BAND[k];
      const want = PROMINENT.has(k) ? 10 : 3;
      let best = [0, 0], bestGap = -Infinity;
      for (let attempt = 0; attempt < (PROMINENT.has(k) ? 60 : 8); attempt++) {
        const angle = sector.start + sector.width * (0.07 + 0.86 * hash(p.id, 2 * attempt + 1));
        const r = R * (lo + (hi - lo) * hash(p.id, 2 * attempt + 2));
        const x = r * Math.cos(angle), y = r * Math.sin(angle);
        let gap = Infinity;
        for (const [qx, qy, qs] of placed) gap = Math.min(gap, Math.hypot(x - qx, y - qy) - SIZE[k] - qs);
        if (gap > bestGap) { bestGap = gap; best = [x, y]; }
        if (gap >= want) break;
      }
      pos.set(p.id, best);
      if (PROMINENT.has(k)) placed.push([best[0], best[1], SIZE[k]]);
    }
    return { sectors, pos };
  }
  function matches(p) {
    const k = kind(p);
    if (S.filter === "all") return true;
    if (S.filter === "saved") return p.feedback === "save";
    return k === S.filter;
  }

  function blip(p) {
    const k = kind(p);
    const [x, y] = S.layout.pos.get(p.id) || [0, 0];
    const on = p.id === S.sel;
    const size = SIZE[k];
    const shape = k === "disc"
      ? s("rect", { class: "dot", x: -size, y: -size, width: size * 2, height: size * 2, transform: "rotate(45)" })
      : s("circle", { class: "dot", r: size });
    const halo = k === "must" || k === "disc" ? s("circle", { class: "halo", r: size + 7 }) : null;
    const g = s("g", {
        class: `blip ${k}${p.feedback ? ` fb-${p.feedback}` : ""}${matches(p) ? "" : " off"}`,
        transform: `translate(${x.toFixed(1)} ${y.toFixed(1)})`, tabindex: k === "archive" || k === "none" ? null : "0",
        role: "button", "aria-label": `${LABEL[k]}: ${flat(p.title)}`, "aria-pressed": String(on),
        onclick: () => { S.sel = p.id; S.expand = false; render(); },
        ondblclick: () => go("paper", p.id),
        onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); S.sel = p.id; render(); } },
      },
      s("title", null, flat(p.title)),
      s("circle", { class: "hit", r: Math.max(size + 9, 13) }),
      halo, shape,
      p.feedback === "save" || p.feedback === "later" ? s("circle", { class: "mark", r: size + 5 }) : null,
      on ? s("circle", { class: "pick", r: size + 11 }) : null);
    return g;
  }

  function scope() {
    const { sectors } = S.layout;
    const svg = s("svg", { viewBox: "-560 -560 1120 1120", role: "group", "aria-label": "Radar of today's papers" },
      s("circle", { class: "ring outer", r: R }),
      s("circle", { class: "ring", r: R * 0.345 }),
      s("circle", { class: "ring", r: R * 0.66 }));
    for (const sector of sectors.list) {
      if (sectors.list.length > 1) {
        svg.append(s("line", { class: "spoke", x1: 0, y1: 0,
          x2: (R * Math.cos(sector.start)).toFixed(1), y2: (R * Math.sin(sector.start)).toFixed(1) }));
      }
      const mid = sector.start + sector.width / 2;
      const cx = Math.cos(mid), cy = Math.sin(mid);
      svg.append(s("text", {
        class: "sector", x: ((R + 28) * cx).toFixed(1), y: ((R + 28) * cy).toFixed(1),
        "text-anchor": Math.abs(cx) < 0.3 ? "middle" : cx > 0 ? "start" : "end", "dominant-baseline": "middle",
      }, s("title", null, sector.key === "other" ? "Other categories" : sector.key), sector.label.toUpperCase()));
    }
    svg.append(s("circle", { r: 5, fill: "#e8eef4" }), s("text", { class: "band", y: 26, "text-anchor": "middle" }, "you"));
    // Quiet papers first, so the ones that matter are drawn on top.
    const drawn = [...S.papers].sort((a, b) => RANK[kind(b)] - RANK[kind(a)]);
    for (const p of drawn) svg.append(blip(p));
    return h("div", { class: "scope" }, h("div", { class: "sweep", "aria-hidden": "true" }), svg);
  }

  function feedbackButtons(p) {
    return SIGNALS.map(([signal, label]) =>
      h("button", { class: `btn ${signal}`, "aria-pressed": String(p.feedback === signal), onclick: () => toggle(p.id, signal) },
        p.feedback === signal && signal === "save" ? "Saved" : label));
  }

  function detail(p) {
    const k = kind(p);
    return h("article", { class: "card" },
      h("div", { class: "row" },
        h("span", { class: `badge ${k}` }, LABEL[k]),
        h("span", { class: "tag" }, `${p.primary}${p.type === "cross" ? " · cross-list" : ""} · arXiv:${p.id}`)),
      h("h1", null, tex(p.title)),
      h("div", { class: "soft small" }, byline(p)),
      p.reason ? h("p", { class: "why" }, tex(p.reason)) : null,
      p.watch.length ? h("div", { class: "small soft" }, "Watchlist: ", h("b", { style: "color: var(--text)" }, p.watch.join(", "))) : null,
      h("p", { class: `abstract small${S.expand ? "" : " clip"}` }, tex(p.abstract)),
      h("button", { class: "linkbtn small", onclick: () => { S.expand = !S.expand; render(); } }, S.expand ? "Show less" : "Show the whole abstract"),
      h("div", { class: "row" },
        h("button", { class: "btn primary", onclick: () => go("paper", p.id) }, "Open workspace"),
        feedbackButtons(p)),
      h("div", { class: "row small" },
        h("a", { href: absUrl(p), target: "_blank", rel: "noopener" }, "abstract"),
        h("a", { href: htmlUrl(p), target: "_blank", rel: "noopener" }, "full text"),
        h("a", { href: pdfUrl(p), target: "_blank", rel: "noopener" }, "pdf")));
  }

  function unscreenedNotice(c) {
    if (!c.none) return null;
    return h("div", { class: "notice" }, `${c.none} of ${S.papers.length} papers are not screened yet. Run `, h("code", null, "astroradar run"), " in the terminal, then reload this page.");
  }

  function radarView() {
    const c = counts();
    const pills = [["all", "All", S.papers.length], ["must", "Must-read", c.must], ["disc", "Discovery", c.disc], ["skim", "Skim", c.skim], ["archive", "Archived", c.archive], ["saved", "Saved", c.saved]];
    const lead = S.order.map((id) => S.byId.get(id)).filter((p) => ["must", "disc"].includes(kind(p)));
    const sel = S.byId.get(S.sel);
    return h("div", null,
      unscreenedNotice(c),
      h("div", { class: "split" },
        h("section", { class: "left" },
          h("div", { class: "pills" }, pills.map(([id, label, n]) =>
            h("button", { class: "pill", "aria-pressed": String(S.filter === id), onclick: () => { S.filter = id; render(); } }, label, h("span", { class: "n" }, n)))),
          scope(),
          h("div", { class: "legend" },
            h("span", null, h("i", { class: "sw must" }), "Must-read"), h("span", null, h("i", { class: "sw skim" }), "Skim"),
            h("span", null, h("i", { class: "sw disc" }), "Discovery"), h("span", null, h("i", { class: "sw archive" }), "Archived")),
          h("p", { class: "small soft", style: "text-align:center" },
            "Rings from the centre: must-read, skim, then everything else. Sectors are arXiv categories. Double-click a paper to open it.")),
        h("aside", { class: "right" },
          sel ? detail(sel) : h("div", { class: "card soft" }, "Select a paper on the radar."),
          lead.length ? h("section", { class: "lead" },
            h("div", { class: "eyebrow" }, "Start here"),
            lead.map((p) => h("button", { "aria-pressed": String(p.id === S.sel), onclick: () => { S.sel = p.id; S.expand = false; render(); } },
              h("i", { class: `sw ${kind(p)}` }), h("span", null, tex(p.title))))) : null,
          h("button", { class: "btn", style: "justify-content: space-between; min-height: 52px", onclick: () => go("triage") },
            "Start triage", h("span", { class: "tag" }, `${triagePool().filter((id) => !S.byId.get(id).feedback).length} to go`)))));
  }

  // ---------- triage ----------
  function triagePool() {
    return S.order.filter((id) => S.triage.all || ["must", "disc", "skim"].includes(kind(S.byId.get(id))));
  }
  function resetTriage() {
    S.triage.queue = triagePool().filter((id) => !S.byId.get(id).feedback);
    S.triage.done = [];
  }
  async function decide(signal) {
    const t = S.triage;
    const id = t.queue[t.done.length];
    if (!id) return;
    t.done.push(signal);
    S.sel = id;
    await setFeedback(id, signal);
  }
  async function undo() {
    const t = S.triage;
    if (!t.done.length) return;
    t.done.pop();
    await setFeedback(t.queue[t.done.length], "clear");
  }

  function triageView() {
    const t = S.triage;
    const total = t.queue.length;
    const i = t.done.length;
    const p = S.byId.get(t.queue[i]);
    const tally = { save: 0, later: 0, known: 0, drop: 0 };
    for (const x of S.papers) if (x.feedback) tally[x.feedback]++;
    const archived = S.papers.filter((x) => ["archive", "none"].includes(kind(x))).length;

    const progress = total <= 48
      ? h("div", { class: "progress", role: "img", "aria-label": `${i} of ${total} triaged` },
          t.queue.map((_, j) => h("div", { class: j < i ? t.done[j] : j === i ? "now" : "" }, j < i ? SIGNALS.find((x) => x[0] === t.done[j])[2] : "")))
      : h("div", { class: "tag", style: "margin-bottom: 14px" }, `${i} of ${total} triaged`);

    const main = p
      ? h("div", { style: "display:flex; flex-direction:column; gap:16px" },
          h("article", { class: "card big" },
            h("div", { class: "row" }, h("span", { class: `badge ${kind(p)}` }, LABEL[kind(p)]),
              h("span", { class: "tag" }, `${p.primary} · arXiv:${p.id} · ${i + 1} of ${total}`)),
            h("h1", null, tex(p.title)),
            h("div", { class: "soft" }, byline(p)),
            p.reason ? h("p", { class: "why" }, tex(p.reason)) : null,
            p.watch.length ? h("div", { class: "small soft" }, `Watchlist: ${p.watch.join(", ")}`) : null,
            h("p", { class: `abstract small${S.expand ? "" : " clip"}` }, tex(p.abstract)),
            h("div", { class: "row small" },
              h("button", { class: "linkbtn", onclick: () => { S.expand = !S.expand; render(); } }, S.expand ? "Show less" : "Whole abstract"),
              h("button", { class: "linkbtn", onclick: () => go("paper", p.id) }, "Open workspace (O)"),
              h("a", { href: absUrl(p), target: "_blank", rel: "noopener" }, "arXiv"))),
          h("div", { class: "actions" }, SIGNALS.map(([signal, label, key]) =>
            h("button", { class: signal, onclick: () => decide(signal) }, label, h("small", null, `key ${key}`)))),
          h("div", { class: "row small soft" },
            h("button", { class: "btn", disabled: i === 0, onclick: undo }, "Undo (U)"),
            "Every choice is stored and will train the ranking."))
      : h("article", { class: "card clear" },
          h("div", { class: "eyebrow" }, niceDate(S.date)),
          h("h1", null, total ? "Radar clear." : "Nothing left to triage."),
          h("p", { class: "why" }, `${tally.save} saved, ${tally.later} for later, ${tally.known} already known, ${tally.drop} not for you.`),
          h("div", { class: "row" },
            h("button", { class: "btn primary", onclick: () => go("radar") }, "Back to the radar"),
            i ? h("button", { class: "btn", onclick: undo }, "Undo the last one") : null,
            !t.all && archived ? h("button", { class: "btn", onclick: () => { t.all = true; resetTriage(); render(); } }, `Go through the other ${archived} too`) : null));

    return h("div", { class: "deck" }, progress,
      h("div", { class: "split" },
        h("section", { class: "left" }, main),
        h("aside", { class: "right", style: "flex-basis: 260px" },
          h("div", { class: "tally" }, SIGNALS.map(([signal, label]) =>
            h("div", null, h("span", { class: "small soft" }, label), h("b", { style: `color: var(--${signal})` }, tally[signal])))),
          h("label", { class: "small soft", style: "display:flex; gap:10px; align-items:flex-start; cursor:pointer" },
            h("input", { type: "checkbox", style: "margin-top:3px; flex:none", checked: t.all, onchange: (e) => { t.all = e.target.checked; resetTriage(); render(); } }),
            `Include the ${archived} archived and unscreened papers`))));
  }

  // ---------- list ----------
  function listView() {
    const q = S.query.trim().toLowerCase();
    const hit = (p) => !q || [p.title, p.abstract, p.reason, p.authors.join(" "), p.primary, p.id, p.topics.join(" ")].join(" ").toLowerCase().includes(q);
    const groups = ["must", "disc", "skim", "none", "archive"].map((k) => [k, S.order.map((id) => S.byId.get(id)).filter((p) => kind(p) === k && hit(p))]);
    return h("div", null,
      h("input", { id: "search", class: "search", type: "search", placeholder: "Search titles, authors, abstracts and reasons", "aria-label": "Search", value: S.query,
        oninput: (e) => { S.query = e.target.value; render(); } }),
      groups.filter(([, items]) => items.length).map(([k, items]) =>
        h("section", { class: "group" },
          h("div", { class: "eyebrow" }, `${LABEL[k]} · ${items.length}`),
          items.map((p) => h("button", { class: "item", onclick: () => go("paper", p.id) },
            h("div", { class: "t" }, tex(p.title)),
            p.reason ? h("div", { class: "r small" }, tex(p.reason)) : null,
            h("div", { class: "m tag" }, [byline(p), p.primary, p.feedback ? `marked: ${p.feedback}` : null, p.watch.length ? `watchlist: ${p.watch.join(", ")}` : null].filter(Boolean).join(" · ")))))),
      groups.every(([, items]) => !items.length) ? h("p", { class: "soft", style: "margin-top: 20px" }, "Nothing matches.") : null);
  }

  // ---------- workspace ----------
  async function loadPaper(id) {
    S.paper = null; S.paperErr = null; S.askErr = null; S.draft = "";
    render();
    try {
      S.paper = await api(`/api/paper/${id}`);
      render();
      if (!S.paper.text || S.paper.text.source !== "html") loadText(id);
    } catch (e) { S.paperErr = e.message; render(); }
  }
  async function loadText(id) {
    S.textBusy = true; render();
    try {
      const text = await api(`/api/paper/${id}/text`, {});
      if (S.paper && S.paper.id === id) S.paper.text = text;
    } catch (e) { if (S.paper && S.paper.id === id) S.paper.textErr = e.message; }
    S.textBusy = false; render();
  }
  async function askNow(question) {
    const text = (question || S.draft).trim();
    const id = S.paperId;
    if (!text || S.asking) return;
    const thread = S.chats.get(id) || [];
    S.chats.set(id, thread);
    const history = thread.map(({ role, content }) => ({ role, content }));
    thread.push({ role: "user", content: text });
    S.draft = ""; S.asking = true; S.askErr = null;
    render();
    try {
      const out = await api("/api/ask", { arxiv_id: id, question: text, history });
      thread.push({ role: "assistant", content: out.answer, meta: out });
      if (S.paper && S.paper.id === id && (!S.paper.text || S.paper.text.source !== out.source)) loadText(id);
      refreshStatus().then(render);
    } catch (e) {
      thread.pop();
      S.draft = text;
      S.askErr = e.message;
    }
    S.asking = false; render();
  }

  // Minimal formatting for answers: paragraphs, lists, bold, italics and code.
  function inline(text) {
    const out = [];
    const pattern = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\s][^*\n]*\*)/g;
    let last = 0;
    for (const m of text.matchAll(pattern)) {
      if (m.index > last) out.push(...tex(text.slice(last, m.index)));
      const token = m[0];
      if (token.startsWith("`")) out.push(h("code", null, token.slice(1, -1)));
      else if (token.startsWith("**")) out.push(h("strong", null, token.slice(2, -2)));
      else out.push(h("em", null, token.slice(1, -1)));
      last = m.index + token.length;
    }
    if (last < text.length) out.push(...tex(text.slice(last)));
    return out;
  }
  function rich(text) {
    const out = [];
    let list = null, para = [];
    const flush = () => {
      if (para.length) { out.push(h("p", null, para.flatMap((line, i) => (i ? [h("br"), ...inline(line)] : inline(line))))); para = []; }
      list = null;
    };
    for (const raw of text.replace(/\r/g, "").split("\n")) {
      const line = raw.trimEnd();
      const bullet = line.match(/^\s*[-*•]\s+(.*)$/);
      const number = line.match(/^\s*\d+[.)]\s+(.*)$/);
      const heading = line.match(/^#{1,6}\s+(.*)$/);
      if (!line.trim()) { flush(); continue; }
      if (bullet || number) {
        const tag = bullet ? "ul" : "ol";
        if (!list || list.tagName.toLowerCase() !== tag) { flush(); list = h(tag); out.push(list); }
        list.append(h("li", null, inline((bullet || number)[1])));
      } else if (heading) { flush(); out.push(h("p", null, h("strong", null, heading[1]))); }
      else { if (list) flush(); para.push(line); }
    }
    flush();
    return out;
  }

  function figures(p) {
    const text = p.text;
    if (S.textBusy && !text) return h("p", { class: "soft dots" }, "Fetching the full text and figures from arXiv");
    if (p.textErr) return h("div", { class: "notice error" }, p.textErr);
    if (!text) return null;
    if (text.source !== "html") {
      return h("div", { class: "notice" }, "arXiv has no HTML version of this paper, so there are no figures here and questions are answered from the abstract only. ",
        h("a", { href: pdfUrl(p), target: "_blank", rel: "noopener" }, "Open the PDF"), ".");
    }
    const shown = text.figures.map((f) => ({ ...f, images: f.images.filter(arxivImage) })).filter((f) => f.images.length);
    if (!shown.length) return h("p", { class: "soft small" }, "No figures were found in the HTML version.");
    return h("div", { class: "figs" }, shown.flatMap((f, i) => f.images.map((src, j) =>
      h("button", { class: "fig", "aria-label": `Open ${f.label || `figure ${i + 1}`}`, onclick: () => { S.light = { src, label: f.label, caption: f.caption }; render(); } },
        h("img", { src, alt: "", loading: "lazy", referrerpolicy: "no-referrer" }),
        h("span", null, h("b", null, f.label || `Figure ${i + 1}`, f.images.length > 1 ? ` (${j + 1}/${f.images.length})` : ""),
          h("span", { class: "cap" }, tex(f.caption)))))));
  }

  function askPanel(p) {
    const thread = S.chats.get(p.id) || [];
    const st = S.status || {};
    const text = p.text;
    const basis = !text ? "" : text.source === "html"
      ? `Full text of v${text.version}${text.truncated ? ", cut for length" : ""} · ${text.chars.toLocaleString()} characters`
      : "Abstract only";
    return h("section", { class: "card ask" },
      h("h2", { style: "font-size: 18px" }, "Ask about this paper"),
      h("div", { class: "tag" }, [st.ask_model, basis, st.spend ? `${money(st.spend.today)} of $${st.caps.today} spent today` : null].filter(Boolean).join(" · ")),
      st.ask_ready === false ? h("div", { class: "notice" }, `${st.ask_key} is not set, so questions cannot be asked yet.`) : null,
      thread.length ? h("div", { class: "thread" }, thread.map((turn) => turn.role === "user"
        ? h("div", { class: "q" }, turn.content)
        : h("div", { class: "a" }, rich(turn.content),
            h("div", { class: "meta" }, [turn.meta.source === "html" ? `from the full text of v${turn.meta.version}` : "from the abstract only",
              money(turn.meta.cost_usd), turn.meta.cache_read_tokens ? `${Math.round((100 * turn.meta.cache_read_tokens) / Math.max(1, turn.meta.input_tokens))}% of input reused` : null].filter(Boolean).join(" · ")))))
        : h("div", { class: "chips" }, STARTERS.map((q) => h("button", { disabled: S.asking, onclick: () => askNow(q) }, q))),
      S.asking ? h("p", { class: "soft dots" }, "Reading the paper") : null,
      S.askErr ? h("div", { class: "notice error" }, S.askErr) : null,
      h("label", { for: "ask-input", class: "small soft" }, "Your question"),
      h("textarea", { id: "ask-input", placeholder: "Ask anything about the methods, numbers, assumptions or figures", value: S.draft,
        oninput: (e) => { S.draft = e.target.value; },
        onkeydown: (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); askNow(); } } }),
      h("div", { class: "row" },
        h("button", { class: "btn primary", disabled: S.asking, onclick: () => askNow() }, "Ask"),
        h("span", { class: "small soft" }, "Ctrl or ⌘ + Enter. Answers come from the text and captions, not the images.")));
  }

  function paperView() {
    if (S.paperErr) return h("div", { class: "notice error" }, S.paperErr);
    const p = S.paper;
    if (!p) return h("p", { class: "soft dots" }, "Opening");
    const k = kind(p);
    return h("div", { class: "paper", style: "display:flex; flex-direction:column; gap:24px" },
      h("section", { class: "section" },
        h("div", { class: "row" },
          h("button", { class: "linkbtn", onclick: () => go("radar") }, "← Radar"),
          h("span", { class: `badge ${k}` }, LABEL[k]),
          h("span", { class: "tag" }, `${p.categories.join(" ")} · arXiv:${p.id}v${p.version} · announced ${niceDate(p.announced)}`)),
        h("h1", null, tex(p.title)),
        h("div", { class: "soft" }, p.n_authors > 12 ? `${p.authors.slice(0, 12).join(", ")} and ${p.n_authors - 12} more` : p.authors.join(", ")),
        p.reason ? h("p", { class: "why" }, tex(p.reason), h("span", { class: "tag" }, "  (screened from the abstract)")) : null,
        p.watch.length ? h("div", { class: "small soft" }, `Watchlist: ${p.watch.join(", ")}`) : null,
        h("div", { class: "row" }, feedbackButtons(p),
          h("a", { class: "btn", href: absUrl(p), target: "_blank", rel: "noopener" }, "arXiv"),
          h("a", { class: "btn", href: pdfUrl(p), target: "_blank", rel: "noopener" }, "PDF"))),
      h("div", { class: "split" },
        h("div", { class: "left", style: "gap: 24px" },
          h("section", { class: "section" }, h("div", { class: "eyebrow" }, "Figures"), figures(p)),
          h("section", { class: "section" }, h("div", { class: "eyebrow" }, "Abstract"), h("p", { class: "abstract" }, tex(p.abstract)))),
        h("aside", { class: "right", style: "flex-basis: 440px" }, askPanel(p))));
  }

  // ---------- frame ----------
  function bar() {
    const i = S.days.findIndex((d) => d.date === S.date);
    const st = S.status;
    return h("header", { class: "bar" },
      h("div", { class: "brand" }, "AstroRadar"),
      h("nav", { class: "nav", "aria-label": "Views" }, [["radar", "Radar"], ["triage", "Triage"], ["list", "List"]].map(([id, label]) =>
        h("button", { "aria-current": S.view === id ? "page" : null, onclick: () => go(id) }, label))),
      h("div", { class: "dates" },
        h("button", { "aria-label": "Earlier day", disabled: i < 0 || i >= S.days.length - 1, onclick: () => loadDay(S.days[i + 1].date) }, "‹"),
        h("select", { "aria-label": "Announcement day", onchange: (e) => loadDay(e.target.value) },
          S.days.map((d) => h("option", { value: d.date, selected: d.date === S.date }, `${niceDate(d.date)} · ${d.papers} papers`))),
        h("button", { "aria-label": "Later day", disabled: i <= 0, onclick: () => loadDay(S.days[i - 1].date) }, "›")),
      st ? h("div", { class: "spend", title: "Model spend" }, `${money(st.spend.today)} today · ${money(st.spend.month)} this month`) : null,
      h("button", { class: "btn", style: "min-height: 40px", "aria-label": "Keyboard shortcuts", onclick: () => { S.help = true; render(); } }, "?"));
  }

  function overlay() {
    if (S.light) {
      const f = S.light;
      return h("div", { class: "shade", onclick: (e) => { if (e.target === e.currentTarget) { S.light = null; render(); } } },
        h("div", { class: "light", role: "dialog", "aria-label": f.label || "Figure" },
          h("img", { src: f.src, alt: f.label || "Figure", referrerpolicy: "no-referrer" }),
          h("div", null, h("b", null, f.label), f.label ? ". " : "", tex(f.caption)),
          h("div", { class: "row" },
            h("button", { class: "btn primary", onclick: () => { const q = `What does ${f.label || "this figure"} show, and what should I take from it?`; S.light = null; askNow(q); } }, `Ask about ${f.label || "this figure"}`),
            h("a", { class: "btn", href: f.src, target: "_blank", rel: "noopener" }, "Open the image"),
            h("button", { class: "btn", onclick: () => { S.light = null; render(); } }, "Close"))));
    }
    if (S.help) {
      const keys = [["S  L  K  X", "Save, later, known, not for me"], ["U", "Undo the last triage choice"], ["← →", "Move between papers on the radar"],
        ["O or Enter", "Open the workspace"], ["1  2  3", "Radar, triage, list"], ["Esc", "Close or go back"], ["?", "This help"]];
      return h("div", { class: "shade", onclick: (e) => { if (e.target === e.currentTarget) { S.help = false; render(); } } },
        h("div", { class: "light", role: "dialog", "aria-label": "Keyboard shortcuts" },
          h("h2", { style: "font-size: 18px" }, "Keyboard"),
          h("div", { class: "help" }, keys.flatMap(([k, what]) => [h("span", { class: "kbd" }, k), h("span", null, what)])),
          h("button", { class: "btn", onclick: () => { S.help = false; render(); } }, "Close")));
    }
    return null;
  }

  function render() {
    const active = document.activeElement;
    const keep = active && active.id ? { id: active.id, start: active.selectionStart, end: active.selectionEnd } : null;
    let body;
    if (S.loading && !S.papers.length) body = h("p", { class: "soft dots" }, "Loading");
    else if (S.view === "paper") body = paperView();
    else if (!S.papers.length) body = null;
    else if (S.view === "triage") body = triageView();
    else if (S.view === "list") body = listView();
    else body = radarView();
    $app.replaceChildren(bar(), h("main", { class: "page" }, S.error ? h("div", { class: "notice error" }, S.error) : null, body), overlay() || "");
    if (keep) {
      const again = document.getElementById(keep.id);
      if (again) { again.focus(); try { again.setSelectionRange(keep.start, keep.end); } catch (_) { /* not a text field */ } }
    }
  }

  // ---------- keyboard ----------
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (S.light || S.help) { S.light = null; S.help = false; render(); }
      else if (S.view === "paper" && !/^(TEXTAREA|INPUT)$/.test(e.target.tagName)) go("radar");
      return;
    }
    if (e.metaKey || e.ctrlKey || e.altKey || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || S.light || S.help) return;
    const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    const signal = { s: "save", l: "later", k: "known", x: "drop" }[key];
    if (key === "?") { S.help = true; render(); return; }
    if (key === "1") return go("radar");
    if (key === "2") return go("triage");
    if (key === "3") return go("list");
    if (S.view === "triage") {
      if (signal) { e.preventDefault(); decide(signal); }
      else if (key === "u") undo();
      else if (key === "o" || key === "Enter") { const id = S.triage.queue[S.triage.done.length]; if (id) go("paper", id); }
    } else if (S.view === "radar") {
      const ring = S.order.filter((id) => matches(S.byId.get(id)) && (S.filter !== "all" || !["archive", "none"].includes(kind(S.byId.get(id)))));
      if (key === "ArrowRight" || key === "ArrowLeft") {
        if (!ring.length) return;
        const at = ring.indexOf(S.sel);
        S.sel = ring[(at + (key === "ArrowRight" ? 1 : -1) + ring.length) % ring.length];
        S.expand = false; e.preventDefault(); render();
      } else if (signal && S.sel) toggle(S.sel, signal);
      else if ((key === "o" || key === "Enter") && S.sel && e.target === document.body) go("paper", S.sel);
    } else if (S.view === "paper" && signal && S.paper) toggle(S.paper.id, signal);
  });

  boot();
})();
