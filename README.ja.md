# SAP Calculation View（計算ビュー）→ dbt 変換ツール

**sap-calcview-to-dbt** — SAP HANA の Graphical Calculation View
（計算ビュー）を、Snowflake SQL と dbt モデルにローカル・決定的に
変換する Claude Code スキル／プラグイン。

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![GitHub stars](https://img.shields.io/github/stars/jinya-tonai/sap-calcview-to-dbt?style=social)](https://github.com/jinya-tonai/sap-calcview-to-dbt)

[English](README.md) | **日本語**

**SAP HANA Graphical Calculation View** の XML（`calculation.xml` /
`.hdbcalculationview`、HANA Studio からエクスポートしたもの）を
パースし、移行前棚卸し（ノード、データソース、カラム単位のリネージ、
式、入力パラメータ、未対応項目）を生成したうえで、**Snowflake SQL**
（ノードごとに 1 CTE）と **そのまま使える dbt プロジェクト**
（staging / intermediate / marts、sources、キーテスト）を出力します。
**SAP BW/HANA → Snowflake 移行**で Calculation View のロジックを
dbt モデルとして再現するためのツールです。

> **実案件コーパスで検証済み:** 本番の Calculation View 186 件を
> 186/186 パース、式の自動変換 99.5%、dbt モデル 586 件生成
> （marts 186 / staging 113 / intermediate 287）、`ref()` の
> 参照切れ 0 件。変換できないものは TODO として報告され、
> 黙って落とされることはありません。

## なぜ作ったか

- 変換 SaaS は存在しますが、クライアントの `calculation.xml` を外部サービスに
  アップロードするのはコンプライアンス上できないことが多い。本スキルは
  **完全にローカルで動作** し、何も外部に出ません。
- HANA Studio の GUI から手作業で仕様書を起こすのが通常のボトルネックです。
  パーサが棚卸し（ノード、リネージ、式、変数、未対応項目）を機械的に生成する
  ので、人間はレビューに集中できます。
- パーサが扱えない要素は **黙って落としません**。`unsupported.md` に報告され、
  中間表現（IR）にも保持されます。
- 変換は **決定的なテンプレート変換** で、同じ XML からは常に同じ出力が
  得られます。移行の判断は、AI の一回限りの回答ではなく、レビュー可能な
  ファイル（マッピング表、プロジェクトプロファイル、棚卸し）に残ります。

設計: [skills/sap-calcview-to-dbt/references/hanacv2sql-reproduction-spec.md](skills/sap-calcview-to-dbt/references/hanacv2sql-reproduction-spec.md)
（HANACV2SQL の変換パイプラインを TROCCO → Snowflake → dbt 構成向けに
再現した仕様書。日本語）

## SaaS 変換ツールとの違い

| | sap-calcview-to-dbt | 一般的な SaaS 変換ツール |
|---|---|---|
| XML の行き先 | **手元から一切出ない** | ベンダーのクラウドへアップロード |
| 変換方式 | 決定的テンプレート（同じ入力→同じ出力） | AI 生成で実行ごとに揺れる |
| 出力 | 棚卸し＋Snowflake SQL＋**dbt プロジェクト一式** | SQL ファイル |
| 未対応ロジック | `unsupported.md` / `ISSUES.md` に件数付きで列挙 | 黙って落ちる・暗黙になりがち |
| 費用 | 無料・MIT・Python 標準ライブラリのみ | 変換クレジット／サブスクリプション |

## インストール

Claude Code プラグインとして（このリポジトリ自体がマーケットプレイスです）:

```
/plugin marketplace add jinya-tonai/sap-calcview-to-dbt
/plugin install sap-calcview-to-dbt@sap-calcview-to-dbt
```

skills CLI でも導入できます（[skills.sh](https://www.skills.sh/jinya-tonai/sap-calcview-to-dbt/sap-calcview-to-dbt) にも掲載）:

```bash
npx skills add jinya-tonai/sap-calcview-to-dbt
```

スキル単体でも使えます。リポジトリを clone して、スキルフォルダを
Claude Code のスキルディレクトリにコピーしてください。

```bash
git clone https://github.com/jinya-tonai/sap-calcview-to-dbt
cp -r sap-calcview-to-dbt/skills/sap-calcview-to-dbt ~/.claude/skills/
```

[Agensi](https://www.agensi.io/skills/sap-calculation-view-to-dbt-converter)
にも「SAP Calculation View to dbt Converter」として掲載しています。
MCP 対応エージェント（Claude、ChatGPT、Cursor など）を接続すれば、
clone なしでそのまま使えます。

## 使い方

Claude Code では、スラッシュコマンドで起動して Calculation View の
XML を渡します。

```
/sap-calcview-to-dbt path/to/calculation.xml
```

普通に頼んでも起動します。「この Calculation View を Snowflake SQL に
変換して」「これらのビューから dbt プロジェクトを作って」のような
依頼に自動でマッチします。

内部では Python スクリプト 3 本を動かしています（標準ライブラリのみ、
Python 3.10+）。スクリプト単体でも実行できます。

棚卸し:

```bash
python3 skills/sap-calcview-to-dbt/scripts/calcview_parser.py path/to/calculation.xml --out output
python3 skills/sap-calcview-to-dbt/scripts/calcview_parser.py folder/with/views/     --out output
```

SQL 生成 — ノードごとに 1 つの CTE を作り、最終 SELECT は
logicalModel に従います（ベースメジャーは再集計せず、そのまま射影します）。

```bash
python3 skills/sap-calcview-to-dbt/scripts/calcview_to_sql.py path/to/calculation.xml --out output_sql
# マッピング表を使う場合（datasource_id, sf_database, sf_schema, sf_table）:
python3 skills/sap-calcview-to-dbt/scripts/calcview_to_sql.py folder/with/views/ --out output_sql --mapping mapping.csv
```

式は仕様 §7.3 の辞書で変換します
（`daysbetween(a, b)` → `datediff(day, a, b)`、`adddays(d, n)` →
`dateadd(day, n, d)`、`$$IP_X$$` → dbt の `var('ip_x', …)` など）。
変換できないものは SQL の冒頭に `-- TODO` として残ります。黙って落とす
ことはありません。マッピング表がない場合、データソースはプレースホルダ名
になり、TODO としてフラグが立ちます。

dbt プロジェクト生成 — sources / staging / intermediate / marts を
`ref()` / `source()` で配線し、`key="true"` 属性からキーテストも生成します。
着地先 DB・スキーマ、レイヤ名、intermediate への分割ルールはプロジェクト
プロファイルで決めます（`skills/sap-calcview-to-dbt/references/project-profile-template.yaml` を
作業フォルダに `project_profile.yaml` としてコピー。収録値は汎用ダミー）。

```bash
python3 skills/sap-calcview-to-dbt/scripts/calcview_to_dbt_project.py folder/with/views/ --out dbt_project \
    --mapping mapping.csv --profile project_profile.yaml
```

```
dbt_project/
├─ dbt_project.yml
├─ ISSUES.md               … TODO・未対応項目を集約した課題一覧（チェックボックス形式）
├─ inventory/              … ビューごとの棚卸し（チーム共有用）
└─ models/
   ├─ _sources.yml          … 着地テーブル（マッピング表から）
   ├─ staging/stg_*.sql     … 着地テーブルごとのパススルーモデル
   ├─ intermediate/int_*.sql … 大きいビューから切り出したノード（プロファイルのルール）
   └─ marts/<view>.sql      … ビューごとの最終モデル＋ _marts.yml（テスト）
```

出力（ビューごと）:

```
output/<ビュー名>/
├─ ir.json                 … 中間表現
├─ summary.md              … ノード数、リネージ解決率、式のカバレッジ
└─ inventory/
   ├─ nodes.csv            … ノード（種別、入力、出力、フィルタ、結合）
   ├─ datasources.csv      … データソース（マッピング表の元）
   ├─ lineage.csv          … 出力カラム → 元テーブル.カラムの系譜
   ├─ expressions.csv      … 式、使用関数、未知関数、変数
   ├─ variables.csv        … 変数 / 入力パラメータと使用箇所
   └─ unsupported.md       … 手作業が必要な項目
```

## サンプル

`skills/sap-calcview-to-dbt/examples/` にフィクスチャが 2 本あります。

- `SALES_ORDER_WORKLIST.hdbcalculationview` — 公開されている openSAP
  サンプルを忠実に再構成したもの（Join × 3、データソース × 4、出力
  16 カラム）。リネージは **16/16** が元テーブルまで解決します
  （`PRODUCTDESC ← PRODUCT_DESCRIPTION` のようなリネームを含む）。
- `SYNTHETIC_ALL_NODES.hdbcalculationview` — 全ノード種別を網羅した
  合成ビュー。Projection（フィルタ + 計算列）、Join、Aggregation、
  Union（定数マッピング付き）、Rank、入力パラメータ、制限メジャー
  （パーサが未対応として正しく検出します）。

期待サマリーと生成 SQL のスナップショットは
`skills/sap-calcview-to-dbt/examples/expected/` にあります。試し方:

```bash
python3 skills/sap-calcview-to-dbt/scripts/calcview_parser.py skills/sap-calcview-to-dbt/examples --out output
python3 skills/sap-calcview-to-dbt/scripts/calcview_to_sql.py skills/sap-calcview-to-dbt/examples --out output_sql
```

## よくある質問

### SAP HANA の計算ビューを Snowflake SQL に変換するには？

HANA Studio で Calculation View を開き、XML 定義を
`calculation.xml` として保存するか、HANA プロジェクトの
`.hdbcalculationview` ファイルを用意して、`calcview_to_sql.py` に
渡してください（本スキルを入れた Claude Code に頼んでも同じです）。
ノードごとに 1 CTE の Snowflake SQL と、そのビューの依存関係の
棚卸しが得られます。

### calculation.xml は外部にアップロードされますか？

されません。パースも生成もすべてローカルの Python（標準ライブラリ
のみ）で完結します。クライアントの XML を外部に出さないことが、
SaaS 変換ツールに対する本ツールの存在理由です。

### SAP BW / BW/4HANA → Snowflake 移行に使えますか？

はい、それが主用途です。エクスポートした Calculation View の
フォルダをパーサに渡せば、資産全体の移行前棚卸し（依存関係、
リネージ、式のカバレッジ、手作業項目）が得られ、ビューごとに
dbt モデルを生成して BW 側の出力と突合できます。対象は
Calculation View 層で、BW 変換ルーチン・ABAP・BEx クエリは
範囲外です。

### 生成される dbt プロジェクトはどんな形ですか？

マッピング表から作る sources、着地テーブルごとのパススルー
staging、大きいビューから切り出す intermediate、Calculation View
ごとの mart を `ref()` / `source()` で配線し、`key="true"` 属性
からキーテストを生成します。レイヤ名や着地先スキーマは
プロジェクトプロファイルで制御できます。

### 対応している Calculation View は？

Graphical（TREE_BASED）Calculation View です。Script-based は
検出して棚卸ししますが、手続きロジックは手作業レビューが要ります。
制限メジャー、階層、通貨換算は近似せず手作業項目として
フラグを立てます。

## リポジトリ構成

```
.claude-plugin/            … プラグイン＋マーケットプレイスのマニフェスト
skills/sap-calcview-to-dbt/
├─ SKILL.md                … スキル定義（Claude Code が読む）
├─ scripts/                … パーサ、SQL 生成、dbt プロジェクト生成、
│                            式変換（Python 標準ライブラリのみ）
├─ references/             … 再現仕様（設計の正本）と
│                            プロジェクトプロファイル雛形
└─ examples/               … フィクスチャ＋期待サマリー・SQL スナップショット
```

## コントリビューション

歓迎します。進め方は [CONTRIBUTING.md](CONTRIBUTING.md)（英語）を見て
ください。特に、実務で出てくる式の関数や XML 構造の知見がありがたいです
（フィクスチャは合成例のみ。クライアントの XML は絶対に commit しないで
ください）。

## ライセンス

MIT
