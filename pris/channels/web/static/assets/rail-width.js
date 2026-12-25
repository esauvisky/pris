"use strict";

// The width of the chat's conversation rail, kept per browser. Loaded in the page's head without defer, like
// text-size.js, so the first draw already has it. On a narrow screen the rail is a drawer with a width of its own,
// and nothing there reads this one.
const RAIL_WIDTH_KEY = "pris.railWidth";
const RAIL_MIN = 220;  // the foot's two switches still fit on a line each
const RAIL_MAX = 520;
const RAIL_MAX_VW = 45;  // of the window, so a width picked in a wide one leaves the page room in a smaller one

// The width picked on this device; theme.css's until somebody moves the edge.
function applyRailWidth() {
  const stored = localStorage.getItem(RAIL_WIDTH_KEY);
  const root = document.documentElement.style;
  if (stored === null) root.removeProperty("--sidebar-w");
  else root.setProperty("--sidebar-w", `min(${stored}px, ${RAIL_MAX_VW}vw)`);
}

applyRailWidth();

// The rail's edge: the same separator as between the admin workbench's columns.
document.addEventListener("DOMContentLoaded", () => {
  const rail = document.getElementById("sidebar");
  const edge = document.getElementById("rail-resize");
  const widest = () => Math.min(RAIL_MAX, Math.floor(window.innerWidth * RAIL_MAX_VW / 100));

  // The window caps the width, and the min() in --sidebar-w follows it without help; only the ARIA values do not.
  function describe() {
    edge.setAttribute("aria-valuemax", String(widest()));
    edge.setAttribute("aria-valuenow", String(rail.offsetWidth));
  }

  function show() {
    applyRailWidth();
    describe();
    // app.js refits what it sized in px to the column.
    window.dispatchEvent(new Event("railwidth"));
  }

  function pick(px) {
    localStorage.setItem(RAIL_WIDTH_KEY, String(Math.max(RAIL_MIN, Math.min(widest(), Math.round(px)))));
    show();
  }

  edge.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();  // or a drag over a selection of the page drags that text instead
    edge.focus({ focusVisible: false });  // as a click would, for the arrows
    edge.setPointerCapture(e.pointerId);
    edge.classList.add("dragging");
    const startX = e.clientX;
    const startWidth = rail.offsetWidth;
    const move = (ev) => pick(startWidth + ev.clientX - startX);
    const end = () => {
      edge.classList.remove("dragging");
      edge.removeEventListener("pointermove", move);
      edge.removeEventListener("lostpointercapture", end);
    };
    edge.addEventListener("pointermove", move);
    edge.addEventListener("lostpointercapture", end);
  });
  edge.addEventListener("keydown", (e) => {
    if (e.altKey || e.ctrlKey || e.metaKey) return;  // Alt+Left is the browser's Back
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    pick(rail.offsetWidth + (e.key === "ArrowLeft" ? -16 : 16));
  });
  edge.addEventListener("dblclick", () => {
    localStorage.removeItem(RAIL_WIDTH_KEY);
    show();
  });
  window.addEventListener("resize", describe);
  // Another tab of this browser moved the edge.
  window.addEventListener("storage", (e) => { if (e.key === RAIL_WIDTH_KEY) show(); });
  show();
});
