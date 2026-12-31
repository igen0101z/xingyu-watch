// How much each model was used today, and what is left of the money
import { reactive } from "../vendor/vue.js";
import { api, attempt } from "./api.js";
import { L } from "./lang/index.js";
import { onMessage } from "./store.js";

export const usage = reactive({ of: {}, busy: false }); // of: model id -> { model_name, balance, usage }
let wanted = false; // nobody has looked at it yet
export async function loadUsage() {
  wanted = true;
  try { Object.assign(usage.of, (await api("/api/billing/summary?refresh=0")).items); } catch (_) { /* the lines stay empty */ }
}
export async function refreshUsage(id) {
  usage.busy = true;
  await attempt(async () => { usage.of[id] = await api(`/api/model-profiles/${encodeURIComponent(id)}/billing?refresh=1`); });
  usage.busy = false;
}
for (const type of ["welcome", "model_profiles_updated"]) onMessage(type, () => wanted && loadUsage());
onMessage("usage_updated", (msg) => { usage.of[msg.model_profile_id] = { ...usage.of[msg.model_profile_id], usage: msg.usage }; });

export const short = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1000 ? `${(n / 1000).toFixed(1)}K` : `${Math.round(n)}`);
export function todayLine(id) {
  const day = usage.of[id]?.usage?.today;
  if (!day) return "";
  const parts = [L.usage.times(day.requests || 0)];
  if (day.total_tokens) parts.push((day.estimated ? L.usage.about : "") + L.usage.tokens(short(day.total_tokens)));
  if (day.search_calls) parts.push(L.usage.searches(day.search_calls));
  if (day.cost_usd >= 0.005) parts.push(`$${day.cost_usd.toFixed(2)}`);
  return parts.join(L.sep);
}
// The same for a day or a month, below the number of requests
export function usageLine(part = {}, withCost = true) {
  const parts = [(part.estimated && part.total_tokens ? L.usage.about : "") + L.usage.tokens(short(part.total_tokens || 0))];
  if (part.search_calls) parts.push(L.usage.searches(part.search_calls));
  if (withCost && part.cost_usd >= 0.001) parts.push(`$${part.cost_usd.toFixed(3)}`);
  return parts.join(L.sep);
}
// The balance on the page of a model: the number, what it is made of, and what to do about it
export function moneyBox(id) {
  const W = L.models.money, info = usage.of[id], b = info?.balance || {}, kind = info?.billing_provider;
  const dollars = (n) => `${{ CNY: "¥", USD: "$" }[b.currency] ?? `${b.currency || ""} `}${Number(n || 0).toFixed(2)}`;
  const box = { label: W.left, value: "—", sub: "", note: "", low: !!b.low_balance, again: !!b.supported };
  if (!info) return { ...box, sub: W.reading };
  if (b.status === "ok") {
    const sub = { deepseek: () => W.deepseek(dollars(b.topped_up_balance), dollars(b.granted_balance)), xai: () => (b.cycle_used_usd > 0 ? W.cycle(b.cycle_used_usd.toFixed(2)) : W.account), openrouter: () => W.used(dollars(b.total_usage)) }[b.provider];
    return { ...box, value: b.formatted || "—", sub: sub ? sub() : "", note: b.low_balance ? W.low : "" };
  }
  if (b.status === "local_free") return { ...box, value: W.free };
  if (b.status === "needs_key") return { ...box, value: W.off, sub: kind === "xai" ? W.needsManagement : W.needsKey, note: kind === "xai" ? W.xaiHow : "" };
  if (b.status === "error") return { ...box, value: W.failed, low: true, note: b.error || L.noAnswer };
  if (kind === "anthropic") return { ...box, value: `$${Number(info.usage?.month?.cost_usd || 0).toFixed(3)}`, label: W.spent, sub: W.claude, note: W.claudeWhy };
  return { ...box, sub: W.cannot };
}
// What to say about the money, whether it is running low, and whether it makes sense to ask again
export function moneyLine(id) {
  const info = usage.of[id], money = info?.balance || {};
  const text = { ok: L.usage.left(money.formatted), local_free: L.usage.free, error: L.usage.failed, needs_key: money.hint || L.usage.needsKey }[money.status] || "";
  return { text, low: !!money.low_balance || money.status === "error", again: ["deepseek", "xai", "openrouter"].includes(info?.billing_provider) };
}
