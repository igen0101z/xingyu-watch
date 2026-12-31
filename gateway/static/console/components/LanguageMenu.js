// Choosing a language, wherever that is. Every language is one line of the menu, so there is room for any number.
export const LanguageMenu = {
  props: { value: { type: String, default: "" }, options: { type: Object, required: true }, label: { type: String, required: true } },
  emits: ["pick"],
  setup(props, { emit }) {
    // It keeps showing what is in use until the answer comes back: a choice can also be refused
    const choose = ({ target }) => { const id = target.value; target.value = props.value; if (id !== props.value) emit("pick", id); };
    return { choose };
  },
  template: /* html */ `
    <span class="language"><icon name="globe" :size="18" /><select :aria-label="label" :value="value" @change="choose"><option v-for="(name, id) in options" :key="id" :value="id">{{ name }}</option></select></span>`,
};
