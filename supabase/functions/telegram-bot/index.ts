// Telegram bot for personal job alerts: every chat has its own search and gets only new jobs that match it.
// Deploy:  supabase functions deploy telegram-bot --no-verify-jwt   (Telegram can't send a Supabase login)
//          Deploy backend (.github/workflows/deploy-backend.yml) also points the bot's webhook here.
//
// Two entry points:
//   - Telegram webhook (header X-Telegram-Bot-Api-Secret-Token): /start, /settings, /latest, /pause, /resume,
//     /stop and the settings buttons. The secret is the first 32 hex characters of sha256(bot token).
//   - POST ?link {"query": "q=python&city=Berlin&german=not_required"} from the website's "Get these jobs on
//     Telegram" button: saves the search for a short while and returns {"url": "https://t.me/<bot>?start=<token>"}.
// The jobs themselves are sent by build/telegram_alerts.py after every deploy (same message format as jobMessage).
// Data: tables tg_subscribers / tg_links and function tg_search (supabase/migrations/20261204130000_telegram_alerts.sql).

type Filters = {
  q?: string; city?: string; tags?: string[]; german?: string[]; remote?: string[]; seniority?: string[];
  salary?: boolean; visa?: boolean; reloc?: boolean; direct?: boolean; desc?: boolean; bluecard?: string; years?: string;
};
type Sub = { chat_id: number; filters: Filters; frequency: string; paused: boolean; awaiting: string | null };
type Job = Record<string, any>;
type Markup = { inline_keyboard: { text: string; callback_data?: string; url?: string }[][] };

// Deno in production; process.env lets the same file be tried out with Node.
const env = (k: string): string => (globalThis as any).Deno?.env.get(k) ?? (globalThis as any).process?.env?.[k] ?? "";
const TOKEN = env("TELEGRAM_BOT_TOKEN");
const DB = env("SUPABASE_URL").replace(/\/$/, "");
const KEY = env("SUPABASE_SERVICE_ROLE_KEY");
const SITE = env("SITE_URL") || "https://www.stellenly.com";

const LIST_KEYS = ["tags", "german", "remote", "seniority"];          // the website's URL keys (web/js/app.js)
const BOOL_KEYS = ["salary", "visa", "reloc", "direct", "desc"];
const NO_GERMAN = ["not_required", "nice_to_have", "not_mentioned"];
const GERMAN: Record<string, string> = {
  not_required: "🇬🇧 No German needed", nice_to_have: "🇩🇪 German nice to have",
  required: "🇩🇪 German required", not_mentioned: "🇬🇧 German not mentioned",
};
const MODES: Record<string, string> = { remote_de: "Remote (Germany)", remote_eu: "Remote (EU)", hybrid: "Hybrid", onsite: "On-site" };
const WORK = [["Remote", ["remote_de", "remote_eu"]], ["Hybrid", ["hybrid"]], ["On-site", ["onsite"]]] as const;
const LEVELS = [["intern", "Intern"], ["junior", "Junior"], ["mid", "Mid-level"], ["senior", "Senior"], ["lead", "Lead"]];
const CITIES = ["Berlin", "Munich", "Hamburg", "Frankfurt", "Cologne", "Stuttgart", "Düsseldorf", "Leipzig"];
const CITY_ALIASES: Record<string, string> = {
  "münchen": "Munich", "muenchen": "Munich", "köln": "Cologne", "koeln": "Cologne", "nürnberg": "Nuremberg",
  "nuernberg": "Nuremberg", "frankfurt am main": "Frankfurt", "duesseldorf": "Düsseldorf", "dusseldorf": "Düsseldorf",
};
const FREQ: Record<string, string> = { instant: "as soon as new jobs arrive", daily: "once a day", weekly: "once a week" };

const esc = (s: unknown) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]!));
const sameSet = (a: string[] = [], b: readonly string[]) => a.length === b.length && b.every((x) => a.includes(x));
const toggle = (list: string[] = [], items: readonly string[]) =>
  items.every((x) => list.includes(x)) ? list.filter((x) => !items.includes(x)) : [...new Set([...list, ...items])];

