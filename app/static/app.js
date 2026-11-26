"use strict";

const $ = (id) => document.getElementById(id);
const modeNames = { manual: "Ручной", schedule: "По расписанию", away: "Отъезд", temporary: "Временный" };
const days = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"];
const shortDays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const scheduleTimePattern = "(?:[01][0-9]|2[0-3]):?[0-5][0-9]";
const legacyControls = "Управление нагревом через панель недоступно для этой прошивки.";
const legacySchedule = "На этой прошивке расписание недоступно через локальную сеть.";
const temperatureFormat = new Intl.NumberFormat("ru", { maximumFractionDigits: 1 });
const consumptionFormat = new Intl.NumberFormat("ru", { maximumFractionDigits: 4 });
const rubleFormat = new Intl.NumberFormat("ru", { style: "currency", currency: "RUB" });
const timeFormat = new Intl.DateTimeFormat("ru", { hour: "2-digit", minute: "2-digit" });
const dateTimeFormat = new Intl.DateTimeFormat("ru", {
  day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
});

let devices = [];
let selectedId = null;
let view = "overview";
let serverOnline = false;
let mqttOnly = false;
let mqttSetupAvailable = false;
let mqttSetupBusy = false;
let listVersion = 0;
let overviewBusy = false;
let pairingPinRequest = null;
let settingsDirty = false;
let initialSettings;
let historyVersion = 0;
let historyData = [];
let consumptionVersion = 0;
let ratedPowerDirty = false;
let ratedPowerSaving = false;
let monthlyVersion = 0;
let tariffDirty = false;
let tariffSaving = false;
let eventVersion = 0;
let eventCursor = null;
let eventsLoading = false;
let eventsExpanded = false;
let scheduleVersion = 0;
let scheduleData = null;
let selectedDay = 0;
let scheduleLoading = false;
let scheduleSaving = false;
let discoveryBusy = false;
let discoverySnapshot = "";
let addExpectedSerial = null;
const scheduleDrafts = new Map();
const pendingPower = new Map();
const compactLayout = window.matchMedia("(max-width: 640px), (max-width: 920px) and (max-height: 500px) and (pointer: coarse)");

const selectedDevice = () => devices.find((device) => device.id === selectedId);
const devicePath = (id) => "/api/devices/" + id;
const temperature = (number) => Number.isFinite(number) ? temperatureFormat.format(number) + " °C" : "—";
const sensor = (state) => Number.isFinite(state?.floor_c) || !Number.isFinite(state?.air_c) ? "floor_c" : "air_c";

function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

function message(id, text = "", kind = "") {
  const element = $(id);
  setText(element, text);
  element.hidden = !text;
  element.dataset.kind = kind;
}

function readParameter(device, key, fallback = null) {
  const raw = device?.parameters?.par?.find((row) => Array.isArray(row) && Number(row[0]) === key)?.[2];
  if (raw == null || raw === "") return fallback;
  const value = Number(raw);
  return Number.isInteger(value) ? value : fallback;
}

function readPowerOff(device) {
  const powerOff = device?.state?.power_off;
  if (typeof powerOff === "boolean") return powerOff;
  const parameter = readParameter(device, 125);
  return parameter === 0 ? false : parameter === 1 ? true : null;
}

function bounds(device) {
  const air = [1, 2].includes(readParameter(device, 3));
  return {
    min: readParameter(device, air ? 34 : 27, 5),
    max: readParameter(device, air ? 33 : 26, air ? 35 : 45),
  };
}

function isOnline(device) {
  if (device?.diagnostics?.link) return device.diagnostics.link.status === "online";
  return Boolean(device?.last_seen && !device.last_error);
}

function hasLiveData(device) {
  const link = device?.diagnostics?.link?.status;
  return serverOnline && (isOnline(device) || ["legacy", "diagnostics_only"].includes(link) || device?.mqtt?.active);
}

function isLocked(device) {
  return !device?.mqtt?.only && Boolean(device?.state?.local_lock || readParameter(device, 114) === 1);
}

function canWriteHttp(device) {
  return serverOnline && device?.capabilities?.local_control !== false && isOnline(device) && !isLocked(device);
}

function canWrite(device) {
  return (serverOnline && device?.mqtt?.control && !isLocked(device)) || canWriteHttp(device);
}

function humanError(error) {
  const detail = error.message;
  if (detail.includes("firmware does not provide local heating control")) return legacyControls;
  if (detail.includes("firmware does not provide local clock access")) return "Эта прошивка не поддерживает настройку часов через локальный API.";
  if (detail.includes("requires the thermostat HTTP interface")) return "Для этого действия нужен HTTP-интерфейс терморегулятора.";
  if (detail.includes("does not provide MQTT control")) return "Управление по MQTT доступно с прошивки 2.5.";
  if (detail.includes("uses telemetry-only MQTT topics")) return "Для этого формата MQTT подтверждено только чтение показаний.";
  if (detail.includes("waiting for current MQTT telemetry")) return "Панель ждёт свежие показания по MQTT.";
  if (detail.includes("MQTT broker is disconnected")) return "Панель потеряла связь с MQTT-брокером.";
  if (detail.includes("MQTT host must be")) return "Введите имя хоста или IPv4-адрес брокера.";
  if (detail.includes("MQTT port must be")) return "Укажите порт от 1 до 65535.";
  if (detail.includes("set the thermostat MQTT host")) return "Укажите адрес брокера в «Настройках MQTT».";
  if (detail.includes("requires a managed broker")) return "Автоматическая настройка доступна с брокером панели в Docker Compose.";
  if (detail.includes("does not expose MQTT configuration")) return "На этой прошивке панель не нашла форму настройки MQTT.";
  if (detail.includes("could not prepare the thermostat MQTT account")) return "Брокер не подтвердил создание учётной записи устройства.";
  if (detail.includes("did not confirm the saved MQTT configuration")) return "Терморегулятор не подтвердил сохранение настроек MQTT. Можно повторить в «Диагностике».";
  if (detail.includes("rejected MQTT configuration")) return "Терморегулятор отклонил настройки MQTT.";
  if (detail.includes("could not send all MQTT commands")) return "Удалось отправить не все команды MQTT. Проверьте текущие показания.";
  if (detail.includes("device serial is required in MQTT-only mode")) return "Введите серийный номер терморегулятора.";
  if (detail.includes("local control is blocked")) return "На терморегуляторе включена блокировка. Для управления установите bLc = oFF.";
  if (detail.includes("already registered")) return "Устройство с таким IP или серийным номером уже добавлено.";
  if (detail.includes("discovered device moved")) return "Адрес устройства изменился. Откройте поиск по сети ещё раз.";
  if (detail.includes("cloud name must be")) return "Введите домен или IP облачного сервера без схемы, порта и пути.";
  if (detail.includes("did not accept Cloud name")) return "Терморегулятор отклонил Cloud name.";
  if (detail.includes("unrecognized Cloud name response")) return "Терморегулятор вернул неизвестный ответ на изменение Cloud name.";
  if (detail.includes("name must contain")) return "Введите название от 1 до 80 символов.";
  if (detail.includes("local IPv4 address")) return "Введите локальный IPv4-адрес терморегулятора.";
  if (detail.includes("device connection failed")) {
    if (detail.includes("Connection reset by peer")) return "Терморегулятор сбросил HTTP-соединение.";
    return detail.includes("timed out")
      ? "Истекло время ожидания ответа локального API терморегулятора."
      : "Не удалось связаться с локальным API терморегулятора.";
  }
  if (detail.includes("serial does not match")) return "По этому IP отвечает другой терморегулятор. Проверьте адрес устройства.";
  if (detail.includes("response has no serial number")) return "Терморегулятор вернул неполный ответ. Обновите его данные и попробуйте ещё раз.";
  if (detail.includes("did not confirm the requested settings")) return "Терморегулятор не подтвердил изменение настроек. Проверьте текущее состояние в панели.";
  if (detail.includes("did not confirm the requested schedule")) return "Терморегулятор не подтвердил сохранение расписания. Обновите неделю и проверьте периоды.";
  if (detail.includes("device rejected the local clock write")) return "Терморегулятор отклонил запись времени через локальный API.";
  if (detail.includes("rated power must be")) return "Введите мощность кабеля целым числом от 1 до 25 000 Вт.";
  if (detail.includes("tariff must be")) return "Введите неотрицательный тариф, до шести цифр перед запятой и четырёх после.";
  if (detail.includes("month must not be in the future")) return "Выберите текущий или прошедший месяц.";
  if (detail.includes("month must be formatted")) return "Выберите месяц в календаре.";
  if (detail.includes("did not confirm clock synchronization")) return "Терморегулятор не подтвердил новое время. Сверьте часы ещё раз.";
  if (detail.includes("device kept its old clock")) return "Терморегулятор вернул прежнее время после записи. Его часы не синхронизировались.";
  if (detail.includes("could not be read after synchronization")) return "Терморегулятор не вернул показание часов после записи. Синхронизацию подтвердить не удалось.";
  if (detail.includes("does not return a clock reading")) return "Прошивка не вернула показание часов. Синхронизацию нельзя проверить.";
  return detail;
}

