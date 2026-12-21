---
name: sap-calcview-to-dbt
description: Parse SAP HANA Graphical Calculation View XML (calculation.xml / .hdbcalculationview exported from HANA Studio) into an intermediate representation and a full inventory — node list, data sources, column-level lineage, expressions, variables/input parameters, and unsupported/manual items — and generate Snowflake SQL (one CTE per node) from it, as the first steps of reproducing SAP BW/HANA calculation-view logic as dbt models on Snowflake. Use when the user provides or mentions a calculation view XML, asks what a calculation view contains or depends on, wants it converted to SQL/dbt, or plans a HANA/BW to Snowflake+dbt migration. All processing is local and deterministic; never upload calculation view XML to external converter services.
license: MIT
metadata:
  version: "0.11.0"
---

# SAP Calculation View → dbt（棚卸し）

HANA Studio等から抜いた Graphical Calculation View の XML を、Snowflake + dbt へ再現するためのスキル。パース＋棚卸し＋SQL生成＋dbtプロジェクト生成まで対応する。

> **English summary:** This skill parses SAP HANA graphical calculation view XML (`.hdbcalculationview` / `calculation.xml` exported from HANA Studio) and produces (1) a full inventory — nodes, data sources, column-level lineage, expressions, input parameters, and unsupported/manual items, (2) Snowflake SQL with one CTE per node, and (3) a ready-to-run dbt project (staging / intermediate / marts, sources, key tests) for SAP BW/HANA → Snowflake migration. All processing is local and deterministic (Python standard library only, no network calls); client XML is never uploaded to external services, and anything unconvertible is reported in `unsupported.md` / `ISSUES.md` instead of being silently dropped. The instructions below are in Japanese; the workflow, scripts, and output formats are language-independent.

## 原則

- **ローカル完結。** クライアントの calculation.xml を外部SaaSにアップロードしない。変換可否の判断材料が要る場合も、XMLそのものではなく構造の要約だけを扱う。同梱スクリプトは Python 標準ライブラリのみで、ネットワーク通信は一切行わず、読み書きはローカルファイルのみ（Scripts are Python standard-library only, make no network calls, and read/write only local files the user points them at）。
- **決定的処理。** パーサはテンプレート変換のみで、LLMに構造解釈をさせない。
- **黙って落とさない。** 変換できない要素・解決できない参照は `unsupported.md` と IR の `extras` に必ず残す。
- **データ型の正は着地側。** HANA側の宣言ではなく、TROCCO等で着地した側（CDS OData `$metadata` 等）を正とする（詳細は `references/` の変換仕様 §4）。
- **棚卸しはチーム共有物。** inventory は個人の手元で完結させず、プロジェクトの共有場所（既定では生成した dbt プロジェクト内の `inventory/`）に置く。変換判断の誤りに気づいたら、共有ファイル（mapping.csv、プロファイル、inventory）側を直して再生成し、変更が他のメンバーに見える形にする。

## プロジェクトプロファイル（最初に聞く）

着地先や dbt のレイヤ構成は案件ごとに違う。前提を決め打ちしない。**案件の作業フォルダに `project_profile.yaml` が置かれていれば、それを読んで従う**（雛形は `references/project-profile-template.yaml`）。ユーザーが自分で yml を置く運用が基本で、スキルから聞くのはファイルが無い場合の補助手段にすぎない。無い場合は、次をユーザーに聞いて保存するか、仮置きした前提を報告に必ず書いて生成する。

- **出力先**: 棚卸し／SQL／dbtプロジェクトの出力ディレクトリ（`outputs` 節）。コマンド引数で都度指定させるのではなく、プロファイルから読む。無い場合は一度だけ聞いて記録する
- **着地先**: RAW のデータベース名・スキーマ名、着地テーブル命名（同名／接頭辞／ケース変換）
- **ビュー参照の扱い**: 他ビューのデータソースになっている Calculation View を、変換後モデルに接続するか、着地済みテーブルとして扱うか
- **dbt レイヤ構成**: レイヤの名前と接頭辞（`stg_`/`int_`/`marts` 等は一例にすぎない）、`_sources.yml` の置き場
- **INT / MART の分割方針**: 何を intermediate モデルに切り出し、何を mart にするか（例: ノード数しきい値、複数ビューから共有されるノードは int、最終ノードは mart）
- **案件固有の規約**: クライアント（MANDT）フィルタの扱い、通貨・単位換算の方針
- **既存の linter / フォーマッタ**: sqlfluff 等を使っているか、その設定ファイル（`.sqlfluff` 等）と dialect。プロファイルに無くても、作業フォルダに設定ファイルがあればそれを正とする
- **dbt のコーディング規約**: SQL スタイル（キーワードケース、インデント、CTE の書き方）、モデル命名の追加ルール、ドキュメント／テストの要求水準、使用中パッケージ（dbt_utils 等）

