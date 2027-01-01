// Every colour in base.css has a fixed lightness and takes only the hue from the character, so text stays readable
// whatever colour a character has. A grey character gets a grey interface.
export function hueOf(hex) {
  const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})/i.exec(hex || "");
  if (!m) return null;
  const [r, g, b] = m.slice(1).map((v) => parseInt(v, 16) / 255).map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b);
  const n = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b);
  const s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
  const x = 1.9779984951 * l - 2.428592205 * n + 0.4505937099 * s, y = 0.0259040371 * l + 0.7827717662 * n - 0.808675766 * s;
  return { h: (((Math.atan2(y, x) * 180) / Math.PI + 360) % 360).toFixed(1), k: Math.min(1, Math.hypot(x, y) / 0.12).toFixed(2) };
}