async function api(path, method = "GET", body) {
  const options = { method, cache: "no-store" };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error("Нет связи с локальным сервером.");
  }
  const data = await response.json().catch(() => null);
  if (!response.ok || data === null) {
    throw new Error(data?.error || "Сервер вернул ошибку (HTTP " + response.status + ").");
  }
  return data;
}

function setDisclosure(id, expanded) {
  $(id).setAttribute("aria-expanded", String(expanded));
}

function closeDevicePicker() {
  if (!compactLayout.matches) return;
  setDisclosure("device-picker-toggle", false);
  $("device-picker-toggle").focus({ preventScroll: true });
  window.scrollTo(0, 0);
}

function renderDevices() {
  const list = $("devices");
  const elements = new Map(Array.from(list.children, (element) => [Number(element.dataset.id), element]));
  $("device-count").hidden = devices.length === 0;
  setText($("device-count"), String(devices.length));
  for (const device of devices) {
    let button = elements.get(device.id);
    if (!button) {
      button = document.createElement("button");
      button.type = "button";
      button.className = "device";
      button.dataset.id = device.id;
      for (const name of ["device-name", "device-host mono", "device-temp"]) {
        const span = document.createElement("span");
        span.className = name;
        button.append(span);
      }
      button.addEventListener("click", () => {
        if (scheduleSaving) return;
        selectDevice(device.id);
        closeDevicePicker();
      });
      list.append(button);
    }
    const live = Boolean(hasLiveData(device));
    const value = device.state?.[sensor(device.state)];
    button.dataset.online = live;
    button.dataset.powered = live && readPowerOff(device) === false && Number.isFinite(value);
    if (device.id === selectedId) button.setAttribute("aria-current", "true");
    else button.removeAttribute("aria-current");
    setText(button.children[0], device.name);
    setText(button.children[1], device.host + (device.firmware ? " · F" + device.firmware : ""));
    setText(button.children[2], live ? temperature(value) : "Офлайн");
    elements.delete(device.id);
  }
  for (const element of elements.values()) element.remove();

  const current = selectedDevice();
  const live = hasLiveData(current);
  const value = current?.state?.[sensor(current.state)];
  const reading = $("picker-temperature");
  setText($("picker-device-name"), current?.name || "Выбрать устройство");
  reading.hidden = !current;
  reading.dataset.online = Boolean(live);
  reading.dataset.powered = Boolean(live && readPowerOff(current) === false && Number.isFinite(value));
  setText(reading, live ? temperature(value) : "Офлайн");
}

function renderDevice() {
  const device = selectedDevice();
  const connection = $("connection");
  connection.dataset.state = serverOnline ? "online" : "error";
  setText(connection, serverOnline ? "Локальный сервер на связи" : "Нет связи с сервером");
  $("add-device").disabled = !serverOnline;
  $("find-devices").disabled = !serverOnline;
  $("mqtt-settings").disabled = !serverOnline;
  $("open-monthly-consumption").disabled = !serverOnline;
  renderDevices();
  $("workspace").hidden = !device;
  $("empty").hidden = Boolean(device);
  if (!device) {
    setText($("empty-title"), serverOnline ? "Нет терморегуляторов" : "Сервер недоступен");
    setText($("empty-copy"), serverOnline
      ? "Найдите терморегуляторы в домашней сети или добавьте устройство по IP."
      : "Проверьте, что локальный сервер запущен, и повторите запрос.");
    setText($("empty-action"), serverOnline ? "Найти в сети" : "Повторить");
    $("empty-action").hidden = false;
    return;
  }

  const state = device.state || {};
  const activeSensor = sensor(state);
  const air = activeSensor === "air_c";
  const legacy = device.legacy_firmware;
  const diagnosticsOnly = device.diagnostics?.link?.status === "diagnostics_only";
  const powerOff = readPowerOff(device);
  const currentMode = modeNames[state.mode] ? state.mode : "";
  const value = state[activeSensor];
  const sample = device.mqtt?.active || device.mqtt?.only ? device.mqtt.last_seen : device.last_seen;
  const time = Date.parse(sample);
  setText($("device-name"), device.name);
  setText($("device-host"), device.host);
  setText($("device-firmware"), device.firmware ? "Прошивка " + device.firmware : "Версия прошивки неизвестна");
  const sampleLabel = (legacy || diagnosticsOnly) && !Number.isFinite(value) ? "Связь " : "Замер ";
  setText($("last-seen"), Number.isFinite(time) ? sampleLabel + dateTimeFormat.format(time) : "Нет замеров");
  setText($("current-label"), air ? "Датчик воздуха" : "Датчик пола");
  setText($("current-temp"), Number.isFinite(value) ? temperatureFormat.format(value) : "—");
  setText($("measured-target"), temperature(state.setpoint_c));
  setText($("additional-label"), air ? "Пол" : "Воздух");
  setText($("additional-temp"), temperature(state[air ? "floor_c" : "air_c"]));
  setText($("wifi"), Number.isFinite(state.wifi_dbm) ? state.wifi_dbm + " dBm" : "—");

  const online = serverOnline && isOnline(device);
  const readingsOnline = hasLiveData(device);
  const heating = readingsOnline && state.heating === true;
  $("load").dataset.state = heating ? "heating" : "waiting";
  setText($("load"), !readingsOnline ? "Офлайн" : powerOff === true ? "Выключен"
    : heating ? "Нагрев идёт" : state.heating === false ? "Нагрев не идёт" : "Нет данных");
  setText($("power-status"), currentMode ? modeNames[currentMode] : "");
  const notice = device.mqtt?.only
    ? (device.mqtt.active ? "" : "Ожидаем публикацию от терморегулятора по MQTT.")
    : diagnosticsOnly && readingsOnline
    ? (device.mqtt?.control ? "Управление работает через MQTT. Локальный HTTP API отвечает только на диагностику."
      : "Терморегулятор отвечает на диагностику. Управление временно недоступно.")
    : legacy && readingsOnline ? legacyControls
    : !online ? (readingsOnline ? (device.mqtt?.control ? "" : "Показания поступают по MQTT. Управление пока недоступно.")
    : device.last_seen ? "Показан последний сохранённый замер." : "Сервер ещё не получил состояние устройства.")
    : isLocked(device) ? "Управление заблокировано на терморегуляторе. Чтобы разрешить изменение настроек, установите bLc = oFF." : "";
  message("device-notice", notice);
  $("refresh").disabled = !serverOnline || overviewBusy;
  $("show-pairing-pin").hidden = Boolean(device.mqtt?.only);
  $("show-pairing-pin").disabled = !serverOnline || pairingPinRequest !== null;
  $("check-clock").disabled = !serverOnline || overviewBusy || device.capabilities?.clock === false;
  $("rename-device").disabled = !serverOnline;
  $("settings-fields").disabled = !canWrite(device) || overviewBusy;

  const change = pendingPower.get(device.serial);
  if (change?.expiresAt) {
    const confirmed = device.mqtt?.active && device.mqtt.last_seen > change.after && powerOff === !change.value;
    if (confirmed || Date.now() >= change.expiresAt) {
      pendingPower.delete(device.serial);
      if (!confirmed) message("feedback", "Терморегулятор не подтвердил переключение питания.", "error");
    }
  }
  const devicePower = device.mqtt?.control ? null : readParameter(device, 125);
  $("power").checked = pendingPower.get(device.serial)?.value ?? (devicePower === null ? powerOff !== true : devicePower !== 1);

  if (!settingsDirty) {
    const mode = ["manual", "schedule"].includes(currentMode) ? currentMode : "";
    const httpTarget = Number(device.telemetry?.["t.5"]) / 16;
    const target = device.mqtt?.active || !Number.isFinite(httpTarget) ? state.setpoint_c : httpTarget;
    initialSettings = { mode, target: Number.isFinite(target) ? String(Math.round(target)) : "" };
    $("mode").value = initialSettings.mode;
    $("target").value = initialSettings.target;
  }
  const limits = bounds(device);
  $("target").min = limits.min;
  $("target").max = limits.max;
  updateSettingsControls();
  updateScheduleControls();
  updateRatedPowerControls();
  renderDiagnostics(device, powerOff);
  if ($("copy-dialog").open) updateCopyControls();
}

