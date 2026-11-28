/* The game screen. All rules (timer, matching, locking) live on the server; this file only
   draws the state the server sends and posts answers back. It never sees the answer pool, and
   scores stay hidden until the day has ended (see results.js). */
(() => {
  "use strict";
  const root = document.getElementById("game");
  if (!root) return;

  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const urls = {
    state: root.dataset.stateUrl,
    next: root.dataset.nextUrl,
    answer: root.dataset.answerUrl,
    suggest: root.dataset.suggestUrl,
    results: root.dataset.resultsUrl,
  };

  let state = null;
  let last = null; // the result of the question you just answered (shown before moving on)
  let timer = null;

  // A polite live region for screen readers (kept outside the re-rendered area).
  const live = document.createElement("div");
  live.className = "vh";
  live.setAttribute("aria-live", "polite");
  live.setAttribute("aria-atomic", "true");
  document.body.append(live);
  const say = (text) => { live.textContent = ""; setTimeout(() => { live.textContent = text; }, 50); };

  // ---------- tiny DOM helper (text is always set as text, never as HTML) ----------
  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === false || value == null) continue;
      if (key === "class") el.className = value;
      else if (key === "text") el.textContent = value;
      else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
      else el.setAttribute(key, value === true ? "" : value);
    }
    for (const kid of kids.flat()) {
      if (kid == null || kid === false) continue;
      el.append(kid.nodeType ? kid : document.createTextNode(kid));
    }
    return el;
  }

  class ApiError extends Error {
    constructor(message, status, code) { super(message); this.status = status; this.code = code; }
  }

  async function api(url, body) {
    const init = body === undefined
      ? { credentials: "same-origin", headers: { Accept: "application/json" } }
      : {
          method: "POST",
          credentials: "same-origin",
          headers: { Accept: "application/json", "Content-Type": "application/json", "X-CSRFToken": csrf },
          body: JSON.stringify(body),
        };
    let res;
    try { res = await fetch(url, init); } catch (e) { throw new ApiError("Network problem. Check your connection and try again.", 0); }
    let data = null;
    try { data = await res.json(); } catch (e) { /* not JSON */ }
    if (!res.ok) {
      const failure = new ApiError((data && data.error && data.error.message) || "Something went wrong.", res.status, data && data.error && data.error.code);
      if (data && data.error && typeof data.error.seconds_left === "number") failure.secondsLeft = data.error.seconds_left;
      throw failure;
    }
    return data;
  }

  // ---------- rendering plumbing ----------
  function stopTimer() { if (timer) { clearInterval(timer); timer = null; } }

  function show(node, focusEl) {
    stopTimer();
    root.replaceChildren(node);
    if (window.initCountdowns) window.initCountdowns(root);
    const target = focusEl || node.querySelector("[data-focus]");
    if (target) { target.setAttribute("tabindex", target.getAttribute("tabindex") || "-1"); target.focus({ preventScroll: false }); }
  }

  function errorBox(message) {
    return h("div", { class: "alert", role: "alert", "data-error": "" }, message);
  }

  function showError(container, message) {
    const old = container.querySelector("[data-error]");
    if (old) old.remove();
    container.append(errorBox(message));
  }

  async function reload(showQuestionId) {
    state = await api(urls.state);
    last = showQuestionId ? (state.answered.find((a) => a.question_id === showQuestionId) || null) : null;
    render();
  }

  // Run a server action from a button, with a disabled state and an inline error.
  async function act(button, container, fn) {
    button.disabled = true;
    try {
      await fn();
    } catch (err) {
      button.disabled = false;
      showError(container, err.message);
    }
  }

  function render() {
    if (!state.ready && state.status === "not_started") return show(screenNotReady());
    if (last) return show(screenResult());
    switch (state.status) {
      case "active": return screenQuestion();
      case "finished": return show(screenFinal());
      default: return show(screenIntro());
    }
  }

  // ---------- shared bits ----------
  function dots(currentPos) {
    const wrap = h("div", { class: "dots", role: "img", "aria-label": `Question ${currentPos || state.answered.length} of ${state.total_questions}` });
    for (let p = 1; p <= state.total_questions; p++) {
      const done = state.answered.find((a) => a.position === p);
      wrap.append(h("span", { class: `dot ${done ? "is-done" : ""} ${p === currentPos ? "is-now" : ""}` }));
    }
    return wrap;
  }

  // ---------- screens ----------
  function screenNotReady() {
    return h("div", { class: "card center" },
      h("h2", { "data-focus": "" }, "Today’s set isn’t ready yet"),
      h("p", { class: "muted" }, "Today’s questions aren’t up yet. Check back soon!"),
      h("p", { class: "muted small" }, "Next reset in ",
        h("strong", { "data-countdown": "", "data-target": state.next_reset_ms, "data-now": state.server_now_ms }, "--:--:--")));
  }

  function screenIntro() {
    const n = state.total_questions;
    const resuming = state.answered.length > 0;
    const card = h("div", { class: "card center" });
    const button = h("button", { class: "btn btn--pink btn--lg", type: "button", "data-focus": "" }, resuming ? "Start next question" : "Start");
    button.addEventListener("click", () => act(button, card, async () => { state = await api(urls.next, {}); last = null; render(); }));
    card.append(
      h("h2", null, resuming ? `${state.answered.length} of ${n} done. Ready for the next one?` : "Today’s set"),
      h("p", { class: "muted" }, `${n} questions, ${state.question_seconds} seconds each, one attempt a day.`),
      h("p", { class: "muted" }, "Think of an answer other people might not. Your score is hidden: after the day ends, answers are ranked by how many players wrote them, and the rarer yours was, the more it’s worth."),
      h("p", { class: "muted" }, "The clock starts the moment a question shows up. Answers lock when you send them, so no take-backs."));
    if (state.pending_reveal) {
      card.append(h("p", null, h("a", { href: urls.results }, "Your results from an earlier day are ready to watch")));
    }
    if (resuming) card.append(dots(0));
    card.append(h("div", { class: "cta row row--center" }, button));
    return card;
  }

  function screenQuestion() {
    const cur = state.current;
    const total = state.question_seconds;
    let deadline = performance.now() + cur.seconds_left * 1000; // monotonic: immune to clock changes
    let sending = false;
    let frozenLeft = null; // while an answer is being checked, the clock on screen holds still

    const input = h("input", {
      type: "text", id: "answer", name: "answer", maxlength: "100", autocomplete: "off", autocapitalize: "off",
      autocorrect: "off", spellcheck: "false", enterkeyhint: "send", "aria-describedby": "q-hint", placeholder: "Type your answer",
    });
    const submit = h("button", { class: "btn btn--pink btn--lg", type: "submit" }, "Lock it in");
    const num = h("span", { class: "timer__num", "aria-hidden": "true" }, String(Math.ceil(cur.seconds_left)));
    const fill = h("div", { class: "bar__fill" });
    const timerBox = h("div", { class: "timer" },
      h("div", { class: "timer__top" }, h("span", null, "Time left"), num),
      h("div", { class: "bar", "aria-hidden": "true" }, fill));
    const form = h("form", { class: "answer-form", autocomplete: "off" }, h("label", { class: "vh", for: "answer" }, "Your answer"), input, submit);
    const card = h("div", { class: "card" },
      h("div", { class: "game__head" }, h("span", null, `Question ${cur.position} of ${state.total_questions}`), dots(cur.position)),
      timerBox,
      h("h2", { class: "prompt", id: "q-prompt", tabindex: "-1" }, cur.prompt),
      h("p", { class: "muted", id: "q-hint" }, cur.hint || ""),
      form);

    async function send() {
      if (sending) return;
      sending = true;
      input.readOnly = true;
      submit.disabled = true;
      frozenLeft = Math.max(0, (deadline - performance.now()) / 1000); // pause the display while it's checked
      submit.textContent = "Checking…";
      try {
        const data = await api(urls.answer, { question_id: cur.question_id, answer: input.value });
        last = data.result;
        state = data;
        render();
      } catch (err) {
        if (err.status === 409) return reload(cur.question_id); // already answered/not started: trust the server
        if (err.code === "no_match") {
          // Not in the pool: the question stays open. Resume from the frozen display time so the number
          // keeps ticking from where it paused (no jump to a different value after the check).
          const resume = frozenLeft !== null ? frozenLeft : Math.max(0, (deadline - performance.now()) / 1000);
          if (resume <= 0) return reload(cur.question_id).catch(() => {});
          deadline = performance.now() + resume * 1000;
          frozenLeft = null;
          submit.textContent = "Lock it in";
          sending = false;
          input.readOnly = false;
          submit.disabled = false;
          input.select();
          showError(card, err.message);
          say(err.message);
          return;
        }
        if ((deadline - performance.now()) <= 0) return reload(cur.question_id).catch(() => {});
        if (frozenLeft !== null) deadline = performance.now() + frozenLeft * 1000;
        frozenLeft = null;
        submit.textContent = "Lock it in";
        sending = false;
        input.readOnly = false;
        submit.disabled = false;
        showError(card, err.message);
      }
    }
    form.addEventListener("submit", (e) => { e.preventDefault(); send(); });

    show(card, input);
    say(`Question ${cur.position} of ${state.total_questions}. ${cur.prompt}. ${total} seconds.`);

    let announced = new Set();
    timer = setInterval(() => {
      const left = frozenLeft !== null ? frozenLeft : Math.max(0, (deadline - performance.now()) / 1000);
      num.textContent = String(Math.ceil(left));
      fill.style.width = `${Math.min(100, (left / total) * 100)}%`;
      timerBox.classList.toggle("is-low", left <= 10 && left > 5);
      timerBox.classList.toggle("is-crit", left <= 5);
      for (const mark of [10, 5]) {
        if (left <= mark && !announced.has(mark)) { announced.add(mark); say(`${mark} seconds left`); }
      }
      if (left <= 0 && !sending) { stopTimer(); send(); } // the server decides whether it still counts
    }, 100);
  }

  // After each answer: confirm it was accepted and which pool answer it counted as. No tier, no points.
  // Those are worked out after the day ends, from what everyone answered.
  function screenResult() {
    const r = last;
    const lastOne = state.finished;
    const card = h("div", { class: "card result" });
    const button = h("button", { class: "btn btn--pink btn--lg", type: "button", "data-focus": "" }, lastOne ? "Finish" : "Next question");
    button.addEventListener("click", () => act(button, card, async () => {
      last = null;
      if (state.finished) return render();
      state = await api(urls.next, {});
      render();
    }));

    let head;
    let line;
    if (r.timed_out) { head = "Time’s up"; line = "No answer counted for this one."; }
    else if (r.matched) { head = "Locked in"; line = ["Counted as ", h("strong", null, r.matched), "."]; }
    else { head = "No valid answer"; line = "Nothing you tried was in the answer pool, so this one is a miss."; }

    card.append(
      h("div", { class: "game__head" }, h("span", null, `Question ${r.position} of ${state.total_questions}`), dots(r.position)),
      h("h2", { class: "result__lock", "data-focus": "", tabindex: "-1" }, head),
      h("p", null, line),
      h("p", { class: "muted small" }, "Your score is a surprise. It’s worked out from what everyone answers and revealed after the day ends."),
      h("div", { class: "cta row row--center" }, button));
    say(`${head}. ${r.matched ? `Counted as ${r.matched}.` : ""}`);
    return card;
  }

  // After the last answer: a small form per question to suggest answers we should have accepted.
  function suggestions() {
    const rows = state.answered.map((a) => {
      const input = h("input", { type: "text", maxlength: "100", autocomplete: "off", placeholder: "An answer we missed", "aria-label": `Suggest an answer for: ${a.prompt}` });
      const note = h("p", { class: "muted small suggest-note", role: "status" });
      const button = h("button", { class: "btn btn--ghost btn--sm", type: "submit" }, "Send");
      const form = h("form", { class: "suggest-row" }, input, button);
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const text = input.value.trim();
        if (!text) { note.textContent = "Type an answer first."; return; }
        button.disabled = true;
        try {
          const out = await api(urls.suggest, { question_id: a.question_id, text });
          input.value = "";
          note.textContent = out.repeat ? "You already sent that one."
            : out.added ? (out.left > 0 ? "Added! It counts as an answer for this question now. You can add another." : "Added! It counts as an answer for this question now.")
            : "Thanks! The team will take a look.";
        } catch (err) {
          note.textContent = err.message;
        }
        button.disabled = false;
      });
      return h("li", null, h("p", { class: "suggest-q" }, a.prompt), form, note);
    });
    return h("details", { class: "suggest-box" },
      h("summary", null, "Think we missed an answer? Add one"),
      h("p", { class: "muted small" }, "If an answer should have counted, add it. It goes straight into this question’s answers for anyone still playing it, and the team can remove anything that doesn’t belong. It won’t change scores that are already worked out."),
      h("ul", { class: "suggest-list" }, rows));
  }

  function screenFinal() {
    const recap = h("ol", { class: "recap" }, state.answered.map((a) =>
      h("li", null,
        h("span", { class: "tier tier-0" }, `#${a.position}`),
        h("span", { class: "q" }, a.prompt,
          h("span", { class: "mine" }, a.timed_out ? "Time ran out" : a.matched ? `You said: ${a.answer} (counted as ${a.matched})` : "No valid answer")),
        h("span", { class: "muted" }, "?"))));

    const card = h("div", { class: "card center" },
      h("h2", { "data-focus": "", tabindex: "-1" }, "All locked in"),
      h("p", { class: "muted" }, "Nobody knows their score yet, including us. Once the day ends, every answer is ranked by how many people wrote it, and you get to watch yours revealed question by question."),
      recap,
      h("p", { class: "mt-l" }, "Results reveal in ",
        h("strong", { "data-countdown": "", "data-target": state.next_reset_ms, "data-now": state.server_now_ms }, "--:--:--")),
      h("p", { class: "muted small" }, "12 am Eastern / 9 pm Pacific, when the next set opens."),
      suggestions());
    if (state.pending_reveal) {
      card.append(h("div", { class: "cta row row--center" },
        h("a", { class: "btn btn--pink", href: urls.results }, "Watch your earlier results")));
    }
    return card;
  }

  // ---------- go ----------
  reload().catch((err) => {
    const card = h("div", { class: "card center" });
    if (err.status === 401) {
      card.append(h("h2", null, "Please sign in"), h("a", { class: "btn btn--pink", href: "/login/?next=/play/" }, "Sign in with osu!"));
    } else {
      card.append(h("h2", null, "The game didn’t load"), h("p", { class: "muted" }, err.message),
        h("button", { class: "btn", type: "button", onclick: () => location.reload() }, "Try again"));
    }
    show(card);
  });
})();
