# wolfpoint-watch

Emails you, and sends a phone push via [ntfy](https://ntfy.sh), when an
apartment matching `config.json` changes on the Wolf Point East availability
map (<https://www.wolfpointeast.com/sightmap/>): newly listed, new price, new
move-in date, or no longer listed.

- `watcher.py` reads the map's public JSON feed, which lists only units that
  are available now, and alerts once per change. After two failed checks in a
  row it sends "not working", and "working again" when checks recover.
- `config.json` chooses what to watch: `min_floor` / `max_floor` (inclusive,
  or `null`) and/or a list of exact `units`.
- `.github/workflows/watch.yml` does one check and exits. `watch-kick-*.yml`
  start it on a schedule; GitHub delays and skips scheduled runs, so expect
  about a dozen checks a day, sometimes hours apart.
- State is kept in `state.json` on the `watch-state` branch, committed only
  when something changed.

## Alerts

Repository secrets:

| Secret | Purpose |
| --- | --- |
| `SMTP_USER`, `SMTP_PASSWORD` | Mailbox to send from. For Gmail, an [app password](https://myaccount.google.com/apppasswords), not the account password. |
| `EMAIL_TO` | Where to send. Optional; defaults to `SMTP_USER`. |
| `SMTP_HOST` | Optional; defaults to `smtp.gmail.com` (port 465, TLS). |
| `NTFY_TOPIC` | Optional phone push. |

If email is not set up, or sending fails, the alert is opened as an issue in
this repository instead.

## Development

Run locally without sending anything:

    python3 watcher.py --state /tmp/wolfpoint-state.json

Tests:

    python3 -m unittest discover -s tests

Manual runs: `gh workflow run watch.yml` does a check now;
`gh workflow run watch.yml -f mode=test` sends a test alert.
