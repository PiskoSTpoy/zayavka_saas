// БЕСКОНЕЧНЫЙ ВХОД В WHATSAPP — регрессионный тест.
//
// Симптом у клиента: ввёл код привязки → «связывание не завершилось» → бот снова
// просит код, и так по кругу. В живом логе это выглядело так:
//     код привязки: YY181V7C
//     закрыт (code=515) loggedOut=false
//     привязка не завершена (код был показан) — ухожу в покой   <-- БАГ
//     подключён
//     закрыт (code=401) loggedOut=true                          <-- полусессия убита
//
// ПРИЧИНА: 515 restartRequired — не сбой, а ОБЯЗАТЕЛЬНЫЙ шаг: после того как код
// принят, WhatsApp закрывает сокет и требует НЕМЕДЛЕННО поднять новый с уже
// сохранёнными ключами. Мы вместо этого уходили в покой → регистрация не
// достраивалась → WhatsApp аннулировал сессию (401) → ключи стирались → круг.
//
// Запуск:  node tests/test_wa_restart515.js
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
    ev: { on(ev, fn) { (cbs[ev] = cbs[ev] || []).push(fn); } },
    end() {}, ws: { close() {} },
    authState: { creds: { registered: false } },
    async requestPairingCode() { pairCodesIssued++; return 'CODE' + socketCount; },
    async groupFetchAllParticipating() { return {}; },
    _emit(ev, arg) { for (const fn of (cbs[ev] || [])) fn(arg); },
  };
  handlers.push(sock);
  return sock;
}
const fakeBaileys = {
  default: makeFakeSocket,
  useMultiFileAuthState: async () => ({ state: { creds: { registered: false }, keys: {} }, saveCreds: async () => {} }),
  // Нужны нашему АТОМАРНОМУ хранилищу авторизации (useAtomicAuthState в worker.js):
  // оно пишет ключи через temp+rename, иначе убийство процесса посреди записи
  // оставляло обрезанный creds.json → разлогин → перепривязка → пуш на телефон.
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
  process.env.WA_WORKER_PORT = '8794';
  process.env.WA_DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'wa515-'));
  require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  // ── СЦЕНАРИЙ КЛИЕНТА: жмёт «Подключить WhatsApp», получает код, вводит его ──
  const res = mockRes();
  await routes.post['/start']({ body: { account_id: '700', phone: '79001112233', pair: true } }, res);
  await wait(250);
  const s1 = handlers[handlers.length - 1];
  check('сокет привязки создан', socketCount === 1);
  check('код привязки выдан клиенту', pairCodesIssued === 1);

  // Человек ввёл код на телефоне → WhatsApp принимает и требует перезапуск (515)
  const nBefore = socketCount;
  const codesBefore = pairCodesIssued;
  s1._emit('connection.update',
    { connection: 'close', lastDisconnect: { error: { output: { statusCode: DR.restartRequired } } } });
  await wait(1400);   // фикс ждёт 1с перед пересозданием

  check('515 → сокет пересоздан СРАЗУ (привязка достраивается)', socketCount === nBefore + 1);
  check('НОВЫЙ код при этом НЕ запрашивается (ключи уже есть)', pairCodesIssued === codesBefore);

  // Новый сокет входит — привязка завершена, клиент подключён
  const s2 = handlers[handlers.length - 1];
  s2._emit('connection.update', { connection: 'open' });
  await wait(100);
  const st = mockRes();
  await routes.get['/status']({ query: { account_id: '700' } }, st);
  check('после перезапуска аккаунт ПОДКЛЮЧЁН', !!(st.body && st.body.connected));

  // ── Защита от вечного цикла: 515 подряд без успешного входа ──
  let cur = handlers[handlers.length - 1];
  for (let i = 0; i < 8; i++) {
    cur._emit('connection.update',
      { connection: 'close', lastDisconnect: { error: { output: { statusCode: DR.restartRequired } } } });
    await wait(1200);
    cur = handlers[handlers.length - 1];
  }
  check('цикл 515 не бесконечен — есть предел попыток', socketCount < 20);
  check('в цикле 515 коды привязки НЕ спамятся клиенту', pairCodesIssued === codesBefore);

  // ── Успешный вход обнуляет счётчик: следующая привязка снова получит свои 5 попыток ──
  cur._emit('connection.update', { connection: 'open' });
  await wait(50);
  const nAfterOpen = socketCount;
  cur._emit('connection.update',
    { connection: 'close', lastDisconnect: { error: { output: { statusCode: DR.restartRequired } } } });
  await wait(1400);
  check('после успешного входа 515 снова обрабатывается (счётчик сброшен)',
        socketCount === nAfterOpen + 1);

  try { fs.rmSync(process.env.WA_DATA_DIR, { recursive: true, force: true }); } catch (e) {}
  console.log('\nИтого: OK=' + ok + ' FAIL=' + fail);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error('ERR', e && e.stack); process.exit(1); });
