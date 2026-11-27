/* ==========================================================================
   UI Genome v2.1 — Framework-Free Vanilla JS SDF Liquid Glass Refraction
   Works in plain HTML/JS, Electron injections, Vue, Svelte, and React.
   - Edge-only convex squircle bezel displacement via SVG <feDisplacementMap>
   - Interior text zone stays 100% flat (zero reading distortion)
   - Uses 0x0 fixed SVG host (never display:none, avoiding Chromium blank filter bug)
   - Automatically degrades to pure-CSS Liquid Glass on Safari/Firefox/lite/reduced-transparency
   ========================================================================== */

const MAP_CACHE = new Map();
let filterSeq = 0;

function supportsSvgBackdropFilter() {
  if (typeof window === "undefined" || typeof CSS === "undefined") return false;
  const ua = navigator.userAgent || "";
  const isChromium = /Chrome|Chromium|Edg\/|Electron\//.test(ua) && !/OPR\//.test(ua);
  if (!isChromium) return false;
  if (window.matchMedia && window.matchMedia("(prefers-reduced-transparency: reduce)").matches) return false;
  if (document.documentElement?.dataset?.perf === "lite") return false;
  return CSS.supports("backdrop-filter", "blur(10px)");
}

function buildSdfBezelMap(width, height, radius, bezelPx) {
  const w = Math.max(48, Math.min(360, Math.round(width)));
  const h = Math.max(48, Math.min(360, Math.round(height)));
  const r = Math.max(4, Math.min(Math.min(w, h) * 0.49, Math.round(radius)));
  const b = Math.max(6, Math.min(Math.min(w, h) * 0.35, Math.round(bezelPx)));
  const key = `${w}x${h}r${r}b${b}`;
  if (MAP_CACHE.has(key)) return MAP_CACHE.get(key);

  const canvas = document.createElement("canvas");
  canvas.width = w;
  canvas.height = h;
  const ctx = canvas.getContext("2d");
  if (!ctx) return "";

  const img = ctx.createImageData(w, h);
  const data = img.data;
  const halfW = w * 0.5;
  const halfH = h * 0.5;
  const innerHalfW = Math.max(0, halfW - r);
  const innerHalfH = Math.max(0, halfH - r);

  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const px = x + 0.5 - halfW;
      const py = y + 0.5 - halfH;
      const qx = Math.abs(px) - innerHalfW;
      const qy = Math.abs(py) - innerHalfH;
      const ox = Math.max(qx, 0);
      const oy = Math.max(qy, 0);
      const outside = Math.hypot(ox, oy);
      const inside = Math.min(Math.max(qx, qy), 0);
      const sdf = outside + inside - r;

      let dx = 0;
      let dy = 0;
      if (sdf < 0 && sdf > -b) {
        // Convex liquid lens bezel profile: flat center -> smooth edge bend
        const t = 1 + sdf / b;
        const slope = t * t * Math.sqrt(Math.max(0, 1 - (1 - t) * (1 - t)));
        let nx = 0;
        let ny = 0;
        if (outside > 0.0001) {
          nx = (ox / outside) * Math.sign(px);
          ny = (oy / outside) * Math.sign(py);
        } else if (qx > qy) {
          nx = Math.sign(px);
        } else {
          ny = Math.sign(py);
        }
        dx = -nx * slope;
        dy = -ny * slope;
      }

      const idx = (y * w + x) * 4;
      data[idx] = Math.max(0, Math.min(255, Math.round(128 + dx * 127)));
      data[idx + 1] = Math.max(0, Math.min(255, Math.round(128 + dy * 127)));
      data[idx + 2] = 128;
      data[idx + 3] = 255;
    }
  }

  ctx.putImageData(img, 0, 0);
  const url = canvas.toDataURL("image/png");
  MAP_CACHE.set(key, url);
  return url;
}

function ensureSvgHost() {
  let svg = document.getElementById("ui-genome-liquid-svg-defs");
  if (svg) return svg;
  const ns = "http://www.w3.org/2000/svg";
  svg = document.createElementNS(ns, "svg");
  svg.id = "ui-genome-liquid-svg-defs";
  svg.setAttribute("aria-hidden", "true");
  // IMPORTANT: never use display:none — Chromium drops SVG filters inside display:none trees
  svg.style.cssText =
    "position:fixed;width:0;height:0;overflow:hidden;pointer-events:none;opacity:0;left:-9999px;top:-9999px;";
  const defs = document.createElementNS(ns, "defs");
  svg.appendChild(defs);
  (document.body || document.documentElement).appendChild(svg);
  return svg;
}

/**
 * Attach real edge-only SDF Liquid Glass refraction to any DOM element.
 * Returns a cleanup function.
 */
