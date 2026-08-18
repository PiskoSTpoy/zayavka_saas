// Тест фильтра shouldIgnoreJid — что мы расшифровываем, а что нет (разбор 07.08).
//
// Зачем он существует. Клиент: «пока в тел вастап открыт проблем нет; если закрою
// щас тел, и поеду по делам — начнутся пуши и прерывание связи».
//
// Механизм, найденный в исходниках Baileys 6.7.x:
//   messages-recv.js:98-101  — на ПЕРВОЙ неудачной расшифровке входящего Baileys
//                              просит переслать сообщение у ПЕРВИЧНОГО ТЕЛЕФОНА
//                              (комментарий в коде: «request a resend via phone»);
//   messages-send.js:210-214 — запрос уходит НА СОБСТВЕННЫЙ НОМЕР владельца с
//                              category:'peer', push_priority:'high_force' —
//                              единственное место в пакете с таким приоритетом;
//   messages-recv.js:734-738 — но сначала ждём 5 секунд, и если телефон успел отдать
//                              сообщение, запрос НЕ отправляется вовсе ('RESOLVED');
//   messages-recv.js:747-751 — иначе библиотека пишет «Phone possibly offline».
// Отсюда и асимметрия: открытый телефон отвечает быстрее 5 секунд и владелец ничего
// не замечает; спящий не отвечает — и получает форсированный пуш.
//
// shouldIgnoreJid отбрасывает узел ДО расшифровки (messages-recv.js:611 — ack и
// выход), поэтому по отброшенному не будет ни retry, ни запроса к телефону. Продукт
// читает ТОЛЬКО группы, значит личку/статусы/каналы расшифровывать незачем.
//
// ЦЕНА ОШИБКИ ЗДЕСЬ ВЫСОКА В ОБЕ СТОРОНЫ, поэтому тест подробный:
//   - зарежем группы  → перестанем ловить заявки (продукт мёртв);
//   - зарежем свой номер → сломаем ответ телефона на запрос пересылки, то есть
//     пропущенные сообщения перестанут дозагружаться.
// Запуск:  node tests/test_wa_ignore_jid.js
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

const DR = { loggedOut: 401, connectionClosed: 428, restartRequired: 515 };

// Перехватываем ОПЦИИ, с которыми создаётся сокет — нам нужен сам колбэк фильтра.
let capturedOpts = null;
const handlers = [];
function makeFakeSocket(opts) {
  capturedOpts = opts;
  const cbs = {};
  const sock = {
    ev: { on(ev, fn) { (cbs[ev] = cbs[ev] || []).push(fn); } },
    ws: { on() {} },
    end() {}, authState: { creds: { registered: true } },
    async requestPairingCode() { return 'CODE'; },
    async groupFetchAllParticipating() { return {}; },
    async logout() {},
    _emit(ev, arg) { for (const fn of (cbs[ev] || [])) fn(arg); },
  };
  handlers.push(sock);
  return sock;
}

// creds, которые «отдаёт» хранилище авторизации: сюда же смотрит фильтр (лениво).
const CREDS = { registered: true, me: { id: '79001112233:12@s.whatsapp.net', lid: '' } };

