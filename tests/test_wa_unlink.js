// Тест НАСТОЯЩЕЙ отвязки устройства от WhatsApp (эндпоинт /unlink, добавлен 06.08).
//
// Зачем он существует. Расследование 06.08: владелец получал шквал пушей
// «Синхронизация с WhatsApp Business на Google Chrome (Ubuntu) завершена».
// Корень — при удалении/переносе аккаунта мы глушили только СВОЙ воркер и стирали
// строку в БД, а привязанное устройство навсегда оставалось в списке связанных на
// телефоне. У WhatsApp лимит устройств (обычно 4); призраки его выедали, WhatsApp
// вышибал ЖИВЫЕ сессии (401 loggedOut), код просил переподвязку, а каждая
// переподвязка = новое устройство = полная синхронизация = ещё один пуш.
// За историю набежало 19 привязок на 2-3 номера (у одного аккаунта 11).
//
// Поэтому здесь проверяется главное: /unlink обязан звать sock.logout() ПО ЖИВОМУ
// сокету (это и есть remove-companion-device для сервера WhatsApp), и обязан
// стереть локальную сессию ДАЖЕ если серверная отвязка провалилась.
// Запуск:  node tests/test_wa_unlink.js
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
let logoutCalls = 0;
let logoutShouldThrow = false;   // имитация «сокет уже нежив»
let logoutShouldHang = false;    // имитация зависшего logout() — не должен блокировать отвязку
const handlers = [];
function makeFakeSocket() {
  socketCount++;
  const cbs = {};
  const sock = {
    ev: { on(ev, fn) { (cbs[ev] = cbs[ev] || []).push(fn); } },
    end() {}, ws: { close() {} },
    authState: { creds: { registered: false } },
    async requestPairingCode() { return 'CODE' + socketCount; },
    async groupFetchAllParticipating() { return {}; },
    async logout() {
      logoutCalls++;
      if (logoutShouldThrow) throw new Error('Connection Closed');
      if (logoutShouldHang) await new Promise(() => {});   // навсегда
    },
    _emit(ev, arg) { for (const fn of (cbs[ev] || [])) fn(arg); },
  };
  handlers.push(sock);
  return sock;
}
const fakeBaileys = {
  default: makeFakeSocket,
  useMultiFileAuthState: async () => ({ state: { creds: { registered: false }, keys: {} }, saveCreds: async () => {} }),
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
function mockRes() {
  return { code: 200, status(c) { this.code = c; return this; },
           json(o) { this.body = o; return this; } };
}

let DATA_DIR;
function authDirOf(id) { return path.join(DATA_DIR, String(id)); }

async function connectAccount(id) {
  const res = mockRes();
  await routes.post['/start']({ body: { account_id: id, phone: '79001112233', pair: false } }, res);
  const sock = handlers[handlers.length - 1];
  sock._emit('connection.update', { connection: 'open' });
  return sock;
}

async function unlink(body) {
  const res = mockRes();
  await routes.post['/unlink']({ body }, res);
  return res;
}

(async () => {
  process.env.WA_WORKER_PORT = '8794';
  DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'waunlink-'));
  process.env.WA_DATA_DIR = DATA_DIR;
  process.env.WA_RECONNECT_BASE_MS = '20';
  process.env.WA_RECONNECT_MAX_MS = '200';
  require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  check('/unlink вообще зарегистрирован в воркере', typeof routes.post['/unlink'] === 'function');

  // ── 1. Живой аккаунт: настоящая отвязка ──────────────────────────────────────
  await connectAccount('501');
  check('подготовка: каталог сессии 501 создан', fs.existsSync(authDirOf(501)));
  const before = logoutCalls;
  const r1 = await unlink({ account_id: '501' });
  check('живой аккаунт: sock.logout() вызван РОВНО один раз (это и есть '
      + 'remove-companion-device — WhatsApp реально снимает устройство)',
        logoutCalls === before + 1);
  check('живой аккаунт: ответ logged_out=true', r1.body && r1.body.logged_out === true);
  check('живой аккаунт: ответ ok=true', r1.body && r1.body.ok === true);
  check('живой аккаунт: локальная сессия стёрта с диска', !fs.existsSync(authDirOf(501)));
  const st1 = mockRes();
  await routes.get['/status']({ query: { account_id: '501' } }, st1);
  check('живой аккаунт: после отвязки /status больше НЕ считает его подключённым',
        !(st1.body && st1.body.connected));

  // ── 2. Мёртвый сокет: logout падает, но локально чистим ВСЁ РАВНО ────────────
  // Это ключевой сценарий: если сессия уже неживая, отвязка на сервере невозможна,
  // но нельзя из-за этого оставлять локальные ключи — иначе аккаунт «наполовину
  // удалён» и при следующем старте воркер попробует их поднять.
  await connectAccount('502');
  check('подготовка: каталог сессии 502 создан', fs.existsSync(authDirOf(502)));
  logoutShouldThrow = true;
  const r2 = await unlink({ account_id: '502' });
  logoutShouldThrow = false;
  check('мёртвый сокет: отвязка НЕ упала с исключением', r2.body !== undefined);
  check('мёртвый сокет: честно сообщает logged_out=false (устройство осталось '
      + 'на телефоне — вызывающий обязан предупредить владельца)',
        r2.body && r2.body.logged_out === false);
  check('мёртвый сокет: локальная сессия всё равно стёрта', !fs.existsSync(authDirOf(502)));

  // ── 3. Зависший logout(): не блокируем отвязку дольше таймаута ───────────────
  await connectAccount('503');
  logoutShouldHang = true;
  const t0 = Date.now();
  const r3 = await unlink({ account_id: '503' });
  const took = Date.now() - t0;
  logoutShouldHang = false;
  check('зависший logout: отвязка всё равно завершилась (не висим вечно)',
        r3.body && r3.body.ok === true);
  check('зависший logout: уложились в таймаут ~5с, а не ждём бесконечно (было бы '
      + 'вечное «Отключаю номер…» в кабинете)', took < 9000);
  // Ловушка, на которой первая версия кода и попалась: `await Promise.race([logout(),
  // sleep()]); loggedOut = true` рапортует успех ДАЖЕ когда выиграл таймаут. Владелец
  // читает «устройство снято», не идёт чистить список на телефоне — и призрак живёт.
  check('зависший logout: logged_out=false, а НЕ ложный успех по выигравшему таймауту',
        r3.body && r3.body.logged_out === false);
  check('зависший logout: локальная сессия стёрта', !fs.existsSync(authDirOf(503)));

  // ── 4. Защита от мусорного ввода ─────────────────────────────────────────────
  const r4 = await unlink({});
  check('без account_id — 400, а не тихий «успех» на пустоте', r4.code === 400);
  const r5 = await unlink({ account_id: 'undefined' });
  check('строка "undefined" (типовой баг сериализации) тоже отбита', r5.code === 400);

  // ── 5. Аккаунт, которого нет в памяти (воркер перезапускался) ────────────────
  // Сессия на диске есть, сокета нет. Отвязать на сервере нечем, но стереть
  // локальные ключи обязаны — иначе призрак останется и у нас, и на телефоне.
  fs.mkdirSync(authDirOf(504), { recursive: true });
  fs.writeFileSync(path.join(authDirOf(504), 'creds.json'), '{}');
  const logoutsBefore = logoutCalls;
  const r6 = await unlink({ account_id: '504' });
  check('аккаунт не в памяти: отвязка не падает', r6.body && r6.body.ok === true);
  check('аккаунт не в памяти: logout() не звали (звать нечего — сокета нет)',
        logoutCalls === logoutsBefore);
  check('аккаунт не в памяти: осиротевшая сессия с диска всё равно стёрта',
        !fs.existsSync(authDirOf(504)));

  // ── 6. Повторная отвязка того же аккаунта — идемпотентность ──────────────────
  const r7 = await unlink({ account_id: '501' });
  check('повторная отвязка уже отвязанного: ok, без исключения (кнопку могли '
      + 'нажать дважды)', r7.body && r7.body.ok === true);

  try { fs.rmSync(DATA_DIR, { recursive: true, force: true }); } catch (e) {}
  console.log(`\nИтого: OK=${ok} FAIL=${fail}`);
  process.exit(fail ? 1 : 0);
})();
