"""live_derive.py — 公開 live JSON（cdn.nba.com）の box / PBP から、試合単位の表を作る

PC の `nba_pbp.duckdb` にあった派生表（作ったスクリプトは PC ごと失われた）を、
nba_api の live エンドポイントから作り直す。`fetch_hist.py` から使う。

    player_quarter_fixed  クォーター別の選手成績（アシストは除く。build_games が PBP から拾う）
    team_quarter          クォーター別のチーム得点（延長を含む）
    player_stint          出場区間（秒）。PBP の交代から組む
    stint_game_qc         上の検算（列名は PC と同じ `合格`）
    pbp                   build_games が読む列だけ（得点推移とアシストの名前）

★ 時刻は試合開始からの経過秒。Q1-4 は 720 秒、延長は 300 秒。
★ ここでの数え方は live box の合計と**完全一致**することを `check_totals()` で確かめる。
  合わない選手が出た試合は、その旨を返すだけで落とさない（数字は box が正）。
"""

from __future__ import annotations

import re

STAT_KEYS = ("pts", "fga", "fgm", "fg3a", "fg3m", "fta", "ftm",
             "oreb", "dreb", "reb", "tov", "pf", "stl", "blk")

# 個人ファウル（box の foulsPersonal）に数えないもの
NOT_PF = {"technical", "double technical", "defensive 3 second", "delay"}


def plen(period: int) -> int:
    return 720 if period <= 4 else 300


def plo(period: int) -> float:
    return (period - 1) * 720 if period <= 4 else 2880 + (period - 5) * 300


def clock_s(clock: str) -> float | None:
    """'PT11M26.00S' -> 残り秒"""
    m = re.match(r"PT(\d+)M([\d.]+)S", clock or "")
    return int(m.group(1)) * 60 + float(m.group(2)) if m else None


def elapsed(period: int, clock: str) -> float | None:
    r = clock_s(clock)
    return None if r is None else round(plo(period) + plen(period) - r, 1)


def box_seconds(minutes: str) -> float:
    """'PT36M06.00S' -> 2166.0"""
    m = re.match(r"PT(\d+)M([\d.]+)S", minutes or "")
    return int(m.group(1)) * 60 + float(m.group(2)) if m else 0.0


def _teams(box: dict) -> dict:
    g = box["game"]
    return {t["teamId"]: t for t in (g["homeTeam"], g["awayTeam"])}


def _actions(pbp: dict) -> list:
    """時系列順。★ orderNumber だけでは並ばない（後から直された動作が後ろに来る）。
    ピリオド → 残り時間の多い順 → orderNumber の順に並べる"""
    a = pbp["game"]["actions"]
    return sorted(a, key=lambda x: (x["period"], -(clock_s(x.get("clock")) or 0),
                                    x.get("orderNumber") or x["actionNumber"]))


# ------------------------------------------------------------ クォーター別

def quarter_stats(box: dict, pbp: dict, stint_rows: list | None = None):
    """-> (player_rows, team_rows)

    player_rows: dict(team_id, period, person_id, **STAT_KEYS)
    team_rows:   dict(team_id, period, pts)

    ★ 出場したが記録が 1 つも無いピリオドは、`stint_rows`（出場区間）があれば
      0 の行を作る。PC 版の表もそうなっていた（無いと画面の一覧から消える）。
    ★ 試合合計は box と完全に一致するが、ピリオドへの振り分けは stats 版と
      ごくまれにずれる（21 試合で 34 / 1,500 行。リバウンドとファウルの帰属）。
    """
    teams = _teams(box)
    pteam = {p["personId"]: tid for tid, t in teams.items() for p in t["players"]}
    acc: dict = {}

    def add(pid, per, k, v=1):
        tid = pteam.get(pid)
        if tid is None:
            return
        r = acc.setdefault((tid, per, pid), dict.fromkeys(STAT_KEYS, 0))
        r[k] += v

    tq: dict = {}
    for x in _actions(pbp):
        t, per, pid = x["actionType"], x["period"], x.get("personId") or 0
        made = x.get("shotResult") == "Made"
        if t in ("2pt", "3pt"):
            add(pid, per, "fga")
            if t == "3pt":
                add(pid, per, "fg3a")
            if made:
                v = 3 if t == "3pt" else 2
                add(pid, per, "fgm")
                add(pid, per, "pts", v)
                if t == "3pt":
                    add(pid, per, "fg3m")
                if x.get("teamId"):
                    tq[(x["teamId"], per)] = tq.get((x["teamId"], per), 0) + v
        elif t == "freethrow":
            add(pid, per, "fta")
            if made:
                add(pid, per, "ftm")
                add(pid, per, "pts")
                if x.get("teamId"):
                    tq[(x["teamId"], per)] = tq.get((x["teamId"], per), 0) + 1
        elif t == "rebound" and pid:
            k = "oreb" if x.get("subType") == "offensive" else "dreb"
            add(pid, per, k)
            add(pid, per, "reb")
        elif t == "turnover" and pid:
            add(pid, per, "tov")
        elif t == "steal" and pid:
            add(pid, per, "stl")
        elif t == "block" and pid:
            add(pid, per, "blk")
        elif t == "foul" and pid and (x.get("subType") or "").lower() not in NOT_PF:
            add(pid, per, "pf")
    for r in stint_rows or []:
        if r["t_out"] - r["t_in"] <= 0:
            continue
        per = next(p for p in range(1, 20) if r["t_in"] < plo(p) + plen(p))
        acc.setdefault((r["team_id"], per, r["person_id"]), dict.fromkeys(STAT_KEYS, 0))
    prow = [dict(team_id=k[0], period=k[1], person_id=k[2], **v)
            for k, v in sorted(acc.items())]
    # 得点が 0 のピリオドも行を作る（延長で片方が無得点など）
    nper = max([x["period"] for x in pbp["game"]["actions"]] or [4])
    trow = [dict(team_id=tid, period=p, pts=tq.get((tid, p), 0))
            for tid in teams for p in range(1, nper + 1)]
    return prow, trow


