#!/usr/bin/env python3
"""Offline smoke test: demo-mode scan, dedupe, scoring, track link."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
for var in list(os.environ):
    if var.endswith(("_GATEWAY_BASE", "_API_KEY", "_TOKEN")):
        del os.environ[var]
os.environ["GITHUB_REPO"] = "example/bounty-radar"

import app  # noqa: E402
import connectors  # noqa: E402

result = app.scan({"skills": "python, javascript", "budget_hours": 20,
                   "window_days": 30,
                   "categories": ["hackathon", "bounty", "grant", "giveaway"]})
assert result["source"] == "demo", result["source"]
assert result["count"] >= 6, result["count"]
assert result["duplicates_dropped"] >= 1, "near-duplicate demo row must collapse"
scores = [o["score"] for o in result["opportunities"]]
assert scores == sorted(scores, reverse=True), "must be ranked by score"
top = result["opportunities"][0]
assert top["days_left"] is not None and top["ev_per_hour"] >= 0
track = connectors.GitHub().create_issue("[Bounty Radar] test", "body")
assert track["url"].startswith("https://github.com/example/bounty-radar/issues/new")
print(f"OK count={result['count']} dropped={result['duplicates_dropped']} "
      f"top={top['title']!r} score={top['score']}")
for o in result["opportunities"]:
    print(f"  {o['score']:>6}  ${o['prize_usd']:>6}  {o['days_left']}d  {o['title']}")
