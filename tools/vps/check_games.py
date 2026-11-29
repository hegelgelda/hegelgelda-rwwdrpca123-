#!/usr/bin/env python3
"""check_games.py — VPS で組んだ DB から試合ページを作り、PC 版（コミット済み）と比べる

PC 版のページが残っている試合（2026-11-10 まで）を作り直して、項目ごとに
一致した数を出す。何も書き出さない。

    NBA_DUCKDB=/opt/nba/hist/nba_hist.duckdb NBA_PBP_DUCKDB=/opt/nba/hist/nba_hist_pbp.duckdb \\
      /opt/nba/venv/bin/python tools/vps/check_games.py [--n 20]

手元の検証（live の PBP だけで 21 試合）で分かっている差
  - score_path: 同時刻の得点の並びで 1〜2 点ずれる試合がある（live と stats の版の差）
  - qbox の 0 の行: PC 版は記録の無い出場を載せたり載せなかったりした。こちらは常に載せる
  - stint: PC 版で検算に落ちた試合（stint_src = null）も、こちらは出せることが多い
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE.parent))
import build_games as B  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=20, help="比べる試合数（等間隔に選ぶ）")
    a = ap.parse_args()
    con = B.connect()
    rows = B.meta_rows(con, B.SEASON)
    have = []
    for r in rows:
        x = subprocess.run(["git", "show", "HEAD:public/data1/games/%s.json" % r[0]],
                           cwd=REPO, capture_output=True, text=True)
        if x.returncode == 0:
            have.append((r, json.loads(x.stdout)))
    step = max(1, len(have) // a.n)
    pick = have[::step][:a.n]
    print("PC 版のある試合 %d / 比べる %d" % (len(have), len(pick)))
    same, tot, ex = Counter(), Counter(), {}
    for r, old in pick:
        new = B.build_one(con, *r, {}, {})
        for k in ("date", "tip_et", "away", "home", "arena", "score", "periods",
                  "quarters", "score_path", "inactive", "stint_ok"):
            tot[k] += 1
            if new[k] == old[k]:
                same[k] += 1
            else:
                ex.setdefault(k, (r[0], str(old[k])[:80], str(new[k])[:80]))
        for t, lst in old["box"].items():
            nb = {y["pid"]: y for y in new["box"].get(t, [])}
            for x in lst:
                y = nb.get(x["pid"])
                for f in x:
                    tot["box." + f] += 1
                    ok = y is not None and (abs((x[f] or 0) - (y.get(f) or 0)) <= 1
                                            if f == "sec" else x[f] == y.get(f))
                    same["box." + f] += ok
                    if not ok:
                        ex.setdefault("box." + f, (r[0], str(x.get(f)), str(y and y.get(f))))
    print("\n%-14s %s" % ("項目", "一致 / 試合（box.* は選手の行）"))
    for k in tot:
        mark = "" if same[k] == tot[k] else "  <-"
        print("%-14s %5d / %5d%s" % (k, same[k], tot[k], mark))
    if ex:
        print("\n食い違いの例")
        for k, v in ex.items():
            print("  %-12s %s  PC: %s  /  VPS: %s" % (k, *v))
    return 0


if __name__ == "__main__":
    sys.exit(main())
