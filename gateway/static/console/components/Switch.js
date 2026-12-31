export const Switch = {
  props: { modelValue: Boolean, label: { type: String, required: true }, disabled: Boolean },
  emits: ["update:modelValue"],
  template: /* html */ `<button type="button" class="switch" role="switch" :aria-checked="modelValue" :aria-label="label" :disabled="disabled" @click="!disabled && $emit('update:modelValue', !modelValue)"></button>`,
};
