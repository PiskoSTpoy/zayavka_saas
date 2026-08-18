// QR-ПРИВЯЗАННЫЙ АККАУНТ УМИРАЛ ОТ ОБЫЧНОГО СЕТЕВОГО БЛИПА — регрессионный тест.
//
// Живой инцидент 09.08 (доказан логом data/wa_worker.log), три аккаунта разом:
//     13:44:58 [wa 14] закрыт (code=428) loggedOut=false
//     13:44:58 [wa 14] обрыв (code=428), переподключаюсь через 10с
//                      (попытка 1, держался 2216с, everConnected=true)   <-- рабочий!
//     13:45:28 [wa 14] закрыт (code=408) loggedOut=false
//     13:45:28 [wa 14] привязка не завершена (код не получен) — ухожу в покой  <-- БАГ
// то же самое для [wa 10] и [wa 11] в те же секунды. В 16:46 владельцу ушли ТРИ
// сообщения «🔴 WhatsApp отключился — переподключите» подряд. Человек идёт
// привязывать заново → телефон получает системный пуш «связано новое устройство».
// Это и есть лавина пушей, с которой мы боремся с 01.08.
//
// ПРИЧИНА: признак «аккаунт привязан» брался из creds.registered, а Baileys
// выставляет его РОВНО В ОДНОМ месте — Socket/messages-recv.js:435, в ветке привязки
// ПО 8-ЗНАЧНОМУ КОДУ. На пути привязки ПО QR он не выставляется никогда, а
// initAuthCreds() (Utils/auth-utils.js:184) кладёт registered:false. Мы сами
// рекомендуем QR как обход 405 — то есть баг бил именно по рекомендованному пути.
// На диске у всех трёх пострадавших: registered:false, но me.id заполнен.
//
// Запуск:  node tests/test_wa_qr_reconnect.js
const path = require('path');
const os = require('os');
const fs = require('fs');
const Module = require('module');

let ok = 0, fail = 0;
function check(name, cond) {
  if (cond) { ok++; console.log('  [OK] ' + name); }
  else { fail++; console.log('  [FAIL] ' + name); }
}

const routes = { get: {}, post: {} };
const fakeApp = {
  use() {}, get(p, h) { routes.get[p] = h; }, post(p, h) { routes.post[p] = h; },
  listen(port, host, cb) { if (cb) cb(); return { close() {} }; },
};
function fakeExpress() { return fakeApp; }
fakeExpress.json = () => (req, res, next) => next && next();

const DR = { loggedOut: 401, forbidden: 403, timedOut: 408, multideviceMismatch: 411,
             connectionClosed: 428, connectionReplaced: 440, badSession: 500,
             unavailableService: 503, restartRequired: 515 };

let socketCount = 0;
let pairCodesIssued = 0;
const handlers = [];
function makeFakeSocket() {
  socketCount++;
  const cbs = {};
  const sock = {
    ev: {
      on(ev, fn) { (cbs[ev] = cbs[ev] || []).push(fn); },
      removeAllListeners(ev) { delete cbs[ev]; },
    },
    end() {}, ws: { close() {} },
    authState: { creds: { registered: false } },
    async requestPairingCode() { pairCodesIssued++; return 'CODE' + socketCount; },
    async groupFetchAllParticipating() { return {}; },
    async sendPresenceUpdate() {},
    _emit(ev, arg) { for (const fn of (cbs[ev] || [])) fn(arg); },
  };
  handlers.push(sock);
  return sock;
}

// СОСТОЯНИЕ НА ДИСКЕ — ровно как у живых аккаунтов 10/11/14 после привязки по QR:
// registered:false (Baileys его на QR-пути не трогает), но me.id заполнен.
const QR_CREDS = {
  registered: false,
  me: { id: '79151950501:7@s.whatsapp.net', name: 'Кто-то', lid: '198303706824933:7@lid' },
};

const fakeBaileys = {
  default: makeFakeSocket,
  useMultiFileAuthState: async () => ({ state: { creds: { ...QR_CREDS }, keys: {} }, saveCreds: async () => {} }),
  initAuthCreds: () => ({ registered: false, me: undefined }),
  BufferJSON: { replacer: (k, v) => v, reviver: (k, v) => v },
  proto: { Message: { AppStateSyncKeyData: { fromObject: (o) => o } } },
  fetchLatestBaileysVersion: async () => ({ version: [2, 3000, 1] }),
  fetchLatestWaWebVersion: async () => ({ version: [2, 3000, 2] }),
  Browsers: { ubuntu: () => ['Ubuntu', 'Chrome', '120'] },
  DisconnectReason: DR,
};
const origLoad = Module._load;
Module._load = function (request) {
  if (request === 'express') return fakeExpress;
  if (request === 'pino') return () => ({ level: 'silent', child() { return this; } });
  if (request === '@whiskeysockets/baileys') return fakeBaileys;
  return origLoad.apply(this, arguments);
};
function mockRes() { return { status() { return this; }, json(o) { this.body = o; return this; } }; }
const wait = (ms) => new Promise(r => setTimeout(r, ms));

