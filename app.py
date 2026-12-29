#!/usr/bin/env python3
"""Bounty Radar - a personal agent that finds money-making opportunities.

Runs on a Fly Sprite (port 8080), zero paid dependencies, Python stdlib only.
Search via Tavily connector, semantic memory via Pinecone connector,
tracking via GitHub connector. Rule-based ROI scoring, no LLM required.
With no connectors configured it runs in demo mode with sample data so the
full flow (scan -> dedupe -> score -> cards -> track) can be shown offline.
"""
import hashlib
import json
import math
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import connectors

ROOT = Path(__file__).parent
SEEN_FILE = ROOT / "seen.json"  # local history fallback when Pinecone is off
STATE_FILE = ROOT / "state.json"  # agent memory: last scan, tracked issues, exports
PORT = int(os.environ.get("PORT", "8080"))

# Weighted toward skill-based, winnable money: hackathons and bounties get
# two targeted queries each; sweepstakes/giveaways are excluded entirely
# (near-zero win probability, they flooded the ranking with huge prizes).
CATEGORY_QUERIES = {
    "hackathon": [
        "online hackathon cash prize pool registration deadline {skills} devpost",
        "AI agent hackathon prize money submissions open deadline {skills}",
    ],
    "bounty": [
        "open source bounty reward USD developers claim issue {skills}",
        "paid coding bounty task reward deadline apply {skills}",
    ],
    "grant": ["micro grant indie hackers creators apply funding deadline"],
}
EXCLUDE_RE = re.compile(
    r"sweepstakes|giveaway|enter to win|no purchase necessary|instant win", re.I)


# ---------- demo data (deadlines relative to today, always demo-able) ----------
def demo_opportunities():
    today = datetime.now(timezone.utc).date()
    rows = [
        ("Fly.io Hack-mas: build a personal agent on Sprites", "hackathon", 2500, 4, 12,
         "https://fly.io/hackmas/", "Build an agent on Sprites with at least one connector. Grand prize $2,500, second $1,500."),
        ("Global AI Agent Hackathon - $10,000 prize pool", "hackathon", 10000, 18, 40,
         "https://example.com/ai-agent-hackathon", "Ship an autonomous agent demo. Python or TypeScript, teams up to 4."),
        ("Open-source bounty: fix flaky CI in popular Python library", "bounty", 750, 9, 6,
         "https://example.com/bounty/ci-fix", "Reward $750 for root-causing intermittent test failures. Python experience wanted."),
        ("Bounty: build a Telegram bot for price alerts", "bounty", 400, 6, 8,
         "https://example.com/bounty/tg-bot", "Fixed-price bounty, Python + Telegram API. Half paid on milestone."),
        ("Creator micro-grant for short-video tools", "grant", 1000, 25, 20,
         "https://example.com/grant/video-tools", "$1,000 no-equity grant for solo builders shipping video tooling."),
        ("Indie prize challenge: ship a browser game, $1,500 prize", "hackathon", 1500, 12, 16,
         "https://example.com/prize-challenge/game", "Solo-friendly prize challenge, judged on shipped demo."),
        ("Docs bounty: write a getting-started guide", "bounty", 250, 14, 4,
         "https://example.com/bounty/docs", "$250 for a clear tutorial with screenshots. English writing."),
        ("Weekend game jam - $2,000 in prizes", "hackathon", 2000, 11, 24,
         "https://example.com/game-jam", "48-hour browser game jam, solo entries welcome, JavaScript."),
        # near-duplicate of the CI bounty: dedupe should collapse this one
        ("Python library CI flakiness bounty ($750 reward)", "bounty", 750, 9, 6,
         "https://example.com/bounty/ci-fix-mirror", "Same Python CI bounty reposted by an aggregator."),
    ]
    return [
        {
            "title": t, "category": c, "prize_usd": p,
            "deadline": (today + timedelta(days=d)).isoformat(),
            "est_hours": h, "url": u, "summary": s, "source": "demo",
        }
        for t, c, p, d, h, u, s in rows
    ]


# ---------- parsing helpers ----------
PRIZE_RE = re.compile(r"\$\s?([\d,]+(?:\.\d+)?)\s?(k|K|million|M)?")
DATE_RE = re.compile(r"(20\d\d)[-/](\d{1,2})[-/](\d{1,2})")


