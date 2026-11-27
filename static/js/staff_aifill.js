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

  const say = (text) => { status.textContent = text; status.hidden = !text; };
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  async function batch() {
    const res = await fetch(box.dataset.url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": box.dataset.token },
      body: JSON.stringify({ target: Number(target.value), retry_full: retry.checked }),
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
        summary.textContent = `${data.todo} of ${data.total} approved question${data.total === 1 ? "" : "s"} still below ${data.target}.`;
        if (data.state === "done") return finish(`All done. ${added} answers added in this run.`);
        if (data.state === "retry") {
          for (let left = data.wait; left > 0 && running; left--) {
            say(`The AI is busy. Trying again in ${left}s…`);
            await sleep(1000);
          }
          continue;
        }
        added += data.added;
        const note = data.used_up ? " (that's all the AI could find)" : "";
        say(`${data.question}: now ${data.size} answers, +${data.added}${note}. ${added} added so far.`);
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
      if (res.ok) { const d = await res.json(); summary.textContent = `${d.todo} of ${d.total} approved questions below ${d.target}.`; }
    } catch (e) { /* the line just stays as it was */ }
  });
})();
