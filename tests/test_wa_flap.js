// Тест ФЛАПА WhatsApp-соединения и растущего бэкоффа (разбор 07.08).
//
// Что случилось. Клиент прислал: «он постоянно пытается наладить связь», «когда
// подключён — у него связь теряется». Замер по data/wa_worker.log: ВСЕ 49 записей
// «переподключаюсь через Nс (попытка K)» имели K=1 и N=10. Ни одной второй попытки,
// ни одной задержки кроме десяти секунд. Экспоненциальный бэкофф 10→20→40→…→30мин
// существовал в коде, но не наступал НИКОГДА.
//
// Причина: ветка connection:'open' делала `acc.reconnects = []`. При флапе
// (подключился → почти сразу отвалился → подключился → отвалился) счётчик
// обнулялся на каждом входе, длина массива всегда возвращалась к 1, delay всегда
// 10с. То есть мы молотили WhatsApp каждые 10 секунд бесконечно — ровно тот
// паттерн, за который WhatsApp и присылает 401 loggedOut.
// Существующий tests/test_wa_reconnect.js этого не ловил: он шлёт close подряд БЕЗ
// open между ними (глухой обрыв), а там счётчик и раньше рос правильно.
//
// Здесь проверяется поведение после правки: сброс серии завязан не на ФАКТ входа,
// а на его ДЛИТЕЛЬНОСТЬ (RECONNECT_STABLE_MS), и у флапа свой потолок паузы,
// СТРОГО меньший порога уведомления клиенту (_WA_STUCK_SEC в manager.py).
// Плюс регресс на A1: разлогин обязан выставлять dormant И terminal.
// Запуск:  node tests/test_wa_flap.js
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
const handlers = [];
function makeFakeSocket() {
  socketCount++;
  const cbs = {};
  const sock = {
    ev: { on(ev, fn) { (cbs[ev] = cbs[ev] || []).push(fn); } },
    end() {}, ws: { close() {} },
    authState: { creds: { registered: true } },
    async requestPairingCode() { return 'CODE' + socketCount; },
    async groupFetchAllParticipating() { return {}; },
    async logout() {},
    _emit(ev, arg) { for (const fn of (cbs[ev] || [])) fn(arg); },
  };
  handlers.push(sock);
  return sock;
}
const fakeBaileys = {
  default: makeFakeSocket,
  useMultiFileAuthState: async () => ({ state: { creds: { registered: true }, keys: {} }, saveCreds: async () => {} }),
  initAuthCreds: () => ({ registered: true, me: undefined }),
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
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

// Ускоренные значения: реальные 10с/2мин/5мин сделали бы тест минутами.
// Соотношения сохранены — поведение от масштаба не зависит.
const BASE = 20, STABLE = 400, FLAP_MAX = 500, HARD_MAX = 4000;

async function status(accId) {
  const res = mockRes();
  await routes.get['/status']({ query: { account_id: accId } }, res);
  return res.body;
}

function seedCreds(accId) {
  // creds.json заранее — иначе фейковый сокет читает wasRegistered=false и уходит
  // по ветке «непривязанный», а не по обычному реконнекту.
  const dir = path.join(process.env.WA_DATA_DIR, String(accId));
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'creds.json'), JSON.stringify({ registered: true }));
}

// /start при pair=false ЖДЁТ подключения до 8с (16 × 500мс) — это штатное
// поведение воркера, не дефект. Ждать его в тесте бессмысленно: сокет создаётся
// сразу, а нам нужен именно он. Поэтому запускаем без await.
async function startAcc(accId) {
  seedCreds(accId);
  const before = socketCount;
  const res = mockRes();
  routes.post['/start'](
    { body: { account_id: accId, phone: '79001112233', pair: false } }, res
  ).catch(() => {});
  return await waitNewSocket(before, 3000);
}

// ИЗОЛЯЦИЯ СЦЕНАРИЕВ. Счётчик сокетов общий на весь процесс, а у отработавшего
// аккаунта остаётся спящий таймер реконнекта — проснувшись, он создаст сокет уже
// во время СЛЕДУЮЩЕГО сценария, и handlers[last] окажется чужим. Поэтому каждый
// сценарий закрывается отвязкой: аккаунт исчезает из accounts, и проснувшийся
// таймер видит accounts[id] !== acc и молча выходит. Заодно это живая проверка
// той самой защиты «после сна» — без неё здесь воскресал бы отвязанный аккаунт.
async function stopAcc(accId) {
  const res = mockRes();
  await routes.post['/unlink']({ body: { account_id: String(accId) } }, res);
  await wait(FLAP_MAX + 250);   // дать самому долгому спящему таймеру проснуться и выйти
}

