"use strict";
const el = id => document.getElementById(id);
const canScan = window.isSecureContext && navigator.bluetooth && navigator.bluetooth.requestDevice;
let key = "", job = null, result = null, tab = "plan", stamp = "", source = "";
const clock = () => new Date().toLocaleTimeString("ru-RU", {hour12: false});
const number = value => String(value).replace(".", ",");
const valueOf = sensor => number(sensor.value) + " " + sensor.unit;
const node = (tag, text = "", cls = "") => {
  const item = document.createElement(tag);
  item.className = cls;
  item.textContent = text;
  return item;
};

function error(message = "") {
  el("error").textContent = message;
  el("error").hidden = !message;
}

async function api(path, body, token, owner) {
  const controller = new AbortController();
  if (owner) owner.controller = controller;
  const timer = setTimeout(() => controller.abort(), 10000);
  try {
    const response = await fetch(path, {
      method: "POST", headers: {"Content-Type": "application/json", Authorization: "Bearer " + token},
      redirect: "error", body: JSON.stringify(body), signal: controller.signal
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Ошибка ноутбука.");
    return data;
  } catch (err) {
    if (err.name !== "Error") throw new Error("Нет ответа ноутбука. Проверь Tailscale и окно «Газика».");
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

function controls() {
  el("scan").hidden = !canScan || !!job;
  el("quick").hidden = el("scan").hidden;
  el("hint").hidden = !!canScan;
  el("stop").hidden = !job || !job.radio;
  el("demo").hidden = !!job;
  el("demo").textContent = result && source === "Демо" ? "Повторить демо" : "Проверить на эмуляторе";
  if (!job) el("frame").hidden = true;
}

el("pair").onsubmit = async event => {
  event.preventDefault();
  const token = el("key").value.trim().toLowerCase();
  const submit = el("pair").querySelector("button");
  submit.disabled = true;
  error();
  try {
    if (!/^[a-f0-9]{16}$/.test(token)) throw new Error("Введи все 16 символов кода с ноутбука.");
    await api("/check", {}, token);
    key = token;
    el("key").value = "";
    el("login").hidden = true;
    el("work").hidden = el("exit").hidden = false;
    controls();
  } catch (err) { error(err.message); }
  finally { submit.disabled = false; }
};

function paper(title, cls = "") {
  const section = node("article", "", "paper " + cls);
  section.append(node("small", title));
  el("detail").append(section);
  return section;
}

function selected() {
  return result.blocks.find(b => b.ecu === el("ecu").value);
}

const modes = [["stored", "Сохранённые"], ["pending", "Ожидающие"]];
const codeList = codes => codes === null ? "Нет ответа" : codes.length ? codes.map(c => c.code + " · " + c.text).join("\n") : "Нет кодов";
const noFrame = "Нет подтверждённого стоп-кадра для сохранённых кодов этого ЭБУ.";

function sensorRows(section, sensors) {
  for (const sensor of sensors) {
    const row = node("div", "", "row");
    row.append(node("span", sensor.name), node("strong", valueOf(sensor)));
    section.append(row);
  }
}

function draw() {
  const block = selected();
  const {stored, pending, sensors, causes, facts, plan, frame} = block;
  const button = el("frame");
  button.hidden = !(tab === "codes" && job && !job.codesOnly && job.radio && stored && stored.length);
  button.disabled = !!(job && job.wantFrame);
  button.textContent = button.disabled ? "Запрошен стоп-кадр…" :
    frame === undefined ? "Прочитать стоп-кадр" : "Повторить чтение стоп-кадра";
  const count = new Set([...(stored || []), ...(pending || [])].map(c => c.code)).size;
  el("meters").replaceChildren();
  for (const [id, title] of [["0C", "об/мин"], ["05", "ОЖ, °C"], ["42", "ЭБУ, В"]]) {
    const sensor = sensors.find(s => s.id === id);
    const box = node("div");
    box.append(node("b", sensor ? number(sensor.value) : "—"), node("span", title));
    el("meters").append(box);
  }
  for (const button of el("tabs").children) {
    button.setAttribute("aria-pressed", String(tab === button.dataset.tab));
    if (button.dataset.tab === "codes") button.textContent = "Ошибки" + (count ? " · " + count : "");
  }
  const missing = modes.filter(([id]) => block[id] === null).map(([, title]) => title.toLowerCase());
  el("warning").hidden = !missing.length;
  el("warning").textContent = "Нет ответа ЭБУ на запрос кодов (" + missing.join(", ") + "). Разбор неполный.";
  el("detail").replaceChildren();
  if (tab === "codes") {
    for (const [id, title] of modes) {
      const section = paper(title.toUpperCase());
      if (!block[id] || !block[id].length) section.append(node("p", codeList(block[id])));
      else for (const entry of block[id]) {
        section.append(node("h3", entry.code, "code"), node("p", entry.text));
      }
      if (id === "stored" && frame !== undefined) {
        const card = paper("СТОП-КАДР" + (frame ? " · " + frame.code : ""), "freeze");
        if (!frame) card.append(node("p", noFrame));
        else {
          card.append(node("p", "В момент записи ошибки" + (frame.partial ? " · Данные неполные" : "")));
          sensorRows(card, frame.sensors);
        }
      }
    }
  } else if (tab === "sensors") {
    const section = paper("ПОСЛЕДНИЙ ОПРОС");
    if (!sensors.length) section.append(node("p", "Нет показаний от этого блока."));
    sensorRows(section, sensors);
  } else {
    if (causes.length) {
      const first = paper("ВЕРОЯТНАЯ ПРИЧИНА");
      first.append(node("h2", causes[0].title));
      for (const why of causes[0].why) first.append(node("p", why));
    } else {
      paper("ВЫВОД").append(node("p", "По этому снимку причину определить нельзя. Сверь коды и параметры с данными профильного сканера."));
    }
    if (plan.length) {
      const next = paper("ЧТО ПРОВЕРИТЬ ПЕРВЫМ", "next");
      next.append(node("h3", plan[0].check), node("p", "Норма — " + plan[0].good),
                  node("p", "Если есть отклонение — " + plan[0].bad));
    }
    if (facts.length) {
      const section = paper("ЧТО ВИДНО ПО ДАННЫМ");
      for (const fact of facts) section.append(node("p", fact));
    }
    if (causes.length > 1) {
      const section = paper("ДРУГИЕ ВЕРСИИ");
      for (const item of causes.slice(1)) section.append(node("p", item.title));
    }
    if (plan.length > 1) {
      const section = paper("ДАЛЬНЕЙШИЕ ПРОВЕРКИ");
      for (const step of plan.slice(1)) {
        section.append(node("h3", step.check), node("p", "Норма — " + step.good),
                       node("p", "При отклонении — " + step.bad));
      }
    }
  }
}

function show(report, demo, codesOnly = false) {
  if (result && !report.blocks.some(block => block.ecu === el("ecu").value)) {
    throw new Error("Выбранный ЭБУ " + el("ecu").value + " перестал отвечать. Показан предыдущий снимок.");
  }
  result = report;
  source = codesOnly ? "ScanX · только ошибки" : (demo ? "Демо" : "ScanX");
  stamp = clock();
  el("mode").textContent = demo ? "Демо · Эмулятор" : "ScanX · Опрос идёт";
  el("mode").classList.toggle("caution", demo);
  el("stamp").textContent = stamp;
  el("start").hidden = true;
  el("result").hidden = false;
  el("meters").hidden = el("tabs").hidden = codesOnly;
  const picker = el("ecu");
  const addresses = report.blocks.map(b => b.ecu);
  if (addresses.join() !== Array.from(picker.options, opt => opt.value).join()) {
    const previous = picker.value;
    picker.replaceChildren(...addresses.map(addr => new Option("ЭБУ " + addr, addr)));
    if (addresses.includes(previous)) picker.value = previous;
    else picker.value = (report.blocks.find(b => b.sensors.some(s => s.id === "0C")) || report.blocks[0]).ecu;
  }
  draw();
}

function stop(message = "") {
  const old = job;
  job = null;
  if (old && old.controller) old.controller.abort();
  if (old && old.radio) old.radio.close();
  el("mode").textContent = result ? "Последний снимок · " + source : "Опрос остановлен";
  el("mode").classList.add("caution");
  el("status").textContent = message || "Обновление остановлено";
  error();
  controls();
}

async function start(demo, codesOnly = false) {
  if (job) return;
  const owner = {codesOnly, wantFrame: false};
  job = owner;
  const progress = text => { if (job === owner) el("status").textContent = text; };
  if (!demo) owner.radio = new ScanX(message => { if (job === owner) stop(message); });
  result = null;
  tab = codesOnly ? "codes" : "plan";
  el("result").hidden = el("meters").hidden = true;
  el("start").hidden = false;
  el("ecu").replaceChildren();
  el("stamp").textContent = "";
  el("mode").classList.toggle("caution", demo);
  el("mode").textContent = demo ? "Эмулятор" : "Подключение";
  error();
  controls();
  try {
    if (demo) {
      progress("Запрашиваю снимок у эмулятора…");
      const report = await api("/demo", {}, key, owner);
      if (job !== owner) return;
      show(report, true);
      progress("Учебные данные · Адаптер не подключён");
      job = null;
      controls();
      return;
    }
    progress("Выбери ScanX в списке Bluetooth");
    await owner.radio.connect(progress);
    while (job === owner) {
      // Кнопка ставит чтение в очередь. В середине обычного цикла ничего не отправляем.
      const withFrame = owner.wantFrame;
      const packet = await owner.radio.scan(cmd =>
        progress((cmd.startsWith("02") ? "Читаю стоп-кадр · " : "Читаю OBD-II · ") + cmd), {codesOnly, withFrame});
      if (job !== owner) return;
      progress("Ноутбук разбирает ответы…");
      const report = await api("/scan", packet, key, owner);
      if (job !== owner) return;
      if (withFrame) owner.wantFrame = false;
      show(report, false, codesOnly);
      if (codesOnly) {
        stop("Сохранённые и ожидающие ошибки опрошены");
        return;
      }
      progress("Получен разбор с ноутбука");
      await new Promise(resolve => setTimeout(resolve, 1200));
    }
  } catch (err) {
    if (job === owner) stop(err.name === "Error" ? err.message : "Не удалось подключиться. Проверь Bluetooth и закрой Car Scanner.");
  }
}

el("tabs").onclick = event => {
  if (event.target.dataset.tab) { tab = event.target.dataset.tab; draw(); }
};
el("ecu").onchange = draw;
el("frame").onclick = () => {
  if (!job || !job.radio || job.codesOnly) return;
  job.wantFrame = true;
  draw();
};
el("demo").onclick = () => start(true);
el("scan").onclick = () => start(false);
el("quick").onclick = () => start(false, true);
el("stop").onclick = () => stop();
el("exit").onclick = () => { stop(); key = ""; location.reload(); };
el("copy").onclick = async () => {
  const b = selected();
  const lines = [source + " · ЭБУ " + b.ecu + " · " + stamp,
    ...modes.map(([id, title]) => title + " — " + codeList(b[id])),
    ...(b.sensors.length ? ["Текущие показания"] : []),
    ...b.sensors.map(s => s.name + " — " + valueOf(s)),
    ...(b.frame === null ? [noFrame] : b.frame ? [
      "Стоп-кадр " + b.frame.code + (b.frame.partial ? " · Неполный" : ""),
      ...b.frame.sensors.map(s => s.name + " — " + valueOf(s))
    ] : []),
    ...b.causes.map(c => "Версия — " + c.title),
    ...b.plan.map(p => p.check + ". Норма — " + p.good + ". При отклонении — " + p.bad)];
  try {
    await navigator.clipboard.writeText(lines.join("\n"));
    el("copy").textContent = "Отчёт скопирован";
    setTimeout(() => { el("copy").textContent = "Скопировать отчёт"; }, 2000);
  } catch { error("Браузер не разрешил копирование. Выдели текст вручную."); }
};
window.addEventListener("pagehide", () => { if (job) stop(); });
document.addEventListener("visibilitychange", () => {
  if (document.hidden && job && job.radio && job.radio.device) stop("Страница ушла в фон. Подключи ScanX заново.");
});
