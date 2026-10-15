# dpes-collector-poc
DPES Collector PoC (Android test build)

## 現在の用途: DPES の外部死活監視

- `.github/workflows/uptime.yml` … dpes.jp / api.dpes.jp を GitHub Actions から定期確認し、落ちていたら Resend でメールする。正常な日は1日1通「稼働中」メールも送る。
- `.github/workflows/keepalive.yml` … 公開リポジトリは60日間動きがないと schedule のワークフローを GitHub が自動停止するため、それを防ぐ（週2回）。
  - 新しい Secret は使わない（GITHUB_TOKEN のみ・ジョブごとに最小権限）。
  - uptime.yml を「有効」に保つ。手動で Disable したものは触らない。
  - 既定ブランチの最終コミットが40日以上前の時だけ、`.github/keepalive.txt` の日付を書き換える自動コミット（github-actions[bot]）を作る。
- テスト: `python3 -m pytest -q tests/`（PyYAML・jq・bash が必要。ネットワークには出ない）