/** Дождаться появления НОВОГО сокета (реконнект отработал) или сдаться по таймауту. */
async function waitNewSocket(prevCount, timeoutMs) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    if (socketCount > prevCount) return handlers[handlers.length - 1];
    await wait(10);
  }
  return null;
}

function closeSock(sock, code) {
  sock._emit('connection.update',
    { connection: 'close', lastDisconnect: { error: { output: { statusCode: code } } } });
}

(async () => {
  process.env.WA_WORKER_PORT = '8795';
  process.env.WA_DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'waflap-'));
  process.env.WA_RECONNECT_BASE_MS = String(BASE);
  process.env.WA_RECONNECT_STABLE_MS = String(STABLE);
  process.env.WA_RECONNECT_FLAP_MAX_MS = String(FLAP_MAX);
  process.env.WA_RECONNECT_MAX_MS = String(HARD_MAX);
  require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  // ── 1. ФЛАП: подключился → сразу отвалился, много раз. Серия ОБЯЗАНА расти ──────
  // Это главный регресс. На коде до правки здесь было бы «попытка 1» все 6 раз.
  {
    let sock = await startAcc('700');
    sock._emit('connection.update', { connection: 'open' });
    const streaks = [];
    for (let i = 1; i <= 6; i++) {
      const n = socketCount;
      closeSock(sock, DR.connectionClosed);          // отвалился, НЕ продержавшись STABLE
      const st = await status('700');
      streaks.push(st.streak);
      sock = await waitNewSocket(n, 3000);
      if (!sock) break;
      sock._emit('connection.update', { connection: 'open' });   // и снова вошёл — флап
    }
    check('флап: серия неудач РАСТЁТ 1,2,3,4,5,6 (до правки было 1,1,1,1,1,1 — '
        + 'бэкофф не наступал никогда)',
          JSON.stringify(streaks) === JSON.stringify([1, 2, 3, 4, 5, 6]));
    check('флап: серия дошла минимум до 6 (не залипла на 1)',
          streaks.length === 6 && streaks[5] === 6);
    await stopAcc('700');
  }

  // ── 2. СТАБИЛЬНАЯ сессия → сброс серии. Быстрое восстановление сохранено ────────
  // Ради этого всё и делалось: единичный сбой после долгой работы НЕ должен
  // наказываться длинной паузой.
  {
    const sock = await startAcc('701');
    sock._emit('connection.update', { connection: 'open' });
    await wait(STABLE + 120);                        // продержался дольше порога
    closeSock(sock, DR.connectionClosed);
    const st = await status('701');
    check('стабильная сессия (держалась дольше порога) → серия сброшена в 1, '
        + 'восстановление быстрое', st.streak === 1);
    await stopAcc('701');
  }

  // ── 3. СМЕШАННЫЙ: флап, флап, флап → одна долгая сессия → сброс ────────────────
  // Доказывает, что сброс завязан на ДЛИТЕЛЬНОСТЬ, а не на факт входа.
  {
    let sock = await startAcc('702');
    sock._emit('connection.update', { connection: 'open' });
    for (let i = 0; i < 3; i++) {
      const n = socketCount;
      closeSock(sock, DR.connectionClosed);
      sock = await waitNewSocket(n, 3000);
      if (!sock) break;
      sock._emit('connection.update', { connection: 'open' });
    }
    const midway = (await status('702')).streak;
    check('смешанный: после трёх флапов серия выросла', midway >= 3);
    await wait(STABLE + 120);                        // теперь держимся долго
    closeSock(sock, DR.connectionClosed);
    const st = await status('702');
    check('смешанный: долгая сессия обнулила серию (сброс по длительности, '
        + 'а не по факту входа)', st.streak === 1);
    await stopAcc('702');
  }

  // ── 4. ЛОВУШКА: openedAt НЕ должен переноситься на новый сокет ─────────────────
  // Если скопировать метку входа в новый объект, то после «продержался долго →
  // упал → следующий сокет не открылся» условие «стабилен» будет истинно на КАЖДОМ
  // обрыве, серия обнулится навсегда и мы вернёмся ровно к исходному багу.
  {
    let sock = await startAcc('703');
    sock._emit('connection.update', { connection: 'open' });
    await wait(STABLE + 120);
    const n = socketCount;
    closeSock(sock, DR.connectionClosed);            // серия -> 1 (был стабилен)
    check('ловушка: после стабильной сессии серия = 1', (await status('703')).streak === 1);
    sock = await waitNewSocket(n, 3000);
    check('ловушка: новый сокет создан', sock !== null);
    if (sock) {
      closeSock(sock, DR.connectionClosed);          // НОВЫЙ сокет НЕ открывался
      const st = await status('703');
      check('ловушка: обрыв БЕЗ входа на новом сокете увеличил серию до 2 — метка '
          + 'входа не унаследована (иначе тихий регресс, выглядящий как рабочий код)',
            st.streak === 2);
    }
    await stopAcc('703');
  }

  // ── 5. ГЛУХОЙ обрыв (open не приходит вовсе) — прежнее поведение сохранено ──────
  {
    const sock = await startAcc('704');              // open НЕ эмитим ни разу
    let cur = sock;
    let last = 0;
    for (let i = 1; i <= 4; i++) {
      const n = socketCount;
      closeSock(cur, DR.connectionClosed);
      last = (await status('704')).streak;
      cur = await waitNewSocket(n, 3000);
      if (!cur) break;
    }
    check('глухой обрыв: серия растёт и здесь (регресс на прежнее поведение)', last === 4);
    await stopAcc('704');
  }

  // ── 6. РАЗЛОГИН (401) обязан честно сказать «я сдался» ─────────────────────────
  // Регресс на правку A1 — САМЫЙ ВАЖНЫЙ по жалобе клиента. Раньше ветка 401 не
  // ставила ни dormant, ни terminal: /status отдавал «не в сети, но сам пробует»,
  // и Python через 20 минут слал клиенту «Бот продолжает пробовать сам» — неправду,
  // потому что после разлогина мы не делаем ни одной попытки. Это ложное сообщение
  // ещё и занимало общий ключ уведомления на сутки, глуша настоящее «нужна привязка».
  {
    const sock = await startAcc('705');
    sock._emit('connection.update', { connection: 'open' });
    const n = socketCount;
    closeSock(sock, DR.loggedOut);
    await wait(600);
    const st = await status('705');
    check('разлогин: dormant=true — Python видит, что попыток больше НЕ будет',
          st.dormant === true);
    check('разлогин: terminal=true — нужна НОВАЯ привязка, а не повтор '
        + '(до правки этот флаг не выставлялся в воркере нигде)', st.terminal === true);
    check('разлогин: новый сокет НЕ создан (не воскрешаем стёртую сессию)',
          socketCount === n);
    check('разлогин: локальная сессия стёрта с диска',
          !fs.existsSync(path.join(process.env.WA_DATA_DIR, '705', 'creds.json')));
  }

  // ── 7. Инвариант констант: потолок флапа < порога уведомления клиенту ──────────
  // Дешёвая защита от будущей правки, которая вернёт жалобу: если пауза между
  // попытками станет длиннее 20 минут, честно работающий бэкофф САМ породит
  // сообщение «не в сети 20 минут», на которое жалуется клиент.
  {
    const managerSrc = fs.readFileSync(
      path.join(__dirname, '..', 'app', 'engine', 'manager.py'), 'utf8');
    const m = managerSrc.match(/_WA_STUCK_SEC\s*=\s*(\d+)\s*\*\s*(\d+)/);
    const stuckSec = m ? parseInt(m[1], 10) * parseInt(m[2], 10) : null;
    check('инвариант: _WA_STUCK_SEC найден в manager.py', stuckSec !== null);
    const workerSrc = fs.readFileSync(
      path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'), 'utf8');
    const fm = workerSrc.match(/WA_RECONNECT_FLAP_MAX_MS\s*\|\|\s*'(\d+)'/);
    const flapMaxMs = fm ? parseInt(fm[1], 10) : null;
    check('инвариант: дефолт WA_RECONNECT_FLAP_MAX_MS найден в worker.js', flapMaxMs !== null);
    check(`инвариант: потолок флапа (${flapMaxMs}мс) СТРОГО меньше порога уведомления `
        + `(${stuckSec}с) — иначе бэкофф сам породит жалобу клиента`,
          stuckSec !== null && flapMaxMs !== null && flapMaxMs < stuckSec * 1000);
  }

  try { fs.rmSync(process.env.WA_DATA_DIR, { recursive: true, force: true }); } catch (e) {}
  console.log(`\nИтого: OK=${ok} FAIL=${fail}`);
  process.exit(fail ? 1 : 0);
})();