export function attachLiquidLens(el, opts = {}) {
  if (!el || !supportsSvgBackdropFilter()) return () => {};
  const {
    bezelPx = 20,
    scale = 18,
    blur = 16,
    saturate = 155,
    brightness = 1.04,
    chromatic = false
  } = opts;

  const ns = "http://www.w3.org/2000/svg";
  const svg = ensureSvgHost();
  const defs = svg.querySelector("defs");
  const filterId = `ui-genome-lens-${++filterSeq}`;

  const filter = document.createElementNS(ns, "filter");
  filter.id = filterId;
  filter.setAttribute("x", "0%");
  filter.setAttribute("y", "0%");
  filter.setAttribute("width", "100%");
  filter.setAttribute("height", "100%");
  filter.setAttribute("color-interpolation-filters", "sRGB");

  const feImg = document.createElementNS(ns, "feImage");
  feImg.setAttribute("preserveAspectRatio", "none");
  feImg.setAttribute("result", "disp-map");
  filter.appendChild(feImg);

  if (chromatic) {
    const channels = [
      { id: "r", s: scale, matrix: "1 0 0 0 0  0 0 0 0 0  0 0 0 0 0  0 0 0 1 0" },
      { id: "g", s: Math.round(scale * 0.93), matrix: "0 0 0 0 0  0 1 0 0 0  0 0 0 0 0  0 0 0 1 0" },
      { id: "b", s: Math.round(scale * 0.86), matrix: "0 0 0 0 0  0 0 0 0 0  0 0 1 0 0  0 0 0 1 0" }
    ];
    for (const c of channels) {
      const disp = document.createElementNS(ns, "feDisplacementMap");
      disp.setAttribute("in", "SourceGraphic");
      disp.setAttribute("in2", "disp-map");
      disp.setAttribute("scale", String(c.s));
      disp.setAttribute("xChannelSelector", "R");
      disp.setAttribute("yChannelSelector", "G");
      disp.setAttribute("result", `d-${c.id}`);
      const mat = document.createElementNS(ns, "feColorMatrix");
      mat.setAttribute("in", `d-${c.id}`);
      mat.setAttribute("type", "matrix");
      mat.setAttribute("values", c.matrix);
      mat.setAttribute("result", `c-${c.id}`);
      filter.appendChild(disp);
      filter.appendChild(mat);
    }
    const b1 = document.createElementNS(ns, "feBlend");
    b1.setAttribute("in", "c-r");
    b1.setAttribute("in2", "c-g");
    b1.setAttribute("mode", "screen");
    b1.setAttribute("result", "c-rg");
    const b2 = document.createElementNS(ns, "feBlend");
    b2.setAttribute("in", "c-rg");
    b2.setAttribute("in2", "c-b");
    b2.setAttribute("mode", "screen");
    filter.appendChild(b1);
    filter.appendChild(b2);
  } else {
    const disp = document.createElementNS(ns, "feDisplacementMap");
    disp.setAttribute("in", "SourceGraphic");
    disp.setAttribute("in2", "disp-map");
    disp.setAttribute("scale", String(scale));
    disp.setAttribute("xChannelSelector", "R");
    disp.setAttribute("yChannelSelector", "G");
    filter.appendChild(disp);
  }

  defs.appendChild(filter);

  const updateMap = () => {
    const rect = el.getBoundingClientRect();
    if (rect.width < 20 || rect.height < 20) return;
    const w = rect.width;
    const h = rect.height;
    const cs = getComputedStyle(el);
    const cssRadius = parseFloat(cs.borderTopLeftRadius) || 18;
    const ratio = Math.min(1, 200 / Math.max(w, h));
    const mw = Math.max(48, Math.round(w * ratio));
    const mh = Math.max(48, Math.round(h * ratio));
    const mr = Math.round(cssRadius * ratio);
    const mb = Math.max(8, Math.round(bezelPx * ratio));
    const url = buildSdfBezelMap(mw, mh, mr, mb);
    if (url) feImg.setAttribute("href", url);
  };

  updateMap();
  const cappedBlur = Math.min(16, Math.max(8, Number(blur) || 14));
  const backdropVal = `url(#${filterId}) blur(${cappedBlur}px) saturate(${saturate}%) brightness(${brightness})`;
  el.style.backdropFilter = backdropVal;
  el.style.webkitBackdropFilter = backdropVal;

  let ro = null;
  let rafId = 0;
  if (typeof ResizeObserver !== "undefined") {
    ro = new ResizeObserver(() => {
      if (rafId) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(() => {
        rafId = 0;
        updateMap();
      });
    });
    ro.observe(el);
  }

  return () => {
    if (rafId) cancelAnimationFrame(rafId);
    if (ro) ro.disconnect();
    filter.remove();
  };
}

/**
 * Automatically attach Liquid Glass SDF refraction to every [data-liquid-lens] element.
 */
export function autoAttachLiquidLenses(root = document) {
  const cleanups = [];
  root.querySelectorAll("[data-liquid-lens]").forEach((el) => {
    if (el.dataset.liquidAttached === "1") return;
    // 跳过当前隐藏区，待 switchView 切入时按需挂载，兼顾视觉质感与显存效率
    const hiddenSec = el.closest("[hidden]");
    if (hiddenSec) return;
    el.dataset.liquidAttached = "1";
    cleanups.push(
      attachLiquidLens(el, {
        bezelPx: Number(el.dataset.liquidBezel) || 20,
        scale: Number(el.dataset.liquidScale) || 18,
        blur: Number(el.dataset.liquidBlur) || 16,
        chromatic: el.dataset.liquidChromatic === "true"
      })
    );
  });
  return () => cleanups.forEach((fn) => fn());
}
