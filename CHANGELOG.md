# Changelog

## Unreleased

Safety fixes.

- POWER_ON, fan boost on and flame effect on are no longer resent when their
  reply is lost: if the fire had been turned off with the remote meanwhile,
  the second copy lit it again. The status is read instead. A fire that's
  running as asked counts as success; one that reads off is left off and
  `EsceaStateError` is raised; boost or flame effect is sent again only to a
  fire that's still on without it. `EsceaTransport.request` sends these
  commands once, whatever `retries` says. Off is retried as before.
- Turning off a fire that was last read as off more than 35 seconds ago now
  starts the 66 s busy window, because someone may have lit it since.
- Sending a command that can light the fire forgets the last status read
  (`EsceaFireplace.last_status` is None until the next read), so an Off soon
  after On starts the full busy window instead of trusting the older "off".
- Docs: check an Off by reading the status 66 s later, even if
  `busy_remaining` is 0. An "off" reading from just before the Off doesn't
  prove the fire is off.
- Generation 3: `async_set(on=False)` goes ahead of queued requests and is
  sent up to three times if the fire doesn't answer. Turning on, fan boost
  and flame effect raise `EsceaStateError` if an Off was asked for while they
  waited, and are sent only once: if the fire doesn't answer, the error is
  raised and no state is read. `EsceaNcapiClient.off_generation` counts the
  Offs.
- Cancelling an Off while it waited for another request could freeze the event
  loop.
- `NcapiStatus.serial` is empty, not "None", if the fire sends a null serial
  number.
- `EsceaFireplace.busy_remaining` can be set, to carry the busy window over a
  restart of your program.
- `NcapiStatus.is_off` (and `Status.is_off`): True only when the fire says
  it's off, cooling down or shutting down. In the `error` and `unknown`
  states both `is_on` and `is_off` are False, since the fire may be burning.
- `async_set_timer` and `async_set_timers` take a `guard`, called once
  connected and right before the form is sent, so an Off during a slow
  connection stops a form that carries power on.
- Generation 3: an impossible temperature in the fire's reply (infinite, not a
  number) reads as None and the rest of the reply is kept, so the fire can still
  be seen and turned off. `target_temperature` can now be None too.

## 0.3.0

Released 14 December 2026.

- UDP port 3300 can be shared with other programs on the same host. On
  Linux and macOS the transport sets `SO_REUSEADDR` and `SO_REUSEPORT` before
  binding, so a second Home Assistant or another Escea tool can start
  alongside it. Fires always reply to port 3300, so each fire's replies still
  reach only one of the sharing programs; the README explains the limit and
  how to give each program its own IP address instead. Windows keeps the
  exclusive bind, and `EsceaPortInUseError` is still raised when the port is
  held by a program that won't share.

## 0.2.0

Released 13 December 2026. Safety fix: Off always wins.

- Pressing On and then Off quickly could leave the fire on, and choosing
  boost or flame effect while Off was being sent could relight it. Every
  Off now bumps `EsceaFireplace.off_generation`. POWER_ON, and fan boost or
  flame effect on, are checked right before each send (retries included)
  and dropped if an Off was asked for since the call started:
  `async_turn_on` and `async_set_mode` then raise `EsceaStateError`.
- POWER_OFF no longer waits behind other commands and their retries. It's
  sent as soon as the request in flight has its reply or times out.
  `EsceaTransport.request` takes new `urgent` and `guard` arguments for this.
- The web client refuses a host that isn't an address or hostname (with an
  optional port) instead of writing it into the raw POST's Host header.
- Workflows: every action is pinned to a commit, checkouts don't keep the
  token, releases only run for commits on main, and Dependabot watches the
  actions and Python dependencies.

## 0.1.6

Released 7 December 2026. Security update.

- Needs aiohttp 3.12.14 or later: earlier releases have published CVEs.
- Command line: the web password can come from the `ESCEA_PASSWORD` environment variable, or a prompt, instead of `--password` (which other users can see in `ps` and which stays in your shell history).
- Tests: the identity capture uses a made-up serial and PIN.
- Release workflow: the PyPI publish action is pinned to a commit, and the workflow token is read-only by default.

## 0.1.5

Released 30 November 2026.

- README: new logo and light/dark banner, matching header and a link to the write-up. No code changes.

## 0.1.4

Released 24 November 2026. Safety fix.

- Saving a timer could turn the fire back on (or off). The save form also
  carries the fire's power switch, and the power state was read once, before
  a login that can take a minute. `async_set_timers` and `async_set_timer`
  take a new `read_power` callable, which is called right before each POST,
  including the resend after an expired login. If the fire was turned on or
  off since the save started, nothing is sent and `EsceaStateError` is
  raised.
- `async_set_timer` no longer needs `current`. Without it, both timers are
  read from the fire inside the same lock as the save, so a change made in
  the Escea app meanwhile isn't undone.
- The tests run on macOS: the fake fire now listens on 127.0.0.1 with its
  own port, not 127.0.0.2.
- The README lists every command-line command and option, and its links
  work on PyPI.

## 0.1.3

Fixes.

- The web login (and saving timers) hung until it timed out on a real
  fire, while the same login worked in a browser. aiohttp sends a POST's
  headers and form in separate TCP segments; the fire's server reads only
  the first and then waits for a body it never sees. POSTs are now sent as
  one raw write, and the reply is read only until it's complete, since the
  server doesn't always close the connection.

## 0.1.2

Fixes.

- The web page timeouts are longer: 30 s to read a page, 60 s to log in or
  save timers (were 10 s and 30 s). Fire web servers often take 10-20 s per
  page, so a working login was reported as "didn't answer".

## 0.1.1

Fixes.

- Turning off a fire that's already off no longer starts the 66 s busy
  window, so a routine "make sure it's off" can't block turning it on.
- Half degrees round up (22.5 °C sets 23 °C). Python's `round()` rounded
  them to the nearest even number, so 22.5 became 22.
- Saving a timer after the web login token expired now logs in again and
  resends, instead of failing with "did not save".
- The web page answering 401 or 403 raises `EsceaAuthError`, not a
  connection error.
- NCAPI temperatures sent as strings or decimals (`"225"`, `225.0`) parse.
- `EsceaNcapiClient` and `async_probe` take a `timeout`, so a quick probe
  doesn't wait the full 10 s on an address that isn't a Wi-Fi fire.
- New `round_half_up()` helper.

## 0.1.0

First release.

- UDP control: status, on, off, target temperature, and normal, boost and
  flame effect modes, with retries and one request per fire at a time.
- Never sends a command it wasn't asked for, so it can't re-light a fire
  turned off with the remote or app.
- Refuses commands during the 66 s lighting window (except turning off), and
  refuses a mode change that would light a fire that's off unless asked.
- Discovery by broadcast on any list of broadcast addresses, and finding one
  fire by serial number after its IP address changes.
- Web page client: the fire's clock, both timers (read and write) and the
  diagnostics page.
- Generation 3 Wi-Fi fires through Escea's NCAPI (HTTP and JSON): state,
  room temperature, remote presence, stored errors, and on/off, boost, flame
  effect and target temperature in one request.
- `aioescea` command-line tool.
