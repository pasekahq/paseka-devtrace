# paseka-devtrace

A developer console for the Paseka host: it reads what the secretary (paseka engine), qb and the
hive already write, and shows it as per-turn timelines, rebuilt prompts and red flags. It exists to
catch bugs and waste by eye: overloaded context, slow or repeated tools, big tool results, cache
rewrites, retries, cards that go in circles. It is not part of the product, changes nothing in it
and only reads.

Python 3.12, standard library only.

## What it reads

| Source | What it gives | Cursor |
|---|---|---|
| paseka engine journal (C8, `journal.sqlite3`) | system prompt, every message, steps with request id and usage; one time per turn | highest message `n` |
| qb usage ledger (`usage.jsonl` + rotated files) | every model call: end time, duration, tokens with cache, tools called, route, login, outcome | inode + offset |
| `hive.db` | cards, events, runs, gates, links | `events.id`, `runs.id`; open runs are re-read until they end |
| `head.log` of a hive run (Claude Code stream-json) | a head's model calls and tool calls with timestamps | read when the run is opened |
| journald of the `paseka-*` units | warnings such as garden timeouts | journal cursor |
| engine debug trace (`engine.trace_file`, paseka ADR-0092) | the exact turn context, the garden call, each request and tool call in ms, the tool definitions a request sent | inode + offset, rotation to `<file>.1` |

The engine and qb are joined by request id (`s<session>-t<turn>-<step>-<tag>`), the hive and its
heads by card and run id. Product databases are opened read-only (`mode=ro`) and read in short
statements: the engine journal runs in rollback-journal mode and its writer must never wait long.

devtrace keeps its own SQLite index (metadata, short previews, flags; tens of MB for a week). Texts
stay in the sources and are read when a page is opened.

## Pages

- **Overview**: the last 24 hours, flags by kind, latest turns and cards.
- **Secretary**: turns of the engine; a turn page has the waterfall of model calls (from the ledger)
  and the time between them (tools plus the engine's own work), the steps with token breakdown,
  and every message of the turn.
- **Prompt of a step**: what went into the model at step N, rebuilt from the journal: the system
  prompt and the live messages at that moment, what was added since the previous step, the
  heaviest messages, and an estimate of the part the journal does not hold.
- **Hive**: cards and runs; a card page has its runs and gates on a timeline and every event; a run
  page parses `head.log` into a waterfall of model and tool calls, context growth, a per-tool table.
- **qb**: calls by client and route with p50/p95, context sizes and cache share; the largest and
  slowest calls; failures.
- **Flags**, **Logs**, **Sources** (collector status, cursors, index size).

## Limits of the rebuilt prompt

Without the engine's debug trace, the journal holds neither the tool definitions nor the turn
context the engine appends to the owner's message when it sends it (reminders, garden pointers),
nor readable thinking. With `engine.trace_file` set in paseka, the pages show the exact turn
context and the tool definitions, and only thinking stays in the estimate. The prompt
page estimates block sizes in tokens from characters, with a characters-per-token ratio fitted on
the step-to-step growth of the real input in the same session, and shows the rest as "остаток".
Ledger end times are whole seconds; several tools of one step cannot be told apart. A trace tap in
the engine (spans with times per tool, the tool list hash) would close both gaps.

## Flags

`ctx_big`, `steps_many`, `tool_slow`, `tool_result_big`, `tool_repeat`, `cache_rewrite`,
`qb_retry`, `qb_fail`, `log_warn`, `run_long`, `run_failed`, `card_loop`, `card_blocked`,
`budget_wait`. Thresholds are in `[thresholds]` of the config. Model calls of other clients than
the engine are flagged per client, route and hour.

## Run

```sh
python3 -m devtrace check --config devtrace.toml    # sources readable?
python3 -m devtrace ingest --config devtrace.toml   # one pass of the collectors
python3 -m devtrace serve --config devtrace.toml    # collectors every poll_seconds + web
python3 -m devtrace smoke --config devtrace.toml    # open the latest pages, report errors and slow ones
```

Tests build synthetic sources in the live shapes (no real content):

```sh
python3 -m unittest discover -s tests -t .
```

## Deploy on the host (user `dev`)

```sh
mkdir -p ~/.local/share/devtrace ~/.config/devtrace ~/.local/state/devtrace
cp -r devtrace deploy config.example.toml ~/.local/share/devtrace/
cp ~/.local/share/devtrace/config.example.toml ~/.config/devtrace/devtrace.toml   # set allow_logins
install -m 0644 ~/.local/share/devtrace/deploy/devtrace.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now devtrace.service
sudo tailscale serve --bg --https=8799 unix:/run/user/1001/devtrace/devtrace.sock
```

Open `https://<host>.<tailnet>.ts.net:8799/`.

### Public access with one-time codes (no Tailscale on the device)

The same scheme as Pulse: a second listener (`[public]`) behind Tailscale Funnel, where every
request needs a session made from a one-time code. Codes are issued only on the host:

```sh
python3 -m devtrace otp issue --config ~/.config/devtrace/devtrace.toml   # code + one-tap link, 10 min, single use
python3 -m devtrace otp audit --config …                                  # issued / login / failed (reason) / blocked
python3 -m devtrace otp revoke-all --config …                             # end every session and the pending code
```

A code is 50 random bits, one at a time, stored as a digest; failures are limited to 5 per IP
and 30 overall per 10 minutes; the login form checks Origin, Host and a double-submit CSRF
cookie; the session cookie (14 days) is `Secure; HttpOnly; SameSite=Strict` with `Path=<prefix>/`,
so other apps on the same Funnel host never receive it. `devtrace-otp-notify.timer` reports every
login to the owner's inbox.

```sh
install -m 0644 ~/.local/share/devtrace/deploy/devtrace-otp-notify.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now devtrace-otp-notify.timer
sudo tailscale funnel --bg --https=10000 --set-path=/devtrace unix:/run/user/1001/devtrace/public.sock
``` The unit runs in `background.slice` with idle I/O
priority and a 320 MB memory cap.

Access: the server listens on a unix socket with mode 0600, so only its user and root
(`tailscaled`) can connect, not the other users of the host. `tailscale serve` (tailnet only, never
funnel) adds `Tailscale-User-Login`; `allow_logins` lets only the listed logins in. The pages hold
the owner's private conversations: never expose the socket or the port any other way.

Remove: `sudo tailscale serve --https=8799 off`, `sudo tailscale funnel --https=10000 --set-path=/devtrace off`,
`systemctl --user disable --now devtrace devtrace-otp-notify.timer`, delete
`~/.local/share/devtrace`, `~/.config/devtrace`, `~/.local/state/devtrace`.
