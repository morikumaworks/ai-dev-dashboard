# 見本

## 定期 Bot

| 未知の列 | id | 名前・役割 | 段階 | 場所 | 起動 | 期待間隔 | 状態ファイル | 持ち主 | 通知先 | 手順書 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 追加列 | sample | 巡回確認 | 試験運用（見本） | pc | `systemd-user:ma1-due-pc.timer`（15分おき） | 15m | `~/.local/state/bots/sample/status.json` | チームA | slack:demo | /private/runbook.md |
| 値 | unknown-unit | 未登録のユニット | 本番運用 | pc | systemd-user:rogue.timer | 30m |
| 値 | bad/identifier | 無効な行 | 試験運用 | pc | systemd-user:crv-watch.timer |
| 値 | remote | 遠隔 Bot | 本番運用 | vps | systemd-user:crv-watch.timer | 1h |
| 値 | manual-bot | 手動 | 試験運用 | pc | manual |
| 値 | pm-bot | PM の見本 | 試験運用 | pc | agent-hub:DEMO-1 |
| 値 | labels | https://private.test/hidden | 試験運用 | pc | manual | — | — | /private/owner | link@example.test | /private/help | 余り |

## ツール

| id | 場所 | 起動 |
| --- | --- | --- |
| tool | pc | systemd-user:crv-watch.timer |
