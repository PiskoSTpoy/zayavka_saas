/*
 * WhatsApp-рассыльщик на Baileys (НЕОФИЦИАЛЬНАЯ библиотека WhatsApp Web).
 *
 * Делает две вещи:
 *   1) node wa_sender.js --list-groups   -> выводит id всех твоих групп WhatsApp
 *   2) node wa_sender.js                  -> поднимает локальный HTTP-мост и
 *                                            рассылает полученный текст по группам
 *
 * Подключение к WhatsApp — по QR-коду (Связанные устройства).
 *
 * ВНИМАНИЕ: рассылка по группам через неофициальный клиент нарушает правила
 * WhatsApp. Используй ОТДЕЛЬНЫЙ номер, который не жалко потерять.
 */

const baileys = require('@whiskeysockets/baileys');
const makeWASocket = baileys.default;
const { useMultiFileAuthState, DisconnectReason, fetchLatestBaileysVersion, Browsers } = baileys;
const qrcode = require('qrcode-terminal');
const QRCode = require('qrcode');
const express = require('express');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { SocksProxyAgent } = require('socks-proxy-agent');
const { HttpsProxyAgent } = require('https-proxy-agent');

const CONFIG_FILE = process.env.FORWARDER_CONFIG || 'config.json';
const CONFIG = JSON.parse(fs.readFileSync(path.join(__dirname, CONFIG_FILE), 'utf8'));
const WA = CONFIG.whatsapp;
const BRIDGE = CONFIG.bridge;
const LIST_GROUPS = process.argv.includes('--list-groups');

// Параметры аккаунта (для запуска нескольких номеров WhatsApp одним и тем же кодом).
const AUTH_DIR = process.env.WA_AUTH_DIR || 'wa_auth';            // папка сессии
const BRIDGE_PORT = Number(process.env.WA_BRIDGE_PORT || BRIDGE.port);  // порт моста
const ACCOUNT_LABEL = process.env.WA_LABEL || 'WA1';

// Прокси для подключения к WhatsApp (если провайдер блокирует серверы Meta).
// Поддерживаются socks5://user:pass@host:port и http://user:pass@host:port
const PROXY_URL = (WA.proxy || process.env.WA_PROXY || '').trim();
function makeProxyAgent() {
  if (!PROXY_URL) return undefined;
  if (PROXY_URL.startsWith('socks')) return new SocksProxyAgent(PROXY_URL);
  return new HttpsProxyAgent(PROXY_URL);
}
const PROXY_AGENT = makeProxyAgent();

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function randomDelayMs() {
  const a = Number(WA.delay_min_seconds);
  const b = Number(WA.delay_max_seconds);
  const lo = Math.min(a, b);
  const hi = Math.max(a, b);
  return Math.round((lo + Math.random() * (hi - lo)) * 1000);
}

let sock = null;
let bridgeStarted = false;
let connOpen = false; // подключён ли WhatsApp прямо сейчас
let pairingDisabled = false; // код-пара не сработала -> переключились на QR

// --- Трекинг активности групп: считаем входящие сообщения по каждой группе.
// Нужно, чтобы потом приоритетно слать в активные группы, а мёртвые убрать. ---
const ACTIVITY_FILE = path.join(__dirname, `activity_${AUTH_DIR}.json`);
let activity = {};
let activityDirty = false;
try { activity = JSON.parse(fs.readFileSync(ACTIVITY_FILE, 'utf8')); } catch (e) { activity = {}; }

// --- ИИ-АГЕНТ аккаунта: поставщики пишут в ЛИЧКУ «есть такая-то техника». Агент по
// ключевым словам понимает тип, находит свежую разосланную заявку этого типа и кидает
// им контакт менеджера из заявки («свяжитесь напрямую»). recent_zayavki.json пишет
// слушатель MAX при каждой рассылке заявки. Отвечаем только при уверенном совпадении.
const RECENT_FILE = path.join(__dirname, 'recent_zayavki.json');
const AI_OFF_FLAG = path.join(__dirname, 'ai_off.flag');     // создать файл -> агент молчит
// Не чаще раза в N сек на чат. Общая настройка с MAX/TG — ai.max_reply_per_chat_seconds
// в config.json (было захардкожено 5 мин). WA_AI_COOLDOWN_SEC — только для тестов.
const AI_DM_COOLDOWN_MS = Number(
  process.env.WA_AI_COOLDOWN_SEC || (CONFIG.ai || {}).max_reply_per_chat_seconds || 300,
) * 1000;
const _aiLastReply = {};

