#!/usr/bin/env python3
"""update_site.py — VPS で今季の試合ページ・順位表・選手ページを作り直して push する

PC の `update_season.py`（PC ごと失われた、2026-11）の置き換え。

    sudo -u nba /opt/nba/venv/bin/python -I tools/vps/update_site.py
    ... update_site.py --no-commit     # 作るだけ（commit / push しない）
    ... update_site.py --no-fetch      # 取得せず、手元のキャッシュから作り直す

手順

  1. fetch_hist.py            nba_api から取得して nba_hist.duckdb を組む（ロックの外。長い）
  2. build_schedule.py        今季の日程（game_schedule）
  3. fetch_rosters.py         今季のロスター（team_roster）
  ---- ここから site-git.lock を取る（publish_reports.py と同じロック）
  4. git pull --ff-only
  5. build_page1.py           teams / schedule / standings / team_stats / season_players / rosters
  6. build_games.py           まだ無い試合のページ + games_index / market（NBA_LIVE_LOCAL=1）
  7. build_players.py         players/*.json
  8. 過去の季の先発数を引き継ぐ（下の keep_past_gs）
  9. stamp_assets.py → 変わっていれば commit / push

★ model.json（モデルの予測）は作らない。predict_upcoming.py が PC ごと失われたため、
  最後の値が据え置かれる（build_page1.py は表が無ければ触らない）。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
REPO = TOOLS.parent
OUT = REPO / "public" / "data1"
HIST = Path(os.environ.get("NBA_HIST_DIR") or "/opt/nba/hist")
LOCK = Path(os.environ.get("NBA_SITE_LOCK") or "/opt/nba/tmp/site-git.lock")
PY = sys.executable
SEASON = "2026-27"
DIST3 = ("2023-24", "2025-26")      # build_players.py と同じ（r3 は DIST3[0] 以降すべて）


def say(*a):
    print(*a, flush=True)


def run(args, **kw):
    say("\n$ " + " ".join(str(x) for x in args))
    r = subprocess.run([str(x) for x in args], cwd=REPO, **kw)
    if r.returncode != 0:
        raise SystemExit("failed (%d): %s" % (r.returncode, " ".join(map(str, args))))


def git(*args, check=True):
    r = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, timeout=300)
    if check and r.returncode != 0:
        sys.stderr.write((r.stdout or "")[-2000:] + (r.stderr or "")[-2000:])
        raise SystemExit("failed: git %s" % " ".join(args))
    return r


def keep_past_gs():
    """過去の季の先発数（gs）を、作り直す前の JSON から引き継ぐ。

    ★ VPS の DB には今季ぶんの先発しか無い（player_track を全試合取り直すと
      数千回の呼び出しになる）。build_players.py は過去の季を gs = null で書くので、
      HEAD の同じ選手・同じ季・同じ種別の行から gs を戻し、通算と直近 3 季の
      gs を季の行の合計で付け直す（PC 版でも通算の gs は季の合計だった）。
    """
    n_row = n_file = 0
    for p in sorted((OUT / "players").glob("*.json")):
        rel = "public/data1/players/" + p.name
        r = git("show", "HEAD:" + rel, check=False)
        if r.returncode != 0:
            continue
        old = json.loads(r.stdout)
        prev = {(s["y"], s["st"]): s.get("gs") for s in old.get("seasons") or []}
        cur = json.loads(p.read_text(encoding="utf-8"))
        changed = False
        for s in cur.get("seasons") or []:
            if s["y"] != SEASON and s.get("gs") is None and prev.get((s["y"], s["st"])) is not None:
                s["gs"] = prev[(s["y"], s["st"])]
                n_row += 1
                changed = True
        reg = [s for s in cur.get("seasons") or [] if s["st"] == "R"]

        def tot(rows):
            v = [s.get("gs") for s in rows]
            return None if not v or any(x is None for x in v) else sum(v)
        if cur.get("career") is not None:
            g = tot(reg)
            changed |= cur["career"].get("gs") != g
            cur["career"]["gs"] = g
        if cur.get("r3") is not None:
            # ★ build_players.py の r3 は `y >= DIST3[0]` で、今季も含む（上限なし）
            g = tot([s for s in reg if s["y"] >= DIST3[0]])
            changed |= cur["r3"].get("gs") != g
            cur["r3"]["gs"] = g
        if changed:
            p.write_text(json.dumps(cur, ensure_ascii=False, separators=(",", ":"),
                                    allow_nan=False), encoding="utf-8")
            n_file += 1
    say("  過去の季の gs を引き継いだ: %d 行 / %d ファイル" % (n_row, n_file))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--no-commit", action="store_true")
    ap.add_argument("--max-games", type=int, default=None)
    a = ap.parse_args()

    db, pdb = HIST / "nba_hist.duckdb", HIST / "nba_hist_pbp.duckdb"
    env = dict(os.environ, NBA_DUCKDB=str(db), NBA_PBP_DUCKDB=str(pdb),
               NBA_LIVE_LOCAL="1", NBA_HIST_DIR=str(HIST),
               # ★ build_players.py は既定が PC のパス（C:\nba\...）。
               #   build_games.py が書き出した VPS 上の JSON を読ませる
               NBA_INJURY_JSON=os.environ.get("NBA_INJURY_JSON")
               or "/opt/nba/reports/injury_games.json")

    t0 = time.time()
    fh = [PY, "-I", HERE / "fetch_hist.py"]
    if a.no_fetch:
        fh.append("--no-fetch")
    if a.max_games is not None:
        fh += ["--max-games", a.max_games]
    run(fh, env=env)
    if not a.no_fetch:
        run([PY, "-I", TOOLS / "build_schedule.py", "--db", db, "--seasons", SEASON,
             "--no-team-schedule"], env=env)
        run([PY, "-I", TOOLS / "fetch_rosters.py", "--db", db, "--season", SEASON], env=env)

    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        for _ in range(60):
            if not (REPO / ".git" / "index.lock").exists():
                break
            time.sleep(5)
        if not a.no_commit:
            git("pull", "--ff-only", "-q")
        # ★ build_* は tools/ を作業ディレクトリにして読み込む（ddi.py を import する）
        run([PY, TOOLS / "build_page1.py", "--db", db], env=env)
        run([PY, TOOLS / "build_games.py"], env=env)
        run([PY, TOOLS / "build_players.py", "--db", db], env=env)
        keep_past_gs()
        run([PY, "-I", TOOLS / "stamp_assets.py"], env=env)

        if a.no_commit:
            say("\n--no-commit: commit しない（%.0f 秒）" % (time.time() - t0))
            return 0
        git("add", "public/data1", "index.html", "js/app.js")
        if git("diff", "--cached", "--quiet", check=False).returncode == 0:
            say("\n変更なし")
            return 0
        idx = json.loads((OUT / "games_index.json").read_text(encoding="utf-8"))
        last = max((g["d"] for g in idx.get("games", [])), default="?")
        msg = "今季の試合ページを更新（%s 時点）" % last
        git("commit", "-q", "-m", msg)
        if git("push", "-q", check=False).returncode != 0:
            git("pull", "--rebase", "-q")
            git("push", "-q")
        say("\n%s（%.0f 秒）" % (msg, time.time() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
