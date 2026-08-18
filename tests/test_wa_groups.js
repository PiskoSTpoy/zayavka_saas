// Тест: /groups отдаёт НАЗВАНИЯ групп, а не JID. Сразу после коннекта
// groupFetchAllParticipating возвращает пустой subject → добираем groupMetadata и
// кэш событий. Мокаем baileys/express. Запуск:  node tests/test_wa_groups.js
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

// группы: у первых двух subject ПУСТОЙ (имя добирается метаданными), у третьей — есть
const PARTICIPATING = {
  'g1@g.us': { id: 'g1@g.us', subject: '' },
  'g2@g.us': { id: 'g2@g.us', subject: '' },
  'g3@g.us': { id: 'g3@g.us', subject: 'СпецТехника МСК' },
};
const METADATA = {
  'g1@g.us': { subject: 'ТРАЛЫ МСК/МО' },
  'g2@g.us': { subject: 'Манипуляторы Заявки' },
  // g3 метаданных не понадобится — имя уже в subject
};
let metadataCalls = 0;

function makeFakeSocket() {
  const cbs = {};
  return {
    ev: { on(ev, fn) { (cbs[ev] = cbs[ev] || []).push(fn); } },
    end() {}, ws: { close() {} },
    authState: { creds: { registered: false } },
    async requestPairingCode() { return 'CODE'; },
    async groupFetchAllParticipating() { return PARTICIPATING; },
    async groupMetadata(jid) { metadataCalls++; if (METADATA[jid]) return METADATA[jid]; throw new Error('no md'); },
    _emit(ev, arg) { for (const fn of (cbs[ev] || [])) fn(arg); },
  };
}
let lastSock = null;
const fakeBaileys = {
  default: () => { lastSock = makeFakeSocket(); return lastSock; },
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
  DisconnectReason: { loggedOut: 401, timedOut: 408, connectionReplaced: 440, badSession: 500 },
};
const origLoad = Module._load;
Module._load = function (request) {
  if (request === 'express') return fakeExpress;
  if (request === 'pino') return () => ({ level: 'silent', child() { return this; } });
  if (request === '@whiskeysockets/baileys') return fakeBaileys;
  return origLoad.apply(this, arguments);
};
function mockRes() { return { _c: 200, body: null, status(c) { this._c = c; return this; }, json(o) { this.body = o; return this; } }; }

(async () => {
  process.env.WA_WORKER_PORT = '8794';
  process.env.WA_DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'wagroups-'));
  require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  // поднять аккаунт (connected=true)
  await routes.post['/start']({ body: { account_id: '700', phone: '79001112233', pair: false } }, mockRes());
  lastSock._emit('connection.update', { connection: 'open' });

  // /groups
  const res = mockRes();
  await routes.get['/groups']({ query: { account_id: '700' } }, res);
  const byId = {};
  for (const g of (res.body.groups || [])) byId[g.group_id] = g.title;

  check('вернулись все 3 группы', (res.body.groups || []).length === 3);
  check('g1: имя из метаданных (не JID, не пусто)', byId['g1@g.us'] === 'ТРАЛЫ МСК/МО');
  check('g2: имя из метаданных', byId['g2@g.us'] === 'Манипуляторы Заявки');
  check('g3: имя из subject (без лишнего запроса метаданных)', byId['g3@g.us'] === 'СпецТехника МСК');
  check('метаданные дёрнули только для безымянных (2, не 3)', metadataCalls === 2);
  check('ни одна группа не осталась с пустым именем', Object.values(byId).every((t) => t && t.length));

  // повторный вызов — имена уже в кэше, метаданные больше не дёргаем
  metadataCalls = 0;
  const res2 = mockRes();
  await routes.get['/groups']({ query: { account_id: '700' } }, res2);
  check('повторный /groups: имена из кэша, метаданные НЕ дёргаем', metadataCalls === 0);

  // событие groups.update меняет имя → отражается в /groups
  lastSock._emit('groups.update', [{ id: 'g1@g.us', subject: 'ТРАЛЫ переименовано' }]);
  const res3 = mockRes();
  await routes.get['/groups']({ query: { account_id: '700' } }, res3);
  const t = (res3.body.groups || []).find((g) => g.group_id === 'g1@g.us');
  check('groups.update обновил имя в кэше', t && t.title === 'ТРАЛЫ переименовано');

  try { fs.rmSync(process.env.WA_DATA_DIR, { recursive: true, force: true }); } catch (e) {}
  console.log('\nИтого: OK=' + ok + ' FAIL=' + fail);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error('ERR', e && e.stack); process.exit(1); });