function diagnosticLine(key, label, detail = "", kind = "") {
  const status = $(key + "-state");
  status.dataset.kind = kind;
  setText(status, label);
  message(key + "-detail", detail);
}

function clockLabel(value) {
  const date = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2}:\d{2})/.exec(value || "");
  if (!date) return "—";
  return date[3] + "." + date[2] + "." + date[1] + " " + date[4];
}

const clockNotes = {
  ok: ["Время совпадает с сервером", "", "ok"],
  fault: ["Терморегулятор сообщил об ошибке часов", "Проверьте дату и время. Расписание может срабатывать не вовремя.", "error"],
  drift: ["Время отличается от времени сервера", "Расписание может срабатывать не вовремя.", "warning"],
  utc_possible: ["Время похоже на UTC", "Сверьте часовой пояс терморегулятора с часами сервера.", "warning"],
  unavailable: ["Время не удалось прочитать", "Прошивка может не передавать часы через локальный API.", ""],
  unsupported: ["Часы недоступны по сети", "Прошивка не отдаёт часы через локальный API.", ""],
  unchecked: ["Ожидаем проверку", "", ""],
  offline: ["Нет свежих данных", "Часы можно проверить, когда устройство снова ответит.", ""],
};

const sensorNotes = {
  not_used: ["Не используется в текущем режиме", "", ""],
  paused: ["Показаний нет", "Терморегулятор выключен и сейчас не передаёт температуру этого датчика.", ""],
  no_reading: ["Датчик не передаёт показания", "Проверьте показания на терморегуляторе.", "warning"],
  missing_sensor: ["Датчик не обнаружен", "Терморегулятор сообщил об отсутствии датчика.", "error"],
  short_circuit: ["Короткое замыкание датчика", "Об этом сообщил терморегулятор.", "error"],
  offline: ["Нет свежих данных", "Ожидаем ответа от устройства.", ""],
  unknown: ["Нет данных о датчике", "", ""],
};

function renderDiagnostics(device, powerOff) {
  const diagnostics = device.diagnostics || {};
  const link = diagnostics.link || {};
  const links = {
    online: ["На связи", "", "ok"],
    legacy: ["На связи", "Данные поступают из встроенной диагностики.", "ok"],
    diagnostics_only: ["Доступна диагностика", "Запрос настроек или телеметрии через локальный API завершился ошибкой.", "warning"],
    mqtt_only: ["На связи по MQTT", device.mqtt?.control ? "Питание, режим и уставка управляются по MQTT." : "", "ok"],
    api_unreachable: ["Виден в Wi-Fi, опрос не удался", "Объявление пришло с " + link.announced_host + ". Локальный API пока не вернул данные.", "warning"],
    offline: ["Нет связи с терморегулятором", "Сервер не получает свежие показания.", "error"],
    waiting: ["Ожидаем первый ответ", "", ""],
  };
  const linkLine = serverOnline ? links[link.status] || links.waiting : ["Нет связи с локальным сервером", "", "error"];
  const onDevice = serverOnline && isOnline(device);
  diagnosticLine("link", ...linkLine);
  const mqtt = device.mqtt;
  $("mqtt-row").hidden = !mqtt?.enabled;
  $("setup-device-mqtt").hidden = !mqttSetupAvailable || Boolean(mqtt?.only);
  $("setup-device-mqtt").disabled = !serverOnline || mqttSetupBusy;
  if (mqtt?.enabled) {
    const lastSample = Date.parse(mqtt.last_seen);
    const active = serverOnline && mqtt.active;
    diagnosticLine("mqtt", active ? (mqtt.control ? "Показания и управление" : "Показания поступают") : "Нет свежих публикаций",
      Number.isFinite(lastSample) ? "Последняя публикация: " + dateTimeFormat.format(lastSample) + "."
        : "Client ID: " + mqtt.client_id + ".", active ? "ok" : "");
  }
  const supportsClock = device.capabilities?.clock !== false;
  const clock = !supportsClock ? { status: "unsupported" }
    : serverOnline && (onDevice || link.status === "diagnostics_only") ? diagnostics.clock || {} : { status: "offline" };
  const [clockState, clockNote, clockKind] = clockNotes[clock.status] || clockNotes.unchecked;
  const comparison = clock.device_time && clock.reference_time
    ? " Терморегулятор: " + clockLabel(clock.device_time) + ". Сервер: " + clockLabel(clock.reference_time) + "."
    : "";
  diagnosticLine("clock", clockState, (clockNote + comparison).trim(), clockKind);
  const canSync = supportsClock && canWriteHttp(device);
  $("sync-clock").disabled = overviewBusy || !canSync;
  const syncNote = !supportsClock ? "" : !onDevice ? "Для синхронизации нужен ответ устройства по HTTP."
    : isLocked(device) ? "Разрешите локальное управление на терморегуляторе через bLc."
    : "Кнопка сверит часы и при расхождении отправит местное время сервера. Если включено расписание, активный период может измениться.";
  setText($("clock-sync-note"), syncNote);
  let issueCount = [linkLine[2], clockKind].filter((kind) => kind === "warning" || kind === "error").length;
  for (const sensorName of ["floor", "air"]) {
    const sensorData = hasLiveData(device) ? diagnostics.sensors?.[sensorName] : { status: "offline" };
    const [label, detail, kind] = sensorData?.status === "ok"
      ? [temperature(sensorData.temperature_c), "Показания поступают.", "ok"]
      : sensorNotes[sensorData?.status] || sensorNotes.unknown;
    diagnosticLine(sensorName, label, detail, kind);
    if (kind === "error" || kind === "warning") issueCount++;
  }
  $("diagnostics-count").hidden = !issueCount;
  setText($("diagnostics-count"), String(issueCount));

  const inactive = !onDevice ? "" : powerOff === true ? "Терморегулятор выключен, нагрев по расписанию не идёт."
    : device.state?.mode === "manual" ? "Выбран ручной режим. Для работы по неделе включите режим «По расписанию»." : "";
  message("diagnostics-mode", inactive);
  message("schedule-diagnostic", device.mqtt?.only ? "Редактирование расписания требует локального HTTP API."
    : device.legacy_firmware ? legacySchedule
    : [clockKind === "warning" || clockKind === "error" ? clockNote : "", inactive].filter(Boolean).join(" "));
}

function updateSettingsControls() {
  const scheduled = $("mode").value === "schedule";
  for (const id of ["target", "target-down", "target-up"]) $(id).disabled = scheduled;
  const { min, max } = bounds(selectedDevice());
  setText($("target-hint"), scheduled ? "Уставку задаёт расписание" : min + "–" + max + " °C · ручной режим");
  $("settings-save").disabled = !settingsDirty;
}

function selectDevice(id) {
  if (selectedId === id || scheduleSaving) return;
  selectedId = id;
  setDisclosure("device-actions-toggle", false);
  settingsDirty = false;
  scheduleData = null;
  scheduleVersion++;
  scheduleLoading = false;
  renderSchedule();
  historyVersion++;
  historyData = [];
  consumptionVersion++;
  ratedPowerDirty = false;
  renderConsumption(null);
  message("consumption-message");
  eventVersion++;
  eventCursor = null;
  eventsLoading = false;
  eventsExpanded = false;
  $("event-list").replaceChildren();
  setText($("events-message"), "");
  $("events-more").hidden = true;
  $("plot").hidden = true;
  $("legend").hidden = true;
  pairingPinRequest = null;
  message("pairing-pin");
  message("feedback");
  message("schedule-message");
  message("day-message");
  renderDevice();
  if (!selectedDevice()) return;
  if (view === "overview") {
    loadHistory();
    loadConsumption();
  } else if (view === "schedule") loadSchedule();
  else if (view === "events") loadEvents();
}

function storeDevice(device) {
  listVersion++;
  devices = devices.map((current) => current.id === device.id ? device : current);
  renderDevice();
}

async function loadDevices() {
  const version = ++listVersion;
  try {
    const result = await api("/api/devices");
    if (version !== listVersion) return;
    const previousSample = selectedDevice()?.last_seen;
    const previousMqtt = selectedDevice()?.mqtt?.last_seen;
    const wasOnline = serverOnline;
    devices = result;
    serverOnline = true;
    if (!selectedDevice()) {
      if (devices.length) selectDevice(devices[0].id);
      else {
        selectedId = null;
        renderDevice();
      }
    } else {
      renderDevice();
      if (view === "overview" && (!wasOnline || previousSample !== selectedDevice().last_seen ||
        previousMqtt !== selectedDevice().mqtt?.last_seen)) loadHistory();
      if (view === "overview") loadConsumption();
      if (view === "events" && !eventsExpanded && !eventsLoading) loadEvents();
    }
  } catch {
    if (version !== listVersion) return;
    serverOnline = false;
    renderDevice();
  }
}

