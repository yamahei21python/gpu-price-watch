# GPU Price Watch

Nebius の Preemptible GPU と Vast.ai のレンタルオファー／公式価格履歴を収集し、地域別の価格推移・30日平均比・急落アラートを表示するローカルダッシュボード + 静的公開用サイト。

- 標準ライブラリのみ / APIキー不要で利用可能（必要なら `VAST_API_KEY`、`VAST_HOST_API_KEY`）
- SQLite に価格履歴を蓄積。価格は `Decimal` の文字列で保存し、JSON出力直前のみ float 化
- Nebius は公式の直近30日履歴を初回から取得
- Vast.ai は2系統。地域別オファーは自前蓄積（30日比は28日分から算出）、公式 `/metrics/gpu/history/` は `VAST_HOST_API_KEY` 設定時に即時30日分を取得
- 欠損・不正価格・履歴不足は `null` / 未判定。デフォルト値で埋めない
- `market-metrics` と `on-demand` / `interruptible` は別系列。混ぜない

## 使い方

```bash
cd gpu-price-watch

# テスト
python3 -m unittest -q test_tracker.py

# 取得 + JSON生成
python3 gpu_price_tracker.py refresh

# 表示
python3 gpu_price_tracker.py serve
# http://127.0.0.1:8788/
```

更新ごとに `refresh` を実行し、ブラウザを再読み込みする。1回の取得で Nebius 3リクエスト + Vast.aiオファー12リクエスト程度。`VAST_HOST_API_KEY` があれば公式metrics 1リクエスト追加。

```bash
# 片方だけ取得
python3 gpu_price_tracker.py refresh --skip-vast
python3 gpu_price_tracker.py refresh --skip-nebius

# 公式metricsだけスキップ
python3 gpu_price_tracker.py refresh --skip-vast-metrics

# 保存先変更
python3 gpu_price_tracker.py refresh --db data/prices.db --output web/dashboard.json
```

- `VAST_API_KEY`: Vast.aiオファー検索の認証が必要な場合のみ
- `VAST_HOST_API_KEY`: 公式metrics取得用。`GET /api/v0/metrics/gpu/history/` に Bearer で渡す
- 未設定時は公式metricsリクエストを送らず、`meta.warnings` に `VAST_HOST_API_KEY未設定` を表示。オファー自前蓄積は継続
- 401/403 は `meta.errors` と画面上部に表示し、終了コード1
- キーは DB・JSON・ログに保存しない

## ファイル

```text
gpu-price-watch/
├── gpu_price_tracker.py        # 取得 / 検証 / SQLite / 保持期間削除 / JSON生成 / HTTPサーバ
├── test_tracker.py             # 数値・欠損・集計・DB・公式metricsの回帰テスト
├── .github/workflows/refresh.yml
├── vercel.json
├── .gitignore
├── web/
│   ├── index.html              # 依存ライブラリなしのダッシュボード
│   └── dashboard.json          # refreshで生成
└── data/
    └── prices.db               # 価格履歴
```

## 指標の定義

| 指標 | 定義 |
|---|---|
| Nebius 7日 / 30日平均 | 公式 `list-series` の1時間平均価格を、各時間点で単純平均 |
| Vast.aiオファー 7日 / 30日平均 | 自前取得した「日別最安値」の単純平均。`on-demand` / `interruptible` を分けて算出 |
| Vast.ai公式 7日 / 30日平均 | `avail_p10` の1時間値を単純平均。`market-metrics` / `global` で算出 |
| 24時間比 | 現在価格と24時間前価格の変化率。Nebiusと公式metricsは±2時間、オファーは±6時間の近傍点 |
| Current | Nebiusは現在SKU価格。オファーは単体GPU・rentableの最安値。公式は最新 `avail_p10` |
| Available | 公式metricsの `avail_verified + avail_unverified`。欠損は `null` |
| Offers | Vast.aiオファーの集計対象数。Nebiusと公式metricsは空欄 |

