// The home page: whether everything is there to talk, what to do next, and what today cost (C-24)
import { computed, onActivated, onBeforeUnmount, onDeactivated } from "../../vendor/vue.js";
import { found, goWithout, look, tell } from "../home.js";
import { L } from "../lang/index.js";
import { onMessage, store } from "../store.js";
import { loadUsage, moneyLine, usage, usageLine } from "../usage.js";
import { FirstCharacter } from "../components/FirstCharacter.js";
import { StarMap } from "../components/StarMap.js";

export const HomePage = {
  components: { FirstCharacter, StarMap },
  setup() {
    let shown = false, soon = 0;
    onActivated(() => { shown = true; look(); loadUsage(); });
    onDeactivated(() => { shown = false; });
    const again = () => { clearTimeout(soon); soon = setTimeout(() => shown && look(), 250); }; // several messages come at once
    for (const type of ["welcome", "profile_changed", "model_profiles_updated", "config_updated", "voice_service_status"]) onBeforeUnmount(onMessage(type, again));

    const now = computed(tell);
    const today = computed(() => Object.entries(usage.of)
      .filter(([, x]) => x.usage?.today?.requests)
      .sort(([, a], [, b]) => b.usage.today.requests - a.usage.today.requests)
      .map(([id, x]) => {
        const day = x.usage.today, money = moneyLine(id);
        return { id, name: x.model_name || id, times: L.usage.times(day.requests), rest: usageLine(day, false), money: day.cost_usd >= 0.005 ? L.home.cost(day.cost_usd.toFixed(2)) : x.balance?.status === "local_free" ? L.home.free : x.balance?.status === "ok" ? money.text : "", low: money.low && x.balance?.status === "ok" };
      }));
    return { L, W: L.home, store, found, look, goWithout, now, today };
  },
  template: /* html */ `
    <section class="home"><main class="main"><div class="main-in">
      <header class="night">
        <div class="night-top">
          <div class="grow" role="status"><h1>{{ now.title }}</h1><p v-if="now.text">{{ now.text }}</p></div>
          <a v-if="now.canTalk" href="#chat" :class="['btn', now.card ? 'soft' : 'fill', 'on-wide']">{{ W.go }}</a>
        </div>
        <star-map :stars="now.stars" />
      </header>
      <first-character v-if="now.first" />
      <section v-if="now.card" :class="['advice', { 'is-bad': now.card.bad }]">
        <div class="grow"><h2>{{ now.card.title }}</h2><p>{{ now.card.text }}</p></div>
        <div class="acts">
          <button v-if="now.card.without" type="button" class="btn" @click="goWithout(now.card.without)">{{ W.without[now.card.without] }}</button>
          <button v-if="now.card.again" type="button" class="btn" :disabled="found.busy" @click="look(true)">{{ found.busy ? W.asking : W.again }}</button>
          <a v-if="now.card.to" class="btn fill" :href="now.card.to">{{ now.card.go }}</a>
        </div>
      </section>
      <a v-if="now.canTalk" href="#chat" :class="['btn', now.card ? 'soft' : 'fill', 'on-phone']">{{ W.go }}</a>
      <section v-if="!store.firstTime && !now.first" class="group">
        <h3>{{ W.today }}</h3>
        <div class="rows">
          <p v-if="!today.length" class="row sub">{{ W.nothingToday }}</p>
          <a v-for="x in today" :key="x.id" class="row" :href="'#settings/model/' + encodeURIComponent(x.id)">
            <span class="grow">{{ x.name }}<span class="sub">{{ x.rest }}</span></span>
            <span class="spent"><b>{{ x.times }}</b><span :class="x.low ? 'low' : 'sub'">{{ x.money }}</span></span>
          </a>
        </div>
      </section>
    </div></main></section>`,
};
