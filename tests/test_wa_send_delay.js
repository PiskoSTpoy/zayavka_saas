// Тёмп отправки WhatsApp-рассылки ЗАДАЁТСЯ Python'ом (manager.py), а не зашитой
// в воркер константой (разбор 15.08). Раньше wa_adapter.py::broadcast() не клал
// delay в тело запроса вообще — воркер ВСЕГДА шёл со своим фиксированным
// SEND_DELAY_MIN/MAX_MS, независимо от настроенной в кабинете «пачки»: живая
// жалоба клиента — рассылка выглядела роботно, «5 штук уходят в один миг».
// Проверяем: если Python передал delay_min_ms/delay_max_ms в /send — воркер
// использует ИМЕННО их, а не свой дефолт из переменных окружения.
// Запуск:  node tests/test_wa_send_delay.js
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

const handlers = [];
function makeFakeSocket() {
  const cbs = {};
  const sock = {
    ev: { on(ev, fn) { (cbs[ev] = cbs[ev] || []).push(fn); } },
    end() {}, ws: { close() {} },
    authState: { creds: { registered: true, me: { name: 'Тест' } } },
    async groupFetchAllParticipating() { return {}; },
    async sendMessage(jid, content) { return { key: { remoteJid: jid, id: 'M', fromMe: true } }; },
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
  DisconnectReason: { loggedOut: 401, badSession: 500, connectionReplaced: 440,
                      multideviceMismatch: 411, forbidden: 403, restartRequired: 515 },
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
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

async function connectAccount(id) {
  const res = mockRes();
  await routes.post['/start']({ body: { account_id: id, phone: '79001112233', pair: false } }, res);
  const sock = handlers[handlers.length - 1];
  sock._emit('connection.update', { connection: 'open' });
  return sock;
}

async function waitDone(batchId) {
  let status;
  for (let i = 0; i < 200; i++) {
    const st = mockRes();
    await routes.get['/send_status']({ query: { batch_id: batchId } }, st);
    status = st.body;
    if (status.done) break;
    await sleep(20);
  }
  return status;
}

(async () => {
  process.env.WA_WORKER_PORT = '8797';
  process.env.WA_DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'wadelay-'));
  // Дефолт воркера намеренно МЕДЛЕННЫЙ (секунды) — чтобы отличить «сработал
  // дефолт» от «сработал явный override» по одному только времени выполнения.
  process.env.WA_SEND_DELAY_MIN_MS = '2000';
  process.env.WA_SEND_DELAY_MAX_MS = '3000';
  // Пол темпа (появился 17.08 после ревью: он не даёт Python попросить у
  // WhatsApp паузу короче безопасной) здесь опускаем до 5мс — этот тест про
  // САМ ФАКТ передачи параметра, а работу пола проверяет test_review_fixes.js.
  process.env.WA_SEND_DELAY_FLOOR_MS = '5';
  require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  await connectAccount('77');

  // ── 1) Без delay_min_ms/max_ms в запросе — используется дефолт воркера ──
  // (обратная совместимость: старый Python без этих полей не должен сломаться)
  const t0 = Date.now();
  const noOverride = mockRes();
  await routes.post['/send']({ body: { account_id: '77', text: 'т1', group_ids: ['g1', 'g2'] } }, noOverride);
  const stNo = await waitDone(noOverride.body.batch_id);
  const elapsedNo = Date.now() - t0;
  check('без override рассылка принята и завершилась', stNo && stNo.done && stNo.ok === 2);
  check('без override реально ждал МЕДЛЕННЫЙ дефолт (>= 2с на 1 паузу)', elapsedNo >= 1900);

  // ── 2) С явным delay_min_ms/max_ms — воркер использует ИХ, не дефолт ──
  const t1 = Date.now();
  const withOverride = mockRes();
  await routes.post['/send']({
    body: { account_id: '77', text: 'т2', group_ids: ['g1', 'g2', 'g3'],
           delay_min_ms: 10, delay_max_ms: 30 },
  }, withOverride);
  const stYes = await waitDone(withOverride.body.batch_id);
  const elapsedYes = Date.now() - t1;
  check('с override рассылка принята и завершилась', stYes && stYes.done && stYes.ok === 3);
  check('с override отработала БЫСТРО (2 паузы по 10-30мс, не секунды)',
        elapsedYes < 1000);
  check('override реально короче дефолтного прогона на порядок',
        elapsedYes < elapsedNo / 3);

  try { fs.rmSync(process.env.WA_DATA_DIR, { recursive: true, force: true }); } catch (e) {}
  console.log('\nИтого: OK=' + ok + ' FAIL=' + fail);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error('ERR', e && e.stack); process.exit(1); });
