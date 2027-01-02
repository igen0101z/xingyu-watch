// Dates and times the way people say them
import { ref } from "../vendor/vue.js";
import { L } from "./lang/index.js";

const format = (options) => { const f = new Intl.DateTimeFormat(L.locale, options); return (ts) => f.format(ts * 1000); };
const midnight = (date) => new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
const weekday = format({ weekday: "short" });
const date = format({ month: "numeric", day: "numeric" });

export const clock = format({ hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
export const daysAgo = (ts) => Math.round((midnight(new Date()) - midnight(new Date(ts * 1000))) / 86400000);
export const when = (ts) => { const n = daysAgo(ts); return n <= 0 ? clock(ts) : n === 1 ? L.yesterday : n < 7 ? weekday(ts) : date(ts); };
export const whenExactly = (ts) => { const n = daysAgo(ts); return n > 0 && n < 7 ? `${when(ts)} ${clock(ts)}` : when(ts); };
export const dayTitle = (ts) => { const n = daysAgo(ts); return n <= 0 ? L.today : n === 1 ? L.yesterday : L.dayTitle(date(ts), weekday(ts)); };

// "12 minutes ago" stays true while the page is open: whatever shows it is drawn again every half minute
export const now = ref(Date.now());
setInterval(() => { now.value = Date.now(); }, 30000);
// The time zone of this browser, and what time it is now in any
export const hereZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
export const timeIn = (timeZone) => new Intl.DateTimeFormat(L.locale, { timeZone, hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(now.value);
const relative = new Intl.RelativeTimeFormat(L.locale, { numeric: "auto" });
export function ago(ts) {
  const minutes = Math.floor((now.value / 1000 - ts) / 60), days = daysAgo(ts);
  if (minutes < 1) return L.justNow;
  if (minutes < 60) return relative.format(-minutes, "minute");
  if (days < 1) return relative.format(-Math.floor(minutes / 60), "hour");
  return days < 7 ? relative.format(-days, "day") : date(ts);
}
