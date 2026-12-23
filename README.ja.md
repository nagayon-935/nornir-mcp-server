[English](README.md) | 日本語

# nornir-mcp-server

`nornir-mcp-server` は、ネットワーク自動化フレームワークである **Nornir** を、AIエージェントから操作可能にするための MCP (Model Context Protocol) サーバーです。

従来の「全機器リストを順番に叩く」アプローチではなく、AI 自身が Nornir の強力なメタデータ・フィルタリング機能（`nornir.filter`）を活用し、「東京拠点のコアルーターだけを対象にする」といった自律的な対象選定と並列実行を可能にします。

## 機能一覧
* `SimpleInventory` (YAML) および NetBox (`nornir_netbox`) サポート
* `show` 系コマンドの並列実行 (SSH/Telnet)
* REST API コマンドの実行サポート (`httpx` 経由)
* ホストへの直接シリアル接続サポート (`netmiko` シリアルモード)
* Jinja2 を用いたコンフィグの動的生成
* 実機への設定投入 (Config Deploy)

## 主な特徴
* **柔軟なインベントリ**: Nornir のプラグインエコシステムをそのまま利用。独自の形式ではなく標準の `SimpleInventory` (hosts.yaml / groups.yaml) を利用します。NetBoxからの動的取得にも対応しています。
* **自律的なフィルタリング**: 実行時に `{"role": "core", "site": "tokyo"}` などのメタデータを AI が指定することで、対象機器を自動で絞り込みます。
* **構成管理と設定投入**: AI にテンプレートを渡すか作らせることで、対象機器ごとの個別コンフィグを瞬時に生成し、そのまま実機へ反映させることが可能です。
* **多様なプロトコル対応**: SSH/Telnetに加え、REST APIや物理シリアルコンソール接続まで単一のMCPサーバーから操作可能です。
* **高速な並列処理**: Nornir の ThreadedRunner により、複数デバイスへのタスク発行を安全かつ高速に処理します（※シリアルポートを除く）。

## インストールと起動

このプロジェクトはパッケージマネージャ `uv` で管理されています。

### 1. 依存関係のインストール
```bash
cd nornir-mcp-server
uv sync
```

### 2. インベントリの設定
デフォルトでは YAML ファイルを使用しますが、`config.yaml` を変更することで NetBox 等に切り替えられます。

読み込む設定ファイルのパスは既定では `server.py` と同じディレクトリの `config.yaml` ですが、環境変数 `NORNIR_MCP_CONFIG` を設定することで任意のパスに変更できます（プロセスの起動ディレクトリに依存しません）。

```bash
export NORNIR_MCP_CONFIG=/path/to/config.yaml
```

この方法で解決されるのは設定ファイル自身のパスだけです。設定ファイル**内**の `host_file` / `group_file` は Nornir がプロセスのカレントディレクトリを基準に解決するため、リポジトリ外に設定ファイルを置く場合はインベントリのパスを絶対パスで指定してください。

`hosts.yaml` / `groups.yaml` / `defaults.yaml` は機器の認証情報を含むため `.gitignore` 対象です。テンプレートからコピーして作成してください。

```bash
cp hosts.yaml.example hosts.yaml
cp groups.yaml.example groups.yaml
```

`groups.yaml` を編集し、すべての `CHANGE_ME` を実際のログイン情報に置き換えてください。トップレベルの `username` / `password`（`run_serial_command` が使用）と、`connection_options.netmiko.extras` 配下（SSH/Telnet が使用）の両方が対象です。これらのファイルはコミットされません。

**`config.yaml` (SimpleInventoryの例):**
```yaml
---
inventory:
  plugin: SimpleInventory
  options:
    host_file: "hosts.yaml"
    group_file: "groups.yaml"
logging:
  enabled: False
```

**`config.yaml` (NetBox連携の例):**

⚠️ インベントリファイルとは異なり、`config.yaml` は **git の管理対象** です。NetBox の API トークンを直接書き込まないでください。`NetBoxInventory2` はトークンを環境変数 `NB_TOKEN` から（URL を `NB_URL` から）読み込みます。

```bash
export NB_TOKEN=your-netbox-api-token
```

```yaml
---
inventory:
  plugin: NetBoxInventory2
  options:
    nb_url: "https://netbox.local"
logging:
  enabled: False
```

### 3. MCP サーバーの起動
以下のコマンドでローカル実行します。

```bash
uv run mcp run server.py
```

### Docker での実行 (GHCR)

GitHub Actions により、`main` ブランチへのコミット時に自動でコンテナイメージがビルドされ、GitHub Container Registry (GHCR) に公開されます。
Docker環境があれば、手元にリポジトリをcloneしなくてもすぐに利用可能です。

```bash
docker pull ghcr.io/nagayon-935/nornir-mcp-server:latest
```

**起動例:**
設定ファイル（`config.yaml` などのインベントリ群）をコンテナの `/app` にマウントして起動します。（※ MCPは標準入出力を利用するため `-i` オプション等が必要です。お使いの MCP クライアントの設定方法に従ってください）