function switchView(next) {
  if (view === next) return;
  view = next;
  $("overview").hidden = view !== "overview";
  $("schedule").hidden = view !== "schedule";
  $("diagnostics").hidden = view !== "diagnostics";
  $("events").hidden = view !== "events";
  for (const button of document.querySelectorAll("[data-view]")) {
    if (button.dataset.view === view) button.setAttribute("aria-current", "true");
    else button.removeAttribute("aria-current");
  }
  if (view === "overview") {
    loadHistory();
    loadConsumption();
  } else if (view === "schedule") {
    if (scheduleData) renderSchedule();
    else loadSchedule();
  } else if (view === "events") {
    loadEvents();
  }
}

function eventRow(event) {
  const row = document.createElement("li");
  row.className = "event-row";
  row.dataset.kind = event.kind;
  const time = document.createElement("time");
  time.className = "subtle";
  time.dateTime = event.recorded_at;
  time.textContent = dateTimeFormat.format(Date.parse(event.recorded_at));
  const content = document.createElement("div");
  const title = document.createElement("strong");
  const titles = { setpoint_changed: "Изменилась уставка", connection_lost: "Потеряна связь",
    connection_restored: "Связь восстановлена" };
  title.textContent = titles[event.kind];
  content.append(title);
  const detail = document.createElement("p");
  detail.className = "subtle";
  if (event.kind === "setpoint_changed") {
    detail.textContent = temperature(event.previous_c) + " → " + temperature(event.setpoint_c);
  } else if (event.kind === "connection_lost" && event.last_seen) {
    detail.textContent = "Последний ответ " + dateTimeFormat.format(Date.parse(event.last_seen));
  }
  if (detail.textContent) content.append(detail);
  row.append(time, content);
  return row;
}

async function loadEvents(older = false) {
  const device = selectedDevice();
  if (!device || view !== "events" || (older && (eventsLoading || eventCursor === null))) return;
  const version = ++eventVersion;
  const list = $("event-list");
  const more = $("events-more");
  eventsLoading = true;
  $("events-refresh").disabled = true;
  more.disabled = true;
  if (!list.children.length) setText($("events-message"), "Загружаем события…");
  try {
    const result = await api(devicePath(device.id) + "/events" + (older ? "?before=" + eventCursor : ""));
    if (version !== eventVersion || view !== "events") return;
    const items = result.events.map(eventRow);
    if (older) list.append(...items);
    else list.replaceChildren(...items);
    eventsExpanded = older;
    eventCursor = result.next_before;
    more.hidden = eventCursor === null;
    setText($("events-message"), list.children.length ? "" : "Событий пока нет.");
  } catch (error) {
    if (version === eventVersion && view === "events") setText($("events-message"), humanError(error));
  } finally {
    if (version === eventVersion) {
      eventsLoading = false;
      $("events-refresh").disabled = false;
      more.disabled = false;
    }
  }
}

async function deviceAction(action, confirmation, { resetSettings = Boolean(confirmation) } = {}) {
  if (overviewBusy) return;
  const id = selectedId;
  overviewBusy = true;
  renderDevice();
  message("feedback", "Связываемся с терморегулятором…");
  try {
    const device = await action(id);
    if (id === selectedId && resetSettings) settingsDirty = false;
    storeDevice(device);
    if (id === selectedId) {
      const note = device.mqtt_command === "submitted" ? "Команда отправлена через MQTT."
        : confirmation || (device.mqtt?.only ? (device.mqtt.active ? "Показаны последние данные MQTT." : "Ожидаем данные MQTT.") : "Данные обновлены.");
      message("feedback", note, "success");
      if (view === "overview") {
        loadHistory();
        loadConsumption();
      }
    }
    return device;
  } catch (error) {
    await loadDevices();
    if (id === selectedId) message("feedback", humanError(error), "error");
  } finally {
    overviewBusy = false;
    renderDevice();
  }
}

function updateRatedPowerControls() {
  $("rated-power").disabled = !serverOnline || ratedPowerSaving;
  $("rated-power-save").disabled = !serverOnline || ratedPowerSaving || !ratedPowerDirty;
}

function renderConsumption(report) {
  const rated = report ? report.rated_power_w : selectedDevice()?.rated_power_w;
  if (!ratedPowerDirty) $("rated-power").value = rated ?? "";
  const format = (value, unit) => Number.isFinite(value) ? consumptionFormat.format(value) + " " + unit : "—";
  $("consumption-metrics").hidden = rated == null;
  setText($("consumption-current"), format(report?.current_w, "Вт"));
  setText($("consumption-average"), format(report?.average_w, "Вт"));
  setText($("consumption-energy"), format(report?.energy_kwh, "кВт·ч"));
  const coverage = report ? Math.floor(100 * report.observed_seconds / report.period_seconds) : 0;
  const coverageLabel = coverage || !report?.observed_seconds ? coverage + " %" : "менее 1 %";
  setText($("consumption-detail"), rated == null
    ? "Укажите мощность кабеля для расчёта."
    : !report ? "Загружаем данные…"
    : report.observed_seconds ? "Оценка по состоянию реле. Данные за " + coverageLabel + " периода."
    : "Пока мало данных о работе реле для расчёта за период.");
  const bars = $("consumption-bars");
  const series = report?.series || [];
  const visible = series.some((bucket) => Number.isFinite(bucket.average_w));
  $("consumption-plot").hidden = !visible;
  if (!visible) {
    bars.replaceChildren();
    return;
  }
  setText($("consumption-start"), dateTimeFormat.format(Date.parse(series[0].start)));
  bars.setAttribute("aria-label", $("consumption-period").value === "week"
    ? "Средняя мощность в ваттах по дням" : "Средняя мощность в ваттах по часам");
  bars.replaceChildren(...series.map((bucket) => {
    const bar = document.createElement("span");
    const known = Number.isFinite(bucket.average_w);
    bar.dataset.known = known;
    bar.title = dateTimeFormat.format(Date.parse(bucket.start)) + " · " + (known ? format(bucket.average_w, "Вт") : "Нет данных");
    if (known) {
      const fill = document.createElement("span");
      fill.style.height = Math.min(100, 100 * bucket.average_w / rated) + "%";
      bar.append(fill);
    }
    return bar;
  }));
}

async function loadConsumption() {
  const device = selectedDevice();
  if (!device || view !== "overview") return;
  const version = ++consumptionVersion;
  try {
    const report = await api(devicePath(device.id) + "/consumption?period=" + $("consumption-period").value);
    if (version === consumptionVersion && view === "overview") renderConsumption(report);
  } catch (error) {
    if (version === consumptionVersion && view === "overview") {
      renderConsumption(null);
      setText($("consumption-detail"), humanError(error));
    }
  }
}

function renderMonthlyConsumption(report) {
  const energy = (value) => Number.isFinite(value) ? consumptionFormat.format(value) + " кВт·ч" : "—";
  const cost = (value) => Number.isFinite(value) ? rubleFormat.format(value) : "—";
  const month = $("billing-month");
  month.value = report.month;
  month.max = report.current_month;
  if (!tariffDirty) $("energy-tariff").value = report.rate_rub_per_kwh?.replace(".", ",") ?? "";
  setText($("monthly-energy"), energy(report.energy_kwh));
  setText($("monthly-cost"), cost(report.cost_rub));
  const notes = ["В расчёт вошли " + report.included_devices + " из " + report.devices.length + " устройств.",
    "Пропуски в истории исключены."];
  if (report.rate_rub_per_kwh === null) notes.push("Укажите тариф для расчёта стоимости.");
  setText($("monthly-detail"), notes.join(" "));
  $("monthly-table-wrap").hidden = report.devices.length === 0;
  $("monthly-devices").replaceChildren(...report.devices.map((device) => {
    const row = document.createElement("tr");
    row.setAttribute("role", "row");
    const name = document.createElement("th");
    name.scope = "row";
    name.textContent = device.name;
    row.append(name);
    for (const [label, value] of [["Потребление", energy(device.energy_kwh)], ["Стоимость", cost(device.cost_rub)]]) {
      const cell = document.createElement("td");
      cell.dataset.label = label;
      cell.textContent = value;
      row.append(cell);
    }
    const coverage = document.createElement("td");
    if (device.rated_power_w == null) {
      const configure = document.createElement("button");
      configure.type = "button";
      configure.className = "button outlined";
      configure.textContent = "Указать мощность";
      configure.addEventListener("click", () => {
        if (scheduleSaving) return;
        $("monthly-consumption-dialog").close();
        selectDevice(device.id);
        switchView("overview");
        setDisclosure("device-picker-toggle", false);
        $("rated-power").focus();
      });
      coverage.append(configure);
    } else if (device.observed_seconds && report.period_seconds) {
      coverage.dataset.label = "Показания";
      const percent = Math.min(100, Math.floor(100 * device.observed_seconds / report.period_seconds));
      coverage.textContent = percent ? percent + " %" : "менее 1 %";
    } else {
      coverage.dataset.label = "Показания";
      coverage.textContent = "Нет данных";
    }
    row.append(coverage);
    return row;
  }));
}

