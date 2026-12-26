const statuses = {
  DRAFT: "Черновик",
  READY: "Готова",
  INTERRUPTED: "Исполнение прервано",
  RUNNING: "В работе",
  STARTING: "Запускается",
  CANCELLING: "Отменяется",
  CANCELLED: "Отменена",
  FAILED: "Ошибка",
  COMPLETED: "Завершена",
};
const reasons = {
  RESTART: "Перезапуск Backend",
  DISCONNECT: "Отключение пользователя",
  AUTH_LOST: "Утрачена авторизация",
  STORAGE_ERROR: "Ошибка хранилища",
  USER_CANCELLED: "Отменено пользователем",
  VERSION_REPLACED: "Замена версии",
  MANDATE_REPLACED: "Замена поручения",
  EXECUTION_ERROR: "Ошибка исполнения",
  ALGORITHM_COMPLETED: "Алгоритм завершён",
};
const operations = {
  interrupt: "Исполнение прервано",
  intent: "Записано намерение покупки",
  cancel_intent: "Запрошена отмена",
  broker_new: "Заявка выставлена",
  broker_partially_filled: "Частичное исполнение",
  broker_filled: "Заявка исполнена",
  broker_cancelled: "Заявка отменена",
  broker_cancel_pending: "Запрошена отмена",
  broker_unknown: "Результат уточняется",
  broker_rejected: "Заявка отклонена",
  observation_lost: "Наблюдение прекращено",
  create: "Создано поручение",
  copy: "Создана копия",
  edit: "Изменено определение",
  new_version: "Создана версия",
  configure: "Изменены параметры",
  validate: "Проверка",
  start: "Запуск",
  activate: "Активация",
  replace: "Замена",
  finish: "Завершение",
  cancel: "Отмена",
  state: "Состояние",
  stop: "Остановка",
};
const groupNames = ["В работе", "Черновики", "Архив"];
const editable = (v) => v?.status === "DRAFT";
const version = (m, id) => m?.versions.find((v) => v.id === id);
const active = (m) => version(m, m?.active_version_id);
const preferred = (m) => active(m) || m.versions.find((v) => v.observing) || m.versions.at(-1);
const group = (m) =>
  m.versions.some((v) => v.observing || ["RUNNING", "STARTING", "CANCELLING"].includes(v.status))
    ? 0
    : m.versions.some((v) => editable(v) || v.status === "READY")
      ? 1
      : 2;
const decimal = (p) => ["percent", "decimal"].includes(p.type);
const normalized = (x) => String(x).trim().replace(/%$/, "").trim().replace(",", ".");
function canonical(x) {
  const s = normalized(x);
  if (!/^-?\d+(\.\d+)?$/.test(s)) return s;
  const [whole, fraction = ""] = s.replace(/^-/, "").split(".");
  const value = whole.replace(/^0+(?=\d)/, "") + "." + fraction.replace(/0+$/, "");
  return s.startsWith("-") && value !== "0." ? "-" + value : value;
}
function equal(p, a, b) {
  if (a == null || b == null) return a === b;
  return decimal(p) || p.type === "integer" ? canonical(a) === canonical(b) : a === b;
}
function parse(p, x) {
  if (x === "" && p.type === "string") return "";
  if (x === "" || x == null) return undefined;
  if (decimal(p)) return normalized(x);
  if (p.type === "integer" && /^-?\d+$/.test(x) && Number.isSafeInteger(Number(x))) return Number(x);
  if (p.type === "boolean") return typeof x === "boolean" ? x : x === "true";
  return x;
}
const inputValue = (p, x) => (x == null ? "" : decimal(p) ? String(x).replace(".", ",") : String(x));
const show = (p, x) =>
  x == null
    ? "—"
    : p.type === "boolean"
      ? x
        ? "Да"
        : "Нет"
      : inputValue(p, x) + (p.unit ? (p.unit === "%" ? "" : " ") + p.unit : "");