```bash
docker run -i --rm \
  -v $(pwd)/config.yaml:/app/config.yaml \
  -v $(pwd)/hosts.yaml:/app/hosts.yaml \
  -v $(pwd)/groups.yaml:/app/groups.yaml \
  ghcr.io/nagayon-935/nornir-mcp-server:latest
```

## 提供する MCP ツール

現在、AI エージェント向けに以下のツールを提供しています。

### `get_inventory`
現在のインベントリから、条件に合致するホスト一覧とメタデータを取得します。
* **引数**: `filter_criteria` (例: `{"site": "tokyo"}`)
* 返却する `data` にはグループ・デフォルトから継承した値も含まれます。ホストに定義した値を優先します。
* 全ツール共通で、`filter_criteria` に指定できるのはデータフィールドと、ホスト属性の `name`, `hostname`, `platform`, `port`, `groups`, `has_parent_group` です。認証情報などそれ以外のホスト属性は、一致の有無から値を推測できるため拒否します。同名のデータフィールドで絞り込む場合は `data__<フィールド名>` を使ってください。

### `run_netmiko_command`
フィルタリングされた対象機器群に対して、並列で `show` 系コマンドを実行します。
* **引数**: `command` (実行するコマンド), `filter_criteria` (対象絞り込み条件), `use_textfsm` (Trueにするとntc-templatesを用いて構造化JSONで返します)

### `run_http_request`
フィルタリングされた対象機器群の REST API エンドポイントに HTTP リクエストを実行します。
* **引数**: `method` (GET/POST等), `path` (APIパス), `filter_criteria`, `json_data`
* ⚠️ GET/HEAD/OPTIONS 以外のメソッドは機器の状態を変更する可能性があります。ツールの説明文で「使用前にユーザーへ確認すること」をエージェントに指示しています。
* 対象ホストのインベントリデータ (`host.data`) に `base_url` (例: `https://192.168.1.1`), `http_headers`, `tls_verify` (True/False), `http_timeout` (秒数、既定は 10) 等の情報を記載して利用します。
* これらの設定はグループ・デフォルトのデータにも定義できます。ホストに定義した値は継承した値より優先されます。

### `run_serial_command`
直接シリアル接続（コンソールケーブル等）を用いてコマンドを実行します。物理ポートは同時に1つのプロセスからしか使えないため、対象が複数ホストでも常に1台ずつ順番に処理されます（並列実行しません）。
* **引数**: `command` (実行するコマンド), `filter_criteria`
* 対象ホストのインベントリデータに `serial_settings` (port, baudrate 等) の記載が必要です。Netmiko のシリアルドライバは `device_type` の末尾が `_serial` である必要があるため、`serial_settings.device_type` を明示するか、未指定の場合は `host.platform`（例: `cisco_ios`）に自動で `_serial` を付与します。
* `serial_settings` はグループ・デフォルトのデータからも継承できます。
* この自動付与は Netmiko のドライバ一覧と照合されません。Netmiko がシリアルドライバを提供しているプラットフォームは一部のみのため、対応するドライバが無い場合（例: `arista_eos` → `arista_eos_serial`）は `Unsupported device_type` で失敗します。その場合は `serial_settings.device_type` を明示してください。
* ログイン認証には `hosts.yaml` / `groups.yaml` / `defaults.yaml` の**トップレベル**の `username` / `password` を使用します。`connection_options.netmiko.extras` 配下の値（SSH接続用）は参照しないため、シリアル接続も使う場合はトップレベルにも認証情報を設定してください（`groups.yaml.example` には両方を記載済みです）。これら3ファイルはいずれも `.gitignore` 対象です。

### `generate_config`
Jinja2 テンプレート（サンドボックス環境で実行）を用いて、コンフィグを動的生成します。（実機への適用は行いません）
* **引数**: `template_string` (Jinja2テンプレート), `filter_criteria`
* テンプレート内で参照できるのは `{{ host.name }}`, `{{ host.hostname }}`, `{{ host.platform }}`, `{{ host.groups }}`, `{{ host.data['key'] }}` のみです。認証情報などその他の属性は意図的に公開されません。
* `host.data` にはグループ・デフォルトから継承した値も含まれ、ホストに定義した値を優先します。データの内容はそのまま公開されるため、インベントリ照会やテンプレートで使うデータに秘密情報を含めないでください。

### `run_netmiko_config`
⚠️ **実機の設定を変更する破壊的な操作です。** 生成したコンフィグや指定のコマンドリストを、対象機器に並列で設定投入 (Config Deploy) します。
* **引数**: `commands` (投入する設定コマンドのリスト), `filter_criteria`
* 設定投入専用の経路ですが、機器を変更しうる唯一の経路ではありません。`run_http_request` は REST API 経由で書き込みができ、`run_netmiko_command` / `run_serial_command` は渡されたコマンドをそのまま送信します。ツールの説明文で「実行前にユーザーへ確認すること」をエージェントに指示しています。このツールについては必ず人間の承認を挟んでください。

## テスト

`tests/` にユニットテストがあります。

```bash
uv sync
uv run pytest tests/ -v
```

ruff による lint / フォーマット:

```bash
uv run ruff check .
uv run ruff format .
```

## License
MIT License