Vast.aiオファーは `H100 SXM`, `H100 NVL`, `H200`, `H200 NVL`, `B200`, `B300` の単体GPUを対象。公式metricsは `gpu_name=all` で取得し、レスポンスに含まれるGPUを variant 別に保存する。

### アラート

- `critical`: 30日比 `<= -50%` または 24時間比 `<= -30%`
- `warning`: 30日比 `<= -20%` または 24時間比 `<= -15%`
- `watch`: 30日比 `<= -10%` または 24時間比 `<= -10%`
- 比較指標がない場合は `normal`。履歴不足でアラートを作らない

Nebiusと公式metricsは取得点数が期待値の80%未満なら未判定。オファーは28日未満なら30日平均を作らない。

### 保持期間

`refresh` 実行時に古いポイントを削除する（DB肥大防止）。

| テーブル | 保持 |
|---|---|
| `nebius_points` | 30日 |
| `vast_snapshots` | 90日 |
| `vast_metric_points` | 90日 |

## GitHub Actions + Vercel 公開

1. このディレクトリを GitHub repo に初期 push する（DBと `web/dashboard.json` は `.gitignore` 対象外なので追跡可能）
2. Vercel で Git 連携して repo を import する。Root Directory は空のまま。`vercel.json` の `outputDirectory: web` が自動適用される（手動指定でも `web`）
3. Actions の Secrets に必要に応じて `VAST_API_KEY` / `VAST_HOST_API_KEY` を設定する。未設定ならそのプロバイダ機能だけ縮退する
4. `.github/workflows/refresh.yml` が1日1回（cron `17 3 * * *` = JST 12:17）と手動実行で `unittest` → `refresh` → `data/prices.db` と `web/dashboard.json` の commit/push を行う。差分がなければ commit しない。commit 後に `git pull --rebase origin "${GITHUB_REF_NAME}"` して push する。**まず1日1回を推奨**。30日比は日次ポイントで十分。当日急落検知が必要なら6時間毎へ変更可。DB約2.1MB / JSON約548KB を毎回 commit するため、頻度を上げると repo が肥大する
5. 通常は Vercel Git integration が bot commit を検出して自動デプロイする。公開URLは誰でも閲覧可能にするため、Vercel の **Deployment Protection / Password Protection を OFF**（または公開許容設定）にする
6. bot commit の author access check でデプロイされない場合だけ、Actions Secrets に `VERCEL_DEPLOY_HOOK` を設定する。commit/push 後に `curl -fsS -X POST` で叩く。Git integration は無効化しないため、hook 利用時は重複デプロイの可能性がある
7. APIキーは Actions Secrets のみで渡す。`web/` には出力しない

Vast.aiオファーの30日比は自前取得開始から28日目以降に出る。`VAST_HOST_API_KEY` を設定していれば公式履歴があるため、初回から7/30日比が出る（キーなしでもオファー履歴は蓄積継続）。

## データ源

- [Nebius Spot Prices](https://nebius.com/spot-prices)
- [Nebius API docs](https://docs.nebius.com/signup-billing/spot-prices)
- [Vast.ai Search Offers API](https://docs.vast.ai/api-reference/search/search-offers)
- [Vast.ai Metrics GPU History](https://docs.vast.ai/api-reference/machines/show-gpu-trends)

## 解釈上の注意

- 価格はGPU1時間あたりUSD。NebiusはPreemptible、Vast.aiはオファー提示価格または公式 `avail_p10`。執行価格や長期契約価格ではない
- Vast.aiの最安値はホスト構成・信頼性・地域の在庫構成に依存する。最安値低下＝同質容量の全面低下ではない
- 公式metricsの `avail_p10` は供給側の提示価格分布。実際の成約価格ではない
- 複数事業者・複数GPUの同時下落は「供給増または需要減」の証拠にはなるが、中国向け計算資源の席替えなど原因は特定しない
- Nebius Q3の長期契約側は別指標。スポット価格だけで長期需要や収益動向を否定しない
- 取得失敗は `meta.errors` と画面上部に表示し、終了コード1。前回DBデータは残るが、stale 表示であることを明示する
