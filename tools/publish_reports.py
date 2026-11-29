#!/usr/bin/env python3
"""publish_reports.py — VPS 側の日次レポート公開

PC 側の fetch_reports.py（PC ごと失われた、2026-11）の置き換え。
VPS の nba_live が書く `/opt/nba/reports/*.md` を、サイトの JSON にして push する。

    sudo -u nba /opt/nba/venv/bin/python -I /opt/nba/rwwdrpca123-/tools/publish_reports.py
    ... publish_reports.py --dry-run     # 書き出すだけ。commit / push しない

やること

  1. git pull --ff-only（main に入った自分自身の更新も拾う）
  2. /opt/nba/reports/YYYY-MM-DD(-first).md を Markdown → HTML にして
       public/data1/reports/<day>.json   {"day", "summary", "html"}
       public/data1/reports_index.json   {"reports": [{"day", "summary"}, ...]}（day の降順）
     旧パイプラインと同じ形（json.dumps の既定の区切り、ensure_ascii=False、改行なし）
  3. tools/stamp_assets.py（DATA_V を振り直す。無いと 10 分キャッシュで古い JSON が出る）
  4. 変わっていれば「日次レポートを更新（<最新> まで N 日分）」でコミットして push

要約（一覧に出す 1 行）は旧パイプラインの出力から逆算したもの
  - 確定版 `YYYY-MM-DD`     : 「版をまたいだ status の変化」表の行数 → 「status の変化 N 件」
                              表が無く「変化なし」なら「status の変化なし」
  - 速報   `YYYY-MM-DD-first`: 「N 試合 / M チーム。injury report を提出したチーム a / b」

★ 同じ clone を nba-props-publish（毎時 :00 / :30）も使う。git がぶつからないように
  /opt/nba/tmp/site-git.lock を flock で取ってから触る。timer も :20 にずらしてある。
★ 依存: python-markdown（`/opt/nba/venv/bin/pip install markdown`）。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
OUT = REPO / "public" / "data1"
SRC = Path(os.environ.get("NBA_REPORTS_DIR") or "/opt/nba/reports")
LOCK = Path(os.environ.get("NBA_SITE_LOCK") or "/opt/nba/tmp/site-git.lock")

NAME = re.compile(r"^(\d{4}-\d{2}-\d{2}(?:-first)?)\.md$")


# ------------------------------------------------------------------ 変換

def md_to_html(text: str) -> str:
    import markdown  # 遅延 import: --help だけなら要らない
    return markdown.markdown(text, extensions=["tables"])


# サイトに出さない節（VPS の運用向け）。旧パイプラインも外していた
PRIVATE_H2 = ("健全性",)


def strip_private(html: str) -> str:
    """`<h2>N. 健全性</h2>` から次の `<h2>` の手前までを落とし、残りの h2 の番号を詰める。

    ★ 健全性はコレクタの稼働状況（失敗回数など）で、運用者向け。
      PC 版の fetch_reports.py もここを外して出していた（2026-10 の JSON で確認）。
    """
    parts = re.split(r"(?=<h2>)", html)
    keep = [p for p in parts
            if not any(re.match(r"<h2>\d+\. %s</h2>" % re.escape(t), p)
                       for t in PRIVATE_H2)]
    n = 0

    def renum(m):
        nonlocal n
        n += 1
        return "<h2>%d. " % n
    out = "".join(re.sub(r"^<h2>\d+\. ", renum, p) for p in keep)
    # ★ `<details>`（injury report の版の一覧など）も運用向けで、PC 版は外していた。
    #   中身は生の Markdown のまま残る（python-markdown は HTML ブロックの中を変換しない）
    return re.sub(r"<details>.*?</details>\n*", "", out, flags=re.S)


def section(md: str, title: str) -> str | None:
    """見出し `title` から次の見出しまでの本文。無ければ None"""
    lines = md.splitlines()
    for k, ln in enumerate(lines):
        if ln.startswith("#") and ln.lstrip("#").strip() == title:
            body = []
            for x in lines[k + 1:]:
                if x.startswith("#"):
                    break
                body.append(x)
            return "\n".join(body)
    return None


def table_rows(body: str) -> int:
    """Markdown の表のデータ行数（見出し行と区切り行を除く）"""
    rows = [x for x in body.splitlines() if x.strip().startswith("|")]
    return max(len(rows) - 2, 0)


def summarize(day: str, md: str) -> str:
    plain = md.replace("**", "")
    if day.endswith("-first"):
        m = re.search(r"(\d+ 試合 / \d+ チーム)。injury report を提出したチーム (\d+ / \d+)",
                      plain)
        return "%s。injury report を提出したチーム %s" % m.groups() if m else ""
    body = section(md, "版をまたいだ status の変化")
    if body is None:
        return ""
    n = table_rows(body)
    return "status の変化 %d 件" % n if n else "status の変化なし"


def dump(obj) -> str:
    # 旧パイプラインと同じ（既定の区切り ", " / ": "、改行なし）
    return json.dumps(obj, ensure_ascii=False)


def build() -> list[dict]:
    days = sorted((m.group(1) for p in SRC.iterdir()
                   if (m := NAME.match(p.name))), reverse=True)
    (OUT / "reports").mkdir(parents=True, exist_ok=True)
    index = []
    for day in days:
        md = (SRC / (day + ".md")).read_text(encoding="utf-8")
        rec = {"day": day, "summary": summarize(day, md), "html": strip_private(md_to_html(md))}
        if not rec["summary"]:
            print("  [warn] 要約を作れなかった: %s" % day)
        write(OUT / "reports" / (day + ".json"), dump(rec))
        index.append({"day": day, "summary": rec["summary"]})
    write(OUT / "reports_index.json", dump({"reports": index}))
    return index


def write(path: Path, text: str) -> None:
    """中身が同じなら触らない（mtime だけの差分を作らない）"""
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    path.write_text(text, encoding="utf-8")


# ------------------------------------------------------------------ git

def git(*args, check=True):
    r = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True,
                       timeout=300)
    if check and r.returncode != 0:
        sys.stderr.write((r.stdout or "")[-2000:] + (r.stderr or "")[-2000:])
        raise SystemExit("failed: git %s" % " ".join(args))
    return r


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="JSON を書くだけ。pull / commit / push しない")
    a = ap.parse_args()

    if a.dry_run:
        idx = build()
        print("書き出し: %d 日分（最新 %s）" % (len(idx), idx[0]["day"] if idx else "-"))
        return 0

    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)      # props の公開が終わるのを待つ
        # flock を使っていない側が走っている最中なら index.lock が残っている
        for _ in range(60):
            if not (REPO / ".git" / "index.lock").exists():
                break
            time.sleep(5)

        git("pull", "--ff-only", "-q")
        idx = build()
        if not idx:
            print("レポートが無い: %s" % SRC)
            return 0
        subprocess.run([sys.executable, "-I", str(HERE / "stamp_assets.py")],
                       cwd=REPO, check=True, timeout=300)

        git("add", "public/data1/reports", "public/data1/reports_index.json",
            "index.html", "js/app.js")
        if git("diff", "--cached", "--quiet", check=False).returncode == 0:
            print("変更なし（%d 日分、最新 %s）" % (len(idx), idx[0]["day"]))
            return 0
        msg = "日次レポートを更新（%s まで %d 日分）" % (idx[0]["day"], len(idx))
        git("commit", "-q", "-m", msg)
        if git("push", "-q", check=False).returncode != 0:
            git("pull", "--rebase", "-q")   # props 側が先に push していた
            git("push", "-q")
        print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