function draft(m, v) {
  return {
    revision: m.revision,
    fields: Object.fromEntries(
      m.parameter_schema.map((p) => [p.key, inputValue(p, v.parameters[p.key])]),
    ),
    errors: {},
    dirty: false,
  };
}
function values(m, b) {
  return Object.fromEntries(
    m.parameter_schema.map((p) => [p.key, parse(p, b.fields[p.key])]).filter(([, x]) => x !== undefined),
  );
}
function compared(m, v) {
  const a = active(m);
  return a && a.id !== v.id ? a : version(m, v.parent_version_id);
}
function context(s) {
  const m = s.cards.find((x) => x.id === s.mid),
    t = s.tabs.get(s.mid);
  if (!m || !t) return {};
  const v = version(m, t.vid) || preferred(m);
  if (t.vid !== v.id) {
    t.vid = v.id;
    t.buffer = null;
  }
  if (!t.buffer || (!t.buffer.dirty && t.buffer.revision !== m.revision)) t.buffer = draft(m, v);
  return { m, t, v, b: t.buffer, a: active(m), base: compared(m, v) };
}
function openCard(s, m, id) {
  if (!m) return;
  s.mid = m.id;
  s.account = m.account_id;
  s.mobile = "center";
  s.tree = false;
  const t = s.tabs.get(m.id) || { section: "Параметры", log: "Журнал", only: false, pair: [] };
  if (id && t.vid !== id) {
    t.vid = id;
    t.buffer = null;
    t.pair = [];
  }
  t.vid ??= preferred(m).id;
  s.tabs.set(m.id, t);
  s.expanded.add(m.id);
  s.closed.delete(group(m));
}
function initial(data) {
  return {
    account: data.accounts[0],
    tabs: new Map(),
    cards: [],
    events: {},
    mid: null,
    expanded: new Set(),
    closed: new Set([2]),
    search: "",
    filter: "",
    mobile: "center",
    tree: false,
    side: true,
    compact: innerHeight < 620,
    tz: "Europe/Moscow",
    online: false,
    settings: data,
  };
}

// An editor selection, a conversation and a sent message have distinct lifetimes.
function conversations(s) {
  const threads = new Map(),
    latest = new Map(),
    byAccount = new Map();
  const key = (account, mid) => JSON.stringify([account, mid || null]);
  function select(chat) {
    byAccount.set(chat.account, chat.id);
    latest.set(key(chat.account, chat.mid), chat.id);
    return chat;
  }
  function bind(chat, mid, vid, background = false) {
    if ((chat.active || chat.waiting) && (chat.mid !== (mid || null) || chat.vid !== (vid || null))) {
      return create(mid || null, vid || null);
    }
    const old = key(chat.account, chat.mid);
    if (latest.get(old) === chat.id) latest.delete(old);
    chat.instrument = null;
    chat.mid = mid || null;
    chat.vid = vid || null;
    if (background && current() !== chat) { latest.set(key(chat.account, mid), chat.id); return chat; }
    return select(chat);
  }
  function create(mid = null, vid = null) {
    const chat = {
      id: crypto.randomUUID(),
      account: s.account,
      mid,
      vid,
      input: "",
      messages: [],
      at: Date.now(),
      waiting: false,
    };
    threads.set(chat.id, chat);
    return select(chat);
  }
  function current() {
    return threads.get(byAccount.get(s.account)) || create();
  }
  function restore(m, v) {
    const chat =
      threads.get(latest.get(key(s.account, m?.id))) ||
      [...threads.values()].reverse().find((x) => x.account === s.account && x.mid === (m?.id || null));
    if (!chat) return create(m?.id, v?.id);
    return bind(chat, m?.id, v?.id);
  }
  function history() {
    return [...threads.values()]
      .filter((x) => x.account === s.account && x.messages.length)
      .sort((a, b) => b.at - a.at);
  }
  function clearDebug() {
    for (const chat of threads.values()) {
      chat.inspect = false;
      for (const task of [chat.task, ...chat.messages.map((msg) => msg.task)]) {
        if (!task) continue;
        delete task.debug;
        delete task.debug_config;
        delete task.debug_requests;
      }
    }
  }
  return { create, current, bind, restore, select, history, clearDebug };
}
function linked(s, ref) {
  const m = s.cards.find((x) => x.account_id === ref.account && x.id === ref.mid);
  return { m, v: version(m, ref.vid) };
}
function preference(name, fallback) {
  try {
    return localStorage.getItem("tradeforge." + name) ?? fallback;
  } catch {
    return fallback;
  }
}
function remember(name, value) {
  try {
    localStorage.setItem("tradeforge." + name, value);
  } catch {
    /* Session-only fallback */
  }
}