// ------------------------------------------------------------------ searches <-> website URL query
export function filtersFromQuery(qs: string): Filters {
  const f: Record<string, unknown> = {};
  for (const [k, v] of new URLSearchParams(qs)) {
    if (LIST_KEYS.includes(k)) f[k] = v.split(",").map((x) => x.trim().slice(0, 40)).filter(Boolean).slice(0, 12);
    else if (BOOL_KEYS.includes(k)) f[k] = v === "1";
    else if (k === "q") f.q = v.trim().slice(0, 100);
    else if (k === "city") f.city = v.trim().slice(0, 60);
    else if (k === "bluecard" && ["standard", "reduced"].includes(v)) f.bluecard = v;
    else if (k === "years" && /^\d{1,2}$/.test(v)) f.years = v;
  }  // days, sort, page: not part of an alert
  return f as Filters;
}

export function searchUrl(f: Filters): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(f)) {
    if (LIST_KEYS.includes(k)) { if ((v as string[]).length) p.set(k, (v as string[]).join(",")); }
    else if (BOOL_KEYS.includes(k)) { if (v) p.set(k, "1"); }
    else if (v) p.set(k, String(v));
  }
  const qs = p.toString();
  return `${SITE}/${qs ? `?${qs}` : ""}`;
}

// ------------------------------------------------------------------ one job = one message (same as telegram_alerts.py)
const k = (n: number) => `€${Math.round(n / 1000)}k`;
export function excerpt(text: string, max = 450): string {
  const t = String(text ?? "").replace(/\r/g, "").replace(/[ \t]+/g, " ").replace(/\n\s+/g, "\n").trim();
  if (t.length <= max) return t;
  const cut = t.slice(0, max);
  return cut.slice(0, Math.max(cut.lastIndexOf(" "), max - 40)).trimEnd() + "…";
}

export function jobMessage(j: Job): { text: string; reply_markup: Markup } {
  const place = [j.city || "Germany", MODES[j.remote_type]].filter(Boolean).join(" · ");
  const pay = j.salary_min ? `💶 ${k(j.salary_min)}${j.salary_max && j.salary_max !== j.salary_min ? `–${k(j.salary_max)}` : ""}` : "";
  const facts = [GERMAN[j.german_level], pay, j.visa_sponsorship && "🛂 Visa sponsorship", j.relocation && "📦 Relocation help"]
    .filter(Boolean).join(" · ");
  const text = [`💼 <b>${esc(j.title)}</b>`, `🏢 ${esc(j.company)} · 📍 ${esc(place)}`, facts, "", esc(excerpt(j.snippet))]
    .filter((x, i) => x || i === 3).join("\n");
  return { text, reply_markup: { inline_keyboard: [[
    { text: "Apply ↗", url: j.url }, { text: "Details on Stellenly", url: `${SITE}/job/${j.id}.html` },
  ]] } };
}

// ------------------------------------------------------------------ settings menu
export function summary(f: Filters): string {
  const german = !f.german?.length ? "any" : sameSet(f.german, NO_GERMAN) ? "no German needed"
    : f.german.map((g) => GERMAN[g]?.replace(/^\S+ /, "") ?? g).join(", ");
  const work = !f.remote?.length ? "any" : WORK.filter(([, v]) => v.some((x) => f.remote!.includes(x))).map(([l]) => l).join(", ");
  const levels = !f.seniority?.length ? "any" : LEVELS.filter(([v]) => f.seniority!.includes(v)).map(([, l]) => l).join(", ");
  return [
    `🔎 Keywords: <b>${esc(f.q || "any")}</b>`,
    `📍 City: <b>${esc(f.city || "anywhere in Germany")}</b>`,
    `🇩🇪 German: <b>${esc(german)}</b>`,
    `🏠 Work mode: <b>${esc(work)}</b>`,
    `🎓 Level: <b>${esc(levels)}</b>`,
    f.tags?.length ? `🏷️ Tags: <b>${esc(f.tags.join(", "))}</b>` : "",
    `🛂 Visa sponsorship only: <b>${f.visa ? "yes" : "no"}</b>`,
    `💶 Salary listed only: <b>${f.salary ? "yes" : "no"}</b>`,
  ].filter(Boolean).join("\n");
}

const btn = (text: string, data: string) => ({ text, callback_data: data });
const back = [btn("« Back", "m")];