def parse_prize(text):
    best = 0
    for num, suffix in PRIZE_RE.findall(text or ""):
        try:
            value = float(num.replace(",", ""))
        except ValueError:
            continue
        if suffix in ("k", "K"):
            value *= 1_000
        elif suffix in ("million", "M"):
            value *= 1_000_000
        best = max(best, value)
    return best


def parse_deadline(text):
    m = DATE_RE.search(text or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                        tzinfo=timezone.utc).date().isoformat()
    except ValueError:
        return None


def est_hours(category, prize):
    base = {"bounty": 8, "hackathon": 24, "grant": 16}.get(category, 10)
    if prize >= 5000:
        base *= 1.8
    elif prize and prize < 300:
        base *= 0.6
    return round(base, 1)


# ---------- local semantic dedupe fallback (TF cosine) ----------
STOP = set("the a an and or for to of in on with your you this that from".split())


def tokens(text):
    return Counter(w for w in re.findall(r"[a-z0-9]+", (text or "").lower())
                   if w not in STOP and len(w) > 2)


def cosine(a, b):
    if not a or not b:
        return 0.0
    dot = sum(a[w] * b[w] for w in a.keys() & b.keys())
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def load_seen():
    try:
        return json.loads(SEEN_FILE.read_text())
    except Exception:
        return []


def save_seen(seen):
    try:
        SEEN_FILE.write_text(json.dumps(seen[-500:], indent=1))
    except Exception:
        pass


# ---------- agent state (evidence panel / patrol memory) ----------
def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(state):
    try:
        STATE_FILE.write_text(json.dumps(state, indent=1))
    except Exception:
        pass


def evidence():
    state = load_state()
    return {
        "connectors": connectors.status(),
        "demo_mode": connectors.Tavily().mode == "off",
        "seen_count": len(load_seen()),
        "last_scan": state.get("last_scan"),
        "tracked": state.get("tracked", [])[-10:],
        "last_export": state.get("last_export"),
        "github_repo": os.environ.get("GITHUB_REPO", ""),
        "live_url": os.environ.get("LIVE_URL", "https://bounty-radar-carc4.sprites.app"),
    }


# ---------- scoring ----------
def score(opp, skills, budget_hours):
    today = datetime.now(timezone.utc).date()
    days_left = None
    if opp.get("deadline"):
        try:
            days_left = (datetime.fromisoformat(opp["deadline"]).date() - today).days
        except ValueError:
            days_left = None
    opp["days_left"] = days_left
    prize = opp.get("prize_usd") or 0
    hours = opp.get("est_hours") or 10
    # expected value per hour, with a rough win-probability prior by category
    win_p = {"bounty": 0.35, "hackathon": 0.06, "grant": 0.1}.get(
        opp["category"], 0.1)
    ev_per_hour = min(prize, 20000) * win_p / max(hours, 0.5)  # cap outlier prize pools
    skill_text = (opp["title"] + " " + opp.get("summary", "")).lower()
    skill_hits = sum(1 for s in skills if s and s.lower() in skill_text)
    urgency = 0
    if days_left is not None:
        if days_left < 0:
            urgency = -50
        elif days_left <= 3:
            urgency = 12
        elif days_left <= 7:
            urgency = 8
        elif days_left <= 14:
            urgency = 4
    fits_budget = hours <= budget_hours if budget_hours else True
    cat_boost = {"hackathon": 18, "bounty": 14, "grant": 4}.get(opp["category"], 0)
    kw_hits = sum(1 for w in ("hackathon", "bounty", "prize", "reward")
                  if w in skill_text)
    total = round(min(ev_per_hour, 60) + skill_hits * 6 + urgency + cat_boost
                  + min(kw_hits * 4, 12)
                  + (5 if fits_budget else -10), 1)
    opp["score"] = total
    opp["ev_per_hour"] = round(ev_per_hour, 2)
    opp["skill_match"] = skill_hits
    opp["fits_budget"] = fits_budget
    return opp


