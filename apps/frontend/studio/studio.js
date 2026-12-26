export default function mount({ parentElement: root, data, setTriggerValue }) {
  if (root.studio) {
    root.studio(data, setTriggerValue);
    return;
  }
  const s = initial(data);
  s.dialogs = conversations(s);
  s.agent = preference("section", "Студия") === "Агент";
  remember("section", s.agent ? "Агент" : "Студия");
  s.chatSearch = "";
  s.editors = new Map();
  s.width = Number(preference("width", "0"));
  s.demo = false;
  const ui = document.createElement("div");
  ui.id = "studio";
  root.append(ui);
  const $ = (q) => ui.querySelector(q);
  const all = (q) => [...ui.querySelectorAll(q)];
  const modal = document.createElement("dialog");
  root.append(modal);
  const ask = (q) => modal.querySelector(q);
  const themes = ["porcelain", "cobalt"];
  function themePreference(value) {
    for (const storage of ["localStorage", "sessionStorage"]) {
      try {
        if (value) window[storage].setItem("tradeforge.theme", value);
        return window[storage].getItem("tradeforge.theme");
      } catch {
        // The current component still holds the choice if both stores are blocked.
      }
    }
  }
  const savedTheme = themePreference();
  let theme = themes.includes(savedTheme)
    ? savedTheme
    : window.matchMedia?.("(prefers-color-scheme: dark)")?.matches
      ? "cobalt"
      : "porcelain";
  function themeAction() {
    return theme === "cobalt" ? "Включить светлую тему" : "Включить тёмную тему";
  }
  function appearance() {
    return `<fieldset class="appearance"><legend>Оформление</legend>${themes
      .map(
        (id) => `<label>
    <input type="radio" name="theme" value="${id}" ${theme === id ? "checked" : ""}>
    <span class="swatches" data-palette="${id}" aria-hidden="true"><span></span><span></span><span></span><span></span><span></span></span>
    ${id === "cobalt" ? "Cobalt · тёмная" : "Porcelain · светлая"}</label>`,
      )
      .join("")}</fieldset>`;
  }
  function setTheme(id, persist = true) {
    theme = id;
    if (persist) themePreference(id);
    const host = root.host || root;
    host.dataset.palette = id;
    document.documentElement.dataset.tradeforge = id;
    const toggle = $('[data-act="theme"]');
    if (toggle) {
      toggle.title = themeAction();
      toggle.setAttribute("aria-label", toggle.title);
      toggle.innerHTML = icon(theme === "cobalt" ? "sun" : "moon");
    }
    for (const input of modal.querySelectorAll('input[name="theme"]'))
      input.checked = input.value === theme;
  }
  setTheme(theme, false);

  let trigger = setTriggerValue,
    pending = null,
    noticeTimer;
  const noticeSize = new ResizeObserver(([entry]) => {
    if (entry.target.isConnected) ui.style.height = "calc(100dvh - " + entry.target.offsetHeight + "px)";
  });
  const small = () => innerWidth < 900;
  function notice(message, long = false) {
    clearTimeout(noticeTimer);
    let box = root.querySelector(".toast");
    if (!box) {
      box = document.createElement("div");
      box.className = "toast";
      box.role = "status";
      root.append(box);
    }
    box.textContent = message;
    noticeSize.observe(box);
    function remove() {
      noticeSize.unobserve(box);
      ui.style.removeProperty("height");
      box.remove();
    }
    noticeTimer = setTimeout(remove, long ? 7000 : 3600);
    box.onclick = remove;
  }
  function dialog(name, html, handle = () => {}) {
    modal.innerHTML = `<div class="row heading"><h2>${esc(name)}</h2><i></i>${ib("dismiss", "close", "Закрыть")}</div><div class="dialogBody">${html}<p class="error" role="alert"></p></div>`;
    modal.onclose = () => {
      if (!modal.open && ask("[name=token]")) ask("[name=token]").value = "";
    };
    modal.onclick = (e) => {
      const button = e.target.closest("button");
      if (button?.dataset.act === "dismiss") modal.close();
      else if (button) handle(button.dataset.act, button);
    };
    if (!modal.open) modal.showModal();
    lock();
  }
  function lock() {
    for (const el of root.querySelectorAll(".write"))
      el.disabled = !s.online || !!pending?.writing || el.hasAttribute("data-busy");
  }
  const viewer = crypto.randomUUID();
  let market = null;
  function marketData() {
    const { snapshot: v, status: st, events, error, missed } = market;
    if (!st) return error ? esc(error) : "";
    const stamp = (t) => (t ? esc(t.slice(0, 19).replace("T", " ")) : "Нет данных");
    const table = (rows) =>
      rows.length
        ? `<div class="md-table"><table><thead><tr><th>Начало</th><th>Open</th><th>High</th><th>Low</th><th>Close</th><th>Шт.</th></tr></thead><tbody>${rows.map((b) => `<tr><td>${stamp(b.start)}</td>${[b.open, b.high, b.low, b.close, b.volume_units].map((x) => `<td>${esc(String(x))}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`
        : "Нет данных";
    const warnings = [
      error,
      st.reason === "MARKET_REQUEST_REJECTED"
        ? "Брокер отклонил параметры запроса рыночных данных."
        : st.reason,
      st.state === "PARTIAL" && "Неполные данные",
      st.pending.length && "Ожидают подтверждения " + st.pending.map(stamp).join(", "),
      st.gap &&
        `Разрыв ${stamp(st.gap.start)} — ${stamp(st.gap.end)} · ${esc(st.gap.result)}. Пропущенные тики не восстановлены.`,
      missed && "Пропуск в журнале событий",
      st.corrections && "Корректировок истории " + st.corrections,
    ].filter(Boolean);
    return `<div class="md-summary"><div>Последняя цена<b>${v?.price ? esc(v.price.price + " " + v.price.currency) : "Нет данных"}</b>${stamp(v?.price?.occurred_at)}</div>
    <div>Поток<b>${esc(st.state)}</b>${stamp(st.last_message)}</div>
    <div>Глубина<b>${st.loaded} / ${st.requested}</b>завершённых</div></div>
    ${warnings.map((w) => `<p role="status">${esc(w)}</p>`).join("")}
    <h3>Текущая свеча</h3>${table(v?.current ? [v.current] : [])}
    <h3>Последние события</h3><div class="md-log">${events.map((e) => `<div>${stamp(e.received_at)} · #${e.sequence} · ${esc(e.kind)} · ${esc(e.data.price ?? e.data.close)}</div>`).join("") || "Пока нет событий"}</div>
    <h3>Завершённые свечи</h3>${table(v?.history || [])}`;
  }
  function marketPanel() {
    const m = market;
    return `<section class="scroll market" id="mdPanel"><div class="row"><h2>Рыночные данные</h2><i></i>${btn("md-close", "Закрыть", "box")}</div>
    <small>${s.broker?.connected ? environment(s.broker) : "Mock"} · UTC · ₽ за акцию · объём в штуках</small>
    ${
      m.id
        ? `<div class="row"><strong>${esc(m.label)} · ${esc(m.interval)}</strong><i></i>${btn("md-stop", "Отписаться", "box write")}</div>`
        : `${s.broker?.connected ? `<div class="row"><input name="mdQuery" placeholder="Тикер или название" value="${esc(m.query)}">${btn("md-find", "Найти", "box write")}</div>` : ""}
    <div class="md-form"><label>Акция${choice("mdShare", "Акция", m.items, m.share)}</label>
    <label>Интервал${choice(
      "mdInterval",
      "Интервал",
      ["1m", "5m", "15m", "1h"].map((x) => [x, x]),
      m.interval,
    )}</label>
    <label>Глубина<input name="mdDepth" type="number" min="0" step="1" value="${esc(String(m.depth))}"></label>
    ${btn("md-start", "Подписаться", "primary write", m.loading ? "data-busy disabled" : "")}</div>`
    }
    <div id="mdData">${marketData()}</div></section>`;
  }
  async function marketAction(action) {
    if (action === "md-open") {
      if (market) return;
      const items = s.broker?.connected
        ? []
        : s.settings.instruments.map((id, i) => [id, i ? "DEMO2" : "DEMO"]);
      market = {
        loading: true,
        items,
        share: items[0]?.[0],
        query: "",
        interval: "1m",
        depth: 200,
        events: [],
      };
      const current = market;
      render();
      const options = await request("market-options");
      if (current !== market) return;
      market.loading = false;
      if (options?.ok && !market.depthEdited) {
        market.depth = options.data.limits.default;
        const field = $('[name="mdDepth"]');
        if (field) field.value = market.depth;
      }
      $('[data-act="md-start"]')?.removeAttribute("data-busy");
      lock();
      return;
    }
    const m = market;
    if (action === "md-close") {
      market = null;
      return render();
    }
    if (action === "md-find") {
      const r = await brokerCall("search", { query: m.query.trim() });
      if (m !== market || fail(r)) return;
      m.items = r.data.map((i) => [i.instrument_id, [i.ticker, i.name, i.venue].join(" · ")]);
      m.share = m.items[0]?.[0];
      if (!m.share) notice("Акции не найдены");
    }
    if (action === "md-start") {
      if (!m.share || !Number.isInteger(m.depth) || m.depth < 0)
        return notice("Выберите акцию и укажите целую глубину от 0");
      const r = await request("market-subscribe", {
        owner: viewer,
        request_id: crypto.randomUUID(),
        instrument_id: m.share,
        interval: m.interval,
        depth: m.depth,
      });
      if (m !== market) return;
      if (!r?.ok)
        return notice(
          r?.data?.available != null
            ? "Доступная глубина " + r.data.available
            : r?.data?.code || "Не удалось подписаться",
        );
      m.label = m.items.find((x) => x[0] === m.share)[1];
      m.status = r.data;
      m.id = r.data.id;
      request();
    }
    if (action === "md-stop") {
      const r = await request("market-unsubscribe", { id: m.id });
      if (fail(r)) return;
      Object.assign(m, {
        id: null,
        status: null,
        snapshot: null,
        cursor: 0,
        events: [],
        error: null,
        missed: false,
      });
    }
    render();
  }
  function request(action = "refresh", body = {}, m = context(s).m, v = context(s).v) {
    if (pending) {
      if (action === "refresh") return Promise.resolve();
      if (pending.writing && action !== "ask" && !action.startsWith("agent-")) return Promise.resolve();
      const sid = s.broker?.session_id,
        account = s.account;
      return pending.done.then(() =>
        sid === s.broker?.session_id && account === s.account ? request(action, body, m, v) : undefined,
      );
    }
    if (!s.online && action !== "refresh") return Promise.resolve();
    const id = crypto.randomUUID();
    let resolve;
    const done = new Promise((r) => (resolve = r));
    pending = { id, done, resolve, action, writing: action !== "refresh" };
    lock();
    trigger("request", {
      market: market?.id,
      cursor: market?.cursor,
      action,
      id,
      body,
      sid: s.broker?.session_id,
      mid: m?.id,
      vid: v?.id,
    });
    return done;
  }
  function accept(d, next) {
    trigger = next;
    const job = pending?.id === d.id ? pending : null;
    if (job) pending = null;
    const changed = s.online !== d.online || !s.initialized;
    if (s.debug && !d.debug) s.dialogs.clearDebug();
    s.debug = d.debug === true;
    s.debugAvailable = d.debug_available === true;
    s.online = d.online;
    let redraw = changed;
    if (!d.online && d.broker?.error) {
      s.cards = [];
      s.mid = null;
      s.events = {};
      s.tabs.clear();
      s.dialogs = conversations(s);
      modal.close();
      s.broker = d.broker;
      s.remote = d.agent_status === "READY" && !s.demo;
      s.agentStatus = d.agent_status;
      notice(d.broker.error, true);
      redraw = true;
    }
    if (d.online) {
      s.last = new Date();
      redraw ||= d.agent_status !== s.agentStatus;
      redraw ||= s.version?.version !== d.version.version || s.health?.adapter !== d.health.adapter;
      s.health = d.health;
      s.version = d.version;
      const accountChanged =
        d.broker?.connected &&
        d.broker.selected_account &&
        s.broker?.selected_account !== d.broker.selected_account;
      const switched = s.broker?.session_id !== d.broker?.session_id || accountChanged;
      redraw ||= JSON.stringify(s.broker) !== JSON.stringify(d.broker);
      if (s.broker?.session_id !== d.broker?.session_id) market = null;
      if (market?.id && d.market?.status.id === market.id) {
        market.snapshot = d.market;
        market.status = d.market.status;
        market.error = null;
        if (d.diagnostics?.events) {
          market.events = [...d.diagnostics.events.reverse(), ...market.events].slice(0, 20);
          market.missed ||= d.diagnostics.missed;
          market.cursor = d.diagnostics.cursor;
        }
        if ($("#mdData")) {
          const offsets = all(".md-table,.md-log").map((x) => [x.scrollTop, x.scrollLeft]);
          $("#mdData").innerHTML = marketData();
          all(".md-table,.md-log").forEach((x, i) => {
            if (offsets[i]) {
              x.scrollTop = offsets[i][0];
              x.scrollLeft = offsets[i][1];
            }
          });
        }
      } else if (market && d.market_error) {
        market.error = d.market_error;
        market.status = d.market_status || market.status;
        if (d.market_error === "UNKNOWN_SUBSCRIPTION") {
          market.id = null;
          market.snapshot = null;
          market.status = null;
          market.events = [];
          market.cursor = 0;
        }
        redraw = true;
      }
      s.brokerChanged = switched;
      s.broker = d.broker;
      s.remote = d.agent_status === "READY" && !s.demo;
      s.agentStatus = d.agent_status;
      brokerNames = s.broker?.accounts || {};
      s.settings = { ...d, accounts: s.broker?.connected ? Object.keys(brokerNames) : d.accounts };
      if (switched) {
        s.demo = false;
        s.account = s.broker?.connected ? s.broker.selected_account || "" : s.settings.accounts[0];
        s.filter = s.search = "";
        if (s.broker?.error) notice(s.broker.error, true);
      }
      const missing = s.cards.some((m) => !d.cards.some((x) => x.id === m.id));
      if (missing || switched) {
        s.tabs.clear();
        s.dialogs = conversations(s);
        s.detail = null;
        s.editors.clear();
        s.mid = null;
        s.events = {};
        s.expanded.clear();
        if (
          job?.action !== "broker-account" &&
          job?.action !== "broker-open" &&
          job?.action !== "broker-deposit"
        )
          modal.close();
      }
      redraw ||= JSON.stringify(s.cards) !== JSON.stringify(d.cards);
      s.cards = d.cards;
      if (d.mid) {
        if (d.mid === s.mid && JSON.stringify(s.events[d.mid]) !== JSON.stringify(d.events))
          redraw = true;
        s.events[d.mid] = d.events;
      }
      if ((!s.initialized || switched) && s.cards.length) {
        const first = s.cards.find((x) => x.account_id === s.account) || s.cards[0];
        openCard(s, first);
        if (!s.agent) s.dialogs.restore(first, preferred(first));
        queueMicrotask(() => request());
      }
    }
    s.initialized = true;
    if (redraw && (!job?.writing || d.broker?.connected || s.brokerChanged)) render();
    lock();
    job?.resolve(d.reply);
    if (job?.writing && !d.online) render();
  }
  function render() {
    const c = context(s);
    const { m, t, v, b, a } = c;
    const chat = s.dialogs.current();
    const oldFeed = $("#chat");
    if (oldFeed?.dataset.chat === chat.id && oldFeed.clientHeight) chat.scroll = oldFeed.scrollTop;
    if (!s.lastAgent && $("#content") && s.previousTab) s.previousTab.scroll = $("#content").scrollTop;
    s.lastAgent = s.agent;
    s.previousTab = t;
    const positions = all(".scroll,.tabs").map((el) => [el.id, el.scrollTop, el.scrollLeft]);
    const focused = root.activeElement,
      fieldKey = focused?.dataset.field,
      fieldName = focused?.name,
      start = focused?.selectionStart,
      end = focused?.selectionEnd;
    const openDetails = all("details:not([data-step])").map((el) => el.open);
    const expandedSteps = new Set(all("details[data-step][open]").map((el) => el.dataset.step));
    ui.className = [
      s.agent ? "fullAgent" : "studioView",
      s.detail ? "withDetail" : "",
      s.side || s.agent ? "" : "hiddenSide",
      s.tree ? "showTree" : "",
      s.compact ? "compact" : "",
      s.agent ? "center" : s.mobile,
      s.online ? "" : "offline",
    ].join(" ");
    const status = s.online
      ? dot("RUNNING") + "Подключено"
      : `Нет связи · Устарело ${s.last ? time(s, s.last) : ""} ${btn("refresh", "Повторить", "box")}`;
    const empty = !s.cards.some((x) => x.account_id === s.account);
    ui.innerHTML = `<header class="row">${ib("tree", "menu", s.agent ? "История диалогов" : "Поручения", "small-screen")}<div class="brand" role="img" aria-label="TradeForge">${logo}<b>TradeForge</b></div>
  <div class="layout">${switcher(["Студия", "Агент"], s.agent ? "Агент" : "Студия", "layout")}</div>
  <label class="account">Счёт ${choice("account", "Счёт", accounts(s), s.account)}</label><i></i>
  <span class="agent-indicator">${s.remote ? "TradeForge Agent" : s.demo ? "Демо-агент" : "Агент не подключён"}</span>${s.broker?.connected ? btn("broker", "T‑Invest · " + environment(s.broker), "mode") : btn("mode", "Учебный режим", "mode") + btn("broker", "Не подключено", "brokerStatus")}<div class="connection">${status}</div>${ib("refresh", "refresh", "Обновить")}${ib("theme", theme === "cobalt" ? "sun" : "moon", themeAction(), "theme-toggle")}</header>
  <div class="workspace">
  ${
    s.agent
      ? agentPage(s, chat)
      : `<aside class="nav">${tree(s)}</aside>
  <main>
   <div class="row tabbar"><div class="tabs" id="tabs">${s.broker?.connected ? btn("overview", "Счёт", "tab write") : ""}${btn("md-open", "Рыночные данные", market ? "tab on" : "tab")}${tabs(s)}</div><i></i>${btn("side", icon("panel") + "Открыть чат", "box show-chat")}</div>
   ${
     market
       ? marketPanel()
       : m
         ? `<div class="headline row"><div class="identity"><h1>${esc(m.ticker)}</h1><span>${esc(m.name)}</span>${m.executor === "python" && !m.script ? `<small style="overflow-wrap:anywhere">ID ${esc(m.id)}</small>` : ""}</div><i></i>
   ${a && a.id !== v.id ? tag(a) : ""}${tag(v, true)}${ib("mandate-chat", "chat", "Написать агенту по поручению", "box")}${m.template_id ? "" : ib("more", "more", "Меню поручения", "box")}</div>
   ${v.finished_at ? `<small class="end">${time(s, v.finished_at, true)} · ${esc(reasons[v.finish_reason] || v.finish_reason)}</small>` : ""}
   <div class="strip row">${switcher(["Параметры", "Алгоритм", "Код", "Версии", "Состояние"], t.section, "section")}</div>
   ${t.section === "Параметры" ? `<section class="editor ${c.base ? "dual" : "single"}">${parameters(s, c)}</section>` : `<section id="content" class="scroll">${content(s, c)}</section>`}
   <section class="bottom">${journal(s, c)}</section>`
         : `<section class="empty"><div class="emptyLogo">${logo}</div>
   <h1>${empty ? "Поручений пока нет" : "Откройте поручение"}</h1>
   <p>${s.broker?.connected ? "Создайте лимитную покупку через «+»." : empty ? "Начните с учебного шаблона «Наращивание позиции»." : "Выберите поручение в дереве или создайте новое."}</p>
   ${btn("create", icon("plus") + "Создать поручение", "primary write")}</section>`
   }
  </main>
  <aside class="right conversation"><div id="split" role="separator" aria-label="Ширина чата" aria-orientation="vertical" tabindex="0"></div>${conversation(s, chat)}</aside>`
  }
  </div>
  <footer class="row"><span>${s.agent ? "Агент" : m ? esc(m.ticker) + "　/　v" + v.version + " · " + statuses[v.status] : "TradeForge Studio"}</span><span class="dirty">${!s.agent && b?.dirty ? "Не сохранено" : ""}</span><i></i>${s.online ? "" : "Данные устарели"} <span>${s.version ? "v" + esc(s.version.version) + " · " + esc(s.version.build) : ""}</span></footer>`;
    lock();
    for (const [id, y, x] of positions) {
      const el = id && $("#" + id);
      if (el) {
        el.scrollTop = y;
        el.scrollLeft = x;
      }
    }
    if ($("#chat")) $("#chat").scrollTop = chat.scroll || 0;
    if ($("#content") && t?.scroll != null) $("#content").scrollTop = t.scroll;
    resize();
    all("details:not([data-step])").forEach((el, i) => (el.open = !!openDetails[i]));
    all("details[data-step]").forEach((el) => (el.open = expandedSteps.has(el.dataset.step)));
    const target = fieldKey
      ? all("[data-field]").find((el) => el.dataset.field === fieldKey)
      : fieldName
        ? all("[name]").find((el) => el.name === fieldName)
        : null;
    if (focused?.dataset.act === "theme" && !modal.open)
      $('[data-act="theme"]')?.focus({ preventScroll: true });
    if (target && !modal.open) {
      target.focus({ preventScroll: true });
      if (start != null) target.setSelectionRange(start, end);
    }
  }
  function fail(r, c) {
    if (!r) return true;
    if (r.ok) return false;
    const err = r.data;
    if (c?.b && r.status === 422) c.b.errors = err.details || {};
    if (modal.open)
      ask(".error").textContent = err.details?.line && err.details?.column
        ? err.message
        : [err.message, ...Object.values(err.details || {})].join(" ");
    else notice(err.message, true);
    if (err.code === "STALE_REVISION" && c?.b.dirty) stale(c);
    render();
    return true;
  }
  function stale(c) {
    const fresh = s.cards.find((x) => x.id === c.m.id),
      saved = version(fresh, c.v.id);
    if (!saved) return;
    dialog(
      "Данные изменились",
      `<p>Слева сохранённая версия, справа ваш ввод. Сравните значения перед сохранением.</p>${comparison(fresh, saved, { parameters: values(c.m, c.b) })}
  <div class="row">${btn("reset", "Не сохранять", "box")}${editable(saved) ? btn("keep", "Оставить мой ввод", "primary") : ""}</div>`,
      (act) => {
        if (act === "reset") c.t.buffer = null;
        else c.b.revision = fresh.revision;
        modal.close();
        render();
      },
    );
  }
  async function save(c, check = false) {
    const { m, v, b, t } = c;
    if (!editable(v) || !s.online) return false;
    let revision = b.revision;
    if (b.dirty) {
      const response = await request("save", { revision, parameters: values(m, b) }, m, v);
      if (fail(response, c)) return false;
      revision = response.data.revision;
      t.buffer = null;
    }
    if (check) {
      const response = await request("validate", { revision }, m, v);
      if (fail(response, context(s))) return false;
    }
    render();
    return true;
  }
  function guard(go, c = context(s)) {
    if (!c.b?.dirty) return go();
    dialog(
      "Не сохранено",
      `<p>Сохранить изменения ${esc(c.m.ticker)} · v${c.v.version}?</p><div class="row wrap">${btn("save", "Сохранить", "primary write")}${btn("discard", "Не сохранять", "box")}${btn("dismiss", "Остаться", "box")}</div>`,
      async (act) => {
        if (act === "save" && !(await save(c))) return;
        if (act === "discard") c.t.buffer = null;
        modal.close();
        go();
      },
    );
  }
  function showCard(m, id) {
    openCard(s, m, id);
    const tab = s.tabs.get(m.id);
    tab.marked = null;
    if (id) tab.section = "Параметры";
    s.dialogs.restore(m, version(m, tab.vid));
    render();
    $(".tab.on")?.scrollIntoView({ block: "nearest", inline: "nearest" });
    request();
  }
  async function mutate(action, extra = {}, c = context(s)) {
    const { m, v } = c;
    const r = await request(action, { revision: m.revision, ...extra }, m, v);
    if (r?.data.code === "ACTIVE_MANDATE_CONFLICT") {
      const owner = s.cards.find((x) => x.id === r.data.details?.mandate_id);
      if (owner && active(owner)?.id === r.data.details.version_id) return replace(c, owner);
    }
    if (fail(r, c)) return;
    modal.close();
    const updated = r.data;
    if (m.template_id && action === "start") {
      c.t.log = "Заявки";
      s.compact = false;
    }
    showCard(updated, action === "versions" ? updated.versions.at(-1).id : v.id);
  }
  function runtimeSummary(m, v) {
    const spec = v.runtime_info?.spec || {};
    return `<p>${esc(s.broker?.connected ? environment(s.broker) : "Mock")} · ${esc(accountName(m.account_id))} · ${esc(m.ticker)} · v${v.version}</p>
    <p>${esc(m.description)}</p><p>${m.parameter_schema.map((p) => esc(p.name + " · " + show(p, v.parameters[p.key]))).join("<br>")}</p>
    ${v.runtime_info?.risk?.message ? `<p class="warning">${esc(v.runtime_info.risk.message)}</p>` : ""}
    <p>Подписки и расписание</p><pre>${esc(JSON.stringify([...(spec.subscriptions || []), ...(spec.timers || []), ...(spec.schedules || [])], null, 2))}</pre>
    <p>Алгоритм может многократно покупать и продавать, заменять и отменять заявки, выставлять и отменять брокерские стопы. Ошибка в коде может привести к убытку. Рекомендуется отдельный счёт.</p>
    <p class="warning">Локальный стоп проверяет алгоритм. При остановке TradeForge проверка цены прекращается. Выставленные заявки могут остаться у брокера. Брокерский стоп действует по условиям брокера.</p>`;
  }
  function replace(c, source) {
    const { m, v } = c,
      old = active(source);
    if (!old || old.status !== "RUNNING") return notice("Дождитесь окончания операции");
    dialog(
      "Подтверждение замены",
      `<p>${esc(accountName(m.account_id))} · ${esc(m.ticker)}</p>
  <p>${esc(source.name)} · v${old.version} → ${esc(m.name)} · v${v.version}</p>
  ${m.id === source.id ? "" : "<p class='warning'>Прежнее поручение прекратит работу. Новый алгоритм получит собственное начальное состояние.</p>"}
  ${m.executor === "python" ? runtimeSummary(m, v) + `<p>Прежние подписки и состояние</p><pre>${esc(JSON.stringify([old.runtime_info?.spec?.subscriptions, old.state], null, 2))}</pre><p>Обязательства</p>${ordersView(s, source)}` : ""}
  ${comparison(m, old, v)}<div class="row wrap">${btn("dismiss", "Оставить текущее", "box")}${btn("replace", `Заменить v${old.version} на v${v.version}`, "primary write")}</div>`,
      () => {
        modal.close();
        mutate(
          "replace",
          {
            confirmation: v.runtime_info?.confirmation,
            source_mandate_id: source.id,
            source_version_id: old.id,
            source_revision: source.revision,
          },
          c,
        );
      },
    );
  }
  function form(action, c = context(s), instrument = null) {
    const { m, v } = c,
      copy = action === "copy",
      create = action === "create";
    const x = create
      ? {
          ...s.settings.template,
          account_id: s.account,
          instrument_id: instrument || s.settings.instruments[0],
        }
      : m;
    const label = create ? "Создать поручение" : copy ? "Создать копию" : "Сохранить определение";
    const fields = {
      name: "Название",
      description: "Назначение",
      instruction: "Инструкция",
      algorithm: "Алгоритм",
      script: "Исходный текст",
    };
    dialog(
      label,
      `<form>${
        create
          ? choice(
              "executor",
              "Исполнитель",
              instrument
                ? [["python", "Python-поручение"]]
                : [
                    ["standard", "Учебный пример"],
                    ["python", "Python-поручение"],
                  ],
              instrument ? "python" : "standard",
            )
          : ""
      }<div class="row wrap"><label>Счёт${choice("account_id", "Целевой счёт", accounts(s), x.account_id)}</label>
  <label>Инструмент${choice(
    "instrument_id",
    "Инструмент",
    (s.broker?.connected ? [x.instrument_id] : s.settings.instruments).map((id) => [id, id]),
    x.instrument_id,
  )}</label></div>
  ${
    copy
      ? "<label>Исходная версия" +
        choice(
          "source_version_id",
          "Исходная версия",
          m.versions.map((a) => [a.id, "v" + a.version]),
          v.id,
        ) +
        "</label>"
      : Object.entries(fields)
          .map(
            ([k, name]) =>
              `<label>${name}${k === "name" ? `<input required name="name" value="${esc(x.name)}">` : `<textarea name="${k}" rows="${k === "script" ? 4 : 2}">${esc(x[k])}</textarea>`}</label>`,
          )
          .join("")
  }
  ${!copy ? `<label id="fileBlock" hidden>Код можно добавить позже. Загрузить один файл .py<input type="file" accept=".py"></label>` : ""}
  <div class="row">${btn("dismiss", "Отмена", "box")}<i></i><button class="primary write">${label}</button></div></form>`,
    );
    if (!copy) {
      const update = () => {
        const python = create ? ask("[name=executor]").value === "python" : m.executor === "python";
        ask("#fileBlock").hidden = !python;
        if (create) {
          ask("[name=script]").value = python ? "" : x.script;
          if (python)
            for (const key of ["name", "description", "algorithm", "instruction"])
              ask("[name=" + key + "]").value = "";
        }
      };
      if (create) ask("[name=executor]").onchange = update;
      update();
      ask("#fileBlock input").onchange = async (e) => {
        const file = e.target.files[0];
        if (!file) return;
        if (file.size > 262144 || !file.name.endsWith(".py"))
          return (ask(".error").textContent = "Выберите файл .py до 256 КиБ");
        try {
          ask("[name=script]").value = new TextDecoder("utf-8", { fatal: true }).decode(
            await file.arrayBuffer(),
          );
        } catch {
          ask(".error").textContent = "Используйте кодировку UTF-8";
        }
      };
    }
    ask("form").onsubmit = async (e) => {
      e.preventDefault();
      const body = Object.fromEntries(new FormData(e.target));
      if (body.executor === "python") {
        body.parameters = {};
        if (!body.description.trim()) body.description = body.name;
        body.algorithm = body.algorithm || body.description;
        body.instruction = body.instruction || body.description;
      }
      const r = await request(
        action,
        create ? { ...s.settings.template, ...body } : { ...body, revision: m.revision },
        m,
        v,
      );
      if (fail(r, c)) return;
      modal.close();
      showCard(r.data, action === "edit" ? v.id : r.data.versions[0].id);
    };
  }
  function tools() {
    dialog(
      "Инструменты",
      `<form><label>Идентификатор инструмента<input name="instrument" value="demo-equity-01" required></label>
  <button class="primary write">Получить инструмент</button></form><section></section>`,
    );
    ask("form").onsubmit = async (e) => {
      e.preventDefault();
      ask("section").innerHTML = "";
      ask(".error").textContent = "";
      const r = await request("instrument", { instrument_id: ask("input").value });
      if (fail(r)) return;
      ask("section").innerHTML =
        facts(r.data, {
          instrument_id: "Идентификатор",
          ticker: "Тикер",
          name: "Название",
          currency: "Валюта",
          lot_size: "Лот",
        }) + details(r.data);
    };
  }

  function selectSection(agent) {
    const { m, v } = context(s);
    const chat = s.dialogs.current();
    if (!agent && s.agent) {
      if (chat.mid !== (m?.id || null)) s.dialogs.restore(m, v);
      else if (m && chat.vid !== v.id) s.dialogs.bind(chat, m.id, v.id);
    }
    s.agent = agent;
    remember("section", agent ? "Агент" : "Студия");
    s.detail = null;
    s.tree = false;
    s.mobile = "center";
    render();
  }
  function scrollLatest(chat) {
    if (s.dialogs.current() !== chat) return;
    const feed = $("#chat");
    if (feed) {
      feed.scrollTop = feed.scrollHeight;
      chat.scroll = feed.scrollTop;
    }
  }
  async function chooseInstrument(chat) {
    const live = s.broker?.connected;
    let rows = [];
    dialog(
      "Выбрать бумагу",
      `<input name="ticker" aria-label="Поиск бумаги" placeholder="Тикер или название">
       ${live ? btn("find", "Найти", "primary write") : ""}<section>Загрузка…</section>`,
      async (id, el) => {
        if (id === "find") {
          const query = input.value.trim();
          if (!query) return input.focus();
          const response = await brokerCall("search", { query });
          if (!active() || fail(response)) return;
          rows = response.data;
          show();
          return;
        }
        const share = rows[el.dataset.index];
        if (!active() || !share) return;
        const next = s.dialogs.create();
        next.instrument = { id: share.instrument_id, label: describe(share) };
        next.input = chat.input;
        chat.input = "";
        modal.close();
        render();
        $("[name=message]")?.focus();
      },
    );
    const input = ask("[name=ticker]");
    const active = () => modal.open && input.isConnected && s.dialogs.current() === chat;
    const describe = (item) => [item.ticker, item.name, item.venue].filter(Boolean).join(" · ");
    const show = () => {
      ask("section").innerHTML = rows.map((row, i) =>
        live || describe(row).toLowerCase().includes(input.value.trim().toLowerCase())
          ? btn("select-paper", esc(describe(row)), "box", `data-index="${i}"`) : ""
      ).join("") || "Бумаги не найдены";
    };
    input.focus();
    if (live) {
      ask("section").textContent = "";
      input.onkeydown = (event) => {
        if (event.key === "Enter") ask("[data-act=find]").click();
      };
      return;
    }
    input.oninput = show;
    for (const instrument_id of s.settings.instruments) {
      const response = await request("instrument", { instrument_id });
      if (!active()) return;
      if (response?.ok) rows.push(response.data);
    }
    show();
  }
  function chooseContext() {
    const chat = s.dialogs.current();
    dialog(
      "Контекст диалога",
      `${s.remote ? btn("instrument-context", "Выбрать бумагу", "box") : ""}<input name="lookup" aria-label="Поиск по названию" placeholder="Название или тикер"><section></section>${chat.mid || chat.instrument ? btn("unbind", "Убрать из контекста", "box") : ""}`,
      (id, el) => {
        if (id === "instrument-context") return chooseInstrument(chat);
        if (id === "unbind" && chat.instrument) s.dialogs.create();
        else if (id === "unbind") s.dialogs.bind(chat, null, null);
        else s.dialogs.bind(chat, el.dataset.mid, id);
        modal.close();
        render();
        $("[name=message]")?.focus();
      },
    );
    const input = ask("input");
    input.oninput = () => {
      ask("section").innerHTML =
        accountCards(s, s.account)
          .filter((x) =>
            (x.name + " " + x.ticker).toLowerCase().includes(input.value.toLowerCase().trim()),
          )
          .map(
            (m) =>
              `<p><b>${esc(m.name)}</b> · ${esc(m.ticker)} · ${m.id.slice(0, 8)}</p><div class="row wrap">${m.versions
                .slice()
                .reverse()
                .map((v) => btn(v.id, versionLabel(v), "box", `data-mid="${m.id}"`))
                .join("")}</div>`,
          )
          .join("") || "<p>Подходящих поручений нет</p>";
    };
    input.oninput();
    input.focus();
  }
  async function refreshObject(m) {
    if (pending) await pending.done;
    await request("refresh", {}, m || null, null);
  }
  async function remoteTask(chat, action, body = {}) {
    const current = chat.task;
    const seq = (chat.seq = (chat.seq || 0) + 1);
    const reply = await request(
      action,
      action === "ask"
        ? body
        : {
            task_id: current.task_id,
            ...(action === "agent-reply"
              ? { revision: current.revision, request_id: crypto.randomUUID() }
              : {}),
            ...body,
          },
    );
    if (seq !== chat.seq) return;
    if (!reply?.ok) {
      chat.waiting = false;
      render();
      return notice(reply?.data?.code || "Не удалось получить ответ агента", true);
    }
    const task = (chat.task = reply.data),
      r = task.result;
    const done = ["DONE", "FAILED", "BLOCKED", "CANCELLED"].includes(task.stage);
    const polling = !done && !task.stage.startsWith("WAITING");
    let item = chat.messages.find((x) => x.id === task.task_id);
    if (!item || action === "agent-reply") {
      if (item) item.id = crypto.randomUUID();
      item = { role: "assistant", id: task.task_id, at: Date.now() };
      chat.messages.push(item);
    }
    chat.active = done ? null : task.task_id;
    chat.waiting = polling || task.stage === "WAITING_CONFIRMATION";
    if (done && r.object?.empty) {
      const { m, v } = linked(s, { account: chat.account, mid: r.object.mandate_id, vid: r.object.version_id });
      if (m && v) s.dialogs.bind(chat, m.id, v.id, true);
    }
    item.task = task;
    item.label =
      "TradeForge Agent · " + (taskStages[task.stage] || task.stage) + " · Исправлений " + task.fixes;
    item.text = [
      r.message || r.code,
      ...Object.values(r.questions || {}).filter((q) => !r.message?.includes(q)),
      taskDetails(r),
      r.next_action,
      r.minimum_amount ? "Минимальная сумма · " + r.minimum_amount : "",
    ]
      .filter(Boolean)
      .join("\n");
    render();
    if (s.dialogs.current() === chat) scrollLatest(chat);
    if (polling)
      setTimeout(() => {
        if (chat.seq === seq && chat.active && chat.account === s.account) remoteTask(chat, "agent-get");
      }, 900);
  }
  async function sendMessage(repair = false) {
    const chat = s.dialogs.current(),
      { m, v } = linked(s, chat);
    if ((!s.demo && !s.remote) || !s.online || chat.waiting || !chat.input.trim()) return;
    const msg = {
      id: crypto.randomUUID(),
      dialogId: chat.id,
      at: Date.now(),
      mid: chat.mid,
      vid: chat.vid,
      account: chat.account,
      label: accountName(chat.account) + " · " + (chat.instrument?.label || contextLabel(m, v)),
      revision: m?.revision,
      role: "user",
      text: chat.input.trim(),
    };
    chat.messages.push(msg);
    chat.input = "";
    chat.waiting = true;
    chat.at = msg.at;
    chat.unread = false;
    render();
    scrollLatest(chat);
    $("[name=message]")?.focus();
    if (s.remote) {
      if (chat.active)
        return remoteTask(chat, "agent-reply", {
          action: chat.task.stage === "WAITING_PLAN_APPROVAL" ? "edit" : "answer",
          text: msg.text,
        });
      return remoteTask(chat, "ask", {
        text: msg.text,
        ...(repair ? {repair:true} : {}),
        request_id: msg.id,
        dialog_id: chat.id,
        account_id: chat.account,
        mandate_id: m?.id,
        version_id: v?.id,
        revision: m?.revision,
        instrument_id: m?.instrument_id || chat.instrument?.id,
      });
    }
    await Promise.all([new Promise((done) => setTimeout(done, 650)), refreshObject(m)]);
    const feed = $("#chat");
    const visible = s.dialogs.current() === chat && feed;
    const reading = visible && feed.scrollHeight - feed.scrollTop - feed.clientHeight > 50;
    if (!s.demo) {
      chat.waiting = false;
      render();
      return;
    }
    const answer = demoAnswer(s, msg, m, v);
    chat.messages.push(answer);
    chat.waiting = false;
    chat.at = answer.at;
    chat.unread = !!reading;
    render();
    if (visible && !reading) scrollLatest(chat);
  }
  function editProject(msg) {
    const x = msg.project;
    dialog(
      "Изменить проект",
      `<form><label>Название *<input name="name" required value="${esc(x.name)}"></label>
   <label>Назначение *<textarea required name="description">${esc(x.description)}</textarea></label>
   <label>Инструмент *${choice(
     "instrument",
     "Инструмент",
     s.settings.instruments.map((i) => [i, i]),
     x.instrument_id,
   )}</label>
   ${s.settings.template.parameter_schema.map((p) => `<label>${esc(p.name)}${p.required ? " *" : ""} · ${esc(p.unit)}<small>от ${esc(p.minimum)} до ${esc(p.maximum)}</small>${field(p, x, false)}<small class="error">${esc(x.errors[p.key])}</small></label>`).join("")}
   <button class="primary">Готово</button></form>`,
    );
    ask("form").onsubmit = (e) => {
      e.preventDefault();
      const fields = new FormData(e.target);
      x.name = fields.get("name").trim();
      x.description = fields.get("description").trim();
      x.instrument_id = fields.get("instrument");
      for (const node of e.target.querySelectorAll("[data-field]"))
        x.fields[node.dataset.field] = node.value;
      x.errors = {};
      msg.error = "";
      modal.close();
      render();
    };
  }
  function saved(chat, msg, m, v) {
    msg.saved = { mid: m.id, vid: v.id };
    msg.done = `${m.name} · ${versionLabel(v)}`;
    if (s.dialogs.current() === chat && chat.mid === msg.mid && chat.vid === msg.vid)
      s.dialogs.bind(chat, m.id, v.id);
    else if (chat.mid === msg.mid && chat.vid === msg.vid) {
      chat.mid = m.id;
      chat.vid = v.id;
    }
    chat.at = Date.now();
  }
  async function saveProject(chat, msg) {
    const x = msg.project,
      template = s.settings.template;
    if (msg.done || msg.busy || !s.online || !s.demo) return;
    if (msg.uncertain) {
      msg.busy = true;
      render();
      await refreshObject(null);
      msg.busy = false;
      render();
      if (!s.online) return;
      const matches = accountCards(s, msg.account).filter(
        (m) => !msg.uncertain.has(m.id) && m.name === x.name && m.instrument_id === x.instrument_id,
      );
      if (matches.length) {
        msg.error =
          "В списке появилось одноимённое поручение. Сверьте его с проектом перед созданием новой карточки.";
        return render();
      }
      msg.uncertain = null;
    }
    const parameters = values(template, x);
    x.errors = Object.fromEntries(
      template.parameter_schema
        .filter((p) => p.required && parameters[p.key] == null)
        .map((p) => [p.key, "Обязательное поле"]),
    );
    if (!x.name || !x.description || Object.keys(x.errors).length) return editProject(msg);
    msg.busy = true;
    render();
    const before = new Set(s.cards.map((m) => m.id));
    const body = {
      ...template,
      account_id: msg.account,
      name: x.name,
      description: x.description,
      instrument_id: x.instrument_id,
      parameters,
    };
    const r = await request("create", body, null, null);
    msg.busy = false;
    if (!r) return render();
    if (r.ok) saved(chat, msg, r.data, r.data.versions[0]);
    else if (r.data.code === "UNKNOWN_RESULT") {
      const candidates = s.cards.filter(
        (m) =>
          !before.has(m.id) &&
          m.account_id === msg.account &&
          m.name === x.name &&
          m.instrument_id === x.instrument_id &&
          m.script === body.script &&
          m.versions.length === 1 &&
          template.parameter_schema.every((p) =>
            equal(p, parameters[p.key], m.versions[0].parameters[p.key]),
          ),
      );
      if (candidates.length === 1) saved(chat, msg, candidates[0], candidates[0].versions[0]);
      else {
        msg.error = r.data.message;
        msg.uncertain = before;
      }
    } else {
      msg.error = r.data.message;
      x.errors = r.data.details || {};
      if (r.status === 422 && s.dialogs.current() === chat) editProject(msg);
    }
    render();
    scrollLatest(chat);
  }
  function guardTarget(m, go) {
    const t = s.tabs.get(m.id);
    if (!t?.buffer?.dirty) return go();
    guard(go, { m, t, v: version(m, t.vid), b: t.buffer });
  }
  async function applyProposal(chat, msg, choiceId) {
    if (msg.busy || msg.done || !msg.changes.length || !s.online || !s.demo) return;
    const { m, v: origin } = linked(s, msg);
    if (!m || validateProposal(msg, m)) return render();
    if (s.tabs.get(m.id)?.buffer?.dirty) return guardTarget(m, () => applyProposal(chat, msg, choiceId));
    let target = version(m, msg.target || choiceId);
    if (!target && !choiceId && editable(origin)) target = origin;
    const drafts = m.versions.filter(editable);
    if (!target && !choiceId && drafts.length) {
      dialog(
        "Выберите черновик",
        drafts.map((x) => btn(x.id, versionLabel(x), "box write")).join("") +
          btn("new", "Создать новый", "box write"),
        (id) => {
          modal.close();
          applyProposal(chat, msg, id);
        },
      );
      return;
    }
    if (target && !editable(target)) return notice("Версия уже недоступна для изменения.");
    msg.busy = true;
    msg.error = "";
    msg.issues = {};
    render();
    try {
      let card = m;
      if (!target) {
        const result = await request(
          "versions",
          { revision: m.revision, source_version_id: origin.id },
          m,
          origin,
        );
        if (result?.data.code === "UNKNOWN_RESULT") {
          card = linked(s, msg).m;
          const created = card?.versions.filter(
            (x) => x.parent_version_id === origin.id && !version(m, x.id) && x.status === "DRAFT",
          );
          if (created?.length !== 1) {
            msg.error = result.data.message;
            return;
          }
          target = created[0];
          msg.target = target.id;
          msg.revision = card.revision;
          msg.error = result.data.message + " Создана v" + target.version + ".";
          return;
        }
        if (!result?.ok) {
          msg.error = result?.data.message;
          return;
        }
        card = result.data;
        target = card.versions.at(-1);
        msg.revision = card.revision;
      }
      msg.target = target.id;
      const parameters = {
        ...target.parameters,
        ...Object.fromEntries(msg.changes.map((x) => [x.key, x.next])),
      };
      const result = await request("save", { revision: card.revision, parameters }, card, target);
      const actual = linked(s, msg).m;
      const checked = version(actual, target.id);
      if (
        !result?.ok &&
        !(
          result?.data.code === "UNKNOWN_RESULT" &&
          checked &&
          actual.revision > card.revision &&
          msg.changes.every((x) => checked.parameters[x.key] === x.next)
        )
      ) {
        if (result?.status === 422) msg.issues = result.data.details;
        msg.error = `v${target.version} · ${result?.data.message || "Сохранение не завершено"} ${Object.entries(
          result?.data.details || {},
        )
          .map(([k, x]) => k + ": " + x)
          .join(", ")}`;
        return;
      }
      const updated = result.ok ? result.data : actual;
      saved(chat, msg, updated, version(updated, target.id));
      const running = active(updated);
      msg.done = `Изменения сохранены в v${target.version}. ${msg.done}.${running ? " Версия v" + running.version + " продолжает работать." : ""}`;
      msg.note = "";
      if (
        !s.agent &&
        s.mid === m.id &&
        s.dialogs.current() === chat &&
        context(s).v.id === origin.id &&
        !context(s).b.dirty
      ) {
        openCard(s, updated, target.id);
        context(s).t.section = "Параметры";
      }
    } finally {
      msg.busy = false;
      render();
      scrollLatest(chat);
    }
  }
  function openResult(chat, msg, el) {
    const { m, v } = linked(s, { account: s.account, mid: el.dataset.mid, vid: el.dataset.vid });
    if (!v) return notice("Версия больше недоступна");
    const go = () => {
      s.dialogs.bind(chat, m.id, v.id);
      s.agent = false;
      remember("section", "Студия");
      s.side = true;
      s.detail = null;
      openCard(s, m, v.id);
      const tab = s.tabs.get(m.id);
      tab.section = el.dataset.section || "Параметры";
      tab.marked = msg.changes?.map((x) => x.key);
      render();
      request();
      const field = all("[data-field]").find((el) => el.dataset.field === msg.changes?.[0]?.key);
      field?.focus();
    };
    if (s.tabs.get(m.id)?.vid !== v.id) return guardTarget(m, go);
    go();
  }

  const brokerCall = (op, body = {}) => request("broker-" + op, body);
  async function loadAccount() {
    if (!s.account || !s.broker?.connected) return;
    const r = await brokerCall("account", { account_id: s.account });
    if (!fail(r)) render();
  }
  function brokerPanel() {
    const b = s.broker;
    if (!b?.connected) {
      dialog(
        "Брокер · T‑Invest",
        `<p>Не подключено</p>
        <label class="demo"><input name="sandbox" type="checkbox" checked>Песочница (Sandbox)</label>
        <div class="brokerCard" id="destination"></div>
        <p class="muted">Новый токен открывает отдельный профиль. После перевыпуска или отзыва токена прежняя история может стать недоступна.</p>
        <label>Токен<input name="token" type="password" autocomplete="off" spellcheck="false"></label>
        ${btn("connect", "", "primary write")}`,
        async () => {
          const field = ask("[name=token]");
          if (!field.value.trim()) {
            ask(".error").textContent = "Введите токен";
            return;
          }
          const button = ask("[data-act=connect]");
          const status = ask(".error");
          const sandbox = toggle.checked;
          const active = () => modal.open && field.isConnected;
          const retry = "Нет ответа от Студии. Обновите страницу и проверьте состояние подключения.";
          status.textContent = "";
          button.dataset.busy = "true";
          button.disabled = toggle.disabled = field.disabled = true;
          const label = button.textContent;
          let timer;
          try {
            // Never queue credentials behind a stalled Streamlit refresh.
            if (pending) {
              button.textContent = "Проверяем связь…";
              await Promise.race([
                pending.done,
                new Promise((resolve) => {
                  timer = setTimeout(resolve, 6000);
                }),
              ]);
              clearTimeout(timer);
              if (!active()) return;
              if (pending || !s.online || s.broker?.connected) {
                status.textContent = retry;
                return;
              }
            }
            button.textContent = "Подключаемся…";
            timer = setTimeout(() => {
              if (active()) status.textContent = retry;
            }, 10000);
            const result = brokerCall("connect", { sandbox, token: field.value.trim() });
            field.value = "";
            const r = await result;
            if (!r) {
              if (active()) status.textContent = retry;
              return;
            }
            if (fail(r)) return;
            if (s.broker?.session_id !== r.data.session_id || sandbox !== r.data.sandbox)
              return notice("Подключение изменилось. Проверьте среду.", true);
            brokerPanel();
          } catch {
            if (active()) status.textContent = retry;
          } finally {
            clearTimeout(timer);
            delete button.dataset.busy;
            button.textContent = label;
            toggle.disabled = field.disabled = false;
            lock();
          }
        },
      );
      const toggle = ask("[name=sandbox]");
      toggle.onchange = () => {
        const field = ask("[name=token]");
        ask(".error").textContent = field.value
          ? "Среда изменена. Введите токен для выбранной среды заново."
          : "";
        field.value = "";
        const sandbox = toggle.checked;
        ask("#destination").innerHTML =
          `<strong>${sandbox ? "Песочница · Виртуальные средства" : "Реальный счёт · Операции с реальными средствами"}</strong><code>${esc(b?.endpoints?.[sandbox ? "sandbox" : "production"])}</code>`;
        ask("[data-act=connect]").textContent = sandbox
          ? "Подключить песочницу"
          : "Подключить реальный счёт";
      };
      toggle.onchange();
      return;
    }
    const x = b.snapshots[s.account];
    const list = (name, rows) =>
      rows?.length
        ? `<h3>${name}</h3>${rows.map((o) => `<p>${esc(o.ticker)} · ${orderStates[o.status]} · исполнено ${o.filled_lots} из ${o.lots}</p>`).join("")}`
        : "";
    dialog(
      "Брокер · T‑Invest",
      `<label class="demo"><input name="sandbox" type="checkbox" disabled ${b.sandbox ? "checked" : ""}>Песочница (Sandbox)</label>
      <div class="brokerCard"><strong>${environment(b)} · Подключено</strong><code>${esc(b.address)}</code></div>
      ${
        s.account
          ? `<label>Счёт${choice("brokerAccount", "Выбор счёта", accounts(s), s.account)}</label>
      <label class="demo"><input name="margin" type="checkbox" ${b.margin_enabled ? "checked" : ""}>Маржинальная торговля</label>
      <p>Разрешает покупки в долг и короткие продажи в пределах подтверждённых лимитов брокера. Возможны рост убытков и принудительное закрытие позиций. Услуга у брокера не подключается. Без подтверждения доступны только покрытые сделки.</p>
      ${btn("saveMargin", "Сохранить настройку", "box write")}
      ${balanceView(s, x)}${list("Ранее отправленные", x?.recovered)}${list("Внешние заявки", x?.external)}
      ${btn("reload", "Обновить счёт", "box write")}`
          : s.settings.accounts.length
            ? `<label>Счёт${choice("brokerAccount", "Выбор счёта", accounts(s), s.account)}</label>`
            : "<p>Нет доступных счетов</p>"
      }
      ${b.sandbox ? btn("open", "Создать учебный счёт", "box write") + (s.account ? `<div class="row wrap funding"><label>Сумма, ₽<input name="amount" inputmode="decimal" placeholder="0,00"></label>${btn("deposit", "Пополнить", "primary write")}</div>` : "") : ""}
      ${btn("disconnect", "Отключить", "box danger write")}${btn("dismiss", "Готово", "box")}`,
      async (act) => {
        if (act === "disconnect") return disconnect(false);
        if (act === "open") {
          const r = await brokerCall("open");
          if (fail(r)) return;
          return brokerPanel();
        }
        if (act === "saveMargin") {
          const enabled = ask("[name=margin]").checked;
          if (fail(await brokerCall("margin", { account_id: s.account, enabled }))) return;
          brokerPanel();
          return notice(enabled ? "Настройка сохранена. Доступность проверяется перед каждой сделкой." : "Заём запрещён. Проверьте ранее выставленные заявки и поручения. Позиции и защита не изменены.");
        }
        if (act === "deposit") {
          const amount = normalized(ask("[name=amount]").value);
          if (!/^\d+(\.\d{1,2})?$/.test(amount)) {
            ask(".error").textContent = "Введите сумму в рублях и копейках";
            return;
          }
          if (fail(await brokerCall("deposit", { amount, account_id: s.account }))) return;
          render();
        } else await loadAccount();
        if (modal.open && ask("[data-act=disconnect]") && !ask(".error").textContent) brokerPanel();
      },
    );
    if (ask("[name=brokerAccount]"))
      ask("[name=brokerAccount]").onchange = (e) => chooseAccount(e.target.value, true);
  }
  async function disconnect(keep_orders) {
    const r = await brokerCall("disconnect", { keep_orders });
    if (r?.data.code === "DISCONNECT_WARNING") {
      return dialog(
        "Заявки останутся у брокера",
        `<p>${esc(r.data.message)}</p>
      ${r.data.orders.map((o) => `<p>${esc(accountName(o.account_id))} · ${esc(o.ticker)} · ${orderStates[o.status]} · ${o.lots} лот.</p>`).join("")}
      ${btn("dismiss", "К поручениям", "box")}${btn("keep", "Отключить с сохранением заявок", "danger box write")}`,
        () => disconnect(true),
      );
    }
    if (!fail(r)) brokerPanel();
  }
  async function accountOverview() {
    const account_id = s.account,
      sid = s.broker?.session_id;
    if (!account_id) return brokerPanel();
    const r = await request("account-summary", { account_id });
    if (fail(r) || sid !== s.broker?.session_id || account_id !== s.account) return;
    const d = r.data,
      b = d.balance;
    const list = (items, draw) =>
      items?.length ? items.map(draw).join("") : items ? "Нет данных" : "Недоступно";
    const section = (key, title, html) => `<h3>${title}</h3><div class="brokerCard">${html}
    <small>Сверка · ${time(s, d.checked[key], true)}</small>
    ${d.errors[key] ? `<p class="error">${esc(d.errors[key])}</p>` : ""}</div>`;
    const order = (
      x,
    ) => `<p>${esc(x.ticker || x.instrument_id)} · ${esc(x.stop_type || x.order_type || "")} ${esc(x.side || "")} · ${x.lots} лот. · ${esc(orderStates[x.status] || x.status)}
     ${x.stop_price ? " · активация " + esc(rub(x.stop_price)) : ""} ${x.limit_price ? " · лимит " + esc(rub(x.limit_price)) : ""}
     ${x.stop_type ? " · " + (x.expires_at ? time(s, x.expires_at, true) : "До отмены") : ""}
     <small>${x.mandate_id ? "Поручение " + esc(x.mandate_id.slice(0, 8)) : "Вне поручения"}</small></p>`;
    let filter = null,
      cursor = null;
    const seen = new Set(),
      cursors = new Set();
    const day = (n) => new Date(Date.now() - n * 86400000).toISOString().slice(0, 10);
    dialog(
      "Счёт",
      `<strong>${esc(accountName(account_id))} · ${environment(s.broker)}</strong>
    ${section("balance", "Средства", b ? `Всего ${esc(rub(b.total))} · Доступно ${esc(rub(b.available))} · Заблокировано ${esc(rub(b.reserved))}` : "Недоступно")}
    ${section("portfolio", "Портфель", esc(rub(d.portfolio?.total)))}
    ${section(
      "positions",
      "Позиции",
      list(d.positions, (p) => {
        const h = d.portfolio?.positions.find((x) => x.instrument_id === p.instrument_id);
        return `<p>${esc(h?.ticker || p.instrument_id)} · ${p.total_units} шт. · доступно ${p.available_units} · заблокировано ${p.reserved_units} · средняя ${esc(rub(h?.average_price))}</p>`;
      }),
    )}
    ${section("orders", "Активные заявки", list(d.orders, order))}
    ${section("stops", "Активные стоп-заявки", list(d.stops, order))}
    ${btn("reload", "Обновить счёт", "box write")}
    <h3>История операций</h3>
    <div class="row wrap"><label>С (UTC)<input type="date" name="from" value="${day(7)}"></label><label>По (UTC)<input type="date" name="until" value="${day(0)}"></label></div>
    <label>Инструмент<input name="instrument" placeholder="UID акции или пусто для всех"></label>
    ${choice(
      "operation",
      "Тип операции",
      [
        ["", "Все операции"],
        ["BUY", "Покупки"],
        ["SELL", "Продажи"],
      ],
      "",
    )}
    ${btn("history", "Показать операции", "primary write")}<div id="history"></div><div id="next"></div>`,
      async (act) => {
        if (act === "reload") return accountOverview();
        if (act === "history") {
          const start = ask("[name=from]").value,
            end = ask("[name=until]").value,
            type = ask("[name=operation]").value;
          if (!start || !end || start > end) {
            ask(".error").textContent = "Проверьте период";
            return;
          }
          filter = {
            account_id,
            start: start + "T00:00:00Z",
            end: new Date(Math.min(Date.now(), Date.parse(end + "T00:00:00Z") + 86400000)).toISOString(),
            instrument_id: ask("[name=instrument]").value.trim() || null,
            types: type ? [type] : [],
          };
          cursor = null;
          seen.clear();
          cursors.clear();
          ask("#history").replaceChildren();
        }
        const target = ask("#history");
        const reply = await request("account-operations", { ...filter, cursor });
        if (!target.isConnected || !modal.open || fail(reply)) return;
        ask(".error").textContent = "";
        for (const x of reply.data.items) {
          if (seen.has(x.id)) continue;
          seen.add(x.id);
          if (!target.querySelector("table")) {
            target.innerHTML = `<table aria-label="История операций">
              <thead><tr><th scope="col">Дата и время · ${s.tz === "UTC" ? "UTC" : "МСК"}</th>
              <th scope="col">Операция</th><th scope="col">Наименование</th>
              <th scope="col">Статус</th><th scope="col">Исполнено, шт.</th>
              <th scope="col">Сумма</th></tr></thead><tbody></tbody></table>`;
          }
          const row = target.querySelector("tbody").insertRow();
          const kind = {
            BUY: "Покупка",
            SELL: "Продажа",
            BROKER_FEE: "Комиссия брокера",
            DEPOSIT: "Пополнение",
            WITHDRAWAL: "Вывод",
          }[x.kind];
          const status =
            {
              EXECUTED: "Исполнена",
              PARTIALLY_FILLED: "Частично исполнена",
              CANCELLED: "Отменена",
              IN_PROGRESS: "В процессе",
            }[x.status] || "Статус неизвестен";
          const cell = (value) => {
            const td = row.insertCell();
            td.textContent = value;
            return td;
          };
          const note = (td, value) => {
            const small = document.createElement("small");
            small.textContent = value;
            td.append(small);
          };
          const [date, clock] = time(s, x.at, true).split(", ");
          const stamp = cell(date);
          if (clock) note(stamp, clock);
          cell(kind || "Прочее");
          cell(x.name || "—");
          const state = cell("");
          const badge = document.createElement("span");
          badge.className = "operation-status";
          badge.dataset.status = x.status;
          badge.textContent = status;
          state.append(badge);
          if (x.cancelled_at) note(state, "Отмена · " + time(s, x.cancelled_at, true));
          if (x.cancel_reason) note(state, x.cancel_reason);
          cell(x.quantity == null ? "—" : (x.quantity_done ?? "—") + " из " + x.quantity);
          if (x.payment == null) {
            cell("—");
            continue;
          }
          const unfilled = x.status === "CANCELLED" && x.quantity_done === 0;
          const raw = String(x.payment);
          const parts = (unfilled ? raw.replace(/^-/, "") : raw).split(".");
          parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, " ");
          const amount = parts.join(",");
          const money = cell(amount + " " + x.currency);
          if (unfilled) note(money, "Сумма заявки");
          else if (x.status !== "EXECUTED") note(money, "По данным брокера");
        }
        if (!seen.size) target.textContent = "Операций за период нет";
        cursor = reply.data.cursor;
        ask("#next").innerHTML =
          cursor && !cursors.has(cursor) ? btn("next", "Следующая страница", "box write") : "";
        cursors.add(cursor);
      },
    );
  }
  function limitForm() {
    if (!s.account) return brokerPanel();
    let results = [];
    dialog(
      "Новое поручение",
      `<label>Шаблон${choice(
        "template",
        "Шаблон",
        [
          ["limit_buy", "Лимитная покупка"],
          ["single_order", "Разовая заявка"],
          ["python", "Python-поручение"],
        ],
        "limit_buy",
      )}</label>
      <label>Тикер или название<input name="query" placeholder="Поиск акции"></label>
      ${btn("search", "Найти", "primary write")}<div id="results"></div>`,
      async (act, el) => {
        ask(".error").textContent = "";
        if (act === "search") {
          const r = await brokerCall("search", { query: ask("[name=query]").value.trim() });
          if (fail(r)) return;
          results = r.data;
          ask("#results").innerHTML =
            results
              .map((i, n) =>
                btn(
                  "select",
                  esc([i.ticker, i.name, i.venue].join(" · ")),
                  "box write",
                  `data-n="${n}"`,
                ),
              )
              .join("") || "Акции не найдены";
        } else {
          const instrument_id = results[el.dataset.n].instrument_id;
          const r = await brokerCall("select", { instrument_id, account_id: s.account });
          if (r.ok && modal.open && ask("[name=template]").value === "python")
            return form("create", context(s), instrument_id);
          if (!fail(r) && modal.open)
            limitInputs(r.data, ask("[name=template]").value === "single_order");
        }
      },
    );
  }
  function limitInputs(data, single = false, side = "BUY", orderType = "LIMIT", quantity = "") {
    const { share: i, quote, available, available_units } = data;
    const marketOrder = orderType === "MARKET",
      selling = side === "SELL";
    dialog(
      single ? "Разовая заявка" : "Лимитная покупка",
      `${
        single
          ? `<div class="row wrap">${choice(
              "direction",
              "Направление",
              [
                ["BUY", "Покупка"],
                ["SELL", "Продажа"],
              ],
              side,
            )}${choice(
              "orderType",
              "Тип заявки",
              [
                ["LIMIT", "Лимитная"],
                ["MARKET", "Рыночная"],
              ],
              orderType,
            )}</div>`
          : ""
      }
      ${selling ? `<p>Доступно ${available_units} шт. Могут быть проданы акции, приобретённые вне TradeForge.</p>` : ""}
      <strong>${esc(i.ticker + " · " + i.name)}</strong>
      <div class="brokerCard">${esc(i.venue)} · ${esc(i.currency)} · Лот ${i.lot_size} шт. · Шаг ${esc(rub(i.price_step))}
      <div>Последняя сделка · ${esc(rub(quote.price))} · ${time(s, quote.occurred_at, true)}</div></div>
      <div class="row wrap">${marketOrder ? "<p>Цена исполнения заранее неизвестна</p>" : '<label>Цена за акцию, ₽<input name="price" inputmode="decimal"></label>'}
      <label>Количество лотов<input name="lots" inputmode="numeric"></label></div>
      <div class="brokerCard"><strong id="cost"></strong>Доступно · ${esc(rub(available))}</div>
      ${(selling ? i.can_sell : i.can_buy) && (marketOrder ? i.market_available : i.limit_available) ? btn("draft", "Создать черновик", "primary write") : "Заявка недоступна"}`,
      async () => {
        if (!recalculate()) {
          ask(".error").textContent = "Проверьте цену и целое число лотов";
          return;
        }
        const r = await request("create", {
          template_id: single ? "single_order" : "limit_buy",
          side,
          order_type: orderType,
          name: single ? "Разовая заявка" : "Лимитная покупка",
          description: "Одна заявка",
          account_id: s.account,
          instrument_id: i.instrument_id,
          parameters: {
            ...(marketOrder ? {} : { price: normalized(price.value) }),
            lots: Number(lots.value),
          },
        });
        if (fail(r)) return;
        modal.close();
        showCard(r.data, r.data.versions[0].id);
      },
    );
    const price = ask("[name=price]"),
      lots = ask("[name=lots]");
    function recalculate() {
      ask(".error").textContent = "";
      const value = marketOrder ? String(quote.price) : normalized(price.value),
        output = ask("#cost");
      output.textContent = "Введите цену и число лотов";
      if (
        !/^\d+(\.\d{1,9})?$/.test(value) ||
        !/^[1-9]\d*$/.test(lots.value) ||
        !Number.isSafeInteger(Number(lots.value))
      )
        return false;
      const units = BigInt(lots.value) * BigInt(i.lot_size);
      const [whole, fraction = ""] = value.split(".");
      const total = units * BigInt(whole + fraction.padEnd(9, "0"));
      const cost = String(total).padStart(10, "0");
      output.textContent =
        units + " акций · " + rub(cost.slice(0, -9) + "." + cost.slice(-9)) + " без комиссии";
      return total > 0n;
    }
    lots.value = quantity;
    if (single) {
      const direction = ask("[name=direction]"),
        kind = ask("[name=orderType]");
      direction.onchange = kind.onchange = () =>
        limitInputs(data, true, direction.value, kind.value, direction.value !== side ? "" : lots.value);
    }
    if (price) price.oninput = recalculate;
    lots.oninput = recalculate;
    recalculate();
  }
  function confirmBuy(c) {
    const { m, v } = c;
    dialog(
      m.side === "SELL" ? "Подтверждение продажи" : "Подтверждение покупки",
      `<strong>T‑Invest · ${environment(s.broker)}</strong>
      <p>${esc(accountName(m.account_id))} · ${esc(m.ticker)} · v${v.version}</p>
      ${summaryBuy({ ...v.execution.preview, available: s.broker.snapshots[s.account]?.available ?? v.execution.preview.available })}
      ${v.version > 1 ? "<p>Новая версия создаст отдельную заявку на указанный объём.</p>" : ""}
      ${s.broker.sandbox ? "" : "<p>Будет отправлена заявка на реальные средства.</p>"}
      ${btn("dismiss", "Отказаться", "box")}${btn("buy", m.side === "SELL" ? "Подтвердить продажу" : "Подтвердить покупку", "primary write")}`,
      () => mutate("start", { confirmation: v.execution.confirmation }, c),
    );
  }

  function chooseAccount(id, panel = false) {
    guard(async () => {
      if (s.broker?.connected) {
        if (!id) return;
        const r = await brokerCall("account", { account_id: id, defer_reconciliation: true });
        if (fail(r)) {
          const field = ask("[name=brokerAccount]");
          if (field) field.value = s.account;
          return;
        }
        if (panel && modal.open) brokerPanel();
        render();
        return;
      }
      s.editors.set(s.account, s.mid);
      s.account = id;
      s.tree = false;
      s.detail = null;
      s.chatSearch = "";
      const card =
        s.cards.find((x) => x.account_id === id && x.id === s.editors.get(id)) ||
        s.cards.find((x) => x.account_id === id);
      s.mid = null;
      if (card) openCard(s, card);
      if (!s.agent) s.dialogs.restore(card, context(s).v);
      render();
      request();
    });
  }
  async function debugMode(enable) {
    const field = ask("[name=admin-password]");
    const password = field?.value || "";
    if (field) field.value = "";
    await request(enable ? "admin-login" : "admin-logout", enable ? { password } : {});
    if (enable && !s.debug) {
      ask(".error").textContent = "Не удалось включить отладку. Проверьте пароль и подключение.";
      field?.focus();
      return;
    }
    modal.close();
    render();
  }
  function settings() {
    dialog(
      "Настройки",
      facts(
        {
          adapter: s.broker?.connected ? "T‑Invest" : s.health?.adapter,
          url: s.settings.url,
          version: s.version?.version,
          status: s.online ? "Подключено" : "Нет связи",
          last: s.last ? time(s, s.last, true) : "—",
        },
        {
          adapter: "Адаптер",
          url: "Сервис",
          version: "Версия",
          status: "Соединение",
          last: "Обновлено",
        },
      ) +
        btn("broker", "Брокер", "box") +
        appearance() +
        "<label>Часовой пояс" +
        choice(
          "tz",
          "Часовой пояс",
          [
            ["Europe/Moscow", "МСК"],
            ["UTC", "UTC"],
          ],
          s.tz,
        ) +
        "</label>" +
        '<label class="demo"><input type="checkbox" name="demo" ' +
        (s.demo ? "checked" : "") +
        '>Демо-агент</label><p class="muted">Фиксированные учебные сценарии. Подключение LLM не требуется.</p>' +
        "<p>TradeForge Agent · " +
        esc(s.agentStatus || "Недоступен") +
        "</p><p>Поставщику модели могут передаваться текст чата, код поручения, рыночные данные, позиции и операции выбранного счёта.</p>" +
        btn("agent-check", "Проверить подключение", "box") +
        (s.debugAvailable
          ? "<h3>Отладка агента</h3>" + (s.debug
            ? btn("admin-logout", "Выключить отладку", "box write")
            : '<label>Пароль администратора<input type="password" name="admin-password" autocomplete="current-password"></label>' +
              btn("admin-login", "Включить отладку", "box write"))
          : "") +
        details({ health: s.health, version: s.version }) +
        btn("dismiss", "Готово", "box"),
      (action) => {
        if (action === "admin-login" || action === "admin-logout") return debugMode(action === "admin-login");
        if (action === "agent-check") return request("agent-check");
        return guard(brokerPanel);
      },
    );
    ask("[name=demo]").disabled = !!s.broker?.connected;
    ask(".appearance").onchange = (e) => setTheme(e.target.value);
    ask("[name=demo]").onchange = (e) => {
      s.demo = e.target.checked;
      s.remote = !s.demo && s.agentStatus === "READY";
      render();
    };
    ask("select").onchange = (e) => {
      s.tz = e.target.value;
      render();
    };
  }
  function resize(value = s.width) {
    const max = Math.min(
      innerWidth * 0.48,
      innerWidth - (innerWidth >= 1440 ? innerWidth * 0.19 : innerWidth >= 1200 ? 230 : 0) - 520,
    );
    const width = Math.round(
      Math.max(310, Math.min(max, value || (innerWidth >= 1440 ? innerWidth * 0.31 : 334))),
    );
    ui.style.setProperty("--chat-width", width + "px");
    const bar = $("#split");
    if (bar) {
      bar.setAttribute("aria-valuemin", 310);
      bar.setAttribute("aria-valuemax", Math.max(310, Math.round(max)));
      bar.setAttribute("aria-valuenow", width);
    }
    return width;
  }
  ui.onpointerdown = (e) => {
    if (e.target.id !== "split") return;
    const bar = e.target;
    bar.setPointerCapture(e.pointerId);
    bar.onpointermove = (move) => {
      s.width = resize(innerWidth - move.clientX);
    };
    bar.onlostpointercapture = () => {
      bar.onpointermove = null;
      remember("width", s.width);
    };
  };
  const observer = new ResizeObserver(() => resize());
  observer.observe(ui);
  function closeDetail() {
    const id = s.detail;
    s.detail = null;
    render();
    $(`article[data-id="${id}"] [data-act="detail"]`)?.focus();
  }
  ui.onkeydown = (e) => {
    if (e.target.id === "split" && ["ArrowLeft", "ArrowRight"].includes(e.key)) {
      e.preventDefault();
      s.width = resize(resize() + (e.key === "ArrowLeft" ? 20 : -20));
      remember("width", s.width);
      return;
    }
    if (e.key === "Escape" && s.detail) return closeDetail();

    if (e.target.name === "message" && e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      sendMessage();
      return;
    }
    if (e.key === "Escape" && s.tree) {
      s.tree = false;
      render();
      $('[data-act="tree"]').focus();
    }
  };
  ui.oninput = (e) => {
    const el = e.target;
    if (market && el.name?.startsWith("md")) {
      const key = { mdDepth: "depth", mdQuery: "query", mdShare: "share", mdInterval: "interval" }[
        el.name
      ];
      if (key === "depth") market.depthEdited = true;
      if (key) market[key] = key === "depth" ? el.valueAsNumber : el.value;
      return;
    }
    if (el.name === "message") {
      const chat = s.dialogs.current();
      chat.input = el.value;
      $("[data-act=send]").disabled =
        (!s.demo && !s.remote) || chat.waiting || !el.value.trim() || !s.online;
      return;
    }
    if (el.name === "chatSearch") {
      s.chatSearch = el.value;
      render();
      return;
    }
    if (el.name === "search") {
      s.search = el.value;
      render();
    }
    if (el.dataset.field) {
      const { b, v } = context(s);
      if (!editable(v)) return;
      b.fields[el.dataset.field] = el.value;
      b.dirty = true;
      b.errors = {};
      render();
    }
  };
  ui.onchange = (e) => {
    const el = e.target;
    if (el.name === "account") {
      const id = el.value;
      el.value = s.account;
      chooseAccount(id);
    }
    if (el.name === "filter") {
      s.filter = el.value;
      render();
    }
    if (el.name === "pair") {
      const { t } = context(s);
      t.pair = el.checked ? [...t.pair, el.value].slice(-2) : t.pair.filter((x) => x !== el.value);
      render();
    }
  };
  ui.onclick = (e) => {
    const el = e.target.closest("button");
    if (!el) return;
    const action = el.dataset.act,
      c = context(s),
      { m, t, v, a } = c;
    const id = el.closest("[data-mid]")?.dataset.mid;
    const target = s.cards.find((x) => x.id === id);
    const chat = s.dialogs.current();
    const msg = chat.messages.find((x) => x.id === el.closest("article")?.dataset.id);
    if (action?.startsWith("md-")) return marketAction(action);
    if (["open", "tab", "version", "create", "layout", "expand-agent"].includes(action)) market = null;
    switch (action) {
      case "theme":
        return setTheme(theme === "cobalt" ? "porcelain" : "cobalt");
      case "layout":
        return selectSection(el.textContent === "Агент");
      case "expand-agent":
        return selectSection(true);
      case "context":
        return chooseContext();
      case "thread": {
        const targetChat = s.dialogs.history().find((x) => x.id === el.dataset.id);
        if (targetChat) s.dialogs.select(targetChat);
        s.tree = false;
        s.detail = null;
        render();
        $("[name=message]")?.focus();
        return;
      }
      case "mandate-chat":
        s.dialogs.restore(m, v).inspect = false;
        s.side = true;
        if (small()) s.mobile = "rightPane";
        render();
        $("[name=message]")?.focus();
        return;
      case "new-chat":
        if (!s.agent && m) s.dialogs.create(m.id, v.id);
        else s.dialogs.create();
        s.detail = null;
        s.tree = false;
        s.chatSearch = "";
        render();
        $("[name=message]")?.focus();
        return;
      case "prompt":
      case "example":
      case "suggest":
        chat.input =
          action === "prompt" ? el.textContent : action === "example" ? exampleChange : examples[1];
        render();
        $("[name=message]")?.focus();
        return;
      case "admin-logout":
        return debugMode(false);
      case "debug-view":
      case "chat-view":
        chat.inspect = action === "debug-view";
        render();
        return;
      case "agent-start":
        s.dialogs.bind(chat, el.dataset.mid, el.dataset.vid).input =
          "Запусти выбранную версию поручения";
        return sendMessage();
      case "agent-edit":
        $("[name=message]").focus();
        return notice("Опишите изменения в сообщении");
      case "agent-stop":
        return remoteTask(chat, "agent-cancel");
      case "agent-approve":
        return remoteTask(chat, "agent-reply", { action: "approve" });
      case "agent-confirm":
        return remoteTask(chat, "agent-reply", {
          action: "confirm",
          confirmation: chat.task.result.confirmation,
        });
      case "agent-check":
        return request("agent-check");
      case "send":
        return sendMessage();
      case "latest":
        chat.unread = false;
        render();
        scrollLatest(chat);
        return;
      case "detail":
        s.detail = msg.id;
        render();
        $("[data-act=dismiss-detail]").focus();
        return;
      case "dismiss-detail":
        return closeDetail();
      case "open-result":
        return openResult(chat, msg, el);
      case "discuss":
        if (!target || target.account_id !== chat.account) return notice("Поручение недоступно");
        s.dialogs.bind(chat, id, el.dataset.vid);
        render();
        $("[name=message]")?.focus();
        return;
      case "edit-project":
        return editProject(msg);
      case "save-project":
        return saveProject(chat, msg);
      case "update-state": {
        const source = linked(s, msg).m;
        if (!source) return;
        refreshObject(source).then(() => {
          const fresh = linked(s, msg);
          if (fresh.v && s.online) msg.snapshot = snapshot(s, fresh.m, fresh.v);
          render();
        });
        return;
      }
      case "apply":
      case "reject":
        if (!msg || msg.done || msg.busy) return;
        if (action === "apply") return applyProposal(chat, msg);
        msg.done = "Предложение отклонено";
        break;

      case "refresh":
        return request();
      case "overview":
        return accountOverview();
      case "broker":
        return guard(brokerPanel);
      case "mode":
        return dialog(
          "Учебный режим",
          "<p>Код поручения не исполняется, заявки брокеру не отправляются. Поручения сохраняются в локальной базе. После перезапуска исполнение не возобновляется.</p><p>Сгенерированные алгоритмы могут содержать ошибки. Проверяйте их до запуска. Для автоматизированной торговли рекомендуется отдельный брокерский счёт.</p>",
        );
      case "tools":
        return tools();
      case "settings":
        return settings();
      case "tree":
        s.tree = !s.tree;
        render();
        $(s.tree ? ".nav button" : "header [data-act=tree]")?.focus();
        return;
      case "side":
        if (small()) {
          s.side = true;
          s.mobile = s.mobile === "rightPane" ? "center" : "rightPane";
        } else s.side = !s.side;
        render();
        $(
          (small() ? s.mobile === "rightPane" : s.side) ? ".right [data-act=new-chat]" : ".show-chat",
        )?.focus();
        return;
      case "filter":
        s.filters = !s.filters;
        break;
      case "group": {
        const i = Number(el.dataset.i);
        if (s.closed.has(i)) s.closed.delete(i);
        else s.closed.add(i);
        break;
      }
      case "expand": {
        const mid = el.parentNode.querySelector(".parent").dataset.mid;
        if (s.expanded.has(mid)) s.expanded.delete(mid);
        else s.expanded.add(mid);
        break;
      }
      case "open":
      case "version":
      case "tab": {
        const vid = action === "open" ? preferred(target).id : el.dataset.vid;
        if (id === s.mid && (!vid || vid === v.id)) {
          if (action === "version") t.section = "Параметры";
          s.tree = false;
          break;
        }
        const go = () => {
          const previous = s.tabs.get(id);
          if (id !== s.mid && vid && previous?.vid !== vid && previous?.buffer?.dirty) {
            showCard(target);
            return guard(() => showCard(target, vid));
          }
          showCard(target, vid);
        };
        return action === "tab" && s.account === target.account_id ? go() : guard(go);
      }
      case "close": {
        const close = () => {
          s.tabs.delete(id);
          if (id === s.mid)
            s.mid = [...s.tabs.keys()]
              .reverse()
              .find((x) => s.cards.some((y) => y.id === x && y.account_id === s.account));
          s.dialogs.restore(context(s).m, context(s).v);
          render();
          request();
        };
        if (id !== s.mid && s.tabs.get(id).buffer?.dirty) {
          showCard(target);
          return guard(close);
        }
        return id === s.mid ? guard(close) : close();
      }
      case "section":
        t.section = el.textContent;
        t.scroll = 0;
        s.previousTab = null;
        break;
      case "clipboard":
        return navigator.clipboard.writeText(m.script).then(() => notice("Код скопирован"));
      case "log":
        t.log = el.textContent;
        s.compact = false;
        break;
      case "only":
        t.only = !t.only;
        break;
      case "compact":
        s.compact = !s.compact;
        break;
      case "event":
        return dialog("Событие", details(s.events[m.id].find((x) => x.id === el.dataset.id)));
      case "create":
        return guard(() => (s.broker?.connected ? limitForm() : form("create")));
      case "more":
        return dialog(
          "Меню поручения",
          (!m.locked_at ? btn("edit", "Редактировать определение", "box write") : "") +
            btn("copy", "Создать копию", "box write"),
          (act) => {
            modal.close();
            guard(() => form(act));
          },
        );
      case "new":
        return guard(() => mutate("versions", { source_version_id: v.id }, context(s)));
      case "save":
        return save(c);
      case "repair-code":
        if (!s.remote || !s.online) return notice("Агент недоступен", true);
        if (c.b.dirty || !c.b.errors?.repairable) return;
        s.dialogs.create(m.id, v.id).input = "Исправь код в отдельной копии. Сохрани условия и значения параметров.";
        s.side = true;
        if (small()) s.mobile = "rightPane";
        return sendMessage(true);
      case "validate":
        return save(c, true);
      case "stale":
        return stale(c);
      case "start":
        if (m.template_id) return confirmBuy(c);
        if (m.executor === "python" && !a)
          return dialog(
            "Запуск Python-поручения",
            runtimeSummary(m, v) + btn("yes", "Подтвердить запуск", "primary write"),
            () => mutate("start", { confirmation: v.runtime_info.confirmation }, c),
          );
        return a ? replace(c, m) : mutate("start", {}, c);
      case "reconcile":
        return mutate("reconcile", {}, c);
      case "cancel":
        if (v.status === "INTERRUPTED" && m.executor !== "python")
          return dialog(
            "Отменить заявку?",
            `<p>${esc(m.ticker)} · v${v.version} · Остаток ${v.execution.remaining_lots} лот. Уже купленные акции останутся на счёте.</p>${btn("dismiss", "Назад", "box")}${btn("yes", "Подтвердить отмену", "danger box write")}`,
            () => mutate("cancel", { confirmed: true }, c),
          );
        return dialog(
          "Отменить исполнение?",
          `<p>Будет остановлена версия v${v.version} · ${esc(m.ticker)} · ${esc(m.name)}.</p><div class="row wrap">${btn("dismiss", "Оставить текущее", "box")}${btn("yes", "Подтвердить отмену", "danger box write")}</div>`,
          () => {
            modal.close();
            mutate("cancel", {}, c);
          },
        );
    }
    render();
  };
  root.studio = accept;
  accept(data, setTriggerValue);
  let showNotice = true;
  try {
    showNotice = !sessionStorage.getItem("tradeforge-notice");
    sessionStorage.setItem("tradeforge-notice", "1");
  } catch {
    /* Storage can be disabled by the browser. */
  }
  if (showNotice && !s.broker?.connected) {
    notice(
      "Учебный режим. Код не исполняется, заявки не отправляются. Поручения сохраняются локально",
      true,
    );
  }
  let pulses = 0;
  const timer = setInterval(() => {
    if (!ui.isConnected) {
      clearInterval(timer);
      observer.disconnect();
    } else if (!pending && (market?.id || ++pulses % 3 === 0)) request();
  }, 1000);
}