const fakeBaileys = {
  default: makeFakeSocket,
  useMultiFileAuthState: async () => ({ state: { creds: CREDS, keys: {} }, saveCreds: async () => {} }),
  initAuthCreds: () => CREDS,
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
const mockRes = () => ({ code: 200, status(c) { this.code = c; return this; },
                         json(o) { this.body = o; return this; } });
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  process.env.WA_WORKER_PORT = '8798';
  process.env.WA_DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'waignore-'));
  process.env.WA_RECONNECT_BASE_MS = '20';
  require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  // creds.json пишем С ПОЛЕМ me: worker.js использует СВОЁ хранилище авторизации
  // (useAtomicAuthState), а не библиотечное, и фильтр смотрит именно в прочитанный
  // с диска state.creds. Без me фильтр по своему же правилу «до логина не режем»
  // пропускал бы вообще всё — и тест ничего бы не проверил.
  const dir = path.join(process.env.WA_DATA_DIR, '800');
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'creds.json'), JSON.stringify({
    registered: true, me: { id: '79001112233:12@s.whatsapp.net', name: 'Тест' },
  }));
  const res = mockRes();
  routes.post['/start']({ body: { account_id: '800', phone: '79001112233', pair: false } }, res)
    .catch(() => {});
  const t0 = Date.now();
  while (!capturedOpts && Date.now() - t0 < 4000) await wait(20);

  check('опции сокета перехвачены', capturedOpts !== null);
  const ignore = capturedOpts && capturedOpts.shouldIgnoreJid;
  check('shouldIgnoreJid передан в makeWASocket', typeof ignore === 'function');
  if (typeof ignore !== 'function') {
    console.log(`\nИтого: OK=${ok} FAIL=${fail}`);
    process.exit(1);
  }

  // ── ЧТО ОБЯЗАНЫ ПРОПУСКАТЬ (иначе ломаем продукт) ─────────────────────────────
  check('группа @g.us НЕ игнорируется — ради групп продукт и существует',
        ignore('120363123456789012@g.us') === false);
  check('группа с участником в jid тоже проходит',
        ignore('120363408845153463@g.us') === false);
  check('СВОЙ номер не игнорируется — на него приходит ответ телефона на запрос '
      + 'пересылки; заглушив его, сломали бы дозагрузку пропущенных сообщений',
        ignore('79001112233@s.whatsapp.net') === false);
  check('свой номер с суффиксом устройства тоже проходит',
        ignore('79001112233:12@s.whatsapp.net') === false);

  // ── ЧТО ОБЯЗАНЫ ОТБРАСЫВАТЬ (ради этого правка и делается) ───────────────────
  check('чужой личный чат игнорируется (продукт его не читает, а неудача его '
      + 'расшифровки дёргает телефон владельца)',
        ignore('79998887766@s.whatsapp.net') === true);
  check('статусы (status@broadcast) игнорируются', ignore('status@broadcast') === true);
  check('рассылки (@broadcast) игнорируются', ignore('12345@broadcast') === true);
  check('каналы/newsletter игнорируются', ignore('123456@newsletter') === true);

  // ── ГРАНИЧНЫЕ СЛУЧАИ ─────────────────────────────────────────────────────────
  check('пустой jid не игнорируется (нечего решать — не режем)', ignore('') === false);
  check('undefined не игнорируется и не роняет фильтр', ignore(undefined) === false);
  check('null не игнорируется и не роняет фильтр', ignore(null) === false);
  check('номер, лишь НАЧИНАЮЩИЙСЯ похоже на свой, но чужой — игнорируется '
      + '(789 != 79001112233)', ignore('789@s.whatsapp.net') === true);

  // ── lid проставляется ПОЗЖЕ создания сокета — фильтр обязан это увидеть ──────
  // Это ловушка: если бы creds захватывались в замыкание по значению, lid остался бы
  // пустым навсегда и мы бы глушили ответы телефона, приходящие на lid.
  check('до появления lid чужой lid-адрес игнорируется',
        ignore('55501234567890@lid') === true);
  // Мутируем ТОТ ЖЕ объект, который читает фильтр (capturedOpts.auth === state):
  // так воспроизводится реальная последовательность — lid проставляется библиотекой
  // уже ПОСЛЕ создания сокета (socket.js:504).
  capturedOpts.auth.creds.me.lid = '55501234567890:3@lid';
  check('после появления lid СВОЙ lid перестаёт игнорироваться (creds читаются '
      + 'лениво, а не захвачены в замыкание при создании сокета)',
        ignore('55501234567890@lid') === false);
  check('чужой lid по-прежнему игнорируется', ignore('99999999999999@lid') === true);

  // ── аккаунт без логина: не режем ничего ──────────────────────────────────────
  const savedMe = capturedOpts.auth.creds.me;
  capturedOpts.auth.creds.me = undefined;
  check('до логина (нет creds.me) не игнорируем ничего — иначе можно потерять '
      + 'сообщения на этапе привязки', ignore('79998887766@s.whatsapp.net') === false);
  capturedOpts.auth.creds.me = savedMe;

  try { fs.rmSync(process.env.WA_DATA_DIR, { recursive: true, force: true }); } catch (e) {}
  console.log(`\nИтого: OK=${ok} FAIL=${fail}`);
  process.exit(fail ? 1 : 0);
})();
