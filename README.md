# MS Watch — Microsoft 障害 & Copilot 新機能ウォッチャー

Microsoft の障害情報と Copilot の新機能情報を集めて日本語で要約し、新着や更新があれば通知します。
あわせてまとめページ（`docs/index.html`）を作ります。

## 取得元

| 種類 | 取得元 | 必要なもの |
|---|---|---|
| 障害 | Azure Status RSS | なし |
| 障害 | Microsoft 365 Service Health（自テナントの Teams / Exchange / Copilot など） | Graph アプリ登録（任意） |
| Copilot | Microsoft 365 ロードマップ RSS（「copilot」で絞り込み） | なし |
| Copilot | Microsoft 365 Blog（Copilot）/ Microsoft Copilot Blog | なし |
| Copilot | メッセージセンター（Copilot 関連のお知らせ） | Graph アプリ登録（任意） |

RSS / Atom 形式のフィードなら `config.yaml` にいくつでも追加できます。

## 通知先（環境変数で指定。設定したものすべてに送信）

| 変数 | 内容 |
|---|---|
| `NTFY_TOPIC` | ntfy のトピック名（`NTFY_SERVER` と `NTFY_TOKEN` は任意） |
| `TEAMS_WEBHOOK_URL` | Teams の「Workflows」で作る Webhook の URL |
| `DISCORD_WEBHOOK_URL` | Discord の Webhook |
| `SLACK_WEBHOOK_URL` | Slack の Incoming Webhook |

- 未解決の新しい障害は優先度「緊急」、状況の更新は「高」、復旧は「低」、Copilot の新着は「通常」で送ります。
- 一度に 8 件を超えた場合は、1 通のまとめ通知にします。
- 初回の実行では、その時点の記事を既読にするだけで通知はしません。

## 要約（日本語）

- **`GEMINI_API_KEY`**（Google AI Studio で無料発行）を Secrets に登録すると、全記事を日本語で要約します
  （種類ラベル・見出し・要点3つ・対象・必要な対応）。
- `ANTHROPIC_API_KEY` を登録すれば Claude でも要約できます。
- どちらも無い場合は英文から要点を抜き出すだけになります。後からキーを登録すると、既存の記事も順に日本語化されます。

## 実行方法

### ローカル

```bash
pip install -r requirements.txt
export NTFY_TOPIC=my-ms-watch-xxxx
python ms_watch.py --test-notify   # 通知のテスト
python ms_watch.py --dry-run       # 通知せずに内容だけ表示
python ms_watch.py --loop 15       # 15 分ごとに常駐して実行
```

### GitHub Actions（おすすめ）

1. このフォルダを GitHub リポジトリ（Public）に push します。
2. **Settings → Pages** で Source を「Deploy from a branch」、Branch を **`main` / `/docs`** にして Save します（最初の1回だけ）。
3. Settings → Secrets and variables → Actions に、上の環境変数を Secret として登録します（通知が要らなければ省略可）。
4. Actions タブで「MS Watch」を手動実行（Run workflow）します。以降は 15 分ごとに自動で更新されます。
5. サイトは `https://<ユーザー名>.github.io/<リポジトリ名>/` で見られます。通知内のリンクもこの URL になります。

## Microsoft 365 Service Health / メッセージセンターを使う場合（任意）

テナント管理者の同意が必要です。

1. Entra 管理センター → アプリの登録 → 新規登録
2. API のアクセス許可 → Microsoft Graph → **アプリケーションの許可** で `ServiceHealth.Read.All` と `ServiceMessage.Read.All` を追加し、管理者の同意を与えます。
3. クライアント シークレットを作成します。
4. `MS_TENANT_ID` / `MS_CLIENT_ID` / `MS_CLIENT_SECRET` を設定します。

Teams や Copilot などに絞り込みたいときは、`config.yaml` の `graph.issues.services` を指定してください。