async function loadMonthlyConsumption() {
  const dialog = $("monthly-consumption-dialog");
  const version = ++monthlyVersion;
  const month = $("billing-month").value;
  setText($("monthly-energy"), "—");
  setText($("monthly-cost"), "—");
  setText($("monthly-detail"), "Загружаем отчёт…");
  $("monthly-table-wrap").hidden = true;
  try {
    const report = await api("/api/consumption/monthly" + (month ? "?month=" + encodeURIComponent(month) : ""));
    if (dialog.open && version === monthlyVersion) renderMonthlyConsumption(report);
  } catch (error) {
    if (dialog.open && version === monthlyVersion) {
      setText($("monthly-detail"), "");
      message("monthly-message", humanError(error), "error");
    }
  }
}

async function loadHistory() {
  const device = selectedDevice();
  if (!device || view !== "overview") return;
  const version = ++historyVersion;
  $("history-message").textContent = historyData.length ? "" : "Загружаем измерения…";
  try {
    const data = await api(devicePath(device.id) + "/history?limit=" + $("history-limit").value);
    if (version !== historyVersion || view !== "overview") return;
    historyData = data.slice().reverse();
    drawHistory();
  } catch (error) {
    if (version !== historyVersion) return;
    $("history-message").textContent = humanError(error);
  }
}

function drawHistory() {
  if (view !== "overview") return;
  const key = sensor(selectedDevice()?.state);
  const points = historyData.map((row) => ({
    time: Date.parse(row.recorded_at),
    actual: row[key],
    target: row.setpoint_c,
  })).filter((point) => Number.isFinite(point.time));
  const values = points.flatMap((point) => [point.actual, point.target]).filter(Number.isFinite);
  $("plot").hidden = !values.length;
  $("legend").hidden = !values.length;
  if (!values.length) {
    $("history-message").textContent = "Пока нет измерений.";
    return;
  }
  $("history-message").textContent = "";
  setText($("history-sensor"), key === "air_c" ? "Воздух" : "Пол");
  const canvas = $("chart");
  const { width, height } = canvas.getBoundingClientRect();
  if (width < 80 || !height) return;
  const pixelRatio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * pixelRatio);
  canvas.height = Math.round(height * pixelRatio);
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.scale(pixelRatio, pixelRatio);

  const left = 41, right = width - 17, top = 10, bottom = height - 27;
  const min = Math.floor(Math.min(...values)) - 1;
  const max = Math.ceil(Math.max(...values)) + 1;
  const start = points[0].time;
  const end = points.at(-1).time;
  const x = (time) => start === end ? (left + right) / 2 : left + (right - left) * (time - start) / (end - start);
  const y = (value) => bottom - (bottom - top) * (value - min) / (max - min);
  ctx.font = "12px system-ui, sans-serif";
  ctx.fillStyle = "#a7b5bc";
  ctx.strokeStyle = "#34444d";
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (let index = 0; index < 5; index++) {
    const temp = min + (max - min) * index / 4;
    const line = y(temp);
    ctx.fillText(temperatureFormat.format(temp) + "°", left - 7, line);
    ctx.beginPath();
    ctx.moveTo(left, line);
    ctx.lineTo(right, line);
    ctx.stroke();
  }
  ctx.textAlign = "center";
  const tickCount = width < 430 ? 3 : 5;
  const ticks = start === end ? [start] : Array.from({ length: tickCount }, (_, index) =>
    start + (end - start) * index / (tickCount - 1));
  ticks.forEach((tick) => ctx.fillText(timeFormat.format(tick), Math.max(20, Math.min(x(tick), width - 23)), height - 9));
  for (const [field, color, dash] of [["target", "#ffc489", [6, 4]], ["actual", "#83e7ce", []]]) {
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.setLineDash(dash);
    ctx.lineWidth = 2;
    ctx.beginPath();
    let connected = false;
    const singles = [];
    for (const point of points) {
      if (!Number.isFinite(point[field])) {
        connected = false;
        continue;
      }
      const px = x(point.time), py = y(point[field]);
      if (connected) ctx.lineTo(px, py);
      else {
        ctx.moveTo(px, py);
        singles.push([px, py]);
      }
      connected = true;
    }
    ctx.stroke();
    for (const [px, py] of singles) {
      ctx.beginPath();
      ctx.arc(px, py, 2.4, 0, Math.PI * 2);
      ctx.fill();
    }
  }
  canvas.setAttribute("aria-label", "История температуры. Измерений: " + points.length
    + ". Период с " + dateTimeFormat.format(start) + " по " + dateTimeFormat.format(end) + ".");
}

const dayKey = (day = selectedDay) => selectedId + ":" + day;
const periodLimit = () => Math.min(16, readParameter(selectedDevice(), 28, 16));

function timeValue(minute) {
  return String(Math.floor(minute / 60)).padStart(2, "0") + ":" + String(minute % 60).padStart(2, "0");
}

function durationFrom(value) {
  if (!new RegExp("^" + scheduleTimePattern + "$").test(value)) return NaN;
  const digits = value.replace(":", "");
  return Number(digits.slice(0, 2)) * 60 + Number(digits.slice(2));
}

function dayPeriods(day) {
  return scheduleDrafts.get(dayKey(day)) || (scheduleData?.[day] || []).map(
    ([minute, tenths]) => ({ time: timeValue(minute), temperature: String(tenths / 10) }),
  );
}

function createWeekDays() {
  days.forEach((name, day) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "day-choice";
    button.setAttribute("aria-label", name);
    button.setAttribute("aria-controls", "schedule-form");
    for (const cssClass of ["day-short", "day-summary", "day-track"]) {
      const part = document.createElement("span");
      part.className = cssClass;
      button.append(part);
    }
    button.children[0].textContent = shortDays[day];
    button.children[2].setAttribute("aria-hidden", "true");
    button.addEventListener("click", () => {
      selectedDay = day;
      message("day-message");
      renderSchedule();
    });
    $("week-days").append(button);
  });
}

function renderWeek() {
  Array.from($("week-days").children).forEach((button, day) => {
    const periods = dayPeriods(day);
    const values = periods.filter((period) => period.temperature !== "").map((period) => Number(period.temperature));
    const min = Math.min(...values);
    const max = Math.max(...values);
    const summary = values.length ? (min === max ? temperatureFormat.format(min)
      : temperatureFormat.format(min) + "–" + temperatureFormat.format(max)) + "°" : "—";
    const draft = scheduleDrafts.has(dayKey(day));
    button.dataset.draft = draft;
    button.setAttribute("aria-pressed", String(day === selectedDay));
    button.setAttribute("aria-label", days[day] + (values.length ? ", " + summary : "") + (draft ? ", есть правки" : ""));
    setText(button.children[1], summary);
    const markers = periods.map((period) => durationFrom(period.time)).filter(Number.isFinite).map((minute) => {
      const marker = document.createElement("span");
      marker.className = "day-marker";
      marker.style.left = Math.min(96, minute * 100 / 1440) + "%";
      return marker;
    });
    button.children[2].replaceChildren(...markers);
  });
}

function renderSchedule() {
  $("schedule-content").hidden = !scheduleData;
  if (!scheduleData) return;
  $("periods").replaceChildren();
  dayPeriods(selectedDay).forEach(addPeriodRow);
  setText($("day-title"), days[selectedDay]);
  renderWeek();
  updateScheduleControls();
}

function updateScheduleControls() {
  const busy = scheduleSaving || scheduleLoading;
  const count = $("periods").children.length;
  const draft = scheduleDrafts.has(dayKey());
  $("delete-device").disabled = !serverOnline || overviewBusy || scheduleSaving;
  $("schedule-fields").disabled = !canWriteHttp(selectedDevice()) || busy;
  for (const button of $("week-days").children) button.disabled = busy;
  $("schedule-reload").disabled = !serverOnline || busy || Boolean(selectedDevice()?.legacy_firmware || selectedDevice()?.mqtt?.only);
  $("period-add").disabled = count >= periodLimit();
  $("schedule-reset").hidden = !draft;
  $("schedule-save").disabled = !draft || !count;
  $("schedule-copy").disabled = !count;
  setText($("day-status"), draft ? "Есть несохранённые правки" : "Периодов: " + count);
}

