(() => {
  const form = document.querySelector("form[data-ai-answers-url]");
  if (!form) return;

  const poolBox = form.querySelector("textarea[name=pool]");
  const count = form.querySelector("[data-pool-count]");
  const btn = form.querySelector("[data-ai-answers]");
  const status = form.querySelector("[data-ai-answers-status]");
  const csrf = form.querySelector("input[name=csrfmiddlewaretoken]")?.value || "";

  function lines() {
    return poolBox.value.split("\n").filter((line) => line.trim()).length;
  }
  function updateCount() {
    if (count) count.textContent = String(lines());
  }
  function setStatus(text) {
    if (!status) return;
    status.textContent = text || "";
    status.hidden = !text;
  }

  poolBox.addEventListener("input", updateCount);
  updateCount();
  if (!btn) return;

  btn.addEventListener("click", async () => {
    const prompt = (form.querySelector("[name=prompt]")?.value || "").trim();
    if (prompt.length < 8) {
      setStatus("Write the question first.");
      return;
    }
    btn.disabled = true;
    setStatus("Asking the AI for more answers…");
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), 50000) : null;
    try {
      const extra = typeof window.llmExtraPayload === "function" ? window.llmExtraPayload(form) : {};
      const res = await fetch(form.dataset.aiAnswersUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
        credentials: "same-origin",
        body: JSON.stringify({ prompt, pool: poolBox.value, ...extra }),
        signal: ctrl ? ctrl.signal : undefined,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setStatus(data.error || "The AI request failed.");
        return;
      }
      poolBox.value = data.pool;
      updateCount();
      const via = data.via ? ` via ${data.via}` : "";
      setStatus(
        data.added
          ? `Added ${data.added} new answer${data.added === 1 ? "" : "s"} (${data.total} total)${via}. Read through them, then save.`
          : `The AI had nothing new to add${via}.`
      );
    } catch (err) {
      if (err && err.name === "AbortError") {
        setStatus("The AI request timed out. Try again.");
      } else {
        setStatus("Network error talking to the server (connection dropped). Try again in a moment.");
      }
    } finally {
      if (timer) clearTimeout(timer);
      btn.disabled = false;
    }
  });
})();
