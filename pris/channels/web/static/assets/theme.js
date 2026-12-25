"use strict";

// Light or dark, for the chat and the admin panel alike. This file is loaded in the page's head without defer and
// under theme.css, so the scheme is set on <html> before anything is drawn. The choice is kept per browser; with
// none, the device's own setting decides.
const THEME_KEY = "pris.theme";
const THEME_CHOICES = [["auto", "Auto"], ["light", "Light"], ["dark", "Dark"]];
const deviceDark = matchMedia("(prefers-color-scheme: dark)");

// "light" or "dark" once somebody chose one here; null: follow the device.
function themeChoice() {
  return localStorage.getItem(THEME_KEY);
}

function applyTheme() {
  const choice = themeChoice();
  document.documentElement.dataset.theme = choice !== null ? choice : (deviceDark.matches ? "dark" : "light");
  // The installed app's status or title bar, and a phone browser's address bar, take the rail's colour.
  document.querySelector('meta[name="theme-color"]').content =
    getComputedStyle(document.documentElement).getPropertyValue("--coast");
  for (const btn of document.querySelectorAll("#theme-switch button")) {
    btn.setAttribute("aria-pressed", String(btn.dataset.theme === (choice !== null ? choice : "auto")));
  }
}

applyTheme();
deviceDark.addEventListener("change", applyTheme);
// Another tab of this browser, the chat or the admin panel, changed the choice.
window.addEventListener("storage", (e) => { if (e.key === THEME_KEY) applyTheme(); });

// The switch in the rail's foot: every page has a #theme-switch for it.
document.addEventListener("DOMContentLoaded", () => {
  const host = document.getElementById("theme-switch");
  host.className = "theme-switch";
  host.setAttribute("role", "group");
  host.setAttribute("aria-label", "Appearance");
  for (const [value, label] of THEME_CHOICES) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.dataset.theme = value;
    btn.textContent = label;
    btn.onclick = () => {
      if (value === "auto") localStorage.removeItem(THEME_KEY);
      else localStorage.setItem(THEME_KEY, value);
      applyTheme();
    };
    host.append(btn);
  }
  applyTheme();
});