// Чёрный список: НЕ отвечать этим номерам (директор, менеджеры, «свои» внутренние).
// Сравниваем по последним 10 цифрам, так что формат (+7/8/пробелы) не важен.
const AGENT_SKIP = (CONFIG.agent_skip_numbers || [])
  .map((n) => String(n).replace(/\D/g, '').slice(-10))
  .filter(Boolean);

function aiEnabled() { return !fs.existsSync(AI_OFF_FLAG); }

// Текст сообщения, на которое человек ОТВЕТИЛ реплаем. Поставщики почти всегда пишут
// «актуально?» / «есть» именно реплаем на нашу рассылку — а в цитате лежит сам текст
// заявки с телефоном менеджера. Это точнее, чем гадать по ключевым словам.
function getQuotedText(msg) {
  const et = msg && msg.message && msg.message.extendedTextMessage;
  const q = et && et.contextInfo && et.contextInfo.quotedMessage;
  if (!q) return '';
  return q.conversation
    || (q.extendedTextMessage && q.extendedTextMessage.text)
    || (q.imageMessage && q.imageMessage.caption)
    || (q.videoMessage && q.videoMessage.caption)
    || '';
}

const PHONE_RE_WA = /(?:\+7|\b8|\b7)[\s.\-()]*\d{3}[\s.\-()]*\d{3}[\s.\-()]*\d{2}[\s.\-()]*\d{2}/;
function extractPhone(text) {
  const m = String(text || '').match(PHONE_RE_WA);
  return m ? m[0] : '';
}

function getMsgText(msg) {
  const mm = (msg && msg.message) || {};
  return mm.conversation
    || (mm.extendedTextMessage && mm.extendedTextMessage.text)
    || (mm.imageMessage && mm.imageMessage.caption)
    || (mm.videoMessage && mm.videoMessage.caption)
    || '';
}

// Ключевое слово ищем С НАЧАЛА СЛОВА, а не подстрокой: иначе «трал» ловится в
// «ценТРАЛьный», а «кран» — в «эКРАН». Окончания ловятся («трал» → «тралы»), т.к.
// ограничена только левая граница. \b тут НЕ годится — в JS он не знает кириллицы.
const _kwCache = new Map();
function kwMatches(low, kw) {
  let rx = _kwCache.get(kw);
  if (!rx) {
    const esc = String(kw).toLowerCase().replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    rx = new RegExp('(?<![а-яёa-z0-9])' + esc);
    _kwCache.set(kw, rx);
  }
  return rx.test(low);
}

function detectTypesWA(text) {
  const low = (text || '').toLowerCase();
  return (CONFIG.routes || [])
    .filter((r) => (r.keywords || []).some((k) => kwMatches(low, k)))
    .map((r) => r.name);
}

// Ответ, когда тип техники распознан, но свежей заявки под него не нашлось: человеку
// рассылка уже приходила, номер менеджера есть в самой заявке — отправляем к нему.
const GENERIC_REPLY = 'Здравствуйте! 🙌\n'
  + 'Наберите, пожалуйста, по номеру, указанному в заявке — менеджер ответит напрямую.';

// Мягкий триггер: тип техники не назван, но человек явно пишет по нашему делу
// («сколько за смену?», «прайс есть?»). Список — ai.soft_words в config.json.
const SOFT_WORDS = ((CONFIG.ai || {}).soft_words || []).map((w) => String(w).toLowerCase());
function softHit(low) { return SOFT_WORDS.some((w) => kwMatches(low, w)); }

// Один и тот же ответ одному собеседнику — не чаще раза в N часов.
const REPEAT_HOURS = Number((CONFIG.ai || {}).repeat_same_reply_hours || 24);