function addPeriodRow(period, index) {
  const row = document.createElement("div");
  row.className = "period";
  const time = document.createElement("input");
  time.type = "text";
  time.inputMode = "numeric";
  time.pattern = scheduleTimePattern;
  time.maxLength = 5;
  time.placeholder = "ЧЧ:ММ";
  time.title = "Введите время в формате 06:30 или 0630";
  time.value = period.time;
  time.required = true;
  time.setAttribute("aria-label", "Начало периода " + (index + 1));
  time.addEventListener("blur", () => {
    const minute = durationFrom(time.value);
    if (Number.isFinite(minute) && time.value !== timeValue(minute)) {
      time.value = timeValue(minute);
      saveDraft();
    }
  });
  const target = document.createElement("input");
  target.type = "number";
  target.step = "0.1";
  target.required = true;
  const limits = bounds(selectedDevice());
  target.min = limits.min;
  target.max = limits.max;
  target.value = period.temperature;
  target.setAttribute("aria-label", "Уставка периода " + (index + 1) + ", °C");
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "button outlined";
  remove.textContent = "×";
  remove.setAttribute("aria-label", "Удалить период " + (index + 1));
  remove.addEventListener("click", () => {
    row.remove();
    saveDraft();
    renderSchedule();
  });
  row.append(time, target, remove);
  $("periods").append(row);
}

function formPeriods() {
  return Array.from($("periods").children, (row) => ({
    time: row.children[0].value,
    temperature: row.children[1].value,
  }));
}

function saveDraft() {
  scheduleDrafts.set(dayKey(), formPeriods());
  message("day-message");
  renderWeek();
  updateScheduleControls();
}

async function loadSchedule() {
  if (!selectedDevice() || selectedDevice().legacy_firmware || selectedDevice().mqtt?.only) return;
  const version = ++scheduleVersion;
  const id = selectedId;
  scheduleLoading = true;
  message("schedule-message", "Читаем расписание…");
  updateScheduleControls();
  try {
    const data = await api(devicePath(id) + "/schedule");
    if (version !== scheduleVersion) return;
    if (!data.tt || typeof data.tt !== "object") throw new Error("Терморегулятор не вернул расписание.");
    scheduleData = data.tt;
    message("schedule-message");
    renderSchedule();
  } catch (error) {
    if (version === scheduleVersion) {
      const mqttNote = selectedDevice()?.mqtt?.active && error.message.includes("device connection failed")
        ? " Показания по MQTT поступают. Для чтения расписания нужен локальный HTTP API."
        : "";
      message("schedule-message", humanError(error) + mqttNote, "error");
    }
  } finally {
    if (version === scheduleVersion) {
      scheduleLoading = false;
      updateScheduleControls();
    }
  }
}

function openAddDialog(device = null) {
  if (!serverOnline) return;
  $("add-form").reset();
  toggleCloudName(false);
  addExpectedSerial = device?.serial || null;
  $("add-host").readOnly = Boolean(device);
  $("add-serial-field").hidden = !mqttOnly;
  $("add-serial").disabled = !mqttOnly;
  $("add-serial").required = mqttOnly;
  $("add-serial").readOnly = Boolean(device);
  $("add-serial").value = device?.serial || "";
  $("add-cloud-toggle").hidden = mqttOnly;
  if (device) {
    $("add-host").value = device.host;
    $("add-name").value = discoveredName(device);
  }
  message("add-message");
  $("add-dialog").showModal();
  if (device) $("add-name").select();
}

function toggleCloudName(open) {
  $("add-cloud-toggle").setAttribute("aria-expanded", String(open));
  $("add-cloud-fields").hidden = !open;
  $("add-cloud-fields").disabled = !open;
  setText($("add-submit"), open ? "Добавить и отправить Cloud name" : "Добавить");
}

function discoveredName(device) {
  return "terneo " + device.model.toUpperCase() + " ." + device.host.split(".").at(-1);
}

function renderDiscovery(result) {
  const list = $("discovery-list");
  const count = result.devices.length;
  const newCount = result.devices.filter((device) => device.device_id === null && !device.address_in_use).length;
  setText($("discovery-status"), !result.available ? "Автопоиск недоступен. Устройство можно добавить вручную по IP."
    : count ? "Обнаружено: " + count + ". Можно добавить: " + newCount + "."
    : "Ожидаем объявления terneo. Список обновится сам.");

  const items = result.devices.map((device) => {
    const item = document.createElement("li");
    const details = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = device.name || discoveredName(device);
    const status = document.createElement("p");
    status.className = "subtle";
    const registered = device.device_id !== null;
    const state = registered ? (device.registered_host === device.host ? "Уже добавлен" : "Проверяем новый IP")
      : device.address_in_use ? "IP занят записью другого устройства" : "Новое устройство";
    status.textContent = device.host + " · " + state;
    details.append(name, status);
    const action = document.createElement("button");
    action.type = "button";
    action.className = "button " + (registered ? "outlined" : "primary");
    action.textContent = registered ? "Открыть" : "Добавить";
    action.setAttribute("aria-label", action.textContent + " " + name.textContent);
    action.disabled = device.address_in_use;
    action.addEventListener("click", () => {
      $("discovery-dialog").close();
      if (registered) selectDevice(device.device_id);
      else openAddDialog(device);
    });
    item.append(details, action);
    return item;
  });
  list.replaceChildren(...items);
}

async function loadDiscovery() {
  if (discoveryBusy || !$("discovery-dialog").open) return;
  discoveryBusy = true;
  try {
    const result = await api("/api/discovery");
    if (!$("discovery-dialog").open) return;
    const snapshot = JSON.stringify(result);
    if (snapshot !== discoverySnapshot) {
      discoverySnapshot = snapshot;
      renderDiscovery(result);
    }
  } catch (error) {
    if ($("discovery-dialog").open) {
      discoverySnapshot = "";
      setText($("discovery-status"), humanError(error));
      $("discovery-list").replaceChildren();
    }
  } finally {
    discoveryBusy = false;
  }
}

function openDiscovery() {
  discoverySnapshot = "";
  setText($("discovery-status"), "Читаем список устройств в сети…");
  $("discovery-list").replaceChildren();
  $("discovery-dialog").showModal();
  loadDiscovery();
}

$("add-device").addEventListener("click", () => openAddDialog());
$("add-cloud-toggle").addEventListener("click", () => {
  const open = $("add-cloud-fields").hidden;
  toggleCloudName(open);
  if (open) $("add-cloud-name").focus();
});
$("find-devices").addEventListener("click", openDiscovery);
$("discovery-close").addEventListener("click", () => $("discovery-dialog").close());
$("empty-action").addEventListener("click", () => serverOnline ? openDiscovery() : loadDevices());
setInterval(loadDiscovery, 3500);
$("dialog-close").addEventListener("click", () => $("add-dialog").close());
$("add-dialog").addEventListener("cancel", (event) => {
  if ($("add-submit").disabled) event.preventDefault();
});

$("add-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const fields = new FormData(event.currentTarget);
  const submit = $("add-submit");
  submit.disabled = true;
  $("dialog-close").disabled = true;
  $("add-cloud-toggle").disabled = true;
  message("add-message", mqttSetupAvailable ? "Добавляем терморегулятор и настраиваем MQTT…" : "Проверяем связь с терморегулятором…");
  try {
    const payload = { name: fields.get("name").trim(), host: fields.get("host").trim() };
    if (addExpectedSerial) payload.expected_serial = addExpectedSerial;
    else if (fields.has("serial")) payload.expected_serial = fields.get("serial").trim();
    if (fields.has("cloud_name")) payload.cloud_name = fields.get("cloud_name");
    const device = await api("/api/devices", "POST", payload);
    listVersion++;
    devices.push(device);
    $("add-dialog").close();
    selectDevice(device.id);
    closeDevicePicker();
    const feedback = ["Устройство добавлено."];
    let issue = Boolean(device.last_error);
    if (device.last_error) feedback.push(humanError(new Error(device.last_error)));
    if (device.mqtt_setup?.status === "configured") {
      feedback.push("Настройки MQTT записаны. Панель ждёт показания.");
    } else if (device.mqtt_setup?.error) {
      issue = true;
      feedback.push(humanError(new Error(device.mqtt_setup.error)));
    }
    if (device.cloud_update?.status === "submitted") {
      feedback.push("Запрос Cloud name отправлен. Сохранённое значение прошивка не показывает.");
    } else if (device.cloud_update?.status === "unconfirmed") {
      issue = true;
      feedback.push("Запись Cloud name не подтверждена. " + humanError(new Error(device.cloud_update.error)));
    }
    message("feedback", feedback.join(" "), issue ? "error" : "success");
  } catch (error) {
    message("add-message", humanError(error), "error");
  } finally {
    submit.disabled = false;
    $("dialog-close").disabled = false;
    $("add-cloud-toggle").disabled = false;
  }
});