def check_totals(box: dict, prow: list) -> list:
    """クォーター別の合計が box と合わない (person_id, 列, pbp, box) を返す"""
    tot: dict = {}
    for r in prow:
        d = tot.setdefault(r["person_id"], dict.fromkeys(STAT_KEYS, 0))
        for k in STAT_KEYS:
            d[k] += r[k]
    m = {"pts": "points", "fga": "fieldGoalsAttempted", "fgm": "fieldGoalsMade",
         "fg3a": "threePointersAttempted", "fg3m": "threePointersMade",
         "fta": "freeThrowsAttempted", "ftm": "freeThrowsMade",
         "oreb": "reboundsOffensive", "dreb": "reboundsDefensive",
         "reb": "reboundsTotal", "tov": "turnovers", "pf": "foulsPersonal",
         "stl": "steals", "blk": "blocks"}
    bad = []
    for t in _teams(box).values():
        for p in t["players"]:
            s = p.get("statistics") or {}
            got = tot.get(p["personId"], dict.fromkeys(STAT_KEYS, 0))
            for k, bk in m.items():
                if bk in s and int(s[bk] or 0) != got[k]:
                    bad.append((p["personId"], k, got[k], int(s[bk] or 0)))
    return bad


# ------------------------------------------------------------ 出場区間

