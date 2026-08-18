// Тест удаления «для всех» уже отправленных сообщений (кнопка «🛑 Отменить
// рассылку», просьба 04.08): /send теперь сохраняет WAMessageKey каждого
// отправленного сообщения (в batch.sent и в /send_status), /delete отзывает их
// по этим ключам. Мокаем express/pino/baileys, гоняем реальные HTTP-обработчики
// worker.js.
// Запуск:  node tests/test_wa_delete.js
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

let msgSeq = 0;
const deleteCalls = [];             // {jid, key}
const DELETE_FAILS_FOR = new Set(); // msg id, для которых delete должен упасть
const handlers = [];                // созданные сокеты (для _emit)

function makeFakeSocket() {
  const cbs = {};
  const sock = {
    ev: { on(ev, fn) { (cbs[ev] = cbs[ev] || []).push(fn); } },
    end() {}, ws: { close() {} },
    authState: { creds: { registered: true, me: { name: 'Тест' } } },
    async groupFetchAllParticipating() { return {}; },
    async sendMessage(jid, content) {
      if (content && content.delete) {
        deleteCalls.push({ jid, key: content.delete });
        if (DELETE_FAILS_FOR.has(content.delete.id)) {
          throw new Error('revoke window expired');
        }
        return {};
      }
      msgSeq++;
      const id = `MSG${msgSeq}`;
      return { key: { remoteJid: jid, id, fromMe: true } };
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

(async () => {
  process.env.WA_WORKER_PORT = '8798';
  process.env.WA_DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'wadelete-'));
  process.env.WA_SEND_DELAY_MIN_MS = '10';
  process.env.WA_SEND_DELAY_MAX_MS = '30';
  require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  await connectAccount('55');

  // ── 1) /send сохраняет key каждого отправленного сообщения ──
  const sendRes = mockRes();
  await routes.post['/send']({ body: { account_id: '55', text: 'тест', group_ids: ['g1', 'g2', 'g3'] } }, sendRes);
  check('/send принят, есть batch_id', sendRes.body && sendRes.body.accepted && !!sendRes.body.batch_id);
  const batchId = sendRes.body.batch_id;

  // дождаться завершения фоновой отправки (без пауз между сообщениями в тесте
  // они всё равно есть — rnd(5000,15000) — так что просто опрашиваем /send_status)
  let status;
  for (let i = 0; i < 60; i++) {
    const st = mockRes();
    await routes.get['/send_status']({ query: { batch_id: batchId } }, st);
    status = st.body;
    if (status.done) break;
    await sleep(50);
  }
  check('рассылка завершена, ok=3', status && status.ok === 3);
  check('/send_status отдаёт sent[] с key для каждого сообщения',
        status && Array.isArray(status.sent) && status.sent.length === 3);
  check('у каждого sent-элемента есть group_id и key.id',
        status.sent.every((s) => s.group_id && s.key && s.key.id));

  // ── 2) /delete отзывает сообщения по сохранённым key ──
  const items = status.sent;
  const delRes = mockRes();
  await routes.post['/delete']({ body: { account_id: '55', items } }, delRes);
  check('/delete: все 3 удалены успешно', delRes.body.deleted === 3 && delRes.body.failed === 0);
  check('sendMessage вызван с {delete: key} для каждого из 3', deleteCalls.length === 3);
  check('удаление ушло в ТЕ ЖЕ jid, что и отправка',
        deleteCalls.every((c) => ['g1@g.us', 'g2@g.us', 'g3@g.us'].includes(c.jid)));

  // ── 3) частичный провал удаления (просрочено окно ревокации) — честно отражён ──
  deleteCalls.length = 0;
  msgSeq = 0;
  const send2 = mockRes();
  await routes.post['/send']({ body: { account_id: '55', text: 'тест2', group_ids: ['g4', 'g5'] } }, send2);
  let status2;
  for (let i = 0; i < 60; i++) {
    const st = mockRes();
    await routes.get['/send_status']({ query: { batch_id: send2.body.batch_id } }, st);
    status2 = st.body;
    if (status2.done) break;
    await sleep(50);
  }
  DELETE_FAILS_FOR.add(status2.sent[1].key.id);   // второе сообщение "не удаляется"
  const delRes2 = mockRes();
  await routes.post['/delete']({ body: { account_id: '55', items: status2.sent } }, delRes2);
  check('/delete: частичный провал честно отражён (1 из 2)',
        delRes2.body.deleted === 1 && delRes2.body.failed === 1);
  check('failed_groups называет ИМЕННО не удалившуюся группу',
        delRes2.body.failed_groups.includes('g5'));

  // ── 4) воркер офлайн — /delete отвечает честной ошибкой, не тихим успехом ──
  const delOffline = mockRes();
  await routes.post['/delete']({ body: { account_id: 'нет-такого', items: [{ group_id: 'x', key: { remoteJid: 'x@g.us', id: 'X' } }] } }, delOffline);
  check('/delete неизвестного/офлайн аккаунта: 503, а не тихий успех',
        delOffline._code === 503 && delOffline.body.deleted === 0);

  try { fs.rmSync(process.env.WA_DATA_DIR, { recursive: true, force: true }); } catch (e) {}
  console.log('\nИтого: OK=' + ok + ' FAIL=' + fail);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error('ERR', e && e.stack); process.exit(1); });