聞いた答えは mapping.csv の `sf_database` / `sf_schema` や、dbtプロジェクト生成のレイヤ分割に反映する。答えが得られなかった項目は空欄＋TODOのままにし、勝手に埋めない。

## 手順

1. **入力を確認する。** 対象は `.hdbcalculationview` / `.calculationview`（ルートが `Calculation:scenario` のXML）。`calculationScenarioType` が `SCRIPT_BASED` のものはノード分解の対象外で、検出して報告するだけに留める。
2. **パーサを実行する**（Python標準ライブラリのみ、追加インストール不要）。

   ```bash
   python3 <このスキルのフォルダ>/scripts/calcview_parser.py <XMLファイル or フォルダ> --out <出力先>
   ```

3. **出力を読む。** ビューごとに `<出力先>/<ビュー名>/` ができる。まず `summary.md` で全体像（ノード数・種別、リネージ解決率、式の自動化候補率、未対応件数）を掴み、次に `inventory/` を見る。
   - `nodes.csv` — ノード一覧（種別・入力・出力カラム数・filter有無・結合情報。結合カーディナリティ `join_cardinality*` 列を含む、v0.8.0）
   - `datasources.csv` — DataSource一覧（マッピング表の元データ）
   - `lineage.csv` — 最終出力カラム → 元テーブル.カラムの系譜
   - `expressions.csv` — 式の一覧（使用関数・未知関数・参照変数・変換可否）
   - `variables.csv` — 変数/入力パラメータ（型・必須・デフォルト・使用箇所）
   - `unsupported.md` — 手作業対象（制限メジャー、階層、通貨換算、未知関数、SCRIPT_BASED等）
   - `ir.json` — 中間表現（変換器が内部で使う表現のダンプ。後段の生成器はXMLを直接読むので、このファイル自体は入力にしない）
4. **報告する。** 次の観点で短くまとめる。
   - ノード構成（種別ごとの件数）と最終ノード
   - リネージ解決率。ただし終端が `constant`（定数マッピング）/ `calculated`（計算列）のものは「辿れない」のではなく、それが正しい終端である旨を添える
   - 式の自動化候補率と、未知関数があればその一覧
   - 未対応・手作業アイテムの一覧（件数だけでなく中身）
   - 入力パラメータと、その使用箇所
5. **（任意）フラットSQLを生成する。** dbtプロジェクト生成（手順6）の前提ではない。手順6はXMLから直接生成する。フラットSQLは、JinjaなしでそのままSnowflakeで実行できる形が必要なとき（BW側との突合の下調べ、変換ロジック自体の切り分け、dbtを使わない案件）にだけ使う。

   ```bash
   python3 <このスキルのフォルダ>/scripts/calcview_to_sql.py <XMLファイル or フォルダ> --out <出力先> [--mapping mapping.csv]
   ```

   - ノード = CTE（依存順）、最終SELECTは logicalModel 準拠。**baseMeasureは再集計しない**（仕様 §5.6）。
   - マッピング表（`datasource_id, sf_database, sf_schema, sf_table`）が無いDataSourceはプレースホルダ名＋TODOで出す。黙って実在しないテーブル名を確定形で出さない。
   - 式は `scripts/expr_translate.py` が仕様 §7.3 の辞書で変換する。`$$VAR$$` は dbt の `var()`（§6.1既定）。未知関数は原形のまま残り、TODOとして数える。
   - 生成SQLの冒頭にTODO件数と内訳が出る。報告ではこの件数と中身を必ず添える。
   - 可能なら sqlglot（Snowflake方言）でパース検証する。`var()` のJinjaは検証時のみリテラルに置換する。
