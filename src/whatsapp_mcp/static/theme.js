(() => {
  const KEY = "wa_mcp_theme";

  function readTheme() {
    try {
      return localStorage.getItem(KEY) === "light" ? "light" : "dark";
    } catch (_e) {
      return "dark";
    }
  }

  function applyTheme(theme) {
    const next = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    const btn = document.getElementById("themeBtn");
    if (!btn) return;
    btn.textContent = next === "dark" ? "Light" : "Dark";
    btn.setAttribute("aria-label", next === "dark" ? "Switch to light theme" : "Switch to dark theme");
    btn.title = next === "dark" ? "Switch to light theme" : "Switch to dark theme";
  }

  function setTheme(theme) {
    applyTheme(theme);
    try { localStorage.setItem(KEY, theme === "light" ? "light" : "dark"); } catch (_e) {}
  }

  applyTheme(readTheme());

  function bindToggle() {
    const btn = document.getElementById("themeBtn");
    if (!btn || btn.dataset.bound === "1") return;
    btn.dataset.bound = "1";
    applyTheme(readTheme());
    btn.addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
      setTheme(cur === "dark" ? "light" : "dark");
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindToggle);
  } else {
    bindToggle();
  }

  window.addEventListener("storage", (event) => {
    if (event.key === KEY) applyTheme(readTheme());
  });
})();