function shouldSendReply(chatKey, reply) {
  // Состояние на диске: переживает перезапуск (иначе после каждого рестарта wa_sender
  // человек получал бы тот же текст заново). Файл свой на аккаунт -> гонок нет.
  const file = path.join(__dirname, `ai_replies_${_deliveryKey()}.json`);
  let state = {};
  try { state = JSON.parse(fs.readFileSync(file, 'utf8')) || {}; } catch (e) { state = {}; }
  const digest = crypto.createHash('md5').update(reply.trim()).digest('hex').slice(0, 12);
  const now = Date.now();
  const prev = state[chatKey] || {};
  if (prev.hash === digest && now - (prev.ts || 0) < REPEAT_HOURS * 3600e3) return false;
  state[chatKey] = { hash: digest, ts: now };
  const cutoff = now - REPEAT_HOURS * 3600e3;                 // чистим протухшее, чтоб файл не пух
  for (const k of Object.keys(state)) if ((state[k].ts || 0) < cutoff) delete state[k];
  try { fs.writeFileSync(file, JSON.stringify(state)); } catch (e) {}
  return true;
}

function loadRecentRequests() {
  try { return JSON.parse(fs.readFileSync(RECENT_FILE, 'utf8')) || []; } catch (e) { return []; }
}

// --- Локальный ИИ (Ollama, бесплатно — «на подписке макс») ПОНИМАЕТ сообщение поставщика
// и выбирает, под какую открытую заявку он предлагает технику. Контакт берём ДОСЛОВНО из
// заявки (ИИ его не сочиняет). ---
const AI_CFG = CONFIG.ai || {};
const OLLAMA_URL = AI_CFG.ollama_url || 'http://localhost:11434/api/chat';
const OLLAMA_MODEL = AI_CFG.model || 'qwen3:8b';

async function ollamaPickZayavka(userText, recent) {
  const list = recent.map((z, i) =>
    `${i + 1}. [${(z.types || []).join('/') || 'без типа'}] ${String(z.text).replace(/\s+/g, ' ').slice(0, 160)}`
  ).join('\n');
  const system =
    'Ты — ассистент компании Аркона (аренда спецтехники). В ЛИЧКУ этого аккаунта пишут '
    + 'ПОСТАВЩИКИ техники в ответ на нашу рассылку заявок.\n'
    + 'Дан список открытых заявок и одно сообщение. Если человек упоминает технику из заявки ИЛИ '
    + 'спрашивает по ней — даже коротко («нашли кран?», «ещё актуально?», «есть экскаватор», «по '
    + 'самосвалу») — это поставщик, готовый предоставить технику → ответь ТОЛЬКО номером самой '
    + 'подходящей заявки (например: 2).\n'
    + 'Ответь SKIP ТОЛЬКО если сообщение ВООБЩЕ не про предоставление техники (привет/спасибо/'
    + 'болтовня/реклама/спам). Только число или SKIP, без пояснений.\n\nОткрытые заявки:\n' + list;
  const payload = {
    model: OLLAMA_MODEL, stream: false, think: false,
    messages: [{ role: 'system', content: system }, { role: 'user', content: userText }],
  };
  const resp = await fetch(OLLAMA_URL, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload), signal: AbortSignal.timeout(90000),
  });
  const r = await resp.json();
  return (((r.message || {}).content) || '').replace(/<think>[\s\S]*?<\/think>/g, '').trim();
}

// ИИ пишет ТОЛЬКО короткую живую первую строку (приветствие+благодарность по типу
// техники). Без цен/сроков/обещаний/номеров. Контакт добавляет код отдельно.
async function ollamaGreeting(userText, tip) {
  const system =
    'Ты — вежливый ассистент компании Аркона (аренда спецтехники). Поставщик написал, что у него '
    + 'есть техника (' + (tip || 'техника') + ') под нашу заявку. Напиши ОДНУ короткую дружелюбную '
    + 'строку: поздоровайся, поблагодари за отклик по теме (' + (tip || 'технике') + '), скажи что '
    + 'заявка актуальна. СТРОГО ЗАПРЕЩЕНО: цены, сроки, условия, обещания, телефоны, ссылки, выдумки. '
    + 'Максимум одно-два коротких предложения, только текст приветствия, без кавычек.';
  const payload = {
    model: OLLAMA_MODEL, stream: false, think: false,
    messages: [{ role: 'system', content: system }, { role: 'user', content: userText }],
  };
  const resp = await fetch(OLLAMA_URL, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload), signal: AbortSignal.timeout(90000),
  });
  const r = await resp.json();
  return (((r.message || {}).content) || '').replace(/<think>[\s\S]*?<\/think>/g, '').trim();
}