def stints(box: dict, pbp: dict):
    """-> (rows, ok, why)

    rows: dict(team_id, person_id, t_in, t_out)。ピリオドごとに区切る
    ok:   検算に通ったか。通らない試合は出さない（build_games が rotation に回す）

    ピリオド開始の 5 人は「そのピリオドで最初に現れたのが交代で入る動作ではない選手」。
    動作が 1 つも無いままフル出場した選手は拾えないので、5 人に満たないピリオドは
    前のピリオドの終わりにコートにいた選手で埋める（Q1 は box の先発）。
    検算は 2 つ: 常に各チーム 5 人 / 選手ごとの合計が box の出場時間と ±2 秒で一致。
    """
    teams = _teams(box)
    pteam = {p["personId"]: tid for tid, t in teams.items() for p in t["players"]}
    acts = _actions(pbp)
    nper = max([x["period"] for x in acts] or [4])
    rows, on_end = [], {tid: set() for tid in teams}
    for tid, t in teams.items():
        on_end[tid] = {p["personId"] for p in t["players"] if p.get("starter") == "1"}

    for per in range(1, nper + 1):
        pa = [x for x in acts if x["period"] == per]
        first: dict = {}
        for x in pa:
            ids = []
            if x["actionType"] == "substitution":
                ids = [(x.get("personId"), "sub_" + (x.get("subType") or ""))]
            elif x["actionType"] not in ("period", "game", "timeout", "instantreplay"):
                if x["actionType"] == "foul" and \
                        (x.get("subType") or "").lower() in ("technical", "double technical"):
                    pass        # ベンチのテクニカルがある
                else:
                    ids = [(x.get("personId"), "act")]
                    for k in ("assistPersonId", "stealPersonId", "blockPersonId",
                              "foulDrawnPersonId"):
                        if x.get(k):
                            ids.append((x[k], "act"))
            for pid, kind in ids:
                if pid and pid in pteam and pid not in first:
                    first[pid] = kind
        start = {tid: {p for p, k in first.items() if k != "sub_in" and pteam[p] == tid}
                 for tid in teams}
        for tid in teams:
            if len(start[tid]) < 5:
                # 動作の無いフル出場を、直前にコートにいた選手で埋める
                for p in sorted(on_end[tid]):
                    if len(start[tid]) >= 5:
                        break
                    if first.get(p) != "sub_in":
                        start[tid].add(p)
        lo, hi = plo(per), plo(per) + plen(per)
        cur = {tid: {p: lo for p in start[tid]} for tid in teams}
        for x in pa:
            if x["actionType"] != "substitution":
                continue
            pid, tid = x.get("personId"), pteam.get(x.get("personId"))
            if tid is None:
                continue
            t = elapsed(per, x["clock"])
            if x.get("subType") == "out" and pid in cur[tid]:
                rows.append(dict(team_id=tid, person_id=pid,
                                 t_in=cur[tid].pop(pid), t_out=t))
            elif x.get("subType") == "in":
                cur[tid][pid] = t
        for tid in teams:
            for pid, t0 in cur[tid].items():
                rows.append(dict(team_id=tid, person_id=pid, t_in=t0, t_out=hi))
            on_end[tid] = set(cur[tid])

    # ---- 検算
    why = []
    for tid in teams:
        for per in range(1, nper + 1):
            lo, hi = plo(per), plo(per) + plen(per)
            pts = sorted({lo, hi} | {r["t_in"] for r in rows if r["team_id"] == tid
                                     and lo <= r["t_in"] < hi}
                         | {r["t_out"] for r in rows if r["team_id"] == tid
                            and lo < r["t_out"] <= hi})
            for a, b in zip(pts, pts[1:]):
                if b - a < 0.05:
                    continue
                mid = (a + b) / 2
                n = sum(1 for r in rows if r["team_id"] == tid
                        and r["t_in"] <= mid < r["t_out"])
                if n != 5:
                    why.append("Q%d に %d 人" % (per, n))
                    break
    sec: dict = {}
    for r in rows:
        sec[r["person_id"]] = sec.get(r["person_id"], 0) + r["t_out"] - r["t_in"]
    for t in teams.values():
        for p in t["players"]:
            b = box_seconds((p.get("statistics") or {}).get("minutes"))
            if abs(sec.get(p["personId"], 0) - b) > 2:
                why.append("%s %.0f 秒 / box %.0f 秒" % (p.get("nameI"),
                                                         sec.get(p["personId"], 0), b))
    return rows, not why, "; ".join(why[:5])


# ------------------------------------------------------------ PBP（build_games 用）

def pbp_rows(pbp: dict, box: dict | None = None) -> list:
    """build_games.py が読む列だけを、stats の PlayByPlayV3 と同じ名前で返す。

    ★ `action_type = 'Made Shot'` は V3 の呼び方。live は '2pt' / '3pt' と
      shotResult なので、ここで読み替える（AST_SQL がこれで拾う）。
    ★ アシストの名前は live だと `(M. Porter Jr. 1 AST)` の頭文字形。
      AST_SQL は名前で選手を引き当てるので、`assistPersonId` から box の
      正式な氏名に書き換えて、引き当てを確実にする。
    """
    name = {}
    if box:
        for t in _teams(box).values():
            for p in t["players"]:
                name[p["personId"]] = p.get("name")
    out = []
    # ★ live の actionNumber は時系列順ではない（交代などが後から番号を振られる）。
    #   build_games は `order by period, action_number` で得点推移を組むので、
    #   orderNumber で並べた通し番号に振り直す
    for seq, x in enumerate(_actions(pbp), 1):
        t = x["actionType"]
        desc = x.get("description") or ""
        scored = (t in ("2pt", "3pt", "freethrow") and x.get("shotResult") == "Made") \
            or (t == "period" and x["period"] == 1 and x.get("subType") == "start")
        if t in ("2pt", "3pt"):
            t = "Made Shot" if x.get("shotResult") == "Made" else "Missed Shot"
            nm = name.get(x.get("assistPersonId"))
            if nm:
                desc = re.sub(r"\(([^()]+?) (\d+) AST\)", lambda m: "(%s %s AST)"
                              % (nm, m.group(2)), desc)
        out.append(dict(
            action_number=seq, period=x["period"], clock=x["clock"],
            team_id=x.get("teamId") or None, person_id=x.get("personId") or None,
            action_type=t, description=desc,
            # ★ live は全動作に「その時点のスコア」が付く。stats の V3 と同じく
            #   得点した動作にだけ残す（同時刻の動作の並びで推移が前後するのを防ぐ）
            score_home=(x.get("scoreHome") or "") if scored else "",
            score_away=(x.get("scoreAway") or "") if scored else ""))
    return out
