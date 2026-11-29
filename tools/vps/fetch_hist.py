#!/usr/bin/env python3
"""fetch_hist.py — VPS で nba_api から試合ログを取り、PC の nba.duckdb と同じ名前の表を作る

PC（2026-11 に故障）の `nba.duckdb` / `nba_pbp.duckdb` の代わり。ここで作った DB に
既存の `build_page1.py` / `build_games.py` / `build_players.py` をそのまま向ける。

    sudo -u nba /opt/nba/venv/bin/python -I tools/vps/fetch_hist.py
    ... fetch_hist.py --no-fetch      # 取得せず、手元のキャッシュから表だけ作り直す
    ... fetch_hist.py --max-games 20  # 1 回に取る試合数の上限（初回の様子見）

置き場所（NBA_HIST_DIR、既定 /opt/nba/hist）

    cache.duckdb       シーズン単位のログ（取ったものを貯める。過去の季は 1 度だけ取る）
    games/<id>/*.json  試合単位の生データ（box / pbp は live、rot / sum / trk は stats）
    nba_hist.duckdb    build_* が読む表（毎回作り直す。game_schedule と team_roster は残す）
    nba_hist_pbp.duckdb  同上（build_games が `p` として attach する側）

表と出どころ

| 表 | 出どころ | 範囲 |
|---|---|---|
| player_game_base | stats PlayerGameLogs (Base) | レギュラー 2014-15〜 / PO・PlayIn 2021-22〜 |
| player_game_adv | stats PlayerGameLogs (Advanced) | 今季 |
| team_game_adv | stats TeamGameLogs (Advanced) | レギュラー 2014-15〜 |
| player_track | live box の先発（`position` に先発の守備位置） | 今季 |
| game_other_stats / game_arena / game_line_score | live box | 今季 |
| team_track | stats BoxScorePlayerTrackV3 | 今季 |
| game_inactive | stats BoxScoreSummaryV2 (InactivePlayers) | 今季 |
| player_rotation / rotation_game_qc | stats GameRotation | 今季 |
| player_stint / stint_game_qc | live PBP の交代から組む（live_derive.py） | 今季 |
| p.pbp / p.team_quarter / p.player_quarter_fixed | live PBP（live_derive.py） | 今季 |

★ `player_track` は今季ぶんしか無い。過去の季の先発数（gs）は、選手ページの
  既存 JSON から引き継ぐ（update_site.py の後処理）。全試合の track を取り直すと
  数千回の呼び出しになるため。
★ stats.nba.com は独自ヘッダを足すと無応答になる。nba_api の既定に任せる。
★ 取得間隔は 1.5 秒（build_schedule.py と同じ）。短くしない。
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
import warnings
from pathlib import Path

import duckdb
import pandas as pd

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
sys.path.insert(0, str(HERE))
import live_derive as L  # noqa: E402

HIST = Path(os.environ.get("NBA_HIST_DIR") or "/opt/nba/hist")
CACHE = HIST / "cache.duckdb"
RAW = HIST / "games"
DB = HIST / "nba_hist.duckdb"
PDB = HIST / "nba_hist_pbp.duckdb"

SEASON = "2026-27"
SLEEP = 1.5
SEASONS = ["%d-%02d" % (y, (y + 1) % 100) for y in range(2014, 2027)]
FIRST_PLAYER = "2021-22"          # build_players.py の FIRST

PBASE = ["season_year", "player_id", "player_name", "team_id", "team_abbreviation",
         "game_id", "game_date", "matchup", "wl", "min", "min_sec",
         "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "oreb", "dreb", "reb",
         "ast", "tov", "stl", "blk", "pf", "pts", "plus_minus"]
PADV = ["game_id", "player_id", "usg_pct", "ts_pct", "off_rating", "def_rating"]
TADV = ["season_year", "team_id", "team_abbreviation", "game_id", "game_date",
        "matchup", "wl", "off_rating", "def_rating", "pace", "poss",
        "oreb_pct", "dreb_pct"]


def say(*a):
    print(*a, flush=True)


# ------------------------------------------------------------ 取得の共通部

def call(make, tries=3):
    """nba_api を呼ぶ。失敗したら間をあけて 3 回まで"""
    for k in range(tries):
        try:
            r = make()
            time.sleep(SLEEP)
            return r
        except Exception as e:                                  # noqa: BLE001
            say("    [retry %d] %s: %s" % (k + 1, type(e).__name__, str(e)[:120]))
            time.sleep(SLEEP * (k + 2) * 2)
    return None


def min_sec(m):
    """MIN（小数の分）-> 'M:SS'。PlayerGameLogs に MIN_SEC が無いとき"""
    if m is None or m != m:
        return None
    s = int(round(float(m) * 60))
    return "%d:%02d" % (s // 60, s % 60)


# ------------------------------------------------------------ シーズン単位

def season_keys():
    keys = []
    for s in SEASONS:
        keys.append(("pbase", s, "Regular Season"))
        keys.append(("tadv", s, "Regular Season"))
        if s >= FIRST_PLAYER:
            keys.append(("pbase", s, "Playoffs"))
            keys.append(("pbase", s, "PlayIn"))
    keys.append(("padv", SEASON, "Regular Season"))
    keys.append(("padv", SEASON, "Playoffs"))
    keys.append(("padv", SEASON, "PlayIn"))
    return keys


def fetch_season_logs(cache, refresh_all=False):
    from nba_api.stats.endpoints import playergamelogs, teamgamelogs
    cache.execute("create table if not exists fetched (kind varchar, season varchar, "
                  "stype varchar, n int, fetched_at timestamp)")
    for kind, s, st in season_keys():
        done = cache.execute("select n from fetched where kind=? and season=? and stype=?",
                             [kind, s, st]).fetchall()
        # ★ 過去の季は 1 度取れば動かない。今季だけ毎回取り直す
        # ★ fetchall で読み切る。DuckDB 2 は読み残しがあると次の register() が落ちる
        if done and s != SEASON and not refresh_all:
            continue
        if kind == "tadv":
            ep = lambda: teamgamelogs.TeamGameLogs(               # noqa: E731
                season_nullable=s, season_type_nullable=st,
                measure_type_player_game_logs_nullable="Advanced", timeout=90)
        else:
            ep = lambda: playergamelogs.PlayerGameLogs(           # noqa: E731
                season_nullable=s, season_type_nullable=st,
                measure_type_player_game_logs_nullable=(
                    "Advanced" if kind == "padv" else "Base"), timeout=90)
        r = call(ep)
        if r is None:
            say("  %-5s %s %-14s 取れなかった（次回やり直す）" % (kind, s, st))
            continue
        d = r.get_data_frames()[0]
        d.columns = [c.lower() for c in d.columns]
        tbl = "c_" + kind
        # ★ まだ行われていない種別（今季のプレーオフなど）は 0 行で、列も無いことがある。
        #   取ったことだけ記録して表には入れない（列の型が決まらない表を作らない）
        if len(d):
            if kind == "pbase" and "min_sec" not in d.columns:
                d["min_sec"] = d["min"].map(min_sec)
            cols = {"pbase": PBASE, "padv": PADV, "tadv": TADV}[kind]
            for c in cols:
                if c not in d.columns:
                    d[c] = None
            d = d[cols].copy()
            d["season_fetched"] = s
            d["season_type"] = st
            cache.register("_d", d)
            cache.execute("create table if not exists %s as select * from _d limit 0" % tbl)
            cache.execute("delete from %s where season_fetched=? and season_type=?" % tbl,
                          [s, st])
            cache.execute("insert into %s by name select * from _d" % tbl)
            cache.unregister("_d")
        cache.execute("delete from fetched where kind=? and season=? and stype=?",
                      [kind, s, st])
        cache.execute("insert into fetched values (?,?,?,?,now())", [kind, s, st, len(d)])
        say("  %-5s %s %-14s %6d 行" % (kind, s, st, len(d)))


# ------------------------------------------------------------ 試合単位

def rpath(gid, name):
    return RAW / gid / (name + ".json.gz")


def rsave(gid, name, obj):
    p = rpath(gid, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(p, "wt", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def rload(gid, name):
    p = rpath(gid, name)
    if not p.exists():
        return None
    with gzip.open(p, "rt", encoding="utf-8") as f:
        return json.load(f)


def fetch_games(game_ids, max_games=None, no_stats=False):
    from nba_api.live.nba.endpoints import boxscore, playbyplay
    from nba_api.stats.endpoints import (boxscoreplayertrackv3, boxscoresummaryv2,
                                         boxscoresummaryv3,
                                         gamerotation)
    n = 0
    for gid in game_ids:
        need = [k for k in ("box", "pbp", "rot", "sum", "trk")
                if not rpath(gid, k).exists() and not (no_stats and k in ("rot", "sum", "trk"))]
        if not need:
            continue
        if max_games is not None and n >= max_games:
            say("  上限 %d 試合に達した。残りは次回" % max_games)
            break
        n += 1
        got = []
        if "box" in need:
            r = call(lambda: boxscore.BoxScore(gid, timeout=60).get_dict())
            if not r or r["game"].get("gameStatus") != 3:
                say("  %s box が取れない / 終わっていない" % gid)
                continue
            rsave(gid, "box", r)
            got.append("box")
        if "pbp" in need:
            r = call(lambda: playbyplay.PlayByPlay(gid, timeout=60).get_dict())
            if r:
                rsave(gid, "pbp", r)
                got.append("pbp")
        if "rot" in need:
            r = call(lambda: gamerotation.GameRotation(game_id=gid, timeout=60))
            if r:
                rsave(gid, "rot", r.get_normalized_dict())
                got.append("rot")
        if "sum" in need:
            # ★ 欠場は V3 から取る。V2 は 2025-04 以降の試合で空の応答（JSONDecodeError）を
            #   返すことが多い（2026-11 の VPS で実測）。V3 で取れないときだけ V2 を 1 回試す
            inact = None
            r = call(lambda: boxscoresummaryv3.BoxScoreSummaryV3(game_id=gid, timeout=60), 2)
            if r is not None:
                try:
                    d = r.inactive_players.get_data_frame()
                    inact = [{"TEAM_ID": x.get("teamId"), "PLAYER_ID": x.get("personId"),
                              "FIRST_NAME": x.get("firstName"),
                              "LAST_NAME": x.get("familyName")}
                             for x in d.to_dict("records")]
                except Exception as e:                          # noqa: BLE001
                    say("    [warn] V3 の欠場を読めない: %s" % str(e)[:100])
            if inact is None:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    r = call(lambda: boxscoresummaryv2.BoxScoreSummaryV2(
                        game_id=gid, timeout=60), 1)
                if r is not None:
                    inact = r.get_normalized_dict().get("InactivePlayers", [])
            if inact is not None:
                rsave(gid, "sum", {"InactivePlayers": inact})
                got.append("sum")
        if "trk" in need:
            r = call(lambda: boxscoreplayertrackv3.BoxScorePlayerTrackV3(
                game_id=gid, timeout=60))
            if r:
                frames = r.get_data_frames()
                team = [f for f in frames if "distance" in f.columns
                        and "personId" not in f.columns]
                if team:
                    rsave(gid, "trk", team[0].to_dict("records"))
                    got.append("trk")
        say("  %s %s" % (gid, " ".join(got) or "（何も取れなかった）"))
    return n


# ------------------------------------------------------------ 表を組む

def build_tables(cache, game_ids):
    con = duckdb.connect(str(DB))
    pcon = duckdb.connect(str(PDB))

    def put(c, name, rows_or_df, cols=None):
        d = rows_or_df if isinstance(rows_or_df, pd.DataFrame) \
            else pd.DataFrame(rows_or_df, columns=cols)
        c.register("_t", d)
        c.execute("create or replace table %s as select * from _t" % name)
        c.unregister("_t")
        return len(d)

    # ---- team_dim（30 チーム、種は tools/team_dim.csv）
    con.execute("create or replace table team_dim as select * from read_csv(?, header=true)",
                [str(TOOLS / "team_dim.csv")])
    tri_of = dict(con.execute("select team_id, tri from team_dim").fetchall())

    # ---- シーズン単位（キャッシュから）
    pb = cache.execute("select * from c_pbase").df()
    # ★ 今季は live box の出場時間（秒まで）で min_sec を上書きする
    live_min = {}
    for gid in game_ids:
        box = rload(gid, "box")
        if not box:
            continue
        for t in (box["game"]["homeTeam"], box["game"]["awayTeam"]):
            for p in t["players"]:
                s = L.box_seconds((p.get("statistics") or {}).get("minutes"))
                if s > 0:
                    live_min[(gid, p["personId"])] = "%d:%02d" % (int(s) // 60,
                                                                  int(round(s)) % 60)
    if live_min:
        pb["min_sec"] = [live_min.get((g, p), m) for g, p, m in
                         zip(pb["game_id"], pb["player_id"], pb["min_sec"])]
    say("  player_game_base %8d 行" % put(con, "player_game_base", pb))
    say("  player_game_adv  %8d 行" % put(con, "player_game_adv",
                                         cache.execute("select * from c_padv").df()))
    say("  team_game_adv    %8d 行" % put(con, "team_game_adv",
                                         cache.execute("select * from c_tadv").df()))

    # ---- 試合単位
    track, other, arena, line, inact, rot, rqc, stint, sqc, tt = ([] for _ in range(10))
    pbp, tq, pq = [], [], []
    n_bad = 0
    for gid in game_ids:
        box, pl = rload(gid, "box"), rload(gid, "pbp")
        if not box:
            continue
        g = box["game"]
        arena.append((gid, (g.get("arena") or {}).get("arenaName"),
                      (g.get("arena") or {}).get("arenaCity")))
        for t in (g["homeTeam"], g["awayTeam"]):
            s = t.get("statistics") or {}
            other.append((gid, t["teamTricode"], s.get("pointsInThePaint"),
                          s.get("pointsSecondChance"), s.get("pointsFastBreak"),
                          s.get("pointsFromTurnovers"), s.get("benchPoints")))
            per = {x["period"]: x["score"] for x in t.get("periods") or []}
            line.append((gid, t["teamTricode"], t["teamId"],
                         per.get(1), per.get(2), per.get(3), per.get(4)))
            for p in t["players"]:
                # ★ 出場した全員を入れる。先発は守備位置、控えは ''（PC の track と同じ）。
                #   控えの行が無いと gs が 0 ではなく null になる
                if L.box_seconds((p.get("statistics") or {}).get("minutes")) > 0:
                    track.append((gid, p["personId"], (p.get("position") or "S")
                                  if p.get("starter") == "1" else ""))
        if pl:
            st, ok, why = L.stints(box, pl)
            sqc.append((gid, ok, why))
            if ok:
                stint += [(gid, r["team_id"], r["person_id"], r["t_in"], r["t_out"])
                          for r in st]
            prow, trow = L.quarter_stats(box, pl, st if ok else None)
            bad = L.check_totals(box, prow)
            if bad:
                n_bad += 1
                say("  [warn] %s クォーター別の合計が box と合わない: %s" % (gid, bad[:3]))
            pq += [dict(game_id=gid, **r) for r in prow]
            tq += [dict(game_id=gid, **r) for r in trow]
            pbp += [dict(game_id=gid, **r) for r in L.pbp_rows(pl, box)]
        sm = rload(gid, "sum")
        for x in (sm or {}).get("InactivePlayers", []):
            inact.append((gid, x.get("TEAM_ID"), x.get("FIRST_NAME"), x.get("LAST_NAME")))
        rt = rload(gid, "rot")
        if rt:
            secs = {}
            for side in ("AwayTeam", "HomeTeam"):
                for x in rt.get(side, []):
                    a, b = x["IN_TIME_REAL"] / 10.0, x["OUT_TIME_REAL"] / 10.0
                    rot.append((gid, x["TEAM_ID"], x["PERSON_ID"], a, b))
                    secs[x["PERSON_ID"]] = secs.get(x["PERSON_ID"], 0) + b - a
            ok = bool(secs) and all(
                abs(secs.get(p["personId"], 0)
                    - L.box_seconds((p.get("statistics") or {}).get("minutes"))) <= 2
                for t in (g["homeTeam"], g["awayTeam"]) for p in t["players"])
            rqc.append((gid, ok))
        tk = rload(gid, "trk")
        for x in tk or []:
            tt.append((gid, x.get("teamTricode"), x.get("distance"), x.get("touches"),
                       x.get("passes"), x.get("contestedFieldGoalsAttempted"),
                       x.get("defendedAtRimFieldGoalsAttempted"),
                       x.get("defendedAtRimFieldGoalsMade")))

    say("  player_track     %8d 行" % put(con, "player_track", track,
                                          ["game_id", "person_id", "position"]))
    put(con, "game_other_stats", other,
        ["game_id", "team_tricode", "points_in_the_paint", "points_second_chance",
         "points_fast_break", "points_from_turnovers", "bench_points"])
    put(con, "game_arena", arena, ["game_id", "arena_name", "arena_city"])
    put(con, "game_line_score", line,
        ["game_id", "team_tricode", "team_id", "period1_score", "period2_score",
         "period3_score", "period4_score"])
    say("  game_inactive    %8d 行" % put(con, "game_inactive", inact,
                                          ["game_id", "team_id", "first_name", "family_name"]))
    put(con, "player_rotation", rot, ["game_id", "team_id", "person_id", "t_in", "t_out"])
    put(con, "rotation_game_qc", rqc, ["game_id", "ok"])
    # ★ ページを作ってよい試合。box / pbp / 欠場（sum）が揃ったものだけ。
    #   build_games.py は一度書いたページを作り直さないので、半端な材料で書かせない
    ready = [(gid,) for gid in game_ids
             if all(rpath(gid, k).exists() for k in ("box", "pbp", "sum"))]
    say("  game_ready       %8d 試合" % put(con, "game_ready", ready, ["game_id"]))
    put(con, "player_stint", stint, ["game_id", "team_id", "person_id", "t_in", "t_out"])
    put(con, "stint_game_qc", sqc, ["game_id", "合格", "why"])
    put(con, "team_track", tt,
        ["game_id", "team_tricode", "distance", "touches", "passes",
         "contested_field_goals_attempted", "defended_at_rim_field_goals_attempted",
         "defended_at_rim_field_goals_made"])
    say("  出場区間 PBP 合格 %d / %d、rotation 合格 %d / %d、track %d 試合"
        % (sum(1 for x in sqc if x[1]), len(sqc), sum(1 for x in rqc if x[1]), len(rqc),
           len(tt) // 2))
    put(pcon, "pbp", pd.DataFrame(pbp))
    put(pcon, "team_quarter", pd.DataFrame(tq))
    put(pcon, "player_quarter_fixed", pd.DataFrame(pq))
    say("  p.pbp %d 行 / クォーター別 %d 行（box と合わない試合 %d）"
        % (len(pbp), len(pq), n_bad))
    con.close()
    pcon.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-fetch", action="store_true", help="取得しない（表だけ作り直す）")
    ap.add_argument("--no-stats", action="store_true",
                    help="試合単位の stats（rot / sum / trk）を取らない")
    ap.add_argument("--max-games", type=int, default=None)
    ap.add_argument("--refresh-all", action="store_true",
                    help="過去の季のシーズンログも取り直す")
    a = ap.parse_args()

    HIST.mkdir(parents=True, exist_ok=True)
    cache = duckdb.connect(str(CACHE))
    if not a.no_fetch:
        say("== シーズン単位のログ")
        fetch_season_logs(cache, a.refresh_all)
    have = {r[0] for r in cache.execute(
        "select table_name from information_schema.tables").fetchall()}
    if not {"c_pbase", "c_tadv"} <= have:
        say("シーズンログがまだ無い（stats.nba.com に届かなかった？）。中止する")
        return 1
    if "c_padv" not in have:
        cache.execute("create table c_padv (game_id varchar, player_id bigint, "
                      "usg_pct double, ts_pct double, off_rating double, "
                      "def_rating double, season_fetched varchar, season_type varchar)")
    gids = [r[0] for r in cache.execute(
        "select distinct game_id from c_tadv where season_fetched = ? order by 1",
        [SEASON]).fetchall()]
    if not a.no_fetch:
        say("== 試合単位（今季 %d 試合）" % len(gids))
        fetch_games(gids, a.max_games, a.no_stats)
    say("== 表を組む -> %s" % DB)
    build_tables(cache, gids)
    cache.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
