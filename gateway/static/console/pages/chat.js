// Talking with a character: the partners on the left, the conversation, and the portrait on the right.
// On the stage the portrait takes the whole page. It is the same element in both, so it goes on moving.
import { computed, onActivated, onBeforeUnmount, onDeactivated, ref, watch, watchEffect } from "../../vendor/vue.js";
import { About } from "../components/About.js";
import { ChatMenu } from "../components/ChatMenu.js";
import { Composer } from "../components/Composer.js";
import { Feed } from "../components/Feed.js";
import { Language } from "../components/Language.js";
import { People } from "../components/People.js";
import { Pop } from "../components/Pop.js";
import { hasDrawing, Portrait } from "../components/Portrait.js";
import { Readings } from "../components/Readings.js";
import { Seen } from "../components/Seen.js";
import { Sky } from "../components/Sky.js";
import { Stage } from "../components/Stage.js";
import { toast } from "../api.js";
import { L } from "../lang/index.js";
import { onStage, stageMode } from "../look.js";
import { mic, voice } from "../sound.js";
import { active, bondOf, store, watchNow } from "../store.js";
import { startOver, stopListening, talk } from "../talk.js";

export const ChatPage = {
  components: { About, ChatMenu, Composer, Feed, Language, People, Pop, Portrait, Readings, Seen, Sky, Stage },
  setup() {
    const open = ref(""), here = ref(true); // open: the dialog that is open, "people" or "menu"
    const nobody = computed(() => store.link === "on" && !active.value);
    const drawn = computed(() => hasDrawing(active.value));
    const stage = computed(() => stageMode.value && drawn.value);
    onActivated(() => { here.value = true; });
    onDeactivated(() => { here.value = false; stopListening(); }); // no other page shows that the microphone is on
    watchEffect(() => { onStage.value = here.value && stage.value; });
    onBeforeUnmount(() => { onStage.value = false; });

    const status = computed(() => {
      if (mic.on || talk.state === "listening") return "listening";
      if (voice.here || voice.there || talk.state === "speaking") return "speaking";
      return talk.state === "thinking" ? "thinking" : "";
    });
    watch(() => talk.touch, (touch) => { if (here.value && !drawn.value) toast(L.chat.touches[touch.kind]); }); // nobody there to show it
    return { L, store, watchNow, startOver, talk, me: active, bond: computed(() => active.value && bondOf(active.value)), open, nobody, drawn, stage, status, setStage: (on) => { stageMode.value = on; } };
  },
  template: /* html */ `
    <section :class="['chat', { 'is-stage': stage, 'is-empty': nobody }]">
      <aside v-if="!nobody && !stage" class="list people"><h1>{{ L.chat.partners }}</h1><div class="list-rows"><people /></div></aside>
      <div v-if="!nobody" class="art">
        <sky :stage="stage" />
        <portrait v-if="me" :profile="me" />
        <div v-if="me && !stage" class="who">
          <img src="/static/icon-192.png" alt="" />
          <h2 :class="{ 'is-long': me.name.length > 7 }" :title="me.name">{{ me.name }}</h2>
          <p>{{ status ? L.chat.states[status] : bond ? bond.title : '' }}<seen /></p>
          <readings />
          <div class="who-buttons">
            <button type="button" class="btn who-swap" @click="open = 'people'">{{ L.chat.swap }}</button>
            <button v-if="drawn" type="button" class="icon-btn" :aria-label="L.chat.stage" @click="setStage(true)"><icon name="stage" :size="22" /></button>
            <button type="button" class="icon-btn" :aria-label="L.chat.more" @click="open = 'menu'"><icon name="more" /></button>
          </div>
        </div>
      </div>
      <main v-if="nobody" class="main"><div class="blank"><icon name="character" :size="44" /><h3>{{ L.chat.nobody }}</h3><p>{{ L.chat.nobodyWhy }}</p><a class="btn fill" href="#home"><icon name="plus" :size="20" />{{ L.character.add }}</a></div></main>
      <template v-else-if="me && !stage">
        <main class="talk">
          <header class="talk-head">
            <div class="grow">
              <h2 :title="me.name">{{ me.name }}</h2>
              <p class="sub"><i :class="['dot', status || (store.watchOn ? 'is-on' : '')]"></i>{{ status ? L.chat.states[status] : L.watch[watchNow] }}<seen /></p>
            </div>
            <language :profile="me" />
            <button v-if="drawn" type="button" class="btn soft" :title="L.chat.stage" @click="setStage(true)"><icon name="stage" :size="21" />{{ L.chat.stage }}</button>
            <button type="button" class="btn clear" :disabled="!talk.messages.length" :aria-label="L.chat.clear" :title="L.chat.clear" @click="startOver(me.id)"><icon name="trash" :size="20" />{{ L.chat.clear }}</button>
          </header>
          <feed :profile="me" />
          <composer :profile="me" />
        </main>
        <about :profile="me" />
      </template>
      <stage v-else-if="me" :profile="me" :status="status" @people="open = 'people'" @leave="setStage(false)" />

      <pop v-if="open === 'people'" :title="L.chat.swap" @close="open = ''"><template #default="{ close }"><div class="picks"><people @picked="close" /></div></template></pop>
      <chat-menu v-if="open === 'menu'" :profile="me" @close="open = ''" />
    </section>`,
};