export function menu(s: Sub, total: number | null): { text: string; reply_markup: Markup } {
  const f = s.filters;
  const status = s.paused ? "⏸ <b>Paused</b> — no jobs are sent." : `⏰ Sends new jobs <b>${FREQ[s.frequency]}</b>.`;
  return {
    text: `⚙️ <b>Your job alert</b>\n\n${summary(f)}\n\n${status}` +
      (total == null ? "" : `\n<b>${total.toLocaleString("en")}</b> open jobs match right now.`),
    reply_markup: { inline_keyboard: [
      [btn("🔎 Keywords", "k"), btn("📍 City", "mc")],
      [btn("🇩🇪 German", "mg"), btn("🏠 Work mode", "mr")],
      [btn("🎓 Level", "ml"), btn("⏰ How often", "mf")],
      [btn(`🛂 Visa only: ${f.visa ? "on" : "off"}`, "t:visa"), btn(`💶 Salary listed: ${f.salary ? "on" : "off"}`, "t:salary")],
      [btn("👀 Show the latest jobs", "l")],
      [btn(s.paused ? "▶️ Resume" : "⏸ Pause", "p"), btn("🗑 Stop & delete", "x")],
    ] },
  };
}

const tick = (on: boolean, label: string) => `${on ? "✅ " : ""}${label}`;
export function submenu(s: Sub, which: string): { text: string; reply_markup: Markup } {
  const f = s.filters;
  if (which === "mg") return { text: "🇩🇪 Which jobs do you want, by German level?", reply_markup: { inline_keyboard: [
    [btn(tick(!f.german?.length, "Any"), "g:any")],
    [btn(tick(sameSet(f.german, NO_GERMAN), "No German needed"), "g:no")],
    [btn(tick(sameSet(f.german, ["not_required"]), "Only jobs that say German is not required"), "g:nr")], back] } };
  if (which === "mr") return { text: "🏠 Work mode (pick one or more; none = any):", reply_markup: { inline_keyboard: [
    ...WORK.map(([l, v], i) => [btn(tick(v.every((x) => f.remote?.includes(x)), l), `r:${i}`)]), back] } };
  if (which === "ml") return { text: "🎓 Level (pick one or more; none = any):", reply_markup: { inline_keyboard: [
    ...LEVELS.map(([v, l]) => [btn(tick(!!f.seniority?.includes(v), l), `s:${v}`)]), back] } };
  if (which === "mf") return { text: "⏰ How often should I send new jobs?", reply_markup: { inline_keyboard: [
    ...Object.entries(FREQ).map(([v, l]) => [btn(tick(s.frequency === v, l[0].toUpperCase() + l.slice(1)), `f:${v}`)]), back] } };
  if (which === "mc") return { text: "📍 Which city? Pick one, or type another.", reply_markup: { inline_keyboard: [
    [btn(tick(!f.city, "Anywhere in Germany"), "c:")],
    ...[0, 2, 4, 6].map((i) => CITIES.slice(i, i + 2).map((c) => btn(tick(f.city === c, c), `c:${c}`))),
    [btn("✍️ Type another city", "ct")], back] } };
  if (which === "x") return { text: "🗑 Stop all alerts and delete your search? You can start again any time with /start.",
    reply_markup: { inline_keyboard: [[btn("Yes, delete", "x!"), btn("No, keep it", "m")]] } };
  return menu(s, null);
}

// Applies one button press to the subscriber. Returns the screen to show next.
export function press(s: Sub, data: string): { sub: Sub; screen: string } {
  const f: Filters = { ...s.filters };
  const [cmd, arg = ""] = data.split(/:(.*)/s);
  if (cmd === "g") f.german = arg === "no" ? [...NO_GERMAN] : arg === "nr" ? ["not_required"] : [];
  else if (cmd === "r" && WORK[Number(arg)]) f.remote = toggle(f.remote, WORK[Number(arg)][1]);
  else if (cmd === "s" && LEVELS.some(([v]) => v === arg)) f.seniority = toggle(f.seniority, [arg]);
  else if (cmd === "t" && (arg === "visa" || arg === "salary")) f[arg] = !f[arg];
  else if (cmd === "c") { if (arg) f.city = arg; else delete f.city; }
  else if (cmd === "f" && FREQ[arg]) return { sub: { ...s, frequency: arg }, screen: "mf" };
  else if (cmd === "p") return { sub: { ...s, paused: !s.paused }, screen: "m" };
  else return { sub: s, screen: data };          // only a screen change: m, mg, mr, ml, mf, mc, x
  const stay = cmd === "r" || cmd === "s" ? (cmd === "r" ? "mr" : "ml") : "m";   // multi-pick menus stay open
  return { sub: { ...s, filters: f }, screen: stay };
}

