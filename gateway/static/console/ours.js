// Goes along with every request that changes something, and says that it comes from one of our own pages. Another program on
// the same host gets our cookie from the browser as well, but its pages cannot send this (C-49).
export const OURS = { "X-XingYu-Console": "1" };
