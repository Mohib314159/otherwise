// Front page of the saved copy: the before/after slider and the method drawer.
import { initHowItWorksDrawer } from "./common.js";

initHowItWorksDrawer();

const el = document.getElementById("compare");
const before = document.getElementById("compare-before");
const divider = document.getElementById("compare-divider");
const presets = [...document.querySelectorAll(".presets button")];
let pct = 50;

function set(p, map = false) {
  pct = Math.max(0, Math.min(100, p));
  before.style.clipPath = `inset(0 ${100 - pct}% 0 0)`;
  divider.style.left = `${pct}%`;
  el.classList.toggle("map-on", map);
  el.setAttribute("aria-valuenow", String(Math.round(pct)));
  el.setAttribute("aria-valuetext", map ? "After image with changed pixels" : `${Math.round(pct)}% before, ${Math.round(100 - pct)}% after`);
  presets.forEach((b) => {
    const on = Number(b.dataset.at) === pct && b.hasAttribute("data-map") === map;
    b.classList.toggle("active", on);
    b.setAttribute("aria-pressed", String(on));
  });
}

const fromEvent = (e) => {
  const r = el.getBoundingClientRect();
  return ((e.clientX - r.left) / r.width) * 100;
};
let dragging = false;
el.addEventListener("pointerdown", (e) => { dragging = true; el.setPointerCapture(e.pointerId); set(fromEvent(e)); });
el.addEventListener("pointermove", (e) => { if (dragging) set(fromEvent(e)); });
for (const type of ["pointerup", "pointercancel"]) el.addEventListener(type, () => { dragging = false; });
el.addEventListener("keydown", (e) => {
  const step = e.shiftKey ? 10 : 2;
  const next = { ArrowLeft: pct - step, ArrowRight: pct + step, Home: 0, End: 100 }[e.key];
  if (next === undefined) return;
  e.preventDefault();
  set(next);
});
presets.forEach((b) => b.addEventListener("click", () => set(Number(b.dataset.at), b.hasAttribute("data-map"))));
set(50);
