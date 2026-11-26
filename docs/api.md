# REST API

[К README](../README.md) · [Развёртывание и настройки](setup.md) · [Работа с панелью](panel.md)

Локальный адрес панели по умолчанию — `http://127.0.0.1:8080`. В примерах `{id}` — числовой идентификатор из ответа `GET /api/devices`, а `{day}` — номер дня недели от 0 для понедельника до 6 для воскресенья.

Передавайте JSON-объект с заголовком `Content-Type: application/json`. Прикладные ошибки возвращаются как объект `{"error":"…"}` и HTTP-статус. Например, `400` означает ошибку запроса, `409` — конфликт или ограничение устройства, `502` — сбой обмена с терморегулятором, `503` — недоступность нужного сервиса, например брокера.

## Устройства и управление

| Метод | Путь | Запрос или результат |
| --- | --- | --- |
| `GET` | `/health` | Доступность панели и состояние флага `mqtt_only`. |
| `GET` | `/api/discovery` | Доступность UDP-обнаружения и найденные устройства. |
| `GET` | `/api/devices` | Список устройств, прошивка и последнее состояние. |
| `POST` | `/api/devices` | `name`, `host`, опционально `expected_serial` и `cloud_name`. Возвращает `201`. В режиме MQTT-only нужен `expected_serial`. |
| `GET` | `/api/devices/{id}` | Состояние одного устройства. |
| `PATCH` | `/api/devices/{id}` | `{"name":"Ванная"}`. |
| `DELETE` | `/api/devices/{id}` | Удаляет запись и историю, возвращает `{"deleted":true}`. |
| `POST` | `/api/devices/{id}/refresh` | Обновляет состояние и сверяет часы, если это доступно. |
| `PUT` | `/api/devices/{id}/settings` | Поля `power` (логическое), `mode` (`manual` или `schedule`), `setpoint_c` (целые градусы). |
| `GET` | `/api/devices/{id}/pairing-pin` | `pin` как строка с ведущими нулями или `null`. |
| `POST` | `/api/devices/{id}/clock/sync` | Пустой JSON-объект `{}`. Синхронизация по местному времени сервера. |

Запись уставки переводит устройство в ручной режим. Температура должна быть в пределах, настроенных на терморегуляторе. При использовании MQTT отметка `mqtt_command: "submitted"` указывает на отправку команды.

## Расписание, история и расход

| Метод | Путь | Запрос или результат |
| --- | --- | --- |
| `GET` | `/api/devices/{id}/schedule` | Неделя в объекте `tt`. |
| `PUT` | `/api/devices/{id}/schedule/{day}` | `periods` с парами `[минута_от_полуночи, температура_в_десятых_градуса]`. Один запрос записывает один день. |
| `GET` | `/api/devices/{id}/history?limit=200` | Последние замеры. `limit` от 1 до 1000, по умолчанию 200. |
| `GET` | `/api/devices/{id}/events` | `events` и `next_before`. Передайте `?before=<next_before>` для следующей страницы. |
| `GET` | `/api/devices/{id}/consumption?period=day` | Мощность и расход за `day` (24 часа) или `week` (7 дней). |
| `PUT` | `/api/devices/{id}/consumption` | `rated_power_w` в целых ваттах от 1 до 25 000. Значение `null` очищает настройку. |
| `GET` | `/api/consumption/monthly?month=2026-11` | Месячный отчёт с итогом и разбивкой по устройствам. Без `month` берётся текущий календарный месяц по Москве. |
| `PUT` | `/api/consumption/tariff` | `rate_rub_per_kwh` как десятичная строка, например `"6.50"`. Значение `null` очищает тариф. |

`last_seen` и `last_error` относятся к HTTP-опросу. Время последнего MQTT-показания указано в `mqtt.last_seen`. Оценка расхода и доля покрытого периода передаются отдельно.

## Настройки MQTT

| Метод | Путь | Запрос или результат |
| --- | --- | --- |
| `GET` | `/api/mqtt/settings` | Хост и порт брокера для устройств и признак доступности автоматической настройки. |
| `PUT` | `/api/mqtt/settings` | `{"host":"192.168.1.10","port":1883}`. |
| `POST` | `/api/devices/{id}/mqtt` | Автоматическая настройка MQTT на уже добавленном устройстве. |

## Примеры

В командах используйте IP своего терморегулятора и его идентификатор в панели.

```bash
BASE_URL=http://127.0.0.1:8080

# Список устройств и добавление по IP
curl "$BASE_URL/api/devices"
curl -X POST "$BASE_URL/api/devices" \
  -H 'Content-Type: application/json' \
  -d '{"name":"Ванная","host":"192.168.1.42"}'

# Включение и уставка
curl -X PUT "$BASE_URL/api/devices/1/settings" \
  -H 'Content-Type: application/json' \
  -d '{"power":true,"setpoint_c":27}'

# Чтение недели и изменение периода на среду
curl "$BASE_URL/api/devices/1/schedule"
curl -X PUT "$BASE_URL/api/devices/1/schedule/2" \
  -H 'Content-Type: application/json' \
  -d '{"periods":[[480,280],[1080,180]]}'

# История и месячный отчёт
curl "$BASE_URL/api/devices/1/history?limit=200"
curl "$BASE_URL/api/consumption/monthly"
```

## Протоколы устройства

- [Локальный HTTP API](https://terneo-api.readthedocs.io/intro.html)
- [Команды и параметры](https://terneo-api.readthedocs.io/commands.html)
- [Телеметрия](https://terneo-api.readthedocs.io/telemetry.html)
- [Расписание](https://terneo-api.readthedocs.io/schedule.html)
- [Блокировка управления](https://terneo-api.readthedocs.io/safety.html)
- [MQTT](https://terneo-api.readthedocs.io/mqtt.html)
