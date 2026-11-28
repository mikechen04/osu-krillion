(() => {
  const box = document.querySelector("[data-fill]");
  if (!box) return;

  const target = box.querySelector("[data-fill-target]");
  const retry = box.querySelector("[data-fill-retry]");
  const summary = box.querySelector("[data-fill-summary]");
  const start = box.querySelector("[data-fill-start]");
  const stop = box.querySelector("[data-fill-stop]");
  const status = box.querySelector("[data-fill-status]");
  const skipList = box.querySelector("[data-fill-skip-list]");
  const SKIP_STORE = "krillion.aifill.skip";
  let running = false;
  let questions = [];

  const describe = (d) => {
    let text = `${d.below} of ${d.total} approved questions have fewer than ${d.target} answers.`;
    if (d.below === 1) text = `1 of ${d.total} approved questions has fewer than ${d.target} answers.`;
    if (d.excluded) text += ` Skipping ${d.excluded}.`;
    if (d.stuck) text += ` The AI has run out of new ideas for ${d.stuck} of them.`;
    return text;
  };
  const say = (text) => { status.textContent = text; status.hidden = !text; };
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function readSkip() {
    try {
      const raw = JSON.parse(sessionStorage.getItem(SKIP_STORE) || "[]");
      return new Set((Array.isArray(raw) ? raw : []).map(Number).filter((n) => Number.isFinite(n)));
    } catch (e) {
      return new Set();
    }
  }

  function writeSkip(ids) {
    try {
      sessionStorage.setItem(SKIP_STORE, JSON.stringify([...ids]));
    } catch (e) { /* ignore */ }
  }

  function excludedIds() {
    if (!skipList) return [];
    return [...skipList.querySelectorAll("input[data-fill-skip]:not(:checked)")].map((el) => Number(el.value));
  }

  function renderSkipList(rows) {
    if (!skipList) return;
    questions = Array.isArray(rows) ? rows : [];
    const skipped = readSkip();
    if (!questions.length) {
      skipList.innerHTML = `<p class="staff-help">Nothing below the target right now.</p>`;
      return;
    }
    skipList.replaceChildren(
      ...questions.map((q) => {
        const label = document.createElement("label");
        label.className = "staff-check staff-fill__skip-item";
        const input = document.createElement("input");
        input.type = "checkbox";
        input.value = String(q.id);
        input.dataset.fillSkip = "";
        input.checked = !skipped.has(q.id); // checked = include in this run
        const text = document.createElement("span");
        text.textContent = `${q.prompt} (${q.size}${q.stuck ? ", stuck" : ""})`;
        label.append(input, text);
        input.addEventListener("change", () => writeSkip(excludedIds()));
        return label;
      })
    );
    writeSkip(excludedIds());
  }

  function extraProvider() {
    return typeof window.llmExtraPayload === "function" ? window.llmExtraPayload(box) : {};
  }

  async function batch() {
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), 50000) : null;
    let res;
    try {
      res = await fetch(box.dataset.url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRFToken": box.dataset.token },
        body: JSON.stringify({
          target: Number(target.value),
          retry_full: retry.checked,
          exclude: excludedIds(),
          ...extraProvider(),
        }),
        signal: ctrl ? ctrl.signal : undefined,
      });
    } catch (err) {
      if (err && err.name === "AbortError") {
        throw new Error("The AI request timed out. Try again — Gemini batches are kept small on purpose.");
      }
      throw new Error("Network error talking to the server (connection dropped). Try again in a moment.");
    } finally {
      if (timer) clearTimeout(timer);
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "Something went wrong.");
    return data;
  }

  function finish(text) {
    running = false;
    start.disabled = false;
    target.disabled = false;
    retry.disabled = false;
    if (skipList) skipList.querySelectorAll("input").forEach((el) => { el.disabled = false; });
    stop.hidden = true;
    say(text);
  }

  async function run() {
    running = true;
    start.disabled = true;
    target.disabled = true;
    retry.disabled = true;
    if (skipList) skipList.querySelectorAll("input").forEach((el) => { el.disabled = true; });
    stop.hidden = false;
    let added = 0;
    try {
      while (running) {
        say("Asking the AI… this takes a few seconds a batch.");
        const data = await batch();
        summary.textContent = describe(data);
        if (data.questions) renderSkipList(data.questions);
        if (data.state === "done") {
          return finish(data.stuck
            ? `Finished: ${added} answers added in this run. The AI couldn't find more for ${data.stuck} question${data.stuck === 1 ? "" : "s"}, so those stay below ${data.target}.`
            : `All done. ${added} answers added in this run.`);
        }
        if (data.state === "retry") {
          const why = data.error ? ` (${data.error})` : "";
          for (let left = data.wait; left > 0 && running; left--) {
            say(`The AI didn't answer${why}. Trying again in ${left}s…`);
            await sleep(1000);
          }
          continue;
        }
        added += data.added;
        const note = data.used_up ? " (that's all the AI could find)" : "";
        const via = data.via ? ` via ${data.via}` : "";
        say(`${data.question}: now ${data.size} answers, +${data.added}${note}${via}. ${added} added so far.`);
        await sleep(800);
      }
      finish(`Stopped. ${added} answers added in this run.`);
    } catch (err) {
      finish(err.message || "Something went wrong.");
    }
  }

  start.addEventListener("click", () => { if (!running) run(); });
  stop.addEventListener("click", () => { running = false; stop.disabled = true; say("Stopping after this batch…"); setTimeout(() => { stop.disabled = false; }, 3000); });
  target.addEventListener("change", async () => {
    try {
      const params = new URLSearchParams({ target: target.value });
      for (const id of excludedIds()) params.append("exclude", String(id));
      const res = await fetch(box.dataset.url + "?" + params.toString(), { credentials: "same-origin" });
      if (res.ok) {
        const data = await res.json();
        summary.textContent = describe(data);
        if (data.questions) renderSkipList(data.questions);
      }
    } catch (e) { /* the line just stays as it was */ }
  });

  // Seed the skip list from the overview already rendered for this target.
  (async () => {
    try {
      const res = await fetch(box.dataset.url + "?target=" + target.value, { credentials: "same-origin" });
      if (res.ok) {
        const data = await res.json();
        if (data.questions) renderSkipList(data.questions);
      }
    } catch (e) { /* empty list until first batch */ }
  })();
})();
