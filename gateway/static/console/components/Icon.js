import { h } from "../../vendor/vue.js";
import { ICONS } from "./icons.js";

export const Icon = (props) => h("svg", { class: "icon", viewBox: "0 0 24 24", width: props.size || 24, height: props.size || 24, "aria-hidden": "true", innerHTML: ICONS[props.name] });
Icon.props = ["name", "size"];
