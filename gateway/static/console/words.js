// What a message shows, and what was spoken when that is something else. Which languages these are is in the message.
const glue = (lang) => (/^(zh|ja|yue|th|lo|km|my)\b/.test(lang || "") ? "" : " "); // these are written without spaces between sentences
export const shown = (m) => (m.lines ? m.lines.map((l) => l.show).join(glue(m.show_lang)) : m.text);
export const spoken = (m) => (m.lines ? m.lines.map((l) => l.say).filter(Boolean).join(glue(m.say_lang)) : "");