// A typed answer while the bot waits for keywords or a city.
export function typed(s: Sub, text: string): Sub {
  const f: Filters = { ...s.filters };
  const v = text.trim();
  const clear = ["-", "any", "none", "anywhere", "all"].includes(v.toLowerCase());
  if (s.awaiting === "q") { if (clear) delete f.q; else f.q = v.slice(0, 100); }
  if (s.awaiting === "city") {
    if (clear) delete f.city;
    else f.city = CITY_ALIASES[v.toLowerCase()] ?? v.slice(0, 60).replace(/(^|[\s-])\p{L}/gu, (c) => c.toUpperCase());
  }
  return { ...s, filters: f, awaiting: null };
}

// ------------------------------------------------------------------ Telegram + database
async function tg(method: string, body: Record<string, unknown>) {
  const r = await fetch(`https://api.telegram.org/bot${TOKEN}/${method}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  return r.ok ? (await r.json()).result : null;
}
const say = (chat: number, text: string, extra: Record<string, unknown> = {}) =>
  tg("sendMessage", { chat_id: chat, text, parse_mode: "HTML", disable_web_page_preview: true, ...extra });

async function db(path: string, init: RequestInit = {}) {
  const r = await fetch(`${DB}/rest/v1/${path}`, { ...init, headers: {
    apikey: KEY, Authorization: `Bearer ${KEY}`, "Content-Type": "application/json", ...(init.headers ?? {}) } });
  if (!r.ok) throw new Error(`${path}: ${r.status} ${await r.text()}`);
  const t = await r.text();
  return t ? JSON.parse(t) : null;
}
const getSub = async (chat: number): Promise<Sub | null> =>
  (await db(`tg_subscribers?chat_id=eq.${chat}&select=chat_id,filters,frequency,paused,awaiting`))?.[0] ?? null;
const saveSub = (s: Partial<Sub> & { chat_id: number }, extra: Record<string, unknown> = {}) =>
  db("tg_subscribers", { method: "POST", headers: { Prefer: "resolution=merge-duplicates" }, body: JSON.stringify({ ...s, ...extra }) });
const search = async (f: Filters, limit: number) =>
  db("rpc/tg_search", { method: "POST", body: JSON.stringify({ p_filters: f, p_since: null, p_limit: limit }) });

async function showLatest(chat: number, f: Filters, n: number) {
  const res = await search(f, n);
  if (!res.items.length) return say(chat, "No open jobs match this search right now. Try fewer filters in /settings.");
  for (const j of res.items) { const m = jobMessage(j); await say(chat, m.text, { reply_markup: m.reply_markup }); }
  if (res.total > n) await say(chat, `${res.total.toLocaleString("en")} jobs match in total: <a href="${esc(searchUrl(f))}">see all on Stellenly</a>.`);
}

async function sendMenu(chat: number, s: Sub, edit?: number) {
  const m = menu(s, (await search(s.filters, 0)).total);
  const body = { chat_id: chat, text: m.text, parse_mode: "HTML", reply_markup: m.reply_markup, disable_web_page_preview: true };
  return edit ? tg("editMessageText", { ...body, message_id: edit }) : tg("sendMessage", body);
}

const HELP = "I send you new English-speaking jobs in Germany that match <b>your</b> search.\n\n" +
  "/settings — change your search and how often I write\n/latest — the newest matching jobs now\n" +
  "/pause and /resume — take a break\n/stop — stop and delete your search\n\n" +
  `Tip: search on <a href="${SITE}">Stellenly</a> and press “Get these jobs on Telegram” to copy a search here.`;

async function onMessage(m: any) {
  if (m.chat?.type !== "private" || typeof m.text !== "string") return;
  const chat: number = m.chat.id, text = m.text.trim();
  const [cmd, payload] = text.split(/\s+/, 2);
  let s = await getSub(chat);
  if (cmd === "/start") {
    const link = payload ? (await db(`tg_links?token=eq.${encodeURIComponent(payload)}&select=filters`))?.[0] : null;
    const filters = link?.filters ?? s?.filters ?? {};
    s = { chat_id: chat, filters, frequency: s?.frequency ?? "daily", paused: false, awaiting: null };
    await saveSub(s, { last_sent_at: new Date().toISOString() });   // from now on: only jobs that are new
    await say(chat, `👋 <b>Welcome to Stellenly job alerts!</b>\n\n${HELP}`);
    if (link || Object.keys(filters).length) { await say(chat, "Here are the newest jobs for your search:"); await showLatest(chat, filters, 3); }
    return sendMenu(chat, s);
  }
  if (!s) return say(chat, "Press /start to set up your job alert.");
  if (s.awaiting && text.startsWith("/")) { s = { ...s, awaiting: null }; await saveSub(s); }   // a command cancels typing
  if (cmd === "/settings" || cmd === "/menu" || cmd === "/filters") return sendMenu(chat, s);
  if (cmd === "/latest") return showLatest(chat, s.filters, 5);
  if (cmd === "/pause" || cmd === "/resume") {
    s = { ...s, paused: cmd === "/pause" };
    await saveSub(s);
    return say(chat, s.paused ? "⏸ Paused. Send /resume to get jobs again." : `▶️ Back on: new jobs ${FREQ[s.frequency]}.`);
  }
  if (cmd === "/stop") return tg("sendMessage", { chat_id: chat, ...submenu(s, "x"), parse_mode: "HTML" });
  if (cmd === "/help") return say(chat, HELP);
  if (s.awaiting && !text.startsWith("/")) {
    s = typed(s, text);
    await saveSub(s);
    if (s.filters.city && !(await search(s.filters, 0)).total) await say(chat, `No open jobs in “${esc(s.filters.city)}” right now — check the spelling (English names, e.g. Munich, Cologne). Saved anyway.`);
    return sendMenu(chat, s);
  }
  return say(chat, "Use /settings to change your search, or /help.");
}

async function onButton(cb: any) {
  const chat: number = cb.message?.chat?.id, msg: number = cb.message?.message_id, data: string = cb.data ?? "";
  await tg("answerCallbackQuery", { callback_query_id: cb.id });
  if (!chat) return;
  let s = await getSub(chat);
  if (!s) return say(chat, "Press /start to set up your job alert.");
  if (data === "x!") {
    await db(`tg_subscribers?chat_id=eq.${chat}`, { method: "DELETE" });
    return tg("editMessageText", { chat_id: chat, message_id: msg, text: "🗑 Done: your search is deleted and I won't send you anything. /start to begin again." });
  }
  if (data === "l") return showLatest(chat, s.filters, 5);
  if (data === "k" || data === "ct") {
    s = { ...s, awaiting: data === "k" ? "q" : "city" };
    await saveSub(s);
    return say(chat, data === "k" ? "🔎 Send me your keywords, e.g. <i>python</i> or <i>product manager</i>. Send <b>-</b> for any."
      : "📍 Send me the city, e.g. <i>Dresden</i>. Send <b>-</b> for anywhere in Germany.");
  }
  const { sub, screen } = press(s, data);
  if (sub !== s) await saveSub(sub);
  if (screen === "m") return sendMenu(chat, sub, msg);
  const m = submenu(sub, screen);
  return tg("editMessageText", { chat_id: chat, message_id: msg, text: m.text, parse_mode: "HTML", reply_markup: m.reply_markup });
}

// ------------------------------------------------------------------ website button: save a search, hand back a t.me link
let botName = "";
async function link(req: Request): Promise<Response> {
  const cors = { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "content-type", "Content-Type": "application/json" };
  if (req.method === "OPTIONS") return new Response(null, { headers: cors });
  const raw = await req.text();
  let query: string | null = null;
  try { query = String(JSON.parse(raw).query ?? ""); } catch { /* not JSON: refused below */ }
  if (req.method !== "POST" || raw.length > 2000 || query === null) return new Response('{"error":"bad request"}', { status: 400, headers: cors });
  const filters = filtersFromQuery(query);
  const token = crypto.randomUUID().replace(/-/g, "").slice(0, 20);
  await db("tg_links", { method: "POST", body: JSON.stringify({ token, filters }) });
  await db(`tg_links?created_at=lt.${new Date(Date.now() - 2 * 86400e3).toISOString()}`, { method: "DELETE" });
  botName ||= (await tg("getMe", {}))?.username ?? "";
  return new Response(JSON.stringify({ url: `https://t.me/${botName}?start=${token}` }), { headers: cors });
}

async function secretOk(header: string | null): Promise<boolean> {
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(TOKEN)));
  return header === [...hash].map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 32);
}

export async function handle(req: Request): Promise<Response> {
  if (new URL(req.url).searchParams.has("link")) return link(req);
  if (req.method !== "POST" || !(await secretOk(req.headers.get("x-telegram-bot-api-secret-token")))) {
    return new Response("Not found", { status: 404 });
  }
  const u = await req.json();
  try {
    if (u.message) await onMessage(u.message);
    else if (u.callback_query) await onButton(u.callback_query);
  } catch (e) {
    console.error(e);   // answer 200 anyway: Telegram would otherwise resend the same update again and again
  }
  return new Response("ok");
}

if ((globalThis as any).Deno) (globalThis as any).Deno.serve(handle);
