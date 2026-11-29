# VPS に置くもの

PC（2026-11 に故障）でやっていた公開処理を VPS に移したもの。
VPS 上の clone は `/opt/nba/rwwdrpca123-`（所有者 `nba`）。

## 日次レポート（nba-reports-publish）

`/opt/nba/reports/*.md`（nba_live が書く）→ `public/data1/reports/` に変換して push する。
毎時 :20 に走り、変わったときだけコミットする。

初回だけ root で:

```bash
sudo -u nba git -C /opt/nba/rwwdrpca123- pull --ff-only
/opt/nba/venv/bin/pip install markdown
sudo -u nba /opt/nba/venv/bin/python -I /opt/nba/rwwdrpca123-/tools/publish_reports.py
cp /opt/nba/rwwdrpca123-/deploy/vps/nba-reports-publish.* /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now nba-reports-publish.timer
```

状態の確認:

```bash
systemctl list-timers nba-reports-publish.timer
journalctl -u nba-reports-publish.service -n 30 --no-pager
```

## 試合ページ・順位表・選手ページ（nba-site-update）

PC の `nba.duckdb` の代わりに、nba_api から VPS 上に DB を組み
（`tools/vps/fetch_hist.py`）、既存の `build_page1.py` / `build_games.py` /
`build_players.py` をそのまま回す（`tools/vps/update_site.py`）。毎日 10:40 UTC。

置き場所は `/opt/nba/hist/`（キャッシュと DB。リポジトリには入れない）。

初回だけ root で:

```bash
mkdir -p /opt/nba/hist && chown nba:nba /opt/nba/hist
/opt/nba/venv/bin/python -c "import pyarrow" || /opt/nba/venv/bin/pip install pyarrow
```

試し運転（本番の clone を汚さないよう、別の作業ツリーで。commit しない）:

```bash
sudo -u nba git -C /opt/nba/rwwdrpca123- worktree add --detach /opt/nba/tmp/site-test origin/main
sudo -u nba /opt/nba/venv/bin/python -I /opt/nba/tmp/site-test/tools/vps/update_site.py --no-commit
cd /opt/nba/tmp/site-test && sudo -u nba env NBA_DUCKDB=/opt/nba/hist/nba_hist.duckdb NBA_PBP_DUCKDB=/opt/nba/hist/nba_hist_pbp.duckdb /opt/nba/venv/bin/python tools/vps/check_games.py
```

初回は今季ぶん（約 300 試合 × 5 回の呼び出し、1.5 秒間隔）を取るので 40 分〜1 時間かかる。
2 回目からは新しい試合だけ。問題なければ作業ツリーを消して timer を入れる:

```bash
sudo -u nba git -C /opt/nba/rwwdrpca123- worktree remove --force /opt/nba/tmp/site-test
cp /opt/nba/rwwdrpca123-/deploy/vps/nba-site-update.* /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now nba-site-update.timer
```

★ 過去の季の先発数（gs）は今季ぶんしか取らないので、HEAD の選手ページから引き継ぐ。
★ model.json（予測）は作らない。最後の値が据え置かれる。