6. **dbtプロジェクトを生成する。**

   ```bash
   python3 <このスキルのフォルダ>/scripts/calcview_to_dbt_project.py <XMLファイル or フォルダ> --out <出力先> [--mapping mapping.csv] [--profile project_profile.yaml]
   ```

   - `models/_sources.yml`（着地テーブル。RAW層のymlはこれだけ）、`staging/stg_<source>__<table>`（source CTE → renamed CTE のパススルー）、`marts/<ビュー>`（最終モデル）を生成する。ymlはレイヤ別集約ではなく**モデル別**（v0.9.0）で、全モデルが `.sql` の隣に `<モデル>.yml` を持ち、カラム・説明・テストをそこに集約する（martは `key="true"` 由来の unique/not_null テスト、複合キーは dbt_utils の `unique_combination_of_columns` を生成）。
   - dbtベストプラクティス適用（v0.10.0、仕様 §11.3）: レイヤ別 `+schema`、全モデルへの `group`/`access`（int・staging は private、mart は public、`models/_groups.yml`）、`ref()` の import CTE 集約、カラム `data_type`（XML宣言型→Snowflake写像）と `description`、`.sqlfluff` と `packages.yml`（dbt_utils）の同梱、プロファイルに `loaded_at_field` がある場合の sources freshness、プロファイルで有効化した場合のモデル契約（全カラム型判明時のみ enforced）。
   - カラムの `description` は、XMLに説明が無い場合に **SAP標準フィールドの論理名（英語）** を内蔵辞書で補う（VBELN = Sales Document Number、VKORG = Sales Organization 等、大半のSAPカラムはこれで埋まる）。辞書に無い項目は推測で埋めず空のままにする。
   - 結合カーディナリティ（片側 `1` → その側の結合キーに unique）と referential 結合（左キー→右キーの relationships）から導いたテストは、対象モデルのモデル別ymlへ `severity: warn` で直接入れる（v0.9.0、仕様 §11.2）。モデルに解決できない結合（CTE入力・複合キー）はテストを生成せず、TODOとして `ISSUES.md` に残す。referential 結合は v0.8.0 から `inner join` に変換する（仕様 §5.2）。
   - あわせて、プロジェクト直下の `inventory/`（プロファイルの `outputs.inventory_out`）にビューごとの棚卸し一式を同梱する。チーム共有が目的なので、dbt プロジェクトと一緒にコミットされる前提で扱う。
   - `dfd/<ビュー>.drawio`（v0.11.0）も一緒に出す。ビューごとのデータフロー図（DFD）で、ルートビューから源泉テーブルまで参照元を再帰的に遡り、JOIN（キーと結合型）・UNION ALL・フィルタ付き Projection（抽出）・集計を内部処理として描く。右端がルートビューで、左へ遡るほど上流。SCRIPT_BASED は黄色で示し、`FROM/JOIN` を書かれた順の JOIN 連鎖として描く（サブクエリ内部・カンマ結合は図に出ない）。入力に無いビュー参照は赤の破線で「XML not found」と出る（図のラベルは英語）ので、**あれば必ず報告する**（レポートの `dfdMissingViews`）。不要なら `--no-dfd`。単体実行は `python3 <このスキルのフォルダ>/scripts/calcview_to_dfd.py <XMLファイル or フォルダ> [--view ビュー名] --out dfd`。draw.io での実描画は自動確認していないので、開いて読みにくければ draw-io スキルで手直しする。
   - プロジェクト直下に `ISSUES.md` も生成する。全ビューの TODO と未対応項目を区分別の件数サマリー＋ビュー別のチェックボックス形式で集約した課題一覧で、人間が読んで担当・対応を決めるためのもの。生成物なので手で編集せず、原因側を直して再生成する。各課題には対応する inventory ファイルへの参照が付き、未知の関数のような CSV で数えられる項目は CSV 側を正として生成する（ISSUES.md と CSV で件数が食い違わないように）。
   - レイヤ名・接頭辞・着地先・INT分割ルールはプロジェクトプロファイルに従う。プロファイルの `node_count > N` ルールに当たるビューはノードを `intermediate/int_<ビュー>__<ノード>` に切り出す。
   - 配線は `ref()` / `source()` で行い、参照先が実在するか（dangling ref が無いか）を生成後に確認する。生成 SQL は Jinja をスタブ化して sqlglot でパース検証できる。
   - 生成後、プロファイルまたはプロジェクトに linter 設定（sqlfluff 等）があれば、生成 SQL をそれで検証して結果を報告する。規約に反する出力は、直せるものは直し、直せないものは TODO として残す。
   - dbt 本体の実行（`dbt compile` 等）はこのスキルの範囲外。生成物の検証はパース＋参照整合＋linter まで。
7. **次の段階を案内する。** 実データ突合（仕様 §11）はBW側の出力サンプルが要る。通貨換算・階層・制限メジャーは引き続き手作業範囲（仕様 §9）。

## リファレンス

- 変換ルール・式辞書・検証仕様・未対応範囲は `references/conversion-spec.md`（変換仕様）に従う。
- `examples/` にフィクスチャ2本（サンプルビューの再構成、全ノード種別を網羅した合成XML）と期待値（`examples/expected/` のサマリー＋生成SQLスナップショット）がある。パーサ／生成器を変更したら両フィクスチャで再実行し、期待値と一致するか確認する。

## 既知の制限

- dbtプロジェクト生成はプロジェクト一式の生成まで。マテリアライゼーションは既定（staging/intermediate=view、marts=table）で、増分戦略やスナップショットは未対応。`dbt compile` での検証は未実施（生成側のパース検証＋参照整合まで）。
- Rankは基本対応（`row_number` + しきい値）を実装済み。ただしRankノードの詳細要素は実データで裏取りできていない（実コーパス186件中0件）ため、決め打ちせず汎用キャプチャ（IRの `extras`）で保持している。変数の `variableProperties` のキーは実データで確認済み。
- マッピング表はテーブル対応のみ対応（`calcview_to_sql.py --mapping`）。カラム対応（仕様 §4.2）は未実装で、`datasources.csv` の `mapped_table` はパーサ単体では空のまま。
- 式辞書は仕様 §7.3 の初期版。`component()` の部品番号対応と `weekday()` の起点補正はTODOフラグ付きで出し、実データ確認が前提。
