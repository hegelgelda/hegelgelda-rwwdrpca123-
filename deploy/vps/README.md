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
