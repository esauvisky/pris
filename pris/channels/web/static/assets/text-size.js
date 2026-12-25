"use strict";

// The chat's text size, kept per browser. Loaded in the page's head without defer, like theme.js, so the first draw
// already has it. Text is sized in rem, so the root size scales all of it. The admin panel does not load this.
const TEXT_SIZE_KEY = "pris.textSize";
const TEXT_SIZES = [13, 14, 15, 16, 17, 18];  // the root font size, in px

// The size picked on this device; theme.css's 16 until somebody picks one.
function textSize() {
  const stored = localStorage.getItem(TEXT_SIZE_KEY);
  return stored === null ? 16 : Number(stored);
}

function applyTextSize() {
  document.documentElement.style.fontSize = `${textSize()}px`;
}

applyTextSize();

// The control in the rail's foot.
document.addEventListener("DOMContentLoaded", () => {
  const [smaller, larger] = document.querySelectorAll("#text-size button");
  const label = document.querySelector("#text-size output");

  function show() {
    applyTextSize();
    const at = TEXT_SIZES.indexOf(textSize());
    smaller.disabled = at === 0;
    larger.disabled = at === TEXT_SIZES.length - 1;
    label.textContent = `Text ${Math.round(textSize() / 16 * 100)}%`;
    // app.js refits what it sized in px to the text.
    window.dispatchEvent(new Event("textsize"));
  }

  function step(by) {
    localStorage.setItem(TEXT_SIZE_KEY, String(TEXT_SIZES[TEXT_SIZES.indexOf(textSize()) + by]));
    show();
  }

  smaller.onclick = () => step(-1);
  larger.onclick = () => step(1);
  // Another tab of this browser changed the size.
  window.addEventListener("storage", (e) => { if (e.key === TEXT_SIZE_KEY) show(); });
  show();
});
