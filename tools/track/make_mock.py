"""wallet 追跡の画面の試作用に、作り物のデータを public/track_mock/ に書く。
★ 数字もアドレスも作り物（乱数）。本物の約定は 1 行も入っていない。
本番では、データ用リポジトリの週次の処理が同じ形の JSON を書く（形は要件定義 §7）。"""
import json, random, hashlib, datetime as dt, pathlib, shutil

OUT = pathlib.Path(__file__).resolve().parents[2] / "public" / "track_mock"
R = random.Random(20261213)
CATS = ["sports:nba", "sports:nfl", "sports:soccer", "sports:tennis", "esports", "politics",
        "elections", "crypto", "finance", "geopolitics", "tech", "pop-culture", "economy", "weather", "other"]
WEEKS = [(dt.date(2026, 10, 19) + dt.timedelta(weeks=k)).isoformat() for k in range(8)]
SEAL, VALID = "2026-11-27T12:00:00Z", "2026-11-11T00:00:00Z"


def addr(i):
    return "0x" + hashlib.sha1(f"mock-{i}".encode()).hexdigest()[:40]


def main():
    shutil.rmtree(OUT, ignore_errors=True); (OUT / "w").mkdir(parents=True)
    wallets = []
    MARKETS = {}
    for i in range(40):
        favs = R.sample(CATS, 3); size = R.choice([2e3, 2e4, 2e5, 1e6])
        a = addr(i); status = "removed" if i in (7, 31) else "active"
        weeks = []
        for k, wk in enumerate(WEEKS):
            active = status == "active" or k < 5
            cats = {}
            if active and R.random() > 0.1:
                for c in favs:
                    if R.random() > 0.3: cats[c] = round(size * R.lognormvariate(0, 0.8) * (0.3 if c != favs[0] else 1), 2)
                if k >= 6 and i % 9 == 0: cats[R.choice(CATS)] = round(size * 2, 2)   # 分野の移り
            vol = round(sum(cats.values()), 2); n = int(vol / max(5, size / 400) * R.uniform(.7, 1.3)) if vol else 0
            mk = R.uniform(.1, .95) if i % 3 else R.uniform(.85, .99)
            weeks.append({"week": wk, "vol": vol, "n": n, "mkts": max(0, n // R.randint(5, 40)),
                          "avg": round(vol / n, 2) if n else 0, "maker": round(mk, 3) if n else None,
                          "maker_usd": round(min(.99, mk + R.uniform(-.1, .1)), 3) if n else None,
                          "rpnl": round(vol * R.gauss(0.01 if i % 4 else 0.04, 0.05), 2),
                          "fees": round(vol * (1 - mk) * 0.01, 2), "open_cost": round(vol * R.uniform(0, .4), 2),
                          "ph": {"pre": round(R.uniform(.2, .7), 3), "in": round(R.uniform(.1, .6), 3)},
                          "reb": round(vol * mk * R.uniform(0, .002), 2),
                          "valid_vol": round(cats.get("sports:nba", 0) * (1 if wk in WEEKS[3:6] else 0), 2),
                          "cats": cats})
        for w in weeks: w["ph"]["post"] = round(max(0, 1 - w["ph"]["pre"] - w["ph"]["in"]), 3)
        last = weeks[-1]; prev = weeks[-5:-1]
        pavg = sum(x["vol"] for x in prev) / 4
        flags = []
        if last["vol"] == 0 and pavg > 0: flags.append(["idle", "今週は動きなし"])
        if pavg == 0 and last["vol"] > 0: flags.append(["back", "4 週ぶりに動いた"])
        new = set(last["cats"]) - set().union(*[set(x["cats"]) for x in prev])
        if new: flags.append(["cat", "新しい分野: " + ", ".join(sorted(new))])
        pa = [x["avg"] for x in prev if x["avg"]]
        if last["avg"] and pa and last["avg"] > 2 * sum(pa) / len(pa): flags.append(["size", "1 約定が前 4 週の 2 倍超"])
        pm = [x["maker"] for x in prev if x["maker"] is not None]
        if last["maker"] is not None and pm and abs(last["maker"] - sum(pm) / len(pm)) > .2: flags.append(["maker", "maker の割合が 20pt 超動いた"])
        lb = [{"cat": c, "period": p, "rank_pnl": R.randint(1, 30000), "pnl": round(R.gauss(0, size / 10), 2),
               "rank_vol": R.randint(1, 30000)} for c in ["overall", "sports", favs[0].split(":")[0]] for p in ["week", "month", "all"]]
        pnl = []; acc = 0
        for d in range(56):
            acc += R.gauss(size / 2000, size / 200); pnl.append([(dt.date(2026, 10, 19) + dt.timedelta(days=d)).isoformat(), round(acc, 2)])
        detail = {"a": a, "status": status, "registered_on": "2026-12-13", "source": "list",
                  "removed_on": "2026-12-06" if status == "removed" else None,
                  "weeks": weeks, "lb_asof": WEEKS[-1], "lb": lb, "pm_pnl": pnl,
                  "pm_stats": {"trades": R.randint(1000, 900000), "join_date": "2024-0" + str(R.randint(1, 9)) + "-01"}}
        (OUT / "w" / f"{a}.json").write_text(json.dumps(detail, ensure_ascii=False, separators=(",", ":")))
        # 市場ごとの表（wallet × 週で 1 ファイル）。封印・hold を捨てた後の行だけ、という前提の作り物
        (OUT / "w" / a).mkdir()
        for w in weeks:
            rows = []
            for c, v in w["cats"].items():
                for j in range(R.randint(1, 8)):
                    vol = round(v * R.uniform(.05, .4), 2); n = max(1, int(vol / max(5, w["avg"] or 5)))
                    game = c.startswith("sports:") and R.random() > .3
                    st = int((dt.datetime.fromisoformat(w["week"]).replace(tzinfo=dt.timezone.utc) + dt.timedelta(days=R.randint(0, 6), hours=R.choice([0, 1, 23]))).timestamp()) if game else None
                    mark = "valid" if c == "sports:nba" and game and w["week"] in WEEKS[3:6] else "open"
                    buy = round(vol * R.uniform(.3, 1), 2); closed = R.random() > .25
                    MK = MARKETS.setdefault(w["week"], [])
                    MK.append({"c": "0x" + hashlib.sha1(f"{a}{w['week']}{c}{j}".encode()).hexdigest()[:8],
                               "t": f"（作り物）{c.split(':')[-1]} の市場 {j + 1}", "slug": None, "cat": c, "mark": mark, "st": st})
                    mk_n = int(n * R.uniform(0, 1))
                    r = {"i": len(MK) - 1, "n": n, "vol": vol, "mk_n": mk_n, "mk_vol": round(vol * mk_n / n, 2), "buy": buy,
                         "sell": round(vol - buy, 2), "fees": round(vol * R.uniform(0, .01), 2)}
                    if closed: r["rpnl"] = round(vol * R.gauss(0, .1), 2); r["closed"] = 1
                    rows.append(r)
            (OUT / "w" / a / f"{w['week']}.json").write_text(json.dumps({"week": w["week"], "rows": rows, "reb": {}, "open_cost": None}, ensure_ascii=False, separators=(",", ":")))
        cats_w = last["cats"]
        wallets.append({"a": a, "status": status, "vol_w": last["vol"], "vol_all": round(sum(x["vol"] for x in weeks), 2),
                        "n_w": last["n"], "maker": last["maker"], "rpnl_w": last["rpnl"],
                        "rpnl_all": round(sum(x["rpnl"] for x in weeks), 2), "fees_all": round(sum(x["fees"] for x in weeks), 2),
                        "reb_w": last["reb"], "top": max(cats_w, key=cats_w.get) if cats_w else None,
                        "cats_w": cats_w, "flags": flags,
                        "spark": [x["vol"] for x in weeks]})
    (OUT / "m").mkdir()
    for wk, ms in MARKETS.items():
        (OUT / "m" / f"{wk}.json").write_text(json.dumps({"week": wk, "markets": ms}, ensure_ascii=False, separators=(",", ":")))
    vol = {c: [round(sum(json.loads((OUT / "w" / f"{x['a']}.json").read_text())["weeks"][k]["cats"].get(c, 0)
                         for x in wallets), 2) for k in range(len(WEEKS))] for c in CATS}
    act = {c: [sum(1 for x in wallets if json.loads((OUT / "w" / f"{x['a']}.json").read_text())["weeks"][k]["cats"].get(c))
               for k in range(len(WEEKS))] for c in CATS}
    tot_act = [sum(1 for x in wallets if json.loads((OUT / "w" / f"{x['a']}.json").read_text())["weeks"][k]["vol"] > 0) for k in range(len(WEEKS))]
    (OUT / "overview.json").write_text(json.dumps({"weeks": WEEKS, "cats": CATS, "vol": vol, "active": act,
                                                   "active_total": tot_act}, separators=(",", ":")))
    (OUT / "watch.json").write_text(json.dumps({"week": WEEKS[-1], "rows": wallets}, separators=(",", ":")))
    (OUT / "ledger.json").write_text(json.dumps({
        "runs": [{"run_id": f"r{wk}", "until": (dt.date.fromisoformat(wk) + dt.timedelta(days=7)).isoformat(), "windows": 40,
                  "calls": R.randint(2500, 5000), "rows": R.randint(200000, 900000), "dropped": {"sealed": R.randint(0, 9000), "hold": R.randint(0, 3000), "unlinked": R.randint(0, 50)},
                  "stopped": None, "checks": "ok", "minutes": R.randint(50, 95)} for wk in WEEKS],
        "openings": [],
        "rules": [{"date": "2026-12-13", "text": "この追跡の wallet・仮説は NBA の封印の期間（2026-11-27 12:00 UTC 以降）では確かめない"},
                  {"date": "2026-12-13", "text": "Polymarket の合計（leaderboard の全分野・user-pnl・user-stats・還元）は残して出す"},
                  {"date": "2026-12-13", "text": "市場ごとのデータは sealed・hold・unlinked を捨ててから、wallet の個別のページに市場ごとの表として出す"}],
        "hypotheses": [{"id": "H0", "date": "2026-12-13", "text": "（作り物）要注意の一覧を確定した", "cat": "-"},
                       {"id": "H1", "date": "2026-12-20", "text": "（作り物）maker の割合が高い wallet は試合中に寄せる", "cat": "sports:nba"}],
        "watch_changes": [{"date": "2026-12-06", "a": addr(7), "action": "removed", "reason": "（作り物）"},
                          {"date": "2026-12-06", "a": addr(31), "action": "removed", "reason": "（作り物）"}],
        "seal": {"seal": SEAL, "valid": VALID}}, ensure_ascii=False, separators=(",", ":")))
    (OUT / "reports.json").write_text(json.dumps([{"date": WEEKS[-1], "title": "（作り物）週次の読み解き",
        "body": "これは画面の試作のための作り物の報告。\n\n- 仮説：……\n- 数字は表から引く。封印・hold の期間の数字は作らない。"}],
        ensure_ascii=False, separators=(",", ":")))
    body = b"".join(p.read_bytes() for p in sorted(OUT.rglob("*.json")))
    (OUT / "manifest.json").write_text(json.dumps({
        "v": hashlib.sha1(body).hexdigest()[:8], "mock": True,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "run_id": "r" + WEEKS[-1], "range": {"start": WEEKS[0], "end": (dt.date.fromisoformat(WEEKS[-1]) + dt.timedelta(days=7)).isoformat()},
        "weeks": WEEKS, "wallets": {"active": sum(x["status"] == "active" for x in wallets), "removed": sum(x["status"] != "active" for x in wallets)},
        "checks": [{"name": n, "ok": True, "detail": d} for n, d in [
            ("期間", "前回の end と今回の start の間に隙間なし・失敗のまま 0"), ("重なり", "同じ（tx・銘柄・売買・株数・wallet）0"),
            ("封印", "sealed・hold の銘柄 0"), ("分野", "leaderboard 12 分野とも 0 行でない"), ("回数", "上限の内側")]],
        "calls": {"week": 3812, "limit": 8000}}, ensure_ascii=False, separators=(",", ":")))
    print("wrote", sum(1 for _ in OUT.rglob("*.json")), "files", sum(p.stat().st_size for p in OUT.rglob("*.json")), "bytes")


if __name__ == "__main__":
    main()
