# Changelog

## 1.1.1

- ProstoCAM learns the current state of your sensors, not only their changes (UA: «ProstoCAM знає поточний стан
  датчика, а не лише його зміни»; RU: «ProstoCAM знает текущее состояние датчика, а не только его изменения»; BG:
  «ProstoCAM знае текущото състояние на датчика, а не само промените му»). A door enabled in the web account while it
  was closed, and never moved since, stayed "open" there for weeks.
- At start of Home Assistant (and of the integration) and whenever the server enables an entity, its current state
  goes out the same way as a change, with `from_state` equal to `to_state`: the server logs it and never takes it for
  an alarm. Alarm panels keep their `initial`. `unavailable`/`unknown` is not sent: the state goes out as soon as the
  entity has one.
- At most once a minute per entity, never into a full queue, in the batches the server allows. Diagnostics:
  `snapshot_owed`.

## 1.1.0

- ProstoCAM can open doors and gates through your relays in Home Assistant (UA: «ProstoCAM може відчиняти
  двері/ворота через ваші реле HA»; RU: «ProstoCAM может открывать двери/ворота через ваши реле HA»; BG: «ProstoCAM може
  да отваря врати/порти чрез вашите релета в HA»). Example: the camera at the door recognises a face of the family and
  pulses the relay of the porch.
- New entity types in the options: switches, locks, covers, buttons and input booleans. Switches and locks are on by
  default; a saved choice of 1.0.x gets them added on update (config entry 1.2 → 1.3), nothing is removed.
- The command comes down the event channel the integration already keeps (`device.command`); ProstoCAM still never
  connects to Home Assistant. It runs only for an entity you chose, before its `expires_at` (2 s of tolerance), once per
  id (ids are remembered 15 minutes, a reconnect never opens twice); an unknown action is refused. `pulse` of a switch
  turns it on, waits 1–30 s and turns it off — the off runs after an error and on unload too.
- The result goes up to `/v2/smart-home/ha/command-result` (`done`, `refused`, `failed`, `expired`,
  `unknown_entity`, `duplicate`), retried twice on a network error.
- One info line of the log per command (id, entity, outcome); diagnostics list the last 20 commands. No token anywhere.

## 1.0.3

- The default server is `https://my.prostocam.fyi`: ProstoCAM left the name `new.prosto.cam`.
- A saved connection to `new.prosto.cam` (with or without `https://` and a trailing slash) moves to
  `https://my.prostocam.fyi` by itself on update (config entry 1.1 → 1.2). The token stays, no new code is needed.
  A server of your own is not changed. Absolute addresses in the replies of the server are used as they come.

## 1.0.2

- A server in trouble is no longer taken for a revoked token. On 18.11.2026 the database of the server was
  recreated, and for six minutes the token check answered `401 token_invalid`; 1.0.1 believed the first 401, raised
  "Reconnect ProstoCAM" and stopped polling, although the connection was alive.
- `401 integration_revoked` (the server's word for a connection removed in the web account) asks for a new code at
  once.
- Any other `401` asks for a new code only when it lasts: 3 refusals in a row with no accepted heartbeat between, the
  first one at least 10 minutes ago. Until then the bridge retries with a backoff, the event channel reconnects and the
  entities are unavailable. Home Assistant that starts during such a refusal loads and keeps retrying.
- Network errors, 5xx and `503 temporarily_unavailable` (with `Retry-After`): retries, entities unavailable, no repair.
- Heartbeats go on while a request for a new code is shown; the first accepted one withdraws the request and reopens
  the event channel.
- Diagnostics: `auth_refusals_in_a_row`, `server_unreachable`.

## 1.0.1

- Errors of actions in plain words: a refusal of the server is a `ServiceValidationError` with a translated phrase
  (uk/ru/en/bg), no 500 and no traceback in the log of Home Assistant.
