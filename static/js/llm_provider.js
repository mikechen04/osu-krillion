/* Optional second OpenAI-compatible provider for staff AI tools.
   Saved in sessionStorage so a fill run can keep using it; never posted except as JSON to staff endpoints. */
(() => {
  const PRESETS = {
    gemini: {
      base_url: "https://generativelanguage.googleapis.com/v1beta/openai",
      model: "gemini-3.5-flash-lite",
    },
    openai: { base_url: "https://api.openai.com/v1", model: "gpt-4o-mini" },
    openrouter: { base_url: "https://openrouter.ai/api/v1", model: "openai/gpt-oss-20b:free" },
    together: { base_url: "https://api.together.ai/v1", model: "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo" },
    groq: { base_url: "https://api.groq.com/openai/v1", model: "openai/gpt-oss-20b" },
  };
  const STORE = "krillion.llm.extra";
  // New AI Studio keys 404 on Gemini 2.5 ("not available to new users").
  const GEMINI_MODEL_ALIASES = {
    "gemini-2.5-flash-lite": "gemini-3.5-flash-lite",
    "gemini-2.5-flash": "gemini-3.8-flash",
    "gemini-2.0-flash-lite": "gemini-3.5-flash-lite",
    "gemini-2.0-flash": "gemini-3.8-flash",
    "gemini-1.5-flash": "gemini-3.5-flash-lite",
  };

  function readStore() {
    try {
      return JSON.parse(sessionStorage.getItem(STORE) || "null") || {};
    } catch (e) {
      return {};
    }
  }

  function writeStore(data) {
    try {
      sessionStorage.setItem(STORE, JSON.stringify(data));
    } catch (e) { /* private mode / quota — fields still work for this page load */ }
  }

  function lockPresetFields(box, name) {
    const base = box.querySelector("[data-llm-base]");
    const model = box.querySelector("[data-llm-model]");
    const preset = PRESETS[name];
    const locked = Boolean(preset);
    if (preset) {
      base.value = preset.base_url;
      model.value = preset.model;
    }
    base.readOnly = locked;
    model.readOnly = locked;
    base.classList.toggle("is-locked", locked);
    model.classList.toggle("is-locked", locked);
  }

  function applyPreset(box, name) {
    lockPresetFields(box, name);
  }

  function payloadFrom(box) {
    const key = (box.querySelector("[data-llm-key]")?.value || "").trim();
    if (!key) return {};
    const name = box.querySelector("[data-llm-provider]")?.value || "custom";
    const preset = PRESETS[name];
    // Named presets always send the concrete known-good URL + model (ignore stale field text).
    if (preset) {
      return { provider: name, api_key: key, base_url: preset.base_url, model: preset.model };
    }
    return {
      provider: "custom",
      api_key: key,
      base_url: (box.querySelector("[data-llm-base]")?.value || "").trim(),
      model: GEMINI_MODEL_ALIASES[(box.querySelector("[data-llm-model]")?.value || "").trim()]
        || (box.querySelector("[data-llm-model]")?.value || "").trim(),
    };
  }

  function wire(box) {
    const provider = box.querySelector("[data-llm-provider]");
    const key = box.querySelector("[data-llm-key]");
    const base = box.querySelector("[data-llm-base]");
    const model = box.querySelector("[data-llm-model]");
    const saved = readStore();

    if (saved.provider && [...provider.options].some((o) => o.value === saved.provider)) {
      provider.value = saved.provider;
    }
    if (saved.api_key) key.value = saved.api_key;
    applyPreset(box, provider.value);
    if (provider.value === "custom") {
      if (saved.base_url) base.value = saved.base_url;
      if (saved.model) model.value = GEMINI_MODEL_ALIASES[saved.model] || saved.model;
    }

    const persist = () => {
      const payload = payloadFrom(box);
      writeStore({
        provider: provider.value,
        api_key: key.value,
        base_url: payload.base_url || base.value,
        model: payload.model || model.value,
      });
    };

    provider.addEventListener("change", () => {
      applyPreset(box, provider.value);
      persist();
    });
    for (const el of [key, base, model]) el.addEventListener("change", persist);
    for (const el of [key, base, model]) el.addEventListener("input", persist);
    persist();

    box._llmPayload = () => payloadFrom(box);
  }

  document.querySelectorAll("[data-llm-extra]").forEach(wire);

  window.llmExtraPayload = (root) => {
    const box = (root || document).querySelector("[data-llm-extra]");
    if (!box) return {};
    if (typeof box._llmPayload === "function") return box._llmPayload();
    return payloadFrom(box);
  };
})();