// Анти-абсурд: чистим и проверяем приветствие от ИИ. Если странное — вернём null (откат).
function cleanGreeting(g) {
  g = String(g || '').replace(/<think>[\s\S]*?<\/think>/g, '').replace(/^["'«»\s]+|["'«»\s]+$/g, '').trim();
  if (!g || g.length < 6 || g.length > 240) return null;   // пусто/слишком коротко/длинно
  if (/\d{6,}/.test(g)) return null;                       // длинный номер -> подозрительно
  return g.replace(/\s*\n+\s*/g, ' ');                     // в одну строку
}

// Короткая сводка заявки БЕЗ телефона (телефон даём отдельной строкой-контактом).
function zayavkaSummary(textRaw, phone) {
  let s = String(textRaw || '');
  if (phone) s = s.split(phone).join(' ');
  s = s.replace(/(?:\+7|\b8|\b7)[\s.\-()]*\d{3}[\s.\-()]*\d{3}[\s.\-()]*\d{2}[\s.\-()]*\d{2}/g, ' ');
  s = s.replace(/\s*\n+\s*/g, ', ').replace(/\s{2,}/g, ' ').replace(/(,\s*)+/g, ', ').replace(/^[\s,]+|[\s,]+$/g, '');
  return s.length > 160 ? s.slice(0, 158).trim() + '…' : s;
}

async function handleSupplierDM(jid, text, senderPn, quoted) {
  if (!aiEnabled() || !text || !text.trim() || !connOpen) return;
  // Реальный номер: у @lid-чатов сам jid — это LID (не телефон!), номер приходит в senderPn.
  // У старой адресации номер — в самом jid. Для @lid без senderPn номер НЕизвестен.
  const pnDigits = String(senderPn || '').replace(/\D/g, '').slice(-10);
  const jidDigits = String(jid).endsWith('@s.whatsapp.net')
    ? String(jid).replace(/\D/g, '').slice(-10) : '';
  const senderDigits = pnDigits || jidDigits;
  // Чёрный список (директор/менеджеры/свои номера) — жёсткий стоп.
  if (senderDigits && AGENT_SKIP.includes(senderDigits)) return;
  // Ключ чата для кулдауна/анти-повтора — НОМЕР, если известен: один и тот же человек
  // не должен получить ответ дважды из-за смены адресации (@lid <-> @s.whatsapp.net).
  const chatKey = senderDigits || jid;
  const clean = text.trim();
  // Видеть, ЧТО реально пишут и почему промолчали. Без этого лога любой разбор — гадание.
  const dbg = (verdict) => console.log(
    `[dm] ${chatKey} | ${JSON.stringify(clean.slice(0, 140))}`
    + (quoted ? ` | реплай на: ${JSON.stringify(String(quoted).slice(0, 60))}` : '')
    + ` | ${verdict}`,
  );
  const now = Date.now();
  if (_aiLastReply[chatKey] && now - _aiLastReply[chatKey] < AI_DM_COOLDOWN_MS) {
    dbg('молчу: кулдаун');
    return;
  }
  if (clean.replace(/[^A-Za-zА-Яа-я]/g, '').length < 4) {
    dbg('молчу: слишком коротко');                                // ок/да/+
    return;
  }

  // Реплай на нашу рассылку — самый точный сигнал: в цитате лежит САМА заявка с телефоном.
  // Человеку, который ответил на конкретную заявку, отвечаем по ней, даже если в его
  // сообщении нет ни одного ключевого слова («ну что?», «я готов»).
  const quotedPhone = extractPhone(quoted);

  // Иначе триггер — тип техники или мягкое слово по нашей теме. Предложение это или запрос
  // не различаем: и тем и другим ответ один — звонить менеджеру по заявке.
  const lowClean = clean.toLowerCase();
  const types = detectTypesWA(clean);
  if (!quotedPhone && !types.length && !softHit(lowClean)) {
    dbg('молчу: не про наше дело');
    return;
  }

  const recentAll = loadRecentRequests().filter((z) => z && z.phone);
  let match = null;
  for (let i = recentAll.length - 1; i >= 0; i--) {
    const z = recentAll[i];
    if (z.types && z.types.some((t) => types.includes(t))) { match = z; break; }
  }
  // НЕ ведём диалог: отправляем к менеджеру. Телефон берём в порядке точности:
  // из процитированной заявки -> из свежей заявки того же типа -> общий текст.
  let reply;
  let how;
  if (quotedPhone) {
    reply = 'Здравствуйте! 🙌\n'
      + `Наберите, пожалуйста, напрямую менеджеру по этой заявке: ${quotedPhone}\n\n`
      + 'Заявка: ' + zayavkaSummary(quoted, quotedPhone);
    how = 'ОТВЕТ: номер из реплая';
  } else if (match) {
    reply = 'Здравствуйте! 🙌\n'
      + `Наберите, пожалуйста, напрямую менеджеру по этой заявке: ${match.phone}\n\n`
      + 'Заявка: ' + zayavkaSummary(match.text, match.phone);
    how = `ОТВЕТ: номер по типу [${types.join(',')}]`;
  } else {
    reply = GENERIC_REPLY;
    how = 'ОТВЕТ: общий текст';
  }
  // Не долбим одного человека одним и тем же текстом (окно ai.repeat_same_reply_hours).
  if (!shouldSendReply(chatKey, reply)) {
    dbg('молчу: тот же ответ уже отправляли');
    return;
  }
  dbg(how);
  _aiLastReply[chatKey] = now;
  try {
    await sock.sendMessage(jid, { text: reply });
    console.log(`[${ACCOUNT_LABEL}] ИИ-агент ответил поставщику ${jid}`);
  } catch (e) { console.error(`[${ACCOUNT_LABEL}] агент: не смог ответить ${jid}: ${e.message}`); }
}

function _deliveryKey() {
  if (AUTH_DIR === 'wa_auth') return 'wa1';
  const m = String(AUTH_DIR).match(/(\d+)$/);
  return m ? 'wa' + m[1] : 'wa1';
}
function bumpDelivery(ok) {
  // Копим РЕАЛЬНО отправленное за день в delivery_<канал>.json — честная сводка, не len() очереди.
  if (!ok) return;
  try {
    const f = path.join(__dirname, `delivery_${_deliveryKey()}.json`);
    let d = {};
    try { d = JSON.parse(fs.readFileSync(f, 'utf8')) || {}; } catch (e) {}
    const t = new Date();
    const day = `${t.getFullYear()}-${String(t.getMonth() + 1).padStart(2, '0')}-${String(t.getDate()).padStart(2, '0')}`;
    d[day] = (d[day] || 0) + ok;
    for (const k of Object.keys(d).sort().slice(0, -40)) delete d[k];  // потолок ~40 дней
    fs.writeFileSync(f, JSON.stringify(d));
  } catch (e) {}
}
function writeBcast(bid, r) {
  // РЕАЛЬНЫЙ результат ЭТОЙ заявки — max_listener прочитает и поправит отчёт на факт доставки.
  try {
    const f = path.join(__dirname, `bcast_${bid}_${_deliveryKey()}.json`);
    fs.writeFileSync(f, JSON.stringify({ ok: (r && r.ok) || 0, fail: (r && r.fail) || 0, total: (r && r.total) || 0 }));
  } catch (e) {}
}

async function broadcast(text, groups) {
  groups = groups || [];
  if (!connOpen) {
    console.error('WhatsApp не подключён — рассылка невозможна сейчас.');
    return { ok: 0, fail: groups.length, total: groups.length, error: 'whatsapp offline' };
  }
  let ok = 0;
  let fail = 0;
  for (let i = 0; i < groups.length; i++) {
    const jid = groups[i];
    try {
      await sock.sendMessage(jid, { text });
      ok++;
      console.log(`  [OK]   ${i + 1}/${groups.length} -> ${jid}`);
    } catch (e) {
      fail++;
      console.error(`  [FAIL] ${i + 1}/${groups.length} -> ${jid}: ${e.message}`);
    }
    if (i < groups.length - 1) await sleep(randomDelayMs());
  }
  console.log(`Рассылка завершена: успех ${ok}, ошибок ${fail}`);
  bumpDelivery(ok);   // РЕАЛЬНО отправленное (для сводки в 22:00)
  return { ok, fail, total: groups.length };
}

function startBridge() {
  if (bridgeStarted) return;
  bridgeStarted = true;
  const app = express();
  app.use(express.json({ limit: '2mb' }));
  app.post('/broadcast', (req, res) => {
    const text = ((req.body && req.body.text) || '').trim();
    const groups = (req.body && req.body.group_ids) || [];
    const bid = (req.body && req.body.bid) || null;
    if (!text) return res.status(400).json({ error: 'empty text' });
    if (!groups.length) return res.status(400).json({ error: 'no group_ids' });
    if (!connOpen) return res.status(503).json({ error: 'whatsapp offline', total: groups.length });
    console.log(`\n[${ACCOUNT_LABEL}] Принято в рассылку: ${groups.length} групп (отправляю в фоне)`);
    // Отвечаем СРАЗУ, рассылаем в фоне: не упираемся в таймаут и переживаем падение слушателя.
    res.json({ accepted: true, total: groups.length });
    broadcast(text, groups)
      .then((r) => { if (bid) writeBcast(bid, r); })      // РЕАЛЬНЫЙ факт заявки для правки отчёта
      .catch((e) => console.error('Ошибка фоновой рассылки:', e.message));
  });
  app.listen(BRIDGE_PORT, BRIDGE.host, () => {
    console.log(`[${ACCOUNT_LABEL}] Мост готов: POST http://${BRIDGE.host}:${BRIDGE_PORT}/broadcast`);
  });
}

async function start() {
  const { state, saveCreds } = await useMultiFileAuthState(path.join(__dirname, AUTH_DIR));
  // Подтягиваем актуальную версию WhatsApp Web — иначе сервер отвечает 405 и QR не выдаётся.
  const { version } = await fetchLatestBaileysVersion();
  if (PROXY_AGENT) console.log(`Подключение к WhatsApp через прокси: ${PROXY_URL.replace(/:[^:@/]+@/, ':****@')}`);
  sock = makeWASocket({
    version,
    auth: state,
    browser: Browsers.ubuntu('Chrome'),
    printQRInTerminal: false,
    syncFullHistory: false,
    // Бот не перехватывает онлайн-статус телефона и реже шлёт уведомления о привязке.
    markOnlineOnConnect: false,
    // Поддерживаем соединение живым, чтобы сервер реже рвал его (меньше переподключений).
    keepAliveIntervalMs: 25000,
    // Прокси для обхода блокировки серверов WhatsApp (если задан).
    agent: PROXY_AGENT,
    fetchAgent: PROXY_AGENT,
  });
  sock.ev.on('creds.update', saveCreds);

  // Считаем входящие сообщения по группам (для рейтинга активности).
  sock.ev.on('messages.upsert', (m) => {
    try {
      for (const msg of (m.messages || [])) {
        const jid = msg.key && msg.key.remoteJid;
        const fromMe = msg.key && msg.key.fromMe;
        if (jid && jid.endsWith('@g.us') && !fromMe) {
          const a = activity[jid] || { count: 0, last: 0 };
          a.count += 1;
          a.last = Date.now();
          activity[jid] = a;
          activityDirty = true;
        } else if (jid && (jid.endsWith('@s.whatsapp.net') || jid.endsWith('@lid')) && !fromMe) {
          // Личное сообщение поставщика -> ИИ-агент аккаунта отвечает контактом из заявки.
          // @lid — новая адресация WhatsApp: личка приходит как «1234567@lid», а НЕ как
          // «79991234567@s.whatsapp.net». Без @lid агент молчал на все личные сообщения.
          // Реальный номер лежит рядом, в key.senderPn.
          handleSupplierDM(jid, getMsgText(msg), msg.key && msg.key.senderPn, getQuotedText(msg))
            .catch(() => {});
        }
      }
    } catch (e) { /* ignore */ }
  });
  setInterval(() => {
    if (activityDirty) {
      try { fs.writeFileSync(ACTIVITY_FILE, JSON.stringify(activity)); } catch (e) {}
      activityDirty = false;
    }
  }, 30000);

  // Мост поднимаем СРАЗУ (не дожидаясь подключения к WhatsApp), чтобы слушатель
  // MAX всегда мог достучаться и не получал "отказ в соединении".
  if (!LIST_GROUPS) startBridge();

  // Вход по КОДУ-ПАРЕ (если в config.json задан whatsapp.login_phone и аккаунт ещё
  // не привязан). Это текстовый 8-значный код вместо QR — удобно для удалённой настройки.
  const loginPhone = String(process.env.WA_LOGIN_PHONE || WA.login_phone || '').replace(/[^0-9]/g, '');
  const usePairing = loginPhone.length > 0 && !pairingDisabled;
  if (usePairing && !sock.authState.creds.registered) {
    setTimeout(async () => {
      try {
        const code = await sock.requestPairingCode(loginPhone);
        const pretty = code.match(/.{1,4}/g)?.join('-') || code;
        console.log('\n=== КОД ДЛЯ ПРИВЯЗКИ WhatsApp ===');
        console.log(`Номер: +${loginPhone}`);
        console.log(`КОД:   ${pretty}`);
        console.log('На телефоне: WhatsApp -> Связанные устройства -> Привязать устройство');
        console.log('-> "Привязать по номеру телефона" -> введи код выше.\n');
      } catch (e) {
        console.error('Не удалось получить код-пару:', e.message);
      }
    }, 3000);
  }

  sock.ev.on('connection.update', async (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      // Показываем QR ВСЕГДА (в т.ч. в режиме кода) — как запасной способ привязки,
      // если код-пара не сработает (баг Baileys). Можно ввести код ИЛИ отсканировать QR.
      console.log(usePairing
        ? '\n(Запасной вариант: можно отсканировать этот QR вместо кода)'
        : '\nWhatsApp -> Связанные устройства -> Привязать устройство. Отсканируй QR:');
      qrcode.generate(qr, { small: true });
      const qrPng = path.join(__dirname, `wa_qr_${AUTH_DIR}.png`);
      QRCode.toFile(qrPng, qr, { width: 600, margin: 2 })
        .then(() => console.log(`QR сохранён картинкой: ${qrPng}`))
        .catch((e) => console.error('Не удалось сохранить PNG:', e.message));
    }

    if (connection === 'open') {
      connOpen = true;
      console.log('WhatsApp подключён.');
      if (LIST_GROUPS) {
        try {
          const groups = await sock.groupFetchAllParticipating();
          console.log('\n=== Твои группы WhatsApp (скопируй нужные id в config.json) ===');
          for (const g of Object.values(groups)) {
            console.log(`${g.id}  |  ${g.subject}`);
          }
        } catch (e) {
          console.error('Не удалось получить группы:', e.message);
        }
        process.exit(0);
      } else {
        startBridge();
      }
    }

    if (connection === 'close') {
      connOpen = false;
      const err = lastDisconnect && lastDisconnect.error;
      const code = err && err.output ? err.output.statusCode : undefined;
      if (code === DisconnectReason.loggedOut) {
        // Если это была попытка входа по КОДУ и привязка не завершилась — не падаем,
        // а переключаемся на QR и продолжаем ждать (надёжное самостоятельное добавление).
        if (loginPhone && !pairingDisabled && !(sock.authState && sock.authState.creds && sock.authState.creds.registered)) {
          pairingDisabled = true;
          console.error('\n⚠️  Код-пара не сработала. Переключаюсь на QR — отсканируй QR (выше в окне или файл wa_qr_' + AUTH_DIR + '.png).');
          await sleep(3000);
          start();
          return;
        }
        console.error('\nWhatsApp разлогинил или заблокировал этот номер.');
        console.error('Удали папку ' + AUTH_DIR + ' и подключи другой номер.');
        process.exit(1);
      } else {
        console.log(`Соединение закрыто (код ${code}). Переподключаюсь через 5 сек...`);
        await sleep(5000);
        start();
      }
    }
  });
}

start();
