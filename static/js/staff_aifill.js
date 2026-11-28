(() => {
  const box = document.querySelector("[data-fill]");
  if (!box) return;

  const target = box.querySelector("[data-fill-target]");
  const retry = box.querySelector("[data-fill-retry]");
  const summary = box.querySelector("[data-fill-summary]");
  const start = box.querySelector("[data-fill-start]");
  const stop = box.querySelector("[data-fill-stop]");
  const status = box.querySelector("[data-fill-status]");
  let running = false;

  const describe = (d) => {
    const q = (n) => `${n} approved question${n === 1 ? "" : "s"}`;
    let text = `${d.below} of ${d.total} approved questions have fewer than ${d.target} answers.`;
    if (d.below === 1) text = `1 of ${d.total} approved questions has fewer than ${d.target} answers.`;
    if (d.stuck) text += ` The AI has run out of new ideas for ${d.stuck} of them.`;
    return text;
  };
  const say = (text) => { status.textContent = text; status.hidden = !text; };
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function extraProvider() {
    return typeof window.llmExtraPayload === "function" ? window.llmExtraPayload(box) : {};
  }

  async function batch() {
    const res = await fetch(box.dataset.url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": box.dataset.token },
      body: JSON.stringify({ target: Number(target.value), retry_full: retry.checked, ...extraProvider() }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "Something went wrong.");
    return data;
  }

  function finish(text) {
    running = false;
    start.disabled = false;
    target.disabled = false;
    retry.disabled = false;
    stop.hidden = true;
    say(text);
  }

  async function run() {
    running = true;
    start.disabled = true;
    target.disabled = true;
    retry.disabled = true;
    stop.hidden = false;
    let added = 0;
    try {
      while (running) {
        say("Asking the AI… this takes a few seconds a batch.");
        const data = await batch();
        summary.textContent = describe(data);
        if (data.state === "done") {
          return finish(data.stuck
            ? `Finished: ${added} answers added in this run. The AI couldn't find more for ${data.stuck} question${data.stuck === 1 ? "" : "s"}, so those stay below ${data.target}.`
            : `All done. ${added} answers added in this run.`);
        }
        if (data.state === "retry") {
          for (let left = data.wait; left > 0 && running; left--) {
            say(`The AI is busy. Trying again in ${left}s…`);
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
    // Refresh the "how many are below target" line for the new number without asking the AI anything.
    try {
      const res = await fetch(box.dataset.url + "?target=" + target.value, { credentials: "same-origin" });
      if (res.ok) summary.textContent = describe(await res.json());
    } catch (e) { /* the line just stays as it was */ }
  });
})();
