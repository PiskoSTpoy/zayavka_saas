// Интеграционный тест защиты кода привязки WhatsApp (worker.js).
// Мокаем express/pino/baileys (без сети и без реального WhatsApp), гоняем реальные
// HTTP-обработчики worker.js и проверяем КОРНЕВОЙ фикс «не удалось связать
// устройство»: повторный /start во время активной привязки НЕ плодит новый код и
// НЕ пересоздаёт сокет — клиенту остаётся тот же живой код.
// Запуск:  node tests/test_wa_pairing.js
const path = require('path');
const os = require('os');
const fs = require('fs');
const Module = require('module');

let ok = 0, fail = 0;
function check(name, cond) {
  if (cond) { ok++; console.log('  [OK] ' + name); }
  else { fail++; console.log('  [FAIL] ' + name); }
}

// ── моки внешних модулей ─────────────────────────────────────────────────────
const routes = { get: {}, post: {} };
const fakeApp = {
  use() {}, get(p, h) { routes.get[p] = h; }, post(p, h) { routes.post[p] = h; },
  listen(port, host, cb) { if (cb) cb(); return { close() {} }; },
};
function fakeExpress() { return fakeApp; }
fakeExpress.json = () => (req, res, next) => next && next();

let socketCount = 0;          // сколько РАЗ создавался сокет — рост = пересоздание = новый код
let endCalls = 0;
function makeFakeSocket() {
  socketCount++;
  const mine = socketCount;
  return {
    ev: { on() {} },          // события не эмитим: аккаунт остаётся !connected (как во время привязки)
    end() { endCalls++; }, ws: { close() {} },
    authState: { creds: { registered: false } },
    async requestPairingCode() { return 'CODE' + mine; },  // разный код на КАЖДЫЙ сокет
    async groupFetchAllParticipating() { return {}; },
  };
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
  fetchLatestBaileysVersion: async () => ({ version: [2, 3000, 1], isLatest: true }),
  fetchLatestWaWebVersion: async () => ({ version: [2, 3000, 2], isLatest: true }),
  Browsers: { ubuntu: () => ['Ubuntu', 'Chrome', '120'] },
  DisconnectReason: { loggedOut: 401, timedOut: 408, connectionLost: 408 },
};
const origLoad = Module._load;
Module._load = function (request) {
  if (request === 'express') return fakeExpress;
  if (request === 'pino') return () => ({ level: 'silent', child() { return this; } });
  if (request === '@whiskeysockets/baileys') return fakeBaileys;
  return origLoad.apply(this, arguments);
};

function mockRes() {
  return { _code: 200, body: null, status(c) { this._code = c; return this; }, json(o) { this.body = o; return this; } };
}
async function callStart(body) {
  const res = mockRes();
  await routes.post['/start'](body ? { body } : { body: {} }, res);
  return res;
}

(async () => {
  process.env.WA_WORKER_PORT = '8792';
  process.env.WA_DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'wapair-'));
  require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  check('route /start зарегистрирован', typeof routes.post['/start'] === 'function');

  // ── 1) первая ЯВНАЯ привязка → выдан код, создан 1 сокет ──
  const r1 = await callStart({ account_id: '777', phone: '+7 900 111 22 33', pair: true });
  check('первый /start вернул код', !!(r1.body && r1.body.code));
  check('создан ровно один сокет', socketCount === 1);
  const firstCode = r1.body.code;

  // ── 2) ПОВТОРНЫЙ /start (клиент кликнул ещё раз) → тот же код, сокет НЕ пересоздан ──
  const r2 = await callStart({ account_id: '777', phone: '+7 900 111 22 33', pair: true });
  check('повторный /start вернул ТОТ ЖЕ код (не новый)', r2.body && r2.body.code === firstCode);
  check('сокет НЕ пересоздан (socketCount==1)', socketCount === 1);
  check('старый сокет не убивался (end не звался)', endCalls === 0);

  // ── 3) фоновое самолечение (pair=false) во время активной привязки → код цел ──
  const r3 = await callStart({ account_id: '777', phone: '79001112233', pair: false });
  check('самолечение pair=false не убило показанный код', r3.body && r3.body.code === firstCode);
  check('сокет всё ещё один (самолечение не пересоздало)', socketCount === 1);

  // ── 4) ДРУГОЙ аккаунт поднимается независимо (свой сокет, свой код) ──
  const r4 = await callStart({ account_id: '888', phone: '79004445566', pair: true });
  check('другой аккаунт получил свой код', !!(r4.body && r4.body.code) && r4.body.code !== firstCode);
  check('для второго аккаунта создан второй сокет', socketCount === 2);

  try { fs.rmSync(process.env.WA_DATA_DIR, { recursive: true, force: true }); } catch (e) {}
  console.log('\nИтого: OK=' + ok + ' FAIL=' + fail);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error('ERR', e && e.stack); process.exit(1); });
