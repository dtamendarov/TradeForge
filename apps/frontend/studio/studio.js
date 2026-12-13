export default function mount({ parentElement: root, data, setTriggerValue }) {
  if (root.studio) {
    root.studio(data, setTriggerValue);
    return;
  }
  const s = initial(data);
  s.chats = new Map();
  s.agent = false;
  s.demo = false;
  const ui = document.createElement("div");
  ui.id = "studio";
  root.append(ui);
  const $ = (q) => ui.querySelector(q);
  const all = (q) => [...ui.querySelectorAll(q)];
  const modal = document.createElement("dialog");
  root.append(modal);
  const ask = (q) => modal.querySelector(q);
  let trigger = setTriggerValue,
    pending = null,
    noticeTimer;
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
    noticeTimer = setTimeout(() => box.remove(), long ? 7000 : 3600);
    box.onclick = () => box.remove();
  }
  function dialog(name, html, handle = () => {}) {
    modal.innerHTML = `<div class="row heading"><h2>${esc(name)}</h2><i></i>${ib("dismiss", "close", "Закрыть")}</div><div class="dialogBody">${html}<p class="error" role="alert"></p></div>`;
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
  function request(action = "refresh", body = {}, m = context(s).m, v = context(s).v) {
    if (pending) {
      if (action === "refresh") return Promise.resolve();
      if (pending.writing) return Promise.resolve();
      return pending.done.then(() => request(action, body, m, v));
    }
    if (!s.online && action !== "refresh") return Promise.resolve();
    const id = crypto.randomUUID();
    let resolve;
    const done = new Promise((r) => (resolve = r));
    pending = { id, done, resolve, writing: action !== "refresh" };
    lock();
    trigger("request", { action, id, body, mid: m?.id, vid: v?.id });
    return done;
  }
  function accept(d, next) {
    trigger = next;
    const job = pending?.id === d.id ? pending : null;
    if (job) pending = null;
    const changed = s.online !== d.online || !s.initialized;
    s.online = d.online;
    let redraw = changed;
    if (d.online) {
      s.last = new Date();
      redraw ||= s.version?.version !== d.version.version || s.health?.adapter !== d.health.adapter;
      s.health = d.health;
      s.version = d.version;
      const missing = s.cards.some((m) => !d.cards.some((x) => x.id === m.id));
      if (missing) {
        s.tabs.clear();
        s.chats.clear();
        s.mid = null;
        s.events = {};
        s.expanded.clear();
        modal.close();
        notice("Данные очищены после перезапуска Backend.", true);
      }
      redraw ||= JSON.stringify(s.cards) !== JSON.stringify(d.cards);
      s.cards = d.cards;
      if (d.mid) {
        if (d.mid === s.mid && JSON.stringify(s.events[d.mid]) !== JSON.stringify(d.events))
          redraw = true;
        s.events[d.mid] = d.events;
      }
      if (!s.initialized && s.cards.length) {
        const first = s.cards.find((x) => x.account_id === s.account) || s.cards[0];
        openCard(s, first);
        queueMicrotask(() => request());
      }
    }
    s.initialized = true;
    if (redraw && !job?.writing) render();
    lock();
    job?.resolve(d.reply);
    if (job?.writing && !d.online) render();
  }
  function render() {
    const c = context(s);
    const { m, t, v, b, a } = c;
    const positions = all(".scroll,.tabs").map((el) => [el.id, el.scrollTop, el.scrollLeft]);
    const focused = root.activeElement,
      fieldKey = focused?.dataset.field,
      fieldName = focused?.name,
      start = focused?.selectionStart,
      end = focused?.selectionEnd;
    const openDetails = all("details").map((el) => el.open);
    ui.className = [
      s.agent ? "agent" : "",
      s.side ? "" : "hiddenSide",
      s.tree ? "showTree" : "",
      s.compact ? "compact" : "",
      s.mobile,
      s.online ? "" : "offline",
    ].join(" ");
    const status = s.online
      ? dot("RUNNING") + "Подключено"
      : `Нет связи · Устарело ${s.last ? time(s, s.last) : ""} ${btn("refresh", "Повторить", "box")}`;
    const empty = !s.cards.some((x) => x.account_id === s.account);
    ui.innerHTML = `<header class="row">${ib("tree", "menu", "Поручения", "small-screen")}<div class="brand">${logo}<b>TradeForge</b></div>
  <div class="layout">${switcher(["Студия", "С агентом"], s.agent ? "С агентом" : "Студия", "layout")}</div>
  <label class="account">Счёт ${choice("account", "Счёт", accounts(s), s.account)}</label><i></i>
  ${btn("mode", "Учебный режим", "mode")}<div class="connection">${status}</div>${ib("refresh", "refresh", "Обновить")}</header>
  <div class="workspace">
  <aside class="nav">${tree(s)}</aside>
  <main>
   <div class="row tabbar"><div class="tabs" id="tabs">${tabs(s)}</div><i></i>${ib("side", "panel", s.side && !small() ? "Свернуть панель" : "Показать панель")}</div>
   ${
     m
       ? `<div class="headline row"><div class="identity"><h1>${esc(m.ticker)}</h1><span>${esc(m.name)}</span></div><i></i>
   ${a && a.id !== v.id ? tag(a) : ""}${tag(v, true)}${ib("more", "more", "Меню поручения", "box")}</div>
   ${v.finished_at ? `<small class="end">${time(s, v.finished_at, true)} · ${esc(reasons[v.finish_reason])}</small>` : ""}
   <div class="strip row">${switcher([...(s.agent ? ["Параметры"] : []), "Алгоритм", "Код", "Версии", "Состояние"], !s.agent && t.section === "Параметры" ? "Алгоритм" : t.section, "section")}</div>
   ${s.agent && t.section === "Параметры" ? `<section class="editor ${c.base ? "dual" : "single"}">${parameters(s, c, true)}</section>` : `<section id="content" class="scroll">${content(s, c)}</section>`}
   <section class="bottom">${journal(s, c)}</section>`
       : `<section class="empty"><div class="emptyLogo">${logo}</div>
   <h1>${empty ? "Поручений пока нет" : "Откройте поручение"}</h1>
   <p>${empty ? "Начните с учебного шаблона «Наращивание позиции»." : "Выберите поручение в дереве или создайте новое."}</p>
   ${btn("create", icon("plus") + "Создать поручение", "primary write")}</section>`
   }
  </main>
  <aside class="right">${
    s.agent
      ? conversation(s, c)
      : `<div class="row heading">${ib("side", "back", "Назад", "mobile-only")}<h2>Параметры</h2><i></i>${ib("side", "panel", "Свернуть", "desktop")}</div>
  ${m ? `<div class="context row">${esc(m.ticker)} ${tag(v, true)}</div>${parameters(s, c)}` : '<p class="pad muted">Здесь появятся параметры выбранной версии.</p>'}`
  }</aside>
  </div>
  <footer class="row"><span>${m ? esc(m.ticker) + "　/　v" + v.version + " · " + statuses[v.status] : "TradeForge Studio"}</span><span class="dirty">${b?.dirty ? "Не сохранено" : ""}</span><i></i>${s.online ? "" : "Данные устарели"} <span>${s.version ? "v" + esc(s.version.version) + " · " + esc(s.version.build) : ""}</span></footer>`;
    lock();
    for (const [id, y, x] of positions) {
      const el = id && $("#" + id);
      if (el) {
        el.scrollTop = y;
        el.scrollLeft = x;
      }
    }
    all("details").forEach((el, i) => (el.open = !!openDetails[i]));
    const target = fieldKey
      ? all("[data-field]").find((el) => el.dataset.field === fieldKey)
      : fieldName
        ? all("[name]").find((el) => el.name === fieldName)
        : null;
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
      ask(".error").textContent = err.message + " " + Object.values(err.details || {}).join(" ");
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
  function guard(go) {
    const c = context(s);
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
    if (s.agent && (!tab.sectionChosen || id)) tab.section = "Параметры";
    render();
    $(".tab.on")?.scrollIntoView({ block: "nearest", inline: "nearest" });
    request();
  }
  async function mutate(action, extra = {}, c = context(s)) {
    const { m, v } = c;
    const r = await request(action, { revision: m.revision, ...extra }, m, v);
    if (r?.data.code === "ACTIVE_MANDATE_CONFLICT") {
      const owner = s.cards.find((x) => x.id === r.data.details.mandate_id);
      if (owner && active(owner)?.id === r.data.details.version_id) return replace(c, owner);
    }
    if (fail(r, c)) return;
    modal.close();
    const updated = r.data;
    showCard(updated, action === "versions" ? updated.versions.at(-1).id : v.id);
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
  ${comparison(m, old, v)}<div class="row wrap">${btn("dismiss", "Оставить текущее", "box")}${btn("replace", `Заменить v${old.version} на v${v.version}`, "primary write")}</div>`,
      () => {
        modal.close();
        mutate(
          "replace",
          { source_mandate_id: source.id, source_version_id: old.id, source_revision: source.revision },
          c,
        );
      },
    );
  }
  function form(action, c = context(s)) {
    const { m, v } = c,
      copy = action === "copy",
      create = action === "create";
    const x = create
      ? { ...s.settings.template, account_id: s.account, instrument_id: s.settings.instruments[0] }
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
      `<form><div class="row wrap"><label>Счёт${choice("account_id", "Целевой счёт", accounts(s), x.account_id)}</label>
  <label>Инструмент${choice(
    "instrument_id",
    "Инструмент",
    s.settings.instruments.map((id) => [id, id]),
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
  <div class="row">${btn("dismiss", "Отмена", "box")}<i></i><button class="primary write">${label}</button></div></form>`,
    );
    ask("form").onsubmit = async (e) => {
      e.preventDefault();
      const body = Object.fromEntries(new FormData(e.target));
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
  function sendMessage(c) {
    const { m, v } = c,
      chat = chatFor(s, m.id);
    if (!s.demo || chat.waiting || !chat.input.trim()) return;
    const msg = {
      id: crypto.randomUUID(),
      at: Date.now(),
      mid: m.id,
      account: m.account_id,
      vid: v.id,
      number: v.version,
      revision: m.revision,
      role: "user",
      text: chat.input.trim(),
    };
    chat.messages.push(msg);
    chat.input = "";
    chat.waiting = true;
    render();
    $("[name=message]")?.focus();
    if ($("#chat")) $("#chat").scrollTop = $("#chat").scrollHeight;
    setTimeout(() => {
      const answer = demoAnswer(msg, m, v);
      chat.messages.push(answer);
      chat.waiting = false;
      if (s.mid === msg.mid && s.agent) {
        render();
        if ($("#chat")) $("#chat").scrollTop = $("#chat").scrollHeight;
      }
    }, 650);
  }
  async function applyProposal(msg, choiceId) {
    const c = context(s),
      { m, t, b } = c;
    if (!m || !s.demo || !s.online || msg.applying || msg.done || !msg.changes.length) return;
    const invalid = validateProposal(msg, m);
    if (invalid) {
      notice(invalid);
      render();
      return;
    }
    if (b.dirty) return guard(() => applyProposal(msg, choiceId));
    const origin = version(m, msg.vid);
    let target = version(m, msg.target || choiceId);
    if (!target && !choiceId && editable(origin)) target = origin;
    const drafts = m.versions.filter(editable);
    if (!target && !choiceId && drafts.length) {
      dialog(
        "Выберите черновик",
        drafts
          .map((x) => btn(x.id, "v" + x.version + " · " + statuses[x.status], "box write"))
          .join("") + btn("new", "Создать новый", "box write"),
        (id) => {
          modal.close();
          applyProposal(msg, id);
        },
      );
      return;
    }
    if (target && !editable(target)) return notice("Версия уже недоступна для изменения.");
    msg.applying = true;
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
        if (fail(result, c)) return;
        card = result.data;
        target = card.versions.at(-1);
        msg.revision = card.revision;
      }
      msg.target = target.id;
      if (s.mid === m.id && t.vid === c.v.id && !t.buffer?.dirty) {
        openCard(s, card, target.id);
        t.section = "Параметры";
        t.lastField = msg.changes[0].key;
      }
      const parameters = {
        ...target.parameters,
        ...Object.fromEntries(msg.changes.map((x) => [x.key, x.next])),
      };
      const result = await request("save", { revision: card.revision, parameters }, card, target);
      if (fail(result, context(s))) return;
      const running = active(result.data);
      msg.done =
        "Изменения сохранены в v" +
        target.version +
        "." +
        (running ? " Версия v" + running.version + " продолжает работать." : "");
      msg.note = "";
      if (s.mid === m.id && t.vid === target.id && !t.buffer?.dirty) {
        t.buffer = null;
        s.mobile = "center";
        notice(msg.done);
      }
    } finally {
      msg.applying = false;
      render();
    }
  }

  function settings() {
    dialog(
      "Настройки",
      facts(
        {
          adapter: s.health?.adapter,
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
        '>Демо-агент</label><p class="muted">Фиксированный учебный ответ. Подключение LLM не требуется.</p>' +
        details({ health: s.health, version: s.version }) +
        btn("dismiss", "Готово", "box"),
    );
    ask("[name=demo]").onchange = (e) => {
      s.demo = e.target.checked;
      render();
    };
    ask("select").onchange = (e) => {
      s.tz = e.target.value;
      render();
    };
  }
  ui.onfocusin = (e) => {
    if (e.target.dataset.field) context(s).t.lastField = e.target.dataset.field;
  };
  ui.onkeydown = (e) => {
    if (e.target.name === "message" && e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      sendMessage(context(s));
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
    if (el.name === "message") {
      chatFor(s, s.mid).input = el.value;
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
      guard(() => {
        s.account = id;
        s.mid = null;
        s.tree = false;
        const m =
          s.cards.find((x) => x.account_id === id && s.tabs.has(x.id)) ||
          s.cards.find((x) => x.account_id === id);
        if (m) showCard(m);
        else render();
      });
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
    switch (action) {
      case "layout": {
        s.agent = el.textContent === "С агентом";
        s.side = true;
        s.mobile = "center";
        if (t && s.agent && (t.lastField || !t.sectionChosen)) t.section = "Параметры";
        render();
        if (t?.lastField)
          all("[data-field]")
            .find((el) => el.dataset.field === t.lastField)
            ?.focus();
        return;
      }
      case "example":
        chatFor(s, m.id).input = el.textContent;
        render();
        $("[name=message]").focus();
        return;
      case "send":
        return sendMessage(c);
      case "chat-copy":
        return guard(() => form("copy"));
      case "apply":
      case "reject": {
        const msg = chatFor(s, m.id).messages.find((x) => x.id === el.closest("article").dataset.id);
        if (!msg || msg.done || msg.applying) return;
        if (action === "apply") return applyProposal(msg);
        msg.done = "Предложение отклонено";
        break;
      }
      case "refresh":
        return request();
      case "mode":
        return dialog(
          "Учебный режим",
          "<p>Код поручения не исполняется, заявки брокеру не отправляются. Данные в памяти очищаются при перезапуске Backend.</p><p>Сгенерированные алгоритмы могут содержать ошибки. Проверяйте их до запуска. Для автоматизированной торговли рекомендуется отдельный брокерский счёт.</p>",
        );
      case "tools":
        return tools();
      case "settings":
        return settings();
      case "tree":
        s.tree = !s.tree;
        break;
      case "side":
        if (small()) s.mobile = s.mobile === "rightPane" ? "center" : "rightPane";
        else s.side = !s.side;
        break;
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
          if (action === "version" && s.agent) t.section = "Параметры";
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
        t.lastField = null;
        t.sectionChosen = true;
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
        return guard(() => form("create"));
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
      case "validate":
        return save(c, true);
      case "stale":
        return stale(c);
      case "start":
        return a ? replace(c, m) : mutate("start", {}, c);
      case "cancel":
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
  if (!sessionStorage.getItem("tradeforge-notice")) {
    notice(
      "Учебный режим. Код не исполняется, заявки не отправляются. Данные хранятся до перезапуска Backend",
      true,
    );
    sessionStorage.setItem("tradeforge-notice", "1");
  }
  const timer = setInterval(() => {
    if (!ui.isConnected) clearInterval(timer);
    else if (!pending) request();
  }, 3000);
}
