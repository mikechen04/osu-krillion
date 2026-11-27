/* The results reveal. Scores are worked out on the server after the day ends; this page walks you
   through them one question at a time: the question comes up, you press Reveal, your avatar climbs
   the pp chart, and the tier and points land. Then the next question, then your final rank. */
(() => {
  "use strict";
  const root = document.getElementById("results");
  if (!root || !root.dataset.apiUrl) return;

  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const urls = { api: root.dataset.apiUrl, seen: root.dataset.seenUrl, board: root.dataset.leaderboardUrl };
  const me = { avatar: root.dataset.avatar || "", name: root.dataset.name || "" };
  const calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  let data = null;
  let cancel = null;

  const live = document.createElement("div");
  live.className = "vh";
  live.setAttribute("aria-live", "polite");
  document.body.append(live);
  const say = (text) => { live.textContent = ""; setTimeout(() => { live.textContent = text; }, 50); };

  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === false || value == null) continue;
      if (key === "class") el.className = value;
      else if (key === "text") el.textContent = value;
      else el.setAttribute(key, value === true ? "" : value);
    }
    for (const kid of kids.flat()) {
      if (kid == null || kid === false) continue;
      el.append(kid.nodeType ? kid : document.createTextNode(kid));
    }
    return el;
  }

  async function getJSON(url) {
    const res = await fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } });
    const body = await res.json().catch(() => null);
    if (!res.ok) throw new Error((body && body.error && body.error.message) || "Couldn’t load your results.");
    return body;
  }

  function markSeen() {
    fetch(urls.seen, { method: "POST", credentials: "same-origin", headers: { "X-CSRFToken": csrf, Accept: "application/json" } }).catch(() => {});
  }

  function show(node) {
    if (cancel) { cancel(); cancel = null; }
    root.replaceChildren(node);
    const target = node.querySelector("[data-focus]");
    if (target) { target.setAttribute("tabindex", "-1"); target.focus({ preventScroll: false }); }
  }

  function dots(index) {
    const wrap = h("div", { class: "dots", role: "img", "aria-label": `Question ${index + 1} of ${data.items.length}` });
    data.items.forEach((_, i) => wrap.append(h("span", { class: `dot ${i < index ? "is-done" : ""} ${i === index ? "is-now" : ""}` })));
    return wrap;
  }

  function youSaid(item) {
    if (item.timed_out) return "Time ran out on this one.";
    if (item.matched) return ["You answered ", h("strong", null, item.answer || item.matched), item.answer && item.answer.toLowerCase() !== item.matched.toLowerCase() ? [", counted as ", h("strong", null, item.matched)] : "", "."];
    return "You didn’t get a valid answer in.";
  }

  // ---- step 1: the question, waiting for you to press Reveal ----
  function stepPrompt(i) {
    const item = data.items[i];
    const button = h("button", { class: "btn btn--pink btn--lg", type: "button", "data-focus": "" }, "Reveal");
    button.addEventListener("click", () => (calm ? show(stepResult(i)) : show(stepClimb(i))));
    const head = i === 0 ? `Your results for ${data.date}` : "";
    show(h("div", { class: "card center" },
      h("div", { class: "game__head" }, h("span", null, `Question ${i + 1} of ${data.items.length}`), dots(i)),
      head ? h("p", { class: "muted" }, head) : null,
      h("h2", { class: "prompt" }, item.prompt),
      h("p", { class: "muted" }, youSaid(item)),
      h("div", { class: "cta row row--center" }, button)));
    say(`Question ${i + 1}. ${item.prompt}`);
  }

  // ---- step 2: the climb (same chart as a pp ladder; 100 points = 1000pp) ----
  function stepClimb(i) {
    const item = data.items[i];
    const target = Math.min(1, Math.max(0, Number(item.points) || 0) / 100);
    const skip = h("button", { class: "btn btn--ghost btn--sm", type: "button", "data-focus": "" }, "Skip");
    const readout = h("div", { class: "reveal__pp", "aria-hidden": "true" }, "0pp");
    const grid = h("div", { class: "chart__grid", "aria-hidden": "true" });
    const rows = [];
    for (let n = 1; n <= 10; n++) {
      const row = h("div", { class: "chart__row" }, h("span", { class: "chart__tick" }, `${n * 100}pp`));
      row.style.bottom = `${n * 10}%`;
      grid.append(row);
      rows.push(row);
    }
    const bar = h("div", { class: "chart__bar", "aria-hidden": "true" });
    const face = me.avatar
      ? h("img", { class: "avatar avatar--md chart__you", src: me.avatar, alt: "", referrerpolicy: "no-referrer" })
      : h("span", { class: "avatar avatar--md avatar--fallback chart__you", "aria-hidden": "true" }, (me.name || "?").slice(0, 1).toUpperCase());
    const chart = h("div", { class: "chart" }, grid, bar, face);
    const card = h("div", { class: "card reveal" },
      h("div", { class: "game__head" }, h("span", null, `Question ${i + 1} of ${data.items.length}`), dots(i)),
      h("p", { class: "muted" }, "Let’s see how rare that was"),
      readout, chart,
      h("div", { class: "cta row row--center" }, skip));

    const D = 5200;
    const ease = (x) => (x < 0.5 ? 2 * x * x : 1 - Math.pow(-2 * x + 2, 2) / 2);
    const prog = (u) => {
      if (u < 0.3) return 0.45 * (1 - Math.pow(1 - u / 0.3, 2));
      if (u < 0.7) return 0.45 + 0.35 * ease((u - 0.3) / 0.4);
      return 0.8 + 0.2 * ease((u - 0.7) / 0.3);
    };
    let raf = 0, tm = 0, t0 = 0, H = 0, done = false;
    const finish = () => {
      if (done) return;
      done = true;
      show(stepResult(i));
    };
    const frame = (now) => {
      if (!t0) t0 = now;
      const u = Math.min(1, (now - t0) / D);
      const lvl = target > 0 ? target * prog(u) : 0.12 * Math.sin(Math.PI * Math.pow(u, 0.7));
      face.style.transform = `translateY(${-lvl * H}px)`;
      bar.style.transform = `scaleY(${lvl})`;
      readout.textContent = `${Math.round((target > 0 ? target * prog(u) : 0) * 1000)}pp`;
      rows.forEach((row, n) => row.classList.toggle("is-lit", lvl * 10 >= n + 1));
      if (u < 1) raf = requestAnimationFrame(frame);
      else tm = setTimeout(finish, 1000);
    };
    skip.addEventListener("click", finish);
    // Armed on the next frame: show() runs right after this returns and must not cancel it.
    requestAnimationFrame(() => {
      cancel = () => { done = true; cancelAnimationFrame(raf); clearTimeout(tm); };
      H = chart.clientHeight;
      raf = requestAnimationFrame(frame);
    });
    say("Revealing your result.");
    return card;
  }

  // ---- step 3: tier and points ----
  function stepResult(i) {
    const item = data.items[i];
    const last = i === data.items.length - 1;
    const button = h("button", { class: "btn btn--pink btn--lg", type: "button", "data-focus": "" }, last ? "See my final score" : "Next question");
    button.addEventListener("click", () => (last ? (markSeen(), show(stepFinal())) : stepPrompt(i + 1)));

    let note;
    if (item.timed_out || !item.matched) note = "No points for this one.";
    else note = `${item.share}% of players gave this answer (${item.plays} of ${item.total}).`;

    const card = h("div", { class: "card result" },
      h("div", { class: "game__head" }, h("span", null, `Question ${i + 1} of ${data.items.length}`), dots(i + 1)),
      h("div", { class: `tier tier-${item.tier} result__tier`, "data-focus": "", tabindex: "-1" }, item.tier_name),
      h("div", { class: `result__points tier-${item.tier}` }, `+${item.points}`),
      h("p", { class: "muted" }, item.tier ? `${item.rarity} answer` : "miss"),
      h("p", { class: "muted small" }, note),
      h("div", { class: "cta row row--center" }, button));
    say(`${item.tier_name}. ${item.points} points.`);
    return card;
  }

  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch (e) { /* fall through */ }
    try {
      const ta = h("textarea", { readonly: "", "aria-hidden": "true" });
      ta.value = text;
      ta.className = "vh";
      document.body.append(ta);
      ta.select();
      const ok = document.execCommand("copy");
      ta.remove();
      return ok;
    } catch (e) { return false; }
  }

  // ---- step 4: final score, rank, share, and what everyone said ----
  function stepFinal() {
    const wrap = h("div", { class: "grid" });
    const row = data.items.map((it) => it.emoji).join("");
    const recap = h("ol", { class: "recap" }, data.items.map((it) =>
      h("li", null,
        h("span", { class: `tier tier-${it.tier}` }, it.tier_name),
        h("span", { class: "q" }, it.prompt,
          h("span", { class: "mine" }, it.timed_out ? "Time ran out" : it.answer ? `You said: ${it.answer}` : "No answer")),
        h("strong", null, `+${it.points}`))));

    const status = h("span", { class: "vh", role: "status" });
    const copyBtn = h("button", { class: "btn btn--pink", type: "button" }, "Copy result");
    copyBtn.addEventListener("click", async () => {
      const ok = await copyText(data.share.text);
      copyBtn.textContent = ok ? "Copied!" : "Copy failed";
      status.textContent = ok ? "Result copied to clipboard" : "Could not copy";
      setTimeout(() => { copyBtn.textContent = "Copy result"; }, 2000);
    });
    const replay = h("button", { class: "btn btn--ghost", type: "button" }, "Watch again");
    replay.addEventListener("click", () => stepPrompt(0));

    wrap.append(h("div", { class: "card center" },
      h("div", { class: "muted", "data-focus": "", tabindex: "-1" }, `Your score for ${data.date}`),
      h("div", { class: "final__score" }, String(data.score), h("small", null, ` / ${data.max_score}`)),
      h("p", { class: "final__rank" }, `Rank #${data.rank} of ${data.players} player${data.players === 1 ? "" : "s"}`),
      h("div", { class: "emoji-row", role: "img", "aria-label": `Tier results: ${data.items.map((a) => a.tier_name).join(", ")}` }, row),
      recap,
      h("pre", { class: "sharebox", "aria-label": "Share text preview" }, data.share.text),
      h("div", { class: "cta row row--center" },
        copyBtn,
        h("a", { class: "btn", href: data.share.url }, "Open share page"),
        h("a", { class: "btn btn--ghost", href: urls.board }, "Leaderboard"),
        replay),
      status));

    const breakdown = h("div", { class: "card" }, h("h2", null, "What everyone answered"),
      h("p", { class: "muted small" }, "Rarity comes from how many players wrote each answer that day."));
    data.items.forEach((it, n) => {
      const list = h("ul", { class: "pop" });
      if (!it.crowd.length) list.append(h("li", null, h("span", { class: "muted" }, "Nobody gave a valid answer.")));
      it.crowd.forEach((a) => {
        const fill = h("div", { class: "bar__fill" });
        fill.style.width = `${Math.max(2, a.share)}%`;
        list.append(h("li", { class: a.mine ? "is-mine" : "" },
          h("span", { class: "name" }, a.text, a.mine ? " (you)" : "", h("span", { class: `tier tier-${a.tier}` }, a.tier ? tierName(a.tier) : "")),
          h("span", { class: "muted" }, `${a.share}% (${a.plays})`),
          h("div", { class: "bar", "aria-hidden": "true" }, fill)));
      });
      breakdown.append(h("details", { class: "break", open: n === 0 },
        h("summary", null, `${n + 1}. ${it.prompt}`), h("div", { class: "body" }, list)));
    });
    wrap.append(breakdown);
    return wrap;
  }

  const TIER_NAMES = JSON.parse(root.dataset.tierNames || "{}");
  function tierName(level) { return TIER_NAMES[level] || ""; }

  getJSON(urls.api).then((payload) => {
    data = payload;
    if (!data.items.length) {
      show(h("div", { class: "card center" }, h("h2", { "data-focus": "" }, "Nothing to reveal"), h("p", { class: "muted" }, "You didn’t answer any questions that day.")));
    } else if (data.revealed) {
      show(stepFinal());
    } else {
      stepPrompt(0);
    }
  }).catch((err) => {
    show(h("div", { class: "card center" }, h("h2", { "data-focus": "" }, "Couldn’t load your results"), h("p", { class: "muted" }, err.message)));
  });
})();
