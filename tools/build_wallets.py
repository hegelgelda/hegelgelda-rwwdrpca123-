#!/usr/bin/env python3
"""build_wallets.py — 板のサイトの約定から、wallet 別の NBA moneyline の成績を作る

    python tools/build_wallets.py                     # 板のサイトを読み、変わっていれば作り直す
    python tools/build_wallets.py --force             # 変わっていなくても作り直す
    python tools/build_wallets.py --cache DIR         # td の控えの置き場所

入力
  - 板のサイト（NBA_BOOKS_URL、既定 https://hegelgelda-nba-books.pages.dev）の
    index.json と td/<id>.td.bin.gz。新しい約定の取得・dRPC はしない。
  - 本体の public/data1/games_index.json（今季の試合の一覧）

★ 試合の数・日付・期間は直書きしない。処理のたびに板の index.json に載っている
  試合をすべて候補にし、games_index.json と（日付・アウェイ・ホーム）が一致する
  試合だけを「今季」とする。プレシーズンは一覧に無いので自動で外れる。
  プレーオフ・プレーイン・カップ決勝も、一覧と板の両方に載れば自動で入る。

td の控え（--cache / NBA_BOOKS_CACHE）
  td/<id>.td.bin.gz と built_at.json。板の index.json の built_at が控えと
  違う試合、控えに無い試合だけを取りにいく。

出力（public/data1/wallets/）
  summary.json   全体の数字・試合の表・日ごとの動向・定義と閾値
  list.json      全 wallet の一覧（列ごとの配列）
  d/<xx>.json    wallet の詳細。住所の 0x の次の 2 文字で 256 に分ける

式（板のビューアーの「wallet 別収支」と同じ）
  maker の持ち高の変化 q = +株数（maker が bid）/ −株数（ask）。taker は −q。
  1 件の損益 = q ×（outcome0 の払い戻し − outcome0 の値段）− taker の手数料。
  試合前・試合中・試合後は、約定の時刻を tip・試合終了（end + 999ms）と比べて分ける。
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shutil
import struct
import sys
import tempfile
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
DATA = REPO / "public" / "data1"
OUT = DATA / "wallets"
BOOKS_URL = (os.environ.get("NBA_BOOKS_URL") or "https://hegelgelda-nba-books.pages.dev").rstrip("/")
CACHE = Path(os.environ.get("NBA_BOOKS_CACHE") or (Path.home() / ".cache" / "nba_books"))

# ---- 閾値（summary.json の defs にも書き出す。変えるのはここだけ）
LIST_MIN_GAMES = 10        # 一覧で最初に見せる最低の試合数
MARK_MIN_GAMES = 10        # maker 型・taker 型の印を付ける最低の試合数
MAKER_TYPE = 0.90          # maker の割合（約定の件数）がこれ以上 → maker 型
TAKER_TYPE = 0.10          # maker の割合がこれ以下 → taker 型
BIG_TOP = 100              # 取引額の上位何位までを大口とするか
REGULAR_SHARE = 0.80       # 対象の試合のうち、これ以上に出てくる → 常連
FLAT = 0.01                # これより小さい持ち高（株）は持っていない扱い
DAILY_TOP = 5              # 日ごとの上位・下位の数
TREND_TOP = 10             # 日ごとの取引額の推移を出す大口の数
# 取引所の仕組みの側の住所（Polymarket）。利用者ではないので印を付ける
EXCHANGE = {
    "0x4bfb41d5b3570defd03c39a9a4d8de6bd8b8982e": "CTF Exchange",
    "0xc5d563a36ae78145c45a50134d48a1215220f80a": "NegRisk CTF Exchange",
    "0xd91e80cf2e7be2e162c6513ced06f1dd0da35296": "NegRisk Adapter",
    "0x4d97dcd97ec945f40cf65f87097ace5ea0476045": "CTF",
}
MARKS = [(1, "maker型"), (2, "taker型"), (4, "大口"), (8, "常連"), (16, "取引所")]
# 取引の時間帯（取引額を入れる箱）。tip からの時間で分ける
TIMING = ["24h超前", "6–24h前", "1–6h前", "1h以内", "試合中", "試合後"]

DT = {"<u2": "<u2", "<i4": "<i4", "<u4": "<u4", "<f8": "<f8", "<f4": "<f4",
      "|u1": "u1", "<i2": "<i2"}
NEED = ["f_t", "f_fee", "f_p", "f_sh", "f_mb", "f_mk", "f_tk"]


def log(*a):
    print(*a, flush=True)


def fetch(url: str, tries: int = 4) -> bytes:
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "nba-site-build"})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            if i == tries - 1:
                raise
            log(f"  ! {url} {e} … 再試行")
            time.sleep(2 * (i + 1))
    raise RuntimeError("unreachable")


def read_td(path: Path) -> dict:
    b = gzip.decompress(path.read_bytes())
    if b[:4] != b"TD01":
        raise ValueError(f"{path.name}: TD01 ではない")
    hl = struct.unpack("<I", b[4:8])[0]
    h = json.loads(b[8:8 + hl])
    x = dict(h)
    arr = {a["name"]: a for a in h["arrays"]}
    for k in NEED:
        a = arr[k]
        x[k] = np.frombuffer(b, dtype=DT[a["dtype"]], count=a["length"],
                             offset=8 + hl + a["offset"])
    return x


def sync_cache(games: list[dict], cache: Path) -> None:
    """板の built_at と違う / 無い td だけを取りにいく"""
    (cache / "td").mkdir(parents=True, exist_ok=True)
    mp = cache / "built_at.json"
    meta = json.loads(mp.read_text()) if mp.exists() else {}
    got = 0
    for g in games:
        p = cache / "td" / f"{g['id']}.td.bin.gz"
        if p.exists() and meta.get(g["id"]) == g.get("built_at"):
            continue
        body = fetch(f"{BOOKS_URL}/td/{g['id']}.td.bin.gz")
        tmp = p.with_suffix(".part")
        tmp.write_bytes(body)
        tmp.replace(p)
        meta[g["id"]] = g.get("built_at")
        got += 1
        if got % 20 == 0:
            mp.write_text(json.dumps(meta, sort_keys=True))
            log(f"  td を {got} 本取り込んだ")
    mp.write_text(json.dumps(meta, sort_keys=True))
    log(f"  td: 取り込み {got} 本 / 対象 {len(games)} 試合")


def r2(v):
    return round(float(v), 2)


def r4(v):
    return round(float(v), 4)


def game_stats(x: dict, tip: int, end: int):
    """1 試合ぶん。wallet の番号ごとの集計と、tip の時点の outcome0 の値段を返す"""
    t = x["f_t"]
    p = x["f_p"].astype(np.float64) / 1000.0
    s = x["f_sh"].astype(np.float64)
    fee = x["f_fee"].astype(np.float64)
    qm = np.where(x["f_mb"] == 1, s, -s)
    w0 = float(x["win0"])
    nW = len(x["wallets"])
    tip_ms, end_ms = tip * 1000, end * 1000 + 999

    # tip の時点の値段 = tip より前の最後の約定。無ければ最初の約定
    pre_i = np.nonzero(t < tip_ms)[0]
    if len(pre_i):
        p_tip = float(p[pre_i[np.argmax(t[pre_i])]])
    elif len(t):
        p_tip = float(p[np.argmin(t)])
    else:
        p_tip = None

    # 1 約定 = maker の脚 + taker の脚
    w = np.concatenate([x["f_mk"], x["f_tk"]]).astype(np.int64)
    q = np.concatenate([qm, -qm])
    pp = np.concatenate([p, p])
    tt = np.concatenate([t, t])
    ss = np.concatenate([s, s])
    ff = np.concatenate([np.zeros_like(fee), fee])
    ism = np.concatenate([np.ones(len(t)), np.zeros(len(t))])
    v = q * (w0 - pp) - ff
    seg = np.where(tt < tip_ms, 0, np.where(tt <= end_ms, 1, 2))
    pa = np.where(q > 0, pp, 1.0 - pp)          # その wallet が買った側の値段
    vol = ss * pa
    hb = (tip_ms - tt) / 3.6e6                   # tip の何時間前か
    tb = np.where(seg == 1, 4, np.where(seg == 2, 5,
         np.where(hb > 24, 0, np.where(hb > 6, 1, np.where(hb > 1, 2, 3)))))

    bc = lambda a: np.bincount(w, weights=a, minlength=nW)  # noqa: E731
    o = {
        "n": np.bincount(w, minlength=nW).astype(np.float64),
        "nm": bc(ism),
        "pnl": bc(v), "fee": bc(ff), "vol": bc(vol), "volm": bc(vol * ism),
        "pre": bc(v * (seg == 0)), "game": bc(v * (seg == 1)), "post": bc(v * (seg == 2)),
        "qend": bc(q), "qtip": bc(q * (tt < tip_ms)),
        "s1": bc(ss), "s2": bc(ss * ss), "s3": bc(ss ** 3),
        "p1": bc(pa), "p2": bc(pa * pa), "sp1": bc(ss * pa), "sp2": bc(ss * pa * pa),
        "tb": np.stack([bc(vol * (tb == k)) for k in range(6)], axis=1),
    }
    first = np.full(nW, np.inf)
    last = np.full(nW, -np.inf)
    np.minimum.at(first, w, tt)
    np.maximum.at(last, w, tt)
    o["first"], o["last"] = first, last
    return o, p_tip, w0


def side_value(q: float, p0: float | None, w0: float):
    """持ち高 q（outcome0 の株、負なら outcome1 を |q| 株）の、tip と決着の評価額"""
    if abs(q) < FLAT:
        return 0.0, 0.0
    if q > 0:
        return q * (p0 if p0 is not None else 0.0), q * w0
    return -q * (1 - p0 if p0 is not None else 0.0), -q * (1 - w0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", type=Path, default=CACHE)
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--force", action="store_true", help="板が変わっていなくても作り直す")
    a = ap.parse_args()

    log(f"板のサイト: {BOOKS_URL}")
    bix = json.loads(fetch(f"{BOOKS_URL}/index.json"))
    gi = json.loads((DATA / "games_index.json").read_text(encoding="utf-8"))
    season = {(g["d"], g["a"], g["h"]): g for g in gi["games"]}
    games = sorted((g for g in bix["games"] if (g["d"], g["a"], g["h"]) in season),
                   key=lambda g: (g["tip"], g["id"]))
    skipped = [g["id"] for g in bix["games"] if (g["d"], g["a"], g["h"]) not in season]
    log(f"  板 {len(bix['games'])} 試合 → 今季 {len(games)} 試合（外した {len(skipped)}）")
    if not games:
        log("  今季の試合が板に無い。何もしない")
        return 0

    # 板が前回と同じなら何もしない（試合の id と built_at の組で見る）
    key = hashlib.sha1(json.dumps([[g["id"], g.get("built_at")] for g in games]).encode()
                       ).hexdigest()[:12]
    sp = a.out / "summary.json"
    if sp.exists() and not a.force:
        try:
            if json.loads(sp.read_text())["src"]["key"] == key:
                log("  板は前回から変わっていない。何もしない")
                return 0
        except Exception:  # noqa: BLE001
            pass

    sync_cache(games, a.cache)

    idx: dict[str, int] = {}
    addrs: list[str] = []
    rows: list[list] = []          # wallet ごとの試合の行
    tbins: list[np.ndarray] = []
    acc_keys = ["n", "nm", "pnl", "fee", "vol", "volm", "pre", "game", "post",
                "s1", "s2", "s3", "p1", "p2", "sp1", "sp2"]
    acc = {k: [] for k in acc_keys + ["g", "win", "absq", "first", "last"]}
    gtab = []
    days = defaultdict(lambda: {"n": 0, "vol": 0.0, "pnl": defaultdict(float),
                                "wv": defaultdict(float)})
    tot = {"fills": 0, "fee": 0.0, "vol": 0.0, "pnl": 0.0, "usd": 0.0}

    for gn, g in enumerate(games):
        x = read_td(a.cache / "td" / f"{g['id']}.td.bin.gz")
        o, p_tip, w0 = game_stats(x, int(x["tip"]), int(x["end"]))
        nf = len(x["f_t"])
        act = np.nonzero(o["n"] > 0)[0]
        fav = None if p_tip is None or p_tip == 0.5 else (0 if p_tip > 0.5 else 1)
        gtab.append([g["id"], g["d"], g["a"], g["h"], g["team0"],
                     g["a"] if g["team0"] == g["h"] else g["h"],
                     w0, None if p_tip is None else r4(p_tip), fav, nf, int(len(act)),
                     int(x["tip"])])
        tot["fills"] += nf
        tot["fee"] += float(o["fee"].sum())
        tot["pnl"] += float(o["pnl"].sum())
        tot["vol"] += float(o["vol"].sum())
        tot["usd"] += float(x["market"]["usd"]) if x.get("market") else 0.0
        day = days[g["d"]]
        day["n"] += 1
        for wi in act:
            ad = x["wallets"][wi].lower()
            j = idx.get(ad)
            if j is None:
                j = idx[ad] = len(addrs)
                addrs.append(ad)
                rows.append([])
                tbins.append(np.zeros(6))
                for k in acc:
                    acc[k].append(0.0 if k not in ("first", "last") else
                                  (np.inf if k == "first" else -np.inf))
            for k in acc_keys:
                acc[k][j] += float(o[k][wi])
            pnl = float(o["pnl"][wi])
            acc["g"][j] += 1
            acc["win"][j] += 1 if pnl > 0 else 0
            qe, qt = float(o["qend"][wi]), float(o["qtip"][wi])
            acc["absq"][j] += abs(qe) if abs(qe) >= FLAT else 0.0
            acc["first"][j] = min(acc["first"][j], gn)
            acc["last"][j] = max(acc["last"][j], gn)
            tbins[j] += o["tb"][wi]
            vt, _ = side_value(qt, p_tip, w0)
            _, ve = side_value(qe, p_tip, w0)
            nm, n = o["nm"][wi], o["n"][wi]
            role = 1 if nm == n else (2 if nm == 0 else 3)
            rows[j].append([gn, role, r2(qt if abs(qt) >= FLAT else 0), r2(vt),
                            r2(qe if abs(qe) >= FLAT else 0), r2(ve), r2(pnl),
                            r2(o["pre"][wi]), r2(o["game"][wi]), r2(o["post"][wi]),
                            r2(o["vol"][wi]), r2(o["fee"][wi]), int(n)])
            day["vol"] += float(o["vol"][wi])
            day["pnl"][j] += pnl
            day["wv"][j] += float(o["vol"][wi])
        if (gn + 1) % 50 == 0:
            log(f"  {gn + 1}/{len(games)} 試合")

    N = len(addrs)
    V = {k: np.array(v, dtype=np.float64) for k, v in acc.items()}
    G = V["g"]
    nG = len(games)
    # ---- 1 約定あたり（その wallet が加わった脚ごと。株数の重み無し / 有り）
    n = np.maximum(V["n"], 1)
    ms = V["s1"] / n
    vs = np.maximum(V["s2"] / n - ms ** 2, 0)
    s1 = np.maximum(V["s1"], 1e-12)
    wms = V["s2"] / s1
    wvs = np.maximum(V["s3"] / s1 - wms ** 2, 0)
    mp = V["p1"] / n
    vp = np.maximum(V["p2"] / n - mp ** 2, 0)
    wmp = V["sp1"] / s1
    wvp = np.maximum(V["sp2"] / s1 - wmp ** 2, 0)
    roi = np.where(V["vol"] > 0, V["pnl"] / np.maximum(V["vol"], 1e-12), 0)
    mkr = V["nm"] / n

    # ---- 印
    mark = np.zeros(N, dtype=np.int64)
    mark |= np.where((G >= MARK_MIN_GAMES) & (mkr >= MAKER_TYPE), 1, 0)
    mark |= np.where((G >= MARK_MIN_GAMES) & (mkr <= TAKER_TYPE), 2, 0)
    big = np.argsort(-V["vol"], kind="stable")[:BIG_TOP]
    mark[big] |= 4
    mark |= np.where(G >= REGULAR_SHARE * nG, 8, 0)
    for i, ad in enumerate(addrs):
        if ad in EXCHANGE:
            mark[i] |= 16

    # ---- 一覧（住所の順）
    order = sorted(range(N), key=lambda i: addrs[i])
    col = lambda arr, f: [f(arr[i]) for i in order]  # noqa: E731
    lst = {
        "n": N,
        "cols": {
            "a": "住所", "g": "試合数", "pnl": "損益", "roi": "ROI", "wr": "勝ち試合率",
            "vol": "取引額", "fee": "手数料", "mk": "maker の割合（約定の件数）",
            "pre": "試合前の損益", "game": "試合中の損益", "post": "試合後の損益",
            "pos": "決着の時点の建玉の平均（株）", "nf": "約定（脚）の数",
            "ms": "株数の平均", "vs": "株数の分散", "wms": "株数の平均（株数で重み）",
            "wvs": "株数の分散（株数で重み）", "mp": "価格の平均", "vp": "価格の分散",
            "wmp": "価格の平均（株数で重み）", "wvp": "価格の分散（株数で重み）",
            "f": "最初の試合（games の番号）", "l": "最後の試合（games の番号）", "m": "印（ビット）",
        },
        "a": [addrs[i] for i in order],
        "g": col(G, int), "pnl": col(V["pnl"], r2), "roi": col(roi, r4),
        "wr": col(V["win"] / np.maximum(G, 1), r4), "vol": col(V["vol"], r2),
        "fee": col(V["fee"], r2), "mk": col(mkr, r4),
        "pre": col(V["pre"], r2), "game": col(V["game"], r2), "post": col(V["post"], r2),
        "pos": col(V["absq"] / np.maximum(G, 1), lambda v: round(float(v), 1)),
        "nf": col(V["n"], int),
        "ms": col(ms, lambda v: round(float(v), 1)), "vs": col(vs, lambda v: round(float(v), 0)),
        "wms": col(wms, lambda v: round(float(v), 1)), "wvs": col(wvs, lambda v: round(float(v), 0)),
        "mp": col(mp, r4), "vp": col(vp, lambda v: round(float(v), 5)),
        "wmp": col(wmp, r4), "wvp": col(wvp, lambda v: round(float(v), 5)),
        "f": col(V["first"], int), "l": col(V["last"], int), "m": col(mark, int),
    }

    # ---- 日ごとの動向
    big10 = list(np.argsort(-V["vol"], kind="stable")[:TREND_TOP])
    dlist = []
    for d in sorted(days):
        day = days[d]
        ranked = sorted(day["pnl"].items(), key=lambda kv: -kv[1])
        dlist.append({
            "d": d, "n": day["n"], "vol": r2(day["vol"]), "w": len(day["pnl"]),
            "top": [[addrs[j], r2(v)] for j, v in ranked[:DAILY_TOP]],
            "bot": [[addrs[j], r2(v)] for j, v in ranked[::-1][:DAILY_TOP]],
            "big": [r2(day["wv"].get(j, 0.0)) for j in big10],
        })

    # ---- 全体
    def share_top(k):
        sv = np.sort(V["vol"])[::-1]
        return r4(sv[:k].sum() / max(sv.sum(), 1e-12))
    pnl10 = V["pnl"][G >= LIST_MIN_GAMES]
    edges = [-1e12, -100000, -10000, -1000, -100, 0, 100, 1000, 10000, 100000, 1e12]
    hist = np.histogram(pnl10, bins=edges)[0].tolist() if len(pnl10) else []
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "src": {"url": BOOKS_URL, "updated": bix.get("updated"), "key": key,
                "board_games": len(bix["games"]), "skipped": len(skipped)},
        "games_cols": ["id", "d", "a", "h", "team0", "team1", "win0", "p_tip", "fav",
                       "fills", "wallets", "tip"],
        "games": gtab,
        "tot": {"games": nG, "wallets": N, "fills": tot["fills"], "vol": r2(tot["vol"]),
                "fee": r2(tot["fee"]), "pnl": r2(tot["pnl"]),
                "first": games[0]["d"], "last": games[-1]["d"],
                "by_games": {str(k): int((G >= k).sum()) for k in (1, 2, 5, 10, 20, 50, 100)},
                "maker_only": int(((V["nm"] > 0) & (V["nm"] == V["n"])).sum()),
                "taker_only": int((V["nm"] == 0).sum()),
                "vol_top": {str(k): share_top(k) for k in (10, 100, 1000)},
                "pnl_hist": {"edges": edges[1:-1], "n": hist, "min_games": LIST_MIN_GAMES},
                "pnl_pct": {str(q): r2(np.percentile(pnl10, q)) for q in (1, 10, 25, 50, 75, 90, 99)}
                if len(pnl10) else {},
                "marks": {nm: int(((mark & b) > 0).sum()) for b, nm in MARKS}},
        "days": dlist,
        "big": [addrs[j] for j in big10],
        "defs": {
            "list_min_games": LIST_MIN_GAMES, "mark_min_games": MARK_MIN_GAMES,
            "maker_type": MAKER_TYPE, "taker_type": TAKER_TYPE, "big_top": BIG_TOP,
            "regular_share": REGULAR_SHARE, "flat": FLAT, "timing": TIMING,
            "marks": [[b, nm] for b, nm in MARKS], "exchange": EXCHANGE,
            "row_cols": ["game", "role(1=maker,2=taker,3=両方)", "q_tip(outcome0 の株)",
                         "v_tip", "q_end", "v_end", "pnl", "pre", "game", "post",
                         "vol", "fee", "n"],
        },
    }

    # ---- 書き出し（一度別の場所に作ってから入れ替える）
    a.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="wallets.", dir=a.out.parent))
    try:
        (tmp / "d").mkdir()
        shards = defaultdict(dict)
        for i in order:
            shards[addrs[i][2:4]][addrs[i]] = {"r": rows[i], "t": [r2(v) for v in tbins[i]]}
        for k in sorted(shards):
            (tmp / "d" / f"{k}.json").write_text(
                json.dumps(shards[k], separators=(",", ":"), ensure_ascii=False))
        (tmp / "list.json").write_text(json.dumps(lst, separators=(",", ":"), ensure_ascii=False))
        (tmp / "summary.json").write_text(
            json.dumps(summary, separators=(",", ":"), ensure_ascii=False))
        os.chmod(tmp, 0o755)
        if a.out.exists():
            shutil.rmtree(a.out)
        tmp.rename(a.out)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)

    log(f"  wallet {N} / 試合 {nG} / 約定 {tot['fills']} / 損益の合計 {tot['pnl']:.2f}"
        f"（手数料の合計 {tot['fee']:.2f}）")
    if abs(tot["pnl"] + tot["fee"]) > 1.0:
        log("  ! 損益の合計が −手数料の合計と合わない")
        return 1
    log(f"  → {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