(async () => {
  process.env.WA_WORKER_PORT = '8795';
  process.env.WA_DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'waqr-'));
  // Быстрый бэкофф, чтобы тест не ждал реальные 10 секунд первой паузы.
  process.env.WA_RECONNECT_BASE_MS = '80';
  // Креды на диск кладём заранее: воркер восстанавливает аккаунт по сохранённой
  // сессии (pair=false) — именно этот путь и ломался.
  const authDir = path.join(process.env.WA_DATA_DIR, '900');
  fs.mkdirSync(authDir, { recursive: true });
  fs.writeFileSync(path.join(authDir, 'creds.json'), JSON.stringify(QR_CREDS));

  require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  // ── Восстановление аккаунта, привязанного по QR (движок при старте, pair=false) ──
  const res = mockRes();
  await routes.post['/start']({ body: { account_id: '900', phone: '79151950501', pair: false } }, res);
  await wait(200);
  check('сокет восстановления создан', socketCount === 1);
  check('код привязки НЕ запрашивался (восстановление, не привязка)', pairCodesIssued === 0);

  const s1 = handlers[handlers.length - 1];
  s1._emit('connection.update', { connection: 'open' });
  await wait(50);
  let st = mockRes();
  await routes.get['/status']({ query: { account_id: '900' } }, st);
  check('QR-аккаунт поднялся и числится подключённым', !!(st.body && st.body.connected));

  // ── ШАГ 1: обрыв 428 у полностью рабочей сессии (как 13:44:58 в логе) ──
  const nBefore = socketCount;
  s1._emit('connection.update',
    { connection: 'close', lastDisconnect: { error: { output: { statusCode: DR.connectionClosed } } } });
  await wait(400);
  check('428 у рабочего аккаунта → переподключаемся (сокет пересоздан)',
        socketCount === nBefore + 1);

  // ── ШАГ 2: новый сокет НЕ успевает войти и падает по таймауту (как 13:45:28) ──
  // ЭТО ГВОЗДЬ ТЕСТА: раньше здесь acc.registered был false (creds.registered:false
  // после QR) → «привязка не завершена» → dormant → 🔴 клиенту.
  const s2 = handlers[handlers.length - 1];
  const nBefore2 = socketCount;
  s2._emit('connection.update',
    { connection: 'close', lastDisconnect: { error: { output: { statusCode: DR.timedOut } } } });
  await wait(500);

  st = mockRes();
  await routes.get['/status']({ query: { account_id: '900' } }, st);
  check('408 до входа НЕ усыпляет QR-аккаунт (dormant=false)',
        !!(st.body && st.body.dormant === false));
  check('408 до входа НЕ помечает сессию терминальной (terminal=false)',
        !!(st.body && st.body.terminal === false));
  check('после 408 продолжаем переподключаться, а не уходим в покой',
        socketCount === nBefore2 + 1);
  check('клиента не просят привязываться заново — код не запрашивался',
        pairCodesIssued === 0);

  // ── Аккаунт возвращается сам, без участия человека ──
  const s3 = handlers[handlers.length - 1];
  s3._emit('connection.update', { connection: 'open' });
  await wait(50);
  st = mockRes();
  await routes.get['/status']({ query: { account_id: '900' } }, st);
  check('аккаунт восстановился САМ (никаких пушей о новой привязке)',
        !!(st.body && st.body.connected));

  // ── Контроль: реальный разлогин по-прежнему терминален (не сломали 401) ──
  const s4 = handlers[handlers.length - 1];
  s4._emit('connection.update',
    { connection: 'close', lastDisconnect: { error: { output: { statusCode: DR.loggedOut } } } });
  await wait(500);
  st = mockRes();
  await routes.get['/status']({ query: { account_id: '900' } }, st);
  check('401 loggedOut ПО-ПРЕЖНЕМУ терминален (нужна новая привязка)',
        !!(st.body && st.body.terminal === true));
  check('401 → аккаунт в покое, авто-код не шлём', !!(st.body && st.body.dormant === true));

  // ── Контроль: аккаунт, которого НИКОГДА не привязывали, не крутит вечный реконнект ──
  // (иначе «лечение» превратило бы честное «нужна привязка» в бесконечные попытки)
  const res2 = mockRes();
  await routes.post['/start']({ body: { account_id: '901', phone: '79001112233', pair: true, mode: 'qr' } }, res2);
  await wait(200);
  const fresh = handlers[handlers.length - 1];
  const nFresh = socketCount;
  fresh._emit('connection.update',
    { connection: 'close', lastDisconnect: { error: { output: { statusCode: DR.timedOut } } } });
  await wait(600);
  st = mockRes();
  await routes.get['/status']({ query: { account_id: '901' } }, st);
  check('непривязанный аккаунт после обрыва уходит в покой, а не в вечный реконнект',
        !!(st.body && st.body.dormant === true) || socketCount === nFresh);

  try { fs.rmSync(process.env.WA_DATA_DIR, { recursive: true, force: true }); } catch (e) {}
  console.log('\nИтого: OK=' + ok + ' FAIL=' + fail);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error('ERR', e && e.stack); process.exit(1); });
