// Otherwise — shared helpers: fetch, formatting, verdict colours, drawer, footer.

export const VERDICT_LABEL = { REAL: "Real change", NOT_REAL: "Not real", CANT_TELL: "Can't tell" };
export const VERDICT_VAR = { REAL: "--real", NOT_REAL: "--notreal", CANT_TELL: "--canttell" };

export const CHANGE_TYPE_LABEL = {
  clearing: "Clearing",
  regrowth: "Regrowth",
  flood: "Flood",
  burn: "Burn",
  construction: "Construction",
  other: "Other",
};

export const SIGNAL_LABEL = {
  NDVI: "greenness (NDVI)",
  NDWI: "surface water (NDWI)",
  NBR: "burn ratio (NBR)",
  VV: "radar VV backscatter (dB)",
  VH: "radar VH backscatter (dB)",
  RATIO: "radar VH/VV (dB)",
  NO2_TRAFFIC: "roadside / traffic NO₂",
  NO2_BACKGROUND: "urban-background NO₂",
};

export const RADAR_SIGNALS = new Set(["VV", "VH", "RATIO"]);
export const AIR_SIGNALS = new Set(["NO2_TRAFFIC", "NO2_BACKGROUND"]);

export const REASON_LABEL = {
  cloud: "Cloud or shadow over the area",
  haze: "Haze the classifier missed",
  duplicate: "Duplicate acquisition (tile overlap, merged)",
  orbit: "Different radar orbit (look angle)",
  edge: "Radar swath edge",
  "read-error": "Could not read scene",
};

// ---- saved static copy -----------------------------------------------------
// scripts/export_static.py writes a copy of the app that has no server and sets
// window.STATIC_DEMO on its pages. The live app never sets it, and then appUrl
// returns every path unchanged.

export const STATIC_DEMO = typeof window !== "undefined" && window.STATIC_DEMO === true;
// this file sits at <root>/static/common.js, whatever folder the copy is in
const SITE_ROOT = STATIC_DEMO ? new URL("../", import.meta.url).pathname : "/";

/** A root path ("/v/abc") as it is reached on this site. */
export function appUrl(path) {
  if (!STATIC_DEMO || typeof path !== "string" || !path.startsWith("/") || path.startsWith("//")) return path;
  // pages are folders in the saved copy
  return SITE_ROOT + path.slice(1).replace(/^(v\/[^/?#]+|track-record)(?=$|[?#])/, "$1/");
}

/** Saved JSON holds root paths to its images; point them into this site. */
function localise(value) {
  if (typeof value === "string") return value.startsWith("/api/") ? appUrl(value) : value;
  if (Array.isArray(value)) return value.map(localise);
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, localise(v)]));
  }
  return value;
}

// only exist on a server: the saved copy does not ask for them
const SERVER_ONLY = /^\/api\/(review\/annotations|air)\b/;

// ---- fetch helpers ---------------------------------------------------------

export async function apiGet(path) {
  if (STATIC_DEMO && SERVER_ONLY.test(path)) {
    const err = new Error("Not part of the saved copy");
    err.status = 404;
    throw err;
  }
  const res = await fetch(STATIC_DEMO ? `${appUrl(path)}.json` : path);
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const j = await res.json();
      detail = j.detail || detail;
    } catch (_) { /* not json */ }
    const err = new Error(detail);
    err.status = res.status;
    throw err;
  }
  return STATIC_DEMO ? localise(await res.json()) : res.json();
}

export async function apiPost(path, body, extraHeaders = {}) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...extraHeaders },
    body: JSON.stringify(body),
  });
  let json = null;
  try { json = await res.json(); } catch (_) { /* empty body */ }
  if (!res.ok) {
    const err = new Error((json && json.detail) || res.statusText);
    err.status = res.status;
    err.detail = json && json.detail;
    throw err;
  }
  return json;
}

// ---- formatting -------------------------------------------------------------

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** "2020-02-14" (or "2020-02-14T10:03:00Z") -> "14 Feb 2020" */
export function fmtDate(iso) {
  if (!iso) return "";
  const [y, m, d] = iso.slice(0, 10).split("-").map(Number);
  return `${d} ${MONTHS[m - 1]} ${y}`;
}

export function todayISO() {
  const d = new Date();
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

/** value formatted per-signal: indices to 2dp, radar (dB) to 1dp with suffix. */
export function fmtSignalValue(signal, value, { sign = false } = {}) {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  const s = sign && value > 0 ? "+" : "";
  if (RADAR_SIGNALS.has(signal)) return `${s}${value.toFixed(1)} dB`;
  if (AIR_SIGNALS.has(signal)) return `${s}${value.toFixed(1)} µg/m³`;
  return `${s}${value.toFixed(2)}`;
}

export function fmtHa(ha) {
  if (ha === null || ha === undefined) return "—";
  const n = Number(ha);
  return (Number.isInteger(n) ? n.toString() : n.toFixed(n < 10 ? 2 : 1)) + " ha";
}

// ---- copy link ---------------------------------------------------------------

export function wireCopyLink(button) {
  if (!button) return;
  const original = button.textContent;
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(location.href);
    } catch (_) {
      // clipboard API unavailable — fall back to a selection-based copy
      const ta = document.createElement("textarea");
      ta.value = location.href;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); } catch (_) { /* give up quietly */ }
      document.body.removeChild(ta);
    }
    button.textContent = "Copied";
    setTimeout(() => { button.textContent = original; }, 1500);
  });
}

// ---- "how this works" drawer --------------------------------------------------

