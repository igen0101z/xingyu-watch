// All words on the screen come from here. A new language: copy zh-TW.js, translate it, and add it below and in app/lang.
// The page is drawn once in one language: changing it loads the page again.
export const LANGUAGES = { "zh-TW": "繁體中文", "zh-CN": "简体中文", en: "English" };

// Until one was chosen, the first language of the browser that there is one for
function wanted() {
  for (const tag of navigator.languages || [navigator.language]) {
    if (/^zh\b/i.test(tag)) return /\b(hant|tw|hk|mo)\b/i.test(tag) ? "zh-TW" : "zh-CN";
    if (/^en\b/i.test(tag)) return "en";
  }
  return "en";
}
const page = document.documentElement;
export const lang = page.dataset.lang in LANGUAGES ? page.dataset.lang : wanted();
page.lang = lang;
export const spoken = lang === "en" ? "en" : "zh"; // what most of what one makes here will be spoken in
export const L = (await import(`./${lang}.js`)).default;
