// The watch around the drawing in the workshop: what covers the character on the main screen. Sizes are parts of the
// radius, the same numbers as in the watch app (`WatchOverlayView.kt`, `TalkButton.kt`).
const MIC = new Path2D("M12 19v3M19 10v2a7 7 0 0 1-14 0v-2");
MIC.roundRect(9, 2, 6, 13, 3);

/** `colour` is the hue and the strength of the character's colour, from `hueOf`. The watch is always dark. */
export function drawWatch(ctx, cx, cy, r, { h, k }, date) {
  ctx.save();
  ctx.fillStyle = "rgba(5, 7, 13, 0.78)";
  ctx.beginPath();
  ctx.rect(0, 0, ctx.canvas.width, ctx.canvas.height);
  ctx.arc(cx, cy, r, 0, Math.PI * 2, true);
  ctx.fill();
  ctx.strokeStyle = "#334155";
  ctx.lineWidth = 8;
  ctx.beginPath();
  ctx.arc(cx, cy, r + 4, 0, Math.PI * 2);
  ctx.stroke();

  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.shadowColor = "rgba(0,0,0,0.85)";
  ctx.shadowBlur = 8;
  ctx.fillStyle = "#fff";
  ctx.font = `500 ${r * 0.198}px sans-serif`;
  ctx.fillText("5:45", cx, cy - r * 0.74);
  ctx.font = `${r * 0.07}px sans-serif`;
  for (const [text, angle] of [[date, -48], ["100%", 48]]) {
    ctx.save();
    ctx.translate(cx, cy);
    ctx.rotate((angle * Math.PI) / 180);
    ctx.fillText(text, 0, -r * 0.892);
    ctx.restore();
  }
  ctx.shadowBlur = 0;

  const y = cy + r * 0.77;
  ctx.fillStyle = `oklch(0.305 ${0.052 * k} ${h} / 0.8)`;
  ctx.beginPath();
  ctx.arc(cx, y, r * 0.16, 0, Math.PI * 2);
  ctx.fill();
  ctx.strokeStyle = `oklch(0.8 ${0.095 * k} ${h})`;
  ctx.lineWidth = r * 0.0125;
  ctx.beginPath();
  ctx.arc(cx, y, r * 0.16 - ctx.lineWidth / 2, 0, Math.PI * 2);
  ctx.stroke();
  const size = (r * 0.165) / 24;
  ctx.translate(cx - 12 * size, y - 12 * size);
  ctx.scale(size, size);
  ctx.strokeStyle = `oklch(0.87 ${0.068 * k} ${h})`;
  ctx.lineWidth = 2;
  ctx.lineCap = ctx.lineJoin = "round";
  ctx.stroke(MIC);
  ctx.restore();
}
