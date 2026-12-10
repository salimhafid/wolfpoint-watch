# wolfpoint-watch

Sends a phone push (via [ntfy](https://ntfy.sh)) when an apartment matching
`config.json` newly appears on the Wolf Point East availability map
(<https://www.wolfpointeast.com/sightmap/>).

- `watcher.py` reads the map's public JSON feed, which lists only units that
  are available now, and pushes once per newly listed matching unit. After
  three failed checks in a row it pushes "not working", and "working again"
  when checks recover.
- `config.json` chooses what to watch: `min_floor` / `max_floor` (inclusive,
  or `null`) and/or a list of exact `units`.
- `.github/workflows/watch.yml` runs the check every 10 minutes as a
  self-dispatching chain; `watch-kick-*.yml` restart it if it dies. State is
  kept in `state.json` on the `watch-state` branch.
- The ntfy topic is the repository secret `NTFY_TOPIC`.
- In Actions every alert is also opened as an issue in this repository, so
  GitHub emails it to the owner. An alert counts as delivered only when its
  issue was created.

Run locally without sending anything:

    python3 watcher.py --state /tmp/wolfpoint-state.json

Tests:

    python3 -m unittest discover -s tests

Manual runs: `gh workflow run watch.yml -f mode=test` sends a test push;
`-f mode=chain` starts the chain.