const HOW_IT_WORKS_HTML = `
<button class="drawer-close" data-drawer-close aria-label="Close">&times;</button>
<div class="method-intro">
  <div class="label">Method</div>
  <h2>The idea in 20 seconds.</h2>
  <p>Seeing a change is easy. The useful question is whether this place changed <em>more than comparable places would have anyway</em>.</p>
</div>
<div class="method-flow">
  <div class="method-step">
    <span class="method-num">01</span>
    <div><strong>Find its twins.</strong><p>Nearby places that moved like this one before the event become the comparison.</p></div>
  </div>
  <div class="method-step">
    <span class="method-num">02</span>
    <div><strong>Hold that match fixed.</strong><p>We use the pre-event relationship to estimate what this place would have looked like without the event.</p></div>
  </div>
  <div class="method-step">
    <span class="method-num">03</span>
    <div><strong>Watch for the break.</strong><p>After the event, we measure how far the observed satellite signal pulls away from its counterfactual.</p></div>
  </div>
  <div class="method-step">
    <span class="method-num">04</span>
    <div><strong>Try to fool it.</strong><p>We repeat the test on untouched control places and on fake earlier dates. If this place does not stand out from the control places, Otherwise does not call the change real; a fake date that also fires is flagged on the verdict page.</p></div>
  </div>
</div>
<div class="verdict-key" aria-label="Verdict meanings">
  <div><span class="method-dot real"></span><strong>Real change</strong><small>Evidence clears the checks.</small></div>
  <div><span class="method-dot no"></span><strong>Not real</strong><small>A meaningful change is ruled out.</small></div>
  <div><span class="method-dot unsure"></span><strong>Can't tell</strong><small>The evidence is not strong enough.</small></div>
</div>
<details class="method-detail">
  <summary>Technical detail</summary>
  <div class="method-detail-body">
    <p>Sentinel-2 optical and Sentinel-1 radar observations are filtered for quality. Candidate controls are screened by land cover and terrain, then ranked by pre-event similarity.</p>
    <p>The counterfactual uses augmented synthetic control. Uncertainty is estimated with conformal inference, with spatial and pre-event placebo checks used as stress tests. Every excluded observation and intermediate diagnostic is kept in the run receipt.</p>
    <p class="method-cites">Methods: Ben-Michael, Feller &amp; Rothstein (2021); Chernozhukov, W&uuml;thrich &amp; Zhu (2021). Data via Microsoft Planetary Computer.</p>
    <p><strong>Prior art.</strong></p>
    <ul class="prior-art">
      <li><a href="https://github.com/oballinger/PWTT" target="_blank" rel="noopener">PWTT (Ballinger)</a> — pixel-wise t-test against each pixel's own history, no matched controls.</li>
      <li><a href="https://github.com/quantifyearth/tmf-implementation" target="_blank" rel="noopener">Cambridge 4C PACT / tmf-implementation</a> — pixel-matched counterfactuals for tropical forest carbon, command line, on a forest-cover map.</li>
      <li><a href="https://github.com/epingchris/placebo_evaluation" target="_blank" rel="noopener">Placebo evaluation of counterfactual methods (4C, 2025)</a> — the idea behind the placebo check.</li>
      <li>Global Forest Watch, Pachama dynamic baselines, CTrees LUCA, Earth Blox.</li>
    </ul>
  </div>
</details>
<div class="method-links">
  <a href="${appUrl("/track-record")}">Track record <span aria-hidden="true">↗</span></a>
  <a href="https://github.com/Mohib314159/otherwise" target="_blank" rel="noopener">Source <span aria-hidden="true">↗</span></a>
</div>`;

/** Mounts the drawer + backdrop once, wires every [data-drawer-trigger] to open it. */
export function initHowItWorksDrawer() {
  if (document.getElementById("how-it-works-drawer")) return;
  const backdrop = document.createElement("div");
  backdrop.className = "drawer-backdrop";
  backdrop.id = "how-it-works-backdrop";
  const drawer = document.createElement("aside");
  drawer.className = "drawer";
  drawer.id = "how-it-works-drawer";
  drawer.innerHTML = HOW_IT_WORKS_HTML;
  document.body.appendChild(backdrop);
  document.body.appendChild(drawer);

  const open = () => { drawer.classList.add("open"); backdrop.classList.add("open"); };
  const close = () => { drawer.classList.remove("open"); backdrop.classList.remove("open"); };

  document.querySelectorAll("[data-drawer-trigger]").forEach((t) => {
    t.addEventListener("click", (e) => { e.preventDefault(); open(); });
  });
  drawer.querySelector("[data-drawer-close]").addEventListener("click", close);
  backdrop.addEventListener("click", close);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
}

// ---- footer --------------------------------------------------------------------

export const DATA_ATTRIBUTION =
  "Contains modified Copernicus Sentinel data. Land cover © ESA WorldCover. " +
  "Terrain © Copernicus DEM. Data via Microsoft Planetary Computer. " +
  "© DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH 2014-2018 provided under " +
  "COPERNICUS by the European Union and ESA; all rights reserved. The organisations in charge " +
  "of the Copernicus programme by law or by delegation do not incur any liability for any use " +
  "of the Copernicus WorldDEM-30.";

export function renderFooter(el, { withHowItWorks = false } = {}) {
  if (!el) return;
  el.innerHTML = `
    <span>${DATA_ATTRIBUTION}</span>
    <span>
      ${withHowItWorks ? '<a href="#" data-drawer-trigger>How this works</a> · ' : ""}
      <a href="${appUrl("/track-record")}">Track record</a> ·
      <a href="https://github.com/Mohib314159/otherwise" target="_blank" rel="noopener">Source</a>
    </span>
  `;
}