# ---------- scan pipeline ----------
def fetch_live(skills, categories, window_days):
    tavily = connectors.Tavily()
    out = []
    for cat in categories:
        for template in CATEGORY_QUERIES[cat]:
            query = template.format(skills=" ".join(skills) or "developer")
            data = tavily.search(query)
            for r in data.get("results", []):
                text = f"{r.get('title','')} {r.get('content','')}"
                if EXCLUDE_RE.search(text):
                    continue
                prize = parse_prize(text)
                deadline = parse_deadline(text)
                out.append({
                    "title": r.get("title", "Untitled"), "category": cat,
                    "prize_usd": prize, "deadline": deadline,
                    "est_hours": est_hours(cat, prize),
                    "url": r.get("url", ""), "summary": (r.get("content") or "")[:280],
                    "source": "tavily",
                })
    return out


def dedupe_and_remember(opps):
    """Pinecone semantic memory when configured; local TF-cosine otherwise."""
    pinecone = connectors.Pinecone()
    seen = load_seen()
    kept, dropped = [], 0
    for opp in opps:
        text = f"{opp['title']}. {opp.get('summary','')}"
        opp_id = hashlib.sha1((opp["url"] or opp["title"]).encode()).hexdigest()[:16]
        opp["id"] = opp_id
        duplicate_of, seen_before = None, False
        if pinecone.mode != "off":
            try:
                hits = pinecone.search_similar(text)
                for h in hits:
                    if h["score"] >= 0.92 and h["url"] != opp["url"]:
                        duplicate_of = h["title"]
                    if h["url"] == opp["url"]:
                        seen_before = True
            except Exception as e:  # gateway/index not ready -> local fallback
                opp["pinecone_error"] = str(e)[:160]
        if duplicate_of is None:
            vec = tokens(text)
            for prev in kept:
                if cosine(vec, tokens(prev["title"] + " " + prev.get("summary", ""))) >= 0.45:
                    duplicate_of = prev["title"]
                    break
            if any(s["url"] == opp["url"] for s in seen):
                seen_before = True
        opp["seen_before"] = seen_before
        if duplicate_of:
            dropped += 1
            continue
        kept.append(opp)
        if pinecone.mode != "off" and "pinecone_error" not in opp:
            try:
                pinecone.remember(opp_id, text, opp["title"], opp["url"])
            except Exception as e:
                opp["pinecone_error"] = str(e)[:160]
        if not seen_before:
            seen.append({"url": opp["url"], "title": opp["title"],
                         "at": datetime.now(timezone.utc).isoformat()})
    save_seen(seen)
    return kept, dropped


def scan(payload):
    skills = [s.strip() for s in str(payload.get("skills", "")).split(",") if s.strip()]
    budget = float(payload.get("budget_hours") or 20)
    window = int(payload.get("window_days") or 30)
    categories = [c for c in payload.get("categories", list(CATEGORY_QUERIES))
                  if c in CATEGORY_QUERIES] or list(CATEGORY_QUERIES)
    mode = connectors.status()
    if mode["tavily"] != "off" and not payload.get("demo"):
        try:
            raw, source = fetch_live(skills, categories, window), "tavily"
        except Exception as e:
            raw, source = demo_opportunities(), f"demo (tavily error: {str(e)[:120]})"
    else:
        raw, source = demo_opportunities(), "demo"
    raw = [o for o in raw if o["category"] in categories
           and not EXCLUDE_RE.search(o["title"] + " " + o.get("summary", ""))]
    kept, dropped = dedupe_and_remember(raw)
    today = datetime.now(timezone.utc).date()
    results = []
    for opp in kept:
        score(opp, skills, budget)
        if opp["days_left"] is not None and not (0 <= opp["days_left"] <= window):
            continue
        results.append(opp)
    results.sort(key=lambda o: o["score"], reverse=True)
    # Patrol mode: the agent diffs against everything it has ever seen
    # (seen.json / Pinecone) and only reports what is NEW since last patrol.
    patrol = bool(payload.get("patrol") or payload.get("only_new"))
    new_results = [o for o in results if not o.get("seen_before")]
    seen_before_count = len(results) - len(new_results)
    shown = new_results if patrol else results
    state = load_state()
    state["last_scan"] = {
        "at": datetime.now(timezone.utc).isoformat(),
        "source": source, "patrol": patrol,
        "count": len(results), "new_count": len(new_results),
        "seen_before_count": seen_before_count,
        "duplicates_dropped": dropped,
        "skills": skills, "budget_hours": budget, "window_days": window,
        "top": [{k: o.get(k) for k in
                 ("title", "category", "prize_usd", "deadline", "days_left",
                  "est_hours", "score", "ev_per_hour", "url", "summary",
                  "seen_before")}
                for o in results[:15]],
    }
    save_state(state)
    return {"source": source, "connectors": mode, "duplicates_dropped": dropped,
            "patrol": patrol, "new_count": len(new_results),
            "seen_before_count": seen_before_count,
            "count": len(shown), "total_count": len(results),
            "opportunities": shown}


