## 定期 Bot

| id | 名前・役割 | 場所 | 起動 | 持ち主 | 通知先 |
| --- | --- | --- | --- | --- | --- |
| crv-watch | 巡回確認（内部メモ） | pc | systemd-user:crv-watch.timer | CRV（担当メモ） | slack:demo |
| ma1-run-due | 期限確認・内部メモ | pc | systemd-user:ma1-due-pc.timer | MA1 担当メモ | なし |
| quota-snapshot | 利用枠の記録、内部メモ | pc | agent-hub:quota-snapshot | AH | なし
| board-digest | ボード集計 | pc | agent-hub:board-digest | AH | なし |
| hub-report | 定期報告 | pc | agent-hub:hub-report | AH | なし |
| hub-check | 定期確認 | pc | agent-hub:hub-check | AH | なし |
| fx-hourly | 毎時分析 | vps | vps:vm1:fx.timer | FX | VM1 経由 |
| vps-monitor（VM1） | VPS 監視 | vps | vps:vm1:monitor.timer | VM1 | slack:demo |
| codex-usage-monitor（CUM） | 利用枠の監視 | external | manual | CUM | slack:demo |