$("mqtt-settings").addEventListener("click", async () => {
  const dialog = $("mqtt-settings-dialog");
  const save = $("mqtt-settings-save");
  save.disabled = true;
  message("mqtt-settings-message", "Загружаем настройки…");
  dialog.showModal();
  try {
    const data = await api("/api/mqtt/settings");
    $("mqtt-device-host").value = data.host;
    $("mqtt-device-port").value = data.port;
    mqttSetupAvailable = data.automatic;
    message("mqtt-settings-message");
    save.disabled = false;
  } catch (error) {
    message("mqtt-settings-message", humanError(error), "error");
  }
});

$("mqtt-settings-close").addEventListener("click", () => $("mqtt-settings-dialog").close());
$("mqtt-settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const save = $("mqtt-settings-save");
  if (save.disabled) return;
  save.disabled = true;
  try {
    const data = await api("/api/mqtt/settings", "PUT", {
      host: $("mqtt-device-host").value.trim(),
      port: $("mqtt-device-port").valueAsNumber,
    });
    mqttSetupAvailable = data.automatic;
    message("mqtt-settings-message", "Настройки сохранены.", "success");
    renderDevice();
  } catch (error) {
    message("mqtt-settings-message", humanError(error), "error");
  } finally {
    save.disabled = false;
  }
});

$("setup-device-mqtt").addEventListener("click", async () => {
  const device = selectedDevice();
  if (!device || mqttSetupBusy || !serverOnline) return;
  mqttSetupBusy = true;
  renderDevice();
  message("feedback", "Настраиваем MQTT на терморегуляторе…");
  try {
    await api(devicePath(device.id) + "/mqtt", "POST");
    if (selectedId === device.id) message("feedback", "Настройки MQTT записаны. Панель ждёт показания.", "success");
  } catch (error) {
    if (selectedId === device.id) message("feedback", humanError(error), "error");
  } finally {
    mqttSetupBusy = false;
    renderDevice();
  }
});

$("rename-device").addEventListener("click", () => {
  const device = selectedDevice();
  if (!device) return;
  $("rename-dialog").dataset.deviceId = device.id;
  $("rename-name").value = device.name;
  message("rename-message");
  $("rename-dialog").showModal();
  $("rename-name").select();
});

$("rename-cancel").addEventListener("click", () => $("rename-dialog").close());
$("rename-dialog").addEventListener("cancel", (event) => {
  if ($("rename-submit").disabled) event.preventDefault();
});
$("rename-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = $("rename-name").value.trim();
  if (!name) {
    message("rename-message", "Введите название терморегулятора.", "error");
    return;
  }
  for (const id of ["rename-name", "rename-cancel", "rename-submit"]) $(id).disabled = true;
  message("rename-message");
  try {
    const device = await api(devicePath($("rename-dialog").dataset.deviceId), "PATCH", { name });
    storeDevice(device);
    $("rename-dialog").close();
    message("feedback", "Имя сохранено.", "success");
  } catch (error) {
    message("rename-message", humanError(error), "error");
  } finally {
    for (const id of ["rename-name", "rename-cancel", "rename-submit"]) $(id).disabled = false;
  }
});

$("delete-device").addEventListener("click", () => {
  const device = selectedDevice();
  if (!device) return;
  $("delete-dialog").dataset.deviceId = device.id;
  setText($("delete-target"), device.name + " · " + device.host);
  message("delete-message");
  $("delete-dialog").showModal();
});

$("delete-cancel").addEventListener("click", () => $("delete-dialog").close());
$("delete-dialog").addEventListener("cancel", (event) => {
  if ($("delete-submit").disabled) event.preventDefault();
});
$("delete-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = $("delete-submit");
  if (submit.disabled) return;
  const id = Number($("delete-dialog").dataset.deviceId);
  submit.disabled = true;
  $("delete-cancel").disabled = true;
  message("delete-message", "Удаляем запись и историю…");
  try {
    await api(devicePath(id), "DELETE");
    listVersion++;
    pendingPower.delete(devices.find((device) => device.id === id)?.serial);
    devices = devices.filter((device) => device.id !== id);
    for (let day = 0; day < days.length; day++) scheduleDrafts.delete(id + ":" + day);
    $("delete-dialog").close();
    if (selectedId === id) selectDevice(devices[0]?.id ?? null);
    else renderDevice();
    if (selectedId !== null) {
      message("feedback", "Терморегулятор удалён из панели.", "success");
      if (compactLayout.matches) closeDevicePicker();
      else $("devices").querySelector('[aria-current="true"]')?.focus();
    } else {
      $("empty-action").focus();
    }
  } catch (error) {
    message("delete-message", humanError(error), "error");
  } finally {
    submit.disabled = false;
    $("delete-cancel").disabled = false;
  }
});

for (const id of ["device-picker-toggle", "device-actions-toggle"]) {
  const toggle = $(id);
  toggle.addEventListener("click", () => setDisclosure(id, toggle.getAttribute("aria-expanded") === "false"));
  toggle.parentElement.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !compactLayout.matches || toggle.getAttribute("aria-expanded") !== "true") return;
    setDisclosure(id, false);
    toggle.focus();
  });
}

for (const button of document.querySelectorAll("[data-view]")) {
  button.addEventListener("click", () => {
    switchView(button.dataset.view);
    if (compactLayout.matches) {
      setDisclosure("device-picker-toggle", false);
      setDisclosure("device-actions-toggle", false);
      window.scrollTo(0, 0);
    }
  });
}
$("events-refresh").addEventListener("click", () => loadEvents());
$("events-more").addEventListener("click", () => loadEvents(true));

function refreshSelected() {
  deviceAction((id) => api(devicePath(id) + "/refresh", "POST"));
}
$("refresh").addEventListener("click", refreshSelected);
$("show-pairing-pin").addEventListener("click", async () => {
  const button = $("show-pairing-pin");
  if (button.disabled || !selectedDevice()) return;
  button.disabled = true;
  message("pairing-pin", "Запрашиваем PIN у терморегулятора…");
  const request = api(devicePath(selectedId) + "/pairing-pin");
  pairingPinRequest = request;
  try {
    const { pin } = await request;
    if (request !== pairingPinRequest) return;
    if (pin) message("pairing-pin", "PIN для подключения · " + pin, "success");
    else message("pairing-pin", "Терморегулятор не выдал PIN. Откройте на нём меню Pin, нажмите «+» или «−» и повторите.");
  } catch (error) {
    if (request === pairingPinRequest) message("pairing-pin", humanError(error), "error");
  } finally {
    if (request === pairingPinRequest) {
      pairingPinRequest = null;
      button.disabled = !serverOnline;
    }
  }
});
$("check-clock").addEventListener("click", refreshSelected);
$("sync-clock").addEventListener("click", () => {
  const device = selectedDevice();
  if (!canWriteHttp(device) || device.capabilities?.clock === false) return;
  deviceAction((id) => api(devicePath(id) + "/clock/sync", "POST", {}), "Часы терморегулятора совпадают со временем сервера.");
});
$("history-limit").addEventListener("change", loadHistory);
$("consumption-period").addEventListener("change", loadConsumption);
$("open-monthly-consumption").addEventListener("click", () => {
  tariffDirty = false;
  const dialog = $("monthly-consumption-dialog");
  dialog.showModal();
  dialog.scrollTop = 0;
  message("monthly-message");
  updateTariffForm();
  loadMonthlyConsumption();
});
$("monthly-close").addEventListener("click", () => $("monthly-consumption-dialog").close());
$("billing-month").addEventListener("change", () => {
  message("monthly-message");
  loadMonthlyConsumption();
});
function updateTariffForm() {
  $("energy-tariff").disabled = tariffSaving;
  $("tariff-save").disabled = tariffSaving || !tariffDirty;
}
$("energy-tariff").addEventListener("input", () => {
  tariffDirty = true;
  message("monthly-message");
  updateTariffForm();
});
$("tariff-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (tariffSaving || !tariffDirty) return;
  tariffSaving = true;
  updateTariffForm();
  try {
    await api("/api/consumption/tariff", "PUT", { rate_rub_per_kwh: $("energy-tariff").value.trim() || null });
    tariffDirty = false;
    await loadMonthlyConsumption();
  } catch (error) {
    message("monthly-message", humanError(error), "error");
  } finally {
    tariffSaving = false;
    updateTariffForm();
  }
});
$("rated-power").addEventListener("input", () => {
  ratedPowerDirty = true;
  message("consumption-message");
  updateRatedPowerControls();
});
$("rated-power-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const device = selectedDevice();
  if (!device || !serverOnline || !ratedPowerDirty || ratedPowerSaving) return;
  const input = $("rated-power");
  const watts = input.value === "" ? null : input.valueAsNumber;
  ratedPowerSaving = true;
  updateRatedPowerControls();
  try {
    const saved = await api(devicePath(device.id) + "/consumption", "PUT", { rated_power_w: watts });
    const current = devices.find((item) => item.id === device.id);
    if (current?.serial === device.serial) storeDevice({ ...current, ...saved });
    if (selectedId === device.id) {
      ratedPowerDirty = false;
      await loadConsumption();
      if (selectedId === device.id) message("consumption-message", "Мощность кабеля сохранена.", "success");
    }
  } catch (error) {
    if (selectedId === device.id) message("consumption-message", humanError(error), "error");
  } finally {
    ratedPowerSaving = false;
    updateRatedPowerControls();
  }
});
window.addEventListener("resize", drawHistory);