# ---------- daily brief export (Box) ----------
def build_brief(opportunities, meta=None):
    meta = meta or {}
    today = datetime.now(timezone.utc).date().isoformat()
    lines = [
        f"# Bounty Radar daily brief — {today}",
        "",
        f"Source: {meta.get('source', 'scan')} · "
        f"{meta.get('new_count', '?')} new · "
        f"{meta.get('duplicates_dropped', '?')} duplicates dropped · "
        f"connectors: {json.dumps(connectors.status())}",
        "",
        "| Score | Prize | Deadline | Category | Opportunity |",
        "|---:|---:|---|---|---|",
    ]
    for o in opportunities:
        title = (o.get("title") or "").replace("|", "/")
        lines.append(
            f"| {o.get('score')} | ${o.get('prize_usd') or 0:,.0f} | "
            f"{o.get('deadline') or '?'} ({o.get('days_left')}d) | "
            f"{o.get('category')} | [{title}]({o.get('url')}) |")
    lines += ["", "_Generated by Bounty Radar, a personal agent on a Fly Sprite._"]
    return "\n".join(lines) + "\n"


def export_to_box(payload):
    opps = payload.get("opportunities")
    meta = {}
    if not opps:
        last = load_state().get("last_scan") or {}
        opps, meta = last.get("top", []), last
    today = datetime.now(timezone.utc).date().isoformat()
    filename = f"bounty-brief-{today}.md"
    brief = build_brief(opps, meta)
    result = connectors.Box().upload_markdown(filename, brief)
    result.update({"filename": filename, "box_mode": connectors.Box().mode,
                   "opportunities": len(opps)})
    if not result.get("uploaded"):
        result["brief_preview"] = brief[:800]
    state = load_state()
    state["last_export"] = {"at": datetime.now(timezone.utc).isoformat(),
                            **{k: result.get(k) for k in
                               ("filename", "uploaded", "url", "error")}}
    save_state(state)
    return result


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/health":
            self._send(200, {"ok": True, "connectors": connectors.status(),
                             "demo_mode": connectors.Tavily().mode == "off"})
        elif self.path == "/api/evidence":
            self._send(200, evidence())
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"error": "bad json"})
        if self.path == "/api/scan":
            self._send(200, scan(payload))
        elif self.path == "/api/track":
            opp = payload.get("opportunity") or {}
            title = f"[Bounty Radar] {opp.get('title','Opportunity')}"
            body = (f"**Prize:** ${opp.get('prize_usd') or '?'}\n"
                    f"**Deadline:** {opp.get('deadline') or 'unknown'} "
                    f"({opp.get('days_left')} days left)\n"
                    f"**Est. effort:** {opp.get('est_hours')}h · "
                    f"**ROI score:** {opp.get('score')}\n"
                    f"**Link:** {opp.get('url')}\n\n{opp.get('summary','')}\n\n"
                    f"_Tracked by Bounty Radar on Fly Sprites._")
            result = connectors.GitHub().create_issue(title, body)
            if result.get("url"):
                state = load_state()
                tracked = state.get("tracked", [])
                tracked.append({"title": opp.get("title"), "url": result["url"],
                                "created": result.get("created", False),
                                "at": datetime.now(timezone.utc).isoformat()})
                state["tracked"] = tracked[-50:]
                save_state(state)
            self._send(200, result)
        elif self.path == "/api/export-box":
            self._send(200, export_to_box(payload))
        else:
            self._send(404, {"error": "not found"})


if __name__ == "__main__":
    print(f"Bounty Radar on :{PORT} connectors={connectors.status()}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
