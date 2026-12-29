# Bounty Radar 🎯

A personal agent that lives on a [Fly Sprite](https://fly.io/hackmas/) and
finds money-making opportunities for its owner: hackathons, open bounties,
micro-grants and giveaways. Built for **Fly.io Hack-mas 2026**.

Tell it your skills, time budget and deadline window. It scans the web,
remembers everything it has already seen, collapses semantic duplicates,
and ranks what's left by expected value per hour — so a solo builder spends
their limited hours where the money actually is. One click turns any
opportunity into a tracked GitHub issue.

## Architecture

```
 Browser ──► Sprite :8080 (this app, Python stdlib only)
                │
                ├─ Tavily connector ──► Sprites gateway ──► api.tavily.com
                │     live search: hackathons / bounties / grants / giveaways
                │
                ├─ Pinecone connector ─► Sprites gateway ──► Pinecone index
                │     semantic memory: dedupe + "seen before" history
                │     (integrated embedding, no LLM needed)
                │
                ├─ GitHub connector ───► Sprites gateway ──► api.github.com
                │     one-click tracking issue per opportunity
                │
                └─ Box connector ──────► Sprites gateway ──► api.box.com
                      daily brief export (bounty-brief-YYYY-MM-DD.md)
```

**Agent patrol mode:** the agent remembers every opportunity it has ever
seen (`seen.json` + Pinecone when available). Patrol diffs a fresh scan
against that memory and only reports what is **new** — run it daily and it
stays silent until fresh money appears. The homepage evidence panel (and
`GET /api/evidence`) shows connector modes, memory size, last scan
(new/seen/duplicates), tracked issues and the last Box export, so the
agent's work is verifiable at a glance. There is also an ugly Christmas
sweater theme toggle (🧶) for Hack-mas.

Credentials never enter the Sprite. Each connector's key/token is stored in
the Fly organization; the app calls
`http://sprite.internal/v1/gateway/<provider>/<connection_id>/<path>`
(Sprites 2) with no `Authorization` header, and the gateway authenticates
the Sprite, checks the access policy, and attaches the credential.
See <https://docs.fly.io/sprites/concepts/connectors>.

Scoring is rule-based (no LLM, no paid dependency):
`EV/hour = prize × win-probability prior ÷ estimated hours`, plus skill
match, deadline urgency, and budget fit.

**Demo mode:** with no connectors configured the app serves sample data and
uses local TF-cosine dedupe + a `seen.json` history file, so the full flow
(scan → dedupe → score → cards → track) works offline. Configure the
connectors and the same code goes live.

## Run locally

```bash
python3 app.py            # http://localhost:8080  (demo mode, zero deps)
```

Live mode via direct keys (local dev only — on a Sprite use the gateway):

```bash
TAVILY_API_KEY=... \
PINECONE_API_KEY=... PINECONE_INDEX_HOST=https://<index-host> \
GITHUB_REPO=owner/repo GITHUB_TOKEN=... \
python3 app.py
```

## Run on a Sprite

1. Create the Sprite and grant it access to the Tavily, Pinecone and GitHub
   connectors in the Fly dashboard (connectors are deny-by-default).
2. Inside the Sprite, find each gateway base URL:
   `sprite-env connectors find tavily` (likewise `pinecone`, `github`).
3. Start the app with those URLs:

```bash
TAVILY_GATEWAY_BASE=http://sprite.internal/v1/gateway/tavily/<connection_id> \
PINECONE_GATEWAY_BASE=http://sprite.internal/v1/gateway/pinecone/<connection_id> \
GITHUB_GATEWAY_BASE=http://sprite.internal/v1/gateway/github/<connection_id> \
GITHUB_REPO=owner/repo \
python3 app.py
```

The Pinecone index should be created with integrated embedding
(e.g. `multilingual-e5-large`) so the records API can embed text server-side.
If GitHub is not connected, "Track" falls back to a prefilled issue URL.

## API

- `GET /` — web UI (evidence panel, patrol, Box export, ugly-sweater toggle)
- `GET /api/health` — connector modes (`gateway` / `direct-key` / `off`)
- `GET /api/evidence` — connector modes, memory size, last scan
  (new/seen/duplicates), tracked issues, last Box export
- `POST /api/scan` — `{skills, budget_hours, window_days, categories[],
  patrol}`; with `patrol: true` only never-seen opportunities are returned
- `POST /api/track` — `{opportunity}` → creates (or links) a GitHub issue
- `POST /api/export-box` — uploads `bounty-brief-YYYY-MM-DD.md` to Box
  (new version if the day's brief already exists)

## Files

- `app.py` — server, scan pipeline, ROI scoring, demo data
- `connectors.py` — Tavily / Pinecone / GitHub / Box connector layer (gateway-first)
- `index.html` — single-file UI
- `tests/smoke_test.py` — offline smoke test (demo mode)

## Live deployment & known limitations

- Live: <https://bounty-radar-carc4.sprites.app> (Sprite `bounty-radar`,
  public URL, service `http` on port 8080).
- Source: <https://github.com/menglingguo418-dotcom/bounty-radar>
- **Tavily connector (gateway): working** — live search runs through the
  Sprites gateway; no API key inside the Sprite.
- **GitHub connector (gateway): working** — with `GITHUB_REPO` set in the
  service env, "Track" creates a real issue via the gateway.
- **Box connector (gateway, OAuth): working** — "Export brief to Box"
  uploads `bounty-brief-YYYY-MM-DD.md` through the gateway
  (`/upload/files/content`); verified live, the evidence panel links the
  uploaded file. All four connectors (Tavily, Pinecone, GitHub, Box) are
  authorized for this Sprite; `/api/health` reports each mode.
- **Pinecone connector (gateway): data-plane returns 403** through the
  gateway in our deployment, so semantic memory currently **falls back to
  local TF-cosine dedupe + `seen.json` history** (the error is surfaced per
  opportunity as `pinecone_error`, never silently swallowed). The Pinecone
  index `bounty-radar` (integrated embedding, NVIDIA llama-text-embed-v2)
  exists and the connector is authorized; if the gateway data-plane path
  opens up, the same code uses it with no changes.
- Search is weighted toward skill-based, winnable money: hackathons and
  bounties get two targeted Tavily queries each plus a scoring boost,
  sweepstakes/giveaways are excluded by regex (near-zero win probability;
  they previously flooded the top of the ranking), and prize pools are
  capped at $20k in the EV calculation so outliers can't dominate.