$("power").addEventListener("change", async () => {
  const device = selectedDevice();
  if (overviewBusy || !canWrite(device)) {
    renderDevice();
    return;
  }
  const previous = pendingPower.get(device.serial);
  const value = $("power").checked;
  const change = { value };
  pendingPower.set(device.serial, change);
  const updated = await deviceAction((id) => api(devicePath(id) + "/settings", "PUT", { power: value }),
    value ? "Терморегулятор включён." : "Терморегулятор выключен.", { resetSettings: false });
  if (updated?.mqtt_command === "submitted") {
    change.after = updated.mqtt?.last_seen ?? "";
    change.expiresAt = Date.now() + 90000;
  } else if (!updated && previous) {
    pendingPower.set(device.serial, previous);
  } else {
    pendingPower.delete(device.serial);
  }
  renderDevice();
});

$("settings-form").addEventListener("input", (event) => {
  if (event.target === $("power")) return;
  settingsDirty = true;
  message("feedback");
  updateSettingsControls();
});

for (const [id, direction] of [["target-down", -1], ["target-up", 1]]) {
  $(id).addEventListener("click", () => {
    const target = $("target");
    const { min, max } = bounds(selectedDevice());
    const current = target.value === "" ? min : Math.round(target.valueAsNumber) + direction;
    target.value = Math.max(min, Math.min(max, current));
    target.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

$("settings-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!canWrite(selectedDevice()) || !settingsDirty) return;
  const settings = {};
  const mode = $("mode").value;
  const target = $("target").value;
  if (mode && mode !== initialSettings.mode) settings.mode = mode;
  if (mode !== "schedule" && target !== initialSettings.target) {
    if (target === "" || !Number.isInteger($("target").valueAsNumber)) {
      message("feedback", "Введите уставку целым числом.", "error");
      return;
    }
    settings.setpoint_c = $("target").valueAsNumber;
  }
  if (!Object.keys(settings).length) {
    settingsDirty = false;
    renderDevice();
    return;
  }
  deviceAction((id) => api(devicePath(id) + "/settings", "PUT", settings), "Настройки сохранены.");
});

$("schedule-reload").addEventListener("click", loadSchedule);
$("schedule-reset").addEventListener("click", () => {
  scheduleDrafts.delete(dayKey());
  message("day-message");
  renderSchedule();
});
$("periods").addEventListener("input", saveDraft);
$("period-add").addEventListener("click", () => {
  const periods = formPeriods();
  const { min, max } = bounds(selectedDevice());
  const measuredTarget = selectedDevice()?.state?.setpoint_c;
  const next = Number.isFinite(measuredTarget) ? Math.max(min, Math.min(max, measuredTarget)) : min;
  addPeriodRow({ time: "", temperature: next.toFixed(1) }, periods.length);
  saveDraft();
  $("periods").lastElementChild.firstElementChild.focus();
});

function editedPeriods() {
  if (!$("schedule-form").reportValidity()) return null;
  const periods = formPeriods().map((period) => [durationFrom(period.time), Math.round(Number(period.temperature) * 10)])
    .sort((a, b) => a[0] - b[0]);
  if (!periods.length || periods.some(([minute], index) => index > 0 && minute === periods[index - 1][0])) {
    message("day-message", "Добавьте хотя бы один период. Время начала у периодов должно различаться.", "error");
    return null;
  }
  return periods;
}

async function writeScheduleDay(day, periods) {
  const data = await api(devicePath(selectedId) + "/schedule/" + day, "PUT", { periods });
  const saved = data.tt?.[day];
  if (!Array.isArray(saved) || saved.length !== periods.length || saved.some((row, index) =>
    Number(row[0]) !== periods[index][0] || Number(row[1]) !== periods[index][1])) {
    throw new Error("Терморегулятор не подтвердил сохранение расписания.");
  }
  scheduleData = data.tt;
  scheduleDrafts.delete(dayKey(day));
}

$("schedule-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (scheduleSaving || !canWriteHttp(selectedDevice()) || !scheduleDrafts.has(dayKey())) return;
  const periods = editedPeriods();
  if (!periods) return;
  scheduleSaving = true;
  updateScheduleControls();
  message("day-message", "Сохраняем день…");
  try {
    await writeScheduleDay(selectedDay, periods);
    renderSchedule();
    message("day-message", "Расписание на этот день сохранено.", "success");
  } catch (error) {
    message("day-message", humanError(error), "error");
  } finally {
    scheduleSaving = false;
    updateScheduleControls();
  }
});

const copyInputs = () => Array.from($("copy-days").querySelectorAll("input"));

function updateCopyControls() {
  $("copy-fields").disabled = scheduleSaving;
  $("copy-cancel").disabled = scheduleSaving;
  $("copy-submit").disabled = scheduleSaving || !canWriteHttp(selectedDevice()) || !copyInputs().some((input) => input.checked);
}

$("schedule-copy").addEventListener("click", () => {
  if (!editedPeriods()) return;
  setText($("copy-source"), (scheduleDrafts.has(dayKey()) ? "Источник — текущие правки. " : "Источник — сохранённый день. ")
    + "Расписание и черновики выбранных дней будут заменены.");
  const choices = days.flatMap((name, day) => {
    if (day === selectedDay) return [];
    const label = document.createElement("label");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = day;
    label.append(input, name);
    return [label];
  });
  $("copy-days").replaceChildren(...choices);
  message("copy-message");
  updateCopyControls();
  $("copy-dialog").showModal();
});

$("copy-days").addEventListener("change", updateCopyControls);
for (const button of document.querySelectorAll("[data-copy-group]")) {
  button.addEventListener("click", () => {
    for (const input of copyInputs()) {
      const workday = Number(input.value) < 5;
      input.checked = button.dataset.copyGroup === "all" || (button.dataset.copyGroup === "work" ? workday : !workday);
    }
    updateCopyControls();
  });
}
$("copy-cancel").addEventListener("click", () => $("copy-dialog").close());
$("copy-dialog").addEventListener("cancel", (event) => {
  if (scheduleSaving) event.preventDefault();
});
$("copy-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (scheduleSaving || !canWriteHttp(selectedDevice())) return;
  const recipients = copyInputs().filter((input) => input.checked);
  const periods = editedPeriods();
  if (!periods || !recipients.length) return;
  const saved = [];
  scheduleSaving = true;
  updateScheduleControls();
  updateCopyControls();
  try {
    for (const input of recipients) {
      const day = Number(input.value);
      message("copy-message", "Сохраняем «" + days[day] + "»…");
      await writeScheduleDay(day, periods);
      input.checked = false;
      saved.push(shortDays[day]);
    }
    $("copy-dialog").close();
    message("day-message", "Расписание скопировано. Дни: " + saved.join(", ") + ".", "success");
  } catch (error) {
    const failedDay = days[Number(recipients[saved.length].value)];
    const prefix = saved.length ? "Сохранены " + saved.join(", ") + ". " : "";
    message("copy-message", prefix + "Не удалось сохранить «" + failedDay + "». " + humanError(error), "error");
  } finally {
    scheduleSaving = false;
    renderSchedule();
    updateCopyControls();
  }
});

createWeekDays();
api("/health").then((data) => { mqttOnly = Boolean(data.mqtt_only); }).catch(() => {});
api("/api/mqtt/settings").then((data) => {
  mqttSetupAvailable = data.automatic;
  renderDevice();
}).catch(() => {});
loadDevices();
setInterval(loadDevices, 15000);
