const pageRoot = document.documentElement;
const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");

function applyTheme(theme) {
  const dark = theme === "dark" || (theme === "auto" && systemTheme.matches);
  pageRoot.dataset.theme = dark ? "dark" : "light";
  const toggle = document.querySelector("[data-theme-toggle]");
  if (toggle) {
    toggle.setAttribute("aria-pressed", String(dark));
    toggle.title = dark ? "밝은 화면으로 전환" : "어두운 화면으로 전환";
  }
}

let theme;
try {
  theme = localStorage.getItem("theme");
} catch {
  theme = null;
}
applyTheme(theme);
systemTheme.addEventListener("change", () => applyTheme(theme));

document.addEventListener("DOMContentLoaded", () => {
  const toggle = document.querySelector("[data-theme-toggle]");
  if (!toggle) return;
  toggle.hidden = false;
  applyTheme(theme);
  toggle.addEventListener("click", () => {
    theme = pageRoot.dataset.theme === "dark" ? "light" : "dark";
    applyTheme(theme);
    try {
      localStorage.setItem("theme", theme);
    } catch {
      // The current page still uses the selected theme.
    }
  });
});
