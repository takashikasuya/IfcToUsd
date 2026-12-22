# IFC2USD

**IFC（建築BIM）モデルを構造化された [OpenUSD](https://openusd.org/) ステージへ変換し、
ボクセル解析・glTF・自己完結型Webビューワー・ビルOS連携のデジタルツイン表示まで、
ひとつのCLIで扱えるツールキット。**

IFCの空間階層（Site → Building → Storey → Space / Element → Object）をUSDのXform階層として再現し、
各エレメントにメッシュ・UsdPreviewSurfaceマテリアル・IFC由来のメタデータ
（GUID・クラス・名称・緯度経度など）を `customData` として付与する。

> 📖 システム全体の解説（概要・アーキテクチャ・機能・使い方・利用技術）は
> [`docs/overview.html`](docs/overview.html) をブラウザで開いても読める。

## 目次

- [主な機能](#主な機能)
- [クイックスタート](#クイックスタート)
- [コンセプトとアーキテクチャ](#コンセプトとアーキテクチャ)
- [CLIコマンド](#cliコマンド)
  - [`convert` — IFC→USD変換](#convert--ifcusd変換)
  - [`voxelize` — ボクセル化](#voxelize--ボクセル化)
  - [`export-gltf` — glTF(GLB)エクスポート](#export-gltf--gltfglbエクスポート)
  - [`serve` — Webビューワー](#serve--webビューワー)
  - [`space-voxelize` — 空間ボクセル化（デジタルツイン用）](#space-voxelize--空間ボクセル化デジタルツイン用)
- [デジタルツイン表示モード](#デジタルツイン表示モード)
- [テスト](#テスト)
- [リポジトリ構成](#リポジトリ構成)
- [動作要件](#動作要件)

## 主な機能

- **IFC→USD変換** — 空間階層・ジオメトリ・マテリアル・メタデータを忠実にUSDへ。
  変換結果が常に唯一の正本（single source of truth）
- **ボクセル化** — 表面/内部充填の占有ボクセルをLOD付きで生成。
  Morton(Z-order)符号化 + delta+RLE圧縮のJSONと、正本を書き換えないPointInstancer USDレイヤーの2形式
- **glTF(GLB)エクスポート** — Webビューワーの表示形式であり、単体でも利用可能
- **自己完結Webビューワー** — three.js同梱・CDN参照なし・ビルド不要。
  階層ツリー、クリック選択、プロパティパネル、表示モード/LOD切替、断面クリップ、
  SDF（符号付き距離場）水平断面オーバーレイ
- **デジタルツイン表示モード** — GUTPビルOSのREST APIと連携し、センサー計測値による
  要素の色マッピング（Live）、部屋単位のボクセルヒートマップ、時系列再生（Playback）

## クイックスタート

[uv](https://docs.astral.sh/uv/) だけで完結する（conda や USD のソースビルドは不要）。

```bash
# 依存関係のインストール（.venv を自動作成）
uv sync

# IFC→USD変換（既定で高速・省容量な output/<name>_structured.usdc を出力）
uv run ifc2usd files/ToyodaLab.ifc

# 変換結果をブラウザで閲覧
uv run ifc2usd serve output/ToyodaLab_structured.usdc
# → http://127.0.0.1:8000 が開く
```

## コンセプトとアーキテクチャ

このリポジトリは大きく2つのことをする。

1. **IFC→USD変換**（`convert`）: IFCの空間階層・ジオメトリ・マテリアル・メタデータを、
   忠実にUSDへ変換する。これが正本になる。
2. **変換結果の統合閲覧**: 変換したUSDを、ボクセル化・SDF解析・軽量な配信形式へと
   派生させ、複数の閲覧手段を提供する。

閲覧手段を1つの独自ビューワーに寄せるのではなく、**Hydra（USDのレンダリング抽象化層）の
設計思想に倣い、「シーンデータの用意」と「実際のレンダリング」を分離**している
（詳細は [`docs/viewer/README.md`](docs/viewer/README.md)）。そのため実行経路は2系統ある:

- **経路A（USDネイティブ）**: `voxelize` が生成するPointInstancerレイヤーを、USDを直接読める
  既存ビューワー（usdview / Blender / NVIDIA Omniverse）でそのまま開く。独自レンダラは書かない。
- **経路B（Webビューワー、本命）**: `serve` が起動する、three.jsベースの自己完結Webビューワー。
  ネットワーク接続の無い環境でも動く（CDN参照なし、three.jsは同梱）。

```mermaid
flowchart LR
    IFC[".ifc"] -->|convert| USD[("structured USD（正本）")]

    USD -->|export-gltf| GLB["GLB"]
    USD -->|voxelize| VOXUSD["PointInstancer USD\n(voxelLOD variantSet)"]
    USD -->|voxelize| VOXJSON["voxels.json v3"]

    IFC -->|space-voxelize| SPACEVOX["space_voxels.json\n(IfcSpace帰属マップ)"]

    USD -->|serve| ASSETS["静的アセット一式\nGLB + scene.json + voxels.json\n(+ sdf.json / twin.json / space_voxels.json)"]
    ASSETS --> VIEWER["three.js Webビューワー\n(ブラウザ、経路B)"]

    BOS["GUTPビルOS\nREST API"] <-->|"/api/twin/* 同一オリジンプロキシ"| VIEWER

    USD -.->|そのまま開ける| NATIVE["usdview / Blender / Omniverse\n(経路A)"]
    VOXUSD -.-> NATIVE
```

設計上の不変条件:

- **`convert` が生成するUSDが常に唯一の正本。** `voxelize`/`export-gltf`/`serve` はいずれも
  この正本を読むだけで書き換えない（PointInstancerレイヤーも既存USDへの参照を持つ独立ファイル）。
- **派生アセットはすべて「付加的」。** voxels.json / sdf.json / twin.json / space_voxels.json は
  存在しなければビューワーの既存動作を一切変えない。`scene.json` の `assets.*` キーで存在を伝える。
- **WebビューワーはUSDを直接パースしない。** `serve` が組み立てるGLB + scene.json ほか軽量な
  派生ファイルだけを読む。
- **ビルOSのURL・認証情報はサーバー側にのみ存在する。** ブラウザからは同一オリジンの
  ホワイトリスト済みプロキシ（`/api/twin/values`・`/api/twin/history`）越しにしか到達できない。

## CLIコマンド

### `convert` — IFC→USD変換

```bash
uv run ifc2usd convert files/ToyodaLab.ifc -o output/model.usda --y-up --verbose
uv run ifc2usd files/ToyodaLab.ifc            # サブコマンド省略時の後方互換形
uv run python -m ifc2usd files/ToyodaLab.ifc  # モジュールとしても起動可能
```

| 引数 | 説明 |
| --- | --- |
| `ifc_path` | 入力する `.ifc` ファイル（必須） |
| `-o, --output` | 出力する `.usd` / `.usda` / `.usdc` パス（既定: `output/<name>_structured.usdc`、明示 `.usda` も可） |
| `--y-up` | Y-UP軸で出力（既定はIFC標準のZ-UP） |
| `--storey GLOBALID` | その IfcBuildingStorey に置かれた要素（下の IfcSpace に置かれた要素を含む）だけを出力 |
| `--global-ids FILE` | FILE に列挙した要素（1 行 1 GlobalId。空行と `#` で始まる行は無視）とその集約の部品だけを出力 |
| `--include-spaces` | `IfcSpace`（部屋）の形状も出力（既定では出さない。下記） |
| `-v, --verbose` | 詳細ログを出力 |

`--storey` と `--global-ids` は同時に指定できない。どちらも空間の階層（Site・Building・Storey）は保ち、
範囲外の要素の prim を出さない。部品だけを選んだ集約の親は空のグループとして残る。範囲はルートの
customData `ifcScope`（`{"storey": ...}` または `{"globalIds": [...]}`）に記録され、`export-gltf` などの
後段は範囲を絞った USD をそのまま入力にする。見つからない GlobalId、階でない `--storey`、空間要素を
含む `--global-ids` は終了コード 2。

```bash
uv run ifc2usd convert files/ToyodaLab.ifc -o output/2f.usdc --storey 2O2Fr$t4X7Zf8NOew3FLOH
uv run ifc2usd convert files/ToyodaLab.ifc -o output/selected.usdc --global-ids selected.txt
```

#### `--include-spaces` — 部屋（IfcSpace）の形状

部屋の形状を `<Space>/spaceMesh` に書く。既定の出力は変わらない。

- `purpose = guide`（既定の表示には出ない）。色は灰色、`displayOpacity` 0.3。GUID・class・Name は、今までどおり親の
  Space の customData にある。
- 建物の要素（`mesh` prim）とは名前を分けてあるので、`voxelize`・`--physics-roles`・`serve` は部屋を要素として扱わない。
- `--storey` と併用すると、その階の部屋だけを出す。`--global-ids` とは併用できない（終了コード 2）。
- 形状を持たない `IfcSpace` は、今までどおり空のグループになる。

```bash
uv run ifc2usd convert files/ToyodaLab.ifc -o output/rooms.usdc --include-spaces
uv run ifc2usd export-gltf output/rooms.usdc -o output/rooms.glb              # 部屋を含む（半透明）
uv run ifc2usd export-gltf output/rooms.usdc -o output/model.glb --no-spaces  # 部屋を省く
```

#### `--physics-roles FILE` — USD Physics（衝突体と扉の関節）

IMS の `physics-roles-v1`（plugin version 3 まで）を読み、`role` どおりに USD Physics を書く。
クラス名からの推測はしない。表に無い要素には何も付けない。`articulated` が無い入力では、出力は
これまでとバイト単位で同一（`/PhysicsJoints` も作らない）。

- `static`: 要素の `mesh` prim に `CollisionAPI` / `MeshCollisionAPI`（剛体は付けない）。
- `articulated`（`IfcDoor` のみ。それ以外は `ValueError`）: 扉本体の `mesh` prim に `RigidBodyAPI` と
  `CollisionAPI` を付け、`/PhysicsJoints/joint_<GlobalId>` に関節を 1 つ書く（prim 名に使えない文字は
  単射に符号化する：英数字はそのまま、`_` → `__`、`$` → `_D`、その他 → `_Xhh`。元の GlobalId は
  `customData.ifcGlobalId`）。衝突の近似は、`approximation` が無ければ `convexHull`（動く剛体は
  三角形メッシュの衝突を持てないため）。`convexHull` / `convexDecomposition` の指定はそのまま使い、
  `none` は理由付きの `ValueError`。`joint` が無い、
  未知の `type` / `state` / `unit`、要素数が 3 でない座標、有限でない数、`lower > upper` は理由付きの
  `ValueError`（CLI では終了コード 2）。`joint` を持たない古い形式もそのまま読める。
- 部品（`parent` を持つ要素、`joint: null`）は**衝突から外す**（剛体にも衝突体にもしない）。
  扉本体の mesh だけが動く剛体で、部品を同じ剛体にまとめる（prim の再配置）ことはしない。

関節の書き方:

| 項目 | 内容 |
| --- | --- |
| 型 | `revolute` → `UsdPhysics.RevoluteJoint`、`prismatic` → `UsdPhysics.PrismaticJoint` |
| `body0` / `body1` | `body0` は空（世界に固定）、`body1` は扉本体の `mesh` prim |
| 単位 | 座標は IFC の長さ単位 × `lengthUnitScale`（m）÷ stage の `metersPerUnit`。`--y-up` は `/IFC_Model` の回転をそのまま通すので、メッシュと軸がずれない |
| 軸 | `physics:axis = "X"`。`localRot0/localRot1` で関節の X 軸を `axis.direction`（直動は `direction`）に合わせる。`localPos0` は世界での軸の原点、`localPos1` は `body1` のローカル。直動は原点を持たないので世界の原点に置く |
| 上下限 | 回転は度のまま。直動は stage の長さ単位へ換算（`lengthUnitScale` / `metersPerUnit`）。角度は軸まわりの右手系で、正の角度が `opensToward` 側に開く |
| `customData` | `state`（`needs-review` / `confirmed`）、`assumptionId`（無ければ空文字）、`operationType`、`passability`（`articulated` では `blocked`/`passable` が必須。欠落・null は ValueError）、`ifcGlobalId`、回転は `opensToward`（stage のワールド向き） |

`state: needs-review` の関節も書き出す。使ってよいかは `customData.state` を見て利用側（BWS の
世界検証）が決める。

### `voxelize` — ボクセル化

変換済みのUSD（推奨）またはIFCを直接、メッシュの占有ボクセルへ変換する。
複数の `--size` を指定するとLOD（詳細度）ごとのボクセルデータになる。

```bash
uv run ifc2usd voxelize output/model.usda --size 1.0 --size 0.5   # 変換済みUSDから（推奨）
uv run ifc2usd voxelize files/ToyodaLab.ifc --size 0.5            # IFCから直接
uv run ifc2usd voxelize output/model.usda --fill                  # 内部充填（既定は表面のみ）
uv run ifc2usd voxelize output/model.usdc --size 1.0 --profile output/voxel-profile.json
```

出力（`-o` はベース名。既定 `output/<name>_voxels`）:

- `<base>.json` — ボクセルJSON v3（[`docs/viewer/spec.md`](docs/viewer/spec.md) §2）。
  要素(GUID)ごとにMorton符号化・delta+RLE圧縮した占有ボクセル座標と色を格納
- `<base>.usda` — PointInstancerボクセルレイヤー。正本USDを書き換えない独立ファイルで、
  `voxelLOD` variantSetで `--size` ごとのLODを切替できる
  （usdviewでの確認手順は [`docs/viewer/usdview-checklist.md`](docs/viewer/usdview-checklist.md)）

内部充填（`--fill`）はボクセルグリッド上の外部flood-fillによる判定で、
非多様体な実モデルでも安定して動く。
`--profile` を指定すると、USD読込・要素抽出・LOD別占有計算・JSON・PointInstancerの
工程別時間をJSONへ出力する。性能調査用で、ボクセル成果物の内容は変わらない。

### `export-gltf` — glTF(GLB)エクスポート

```bash
uv run ifc2usd export-gltf output/model.usda -o output/model.glb
```

各ノードの `extras` にGUID/class/nameを書き出すため、glTF側でもIFC要素との対応が追える。
`convert --include-spaces` で作った USD では、部屋の形状も半透明のメッシュとして `extras.class: IfcSpace` のノードに付く。
glTF には `purpose` が無く常に表示されるので、要らなければ `--no-spaces` で省く。

### `benchmark` — 性能計測

変換・USD cold open・GLB出力・ボクセル化をそれぞれ新規プロセスで測り、
新規Chromiumプロセスで初回メッシュ表示、全アセット完了、draw calls、
フレーム時間p50/p95を測る。各工程の時間とピークRSS、成果物サイズを
バージョン付きJSONへまとめる。

```bash
# CI向け軽量fixture
uv run ifc2usd benchmark tests/fixtures/minimal.ifc -o output/report

# kawasaki手動・夜間計測。前回値との差分もcomparison.mdへ出力
uv run ifc2usd benchmark files/kawasaki-model.ifc -o output/report \
  --size 2.0 --size 1.0 --baseline output/baseline/metrics.json
```

`<output>/metrics.json`、`<output>/comparison.md`、計測に使った `artifacts/` と
`viewer/` を1コマンドで生成する。`cachePolicy` はCLI工程を `cold`、ブラウザを
`cold-new-browser`、RSS監視間隔を `rssSampleIntervalSeconds` として明記する。
ボクセルサイズの既定は通常viewerと同じ0.5 m。
同一マシン・同一viewportで比較すること。

### `serve` — Webビューワー

変換済みUSDを、ブラウザで動くthree.jsベースのローカルWebビューワーとして配信する。

```bash
uv run ifc2usd serve output/model.usda
# --port 8000（既定） / --no-open でブラウザ自動起動を抑止

# 要素ごとのSDF水平スライスも生成（既定off、追加の計算コストがあるためopt-in）
uv run ifc2usd serve output/model.usda --sdf-slices

# デジタルツインモード（後述）
uv run ifc2usd serve output/model.usda --twin twin-config.json --space-voxels output/spaces.json
```

ビューワーの機能:

- 階層ツリー表示・要素ごとの表示/非表示切替・検索・アイソレート
- 3Dクリックまたはツリーからの選択（GUID/class/customDataを表示するプロパティパネル付き。
  ボクセル表示モードでも選択要素のボクセルがハイライトされる）・ホバー/アウトラインハイライト
- メッシュ/ボクセル/両方の表示モード切替とボクセルLOD切替
- 断面クリップ（高さスライダーで、その高さより上を隠す）
- `--sdf-slices` 指定時: 選択要素のnarrow-band SDF水平断面を半透明オーバーレイ表示
  （白=表面、青=内部、橙=外部）
- `--twin` 指定時: Live色マッピング・凡例・Live Dataパネル・空間ヒートマップ・時系列再生
  （[デジタルツイン表示モード](#デジタルツイン表示モード)参照）

サーバーは `127.0.0.1` のみにバインドし、ディレクトリリスティングは無効。

### `space-voxelize` — 空間ボクセル化（デジタルツイン用）

`IfcSpace`（部屋）ジオメトリをボクセル化し、「どのボクセルがどの部屋に属するか」の
帰属マップを生成する。部屋単位ヒートマップ（E9-5）の前提データで、正本USDには
IfcSpaceが含まれないため、元の `.ifc` と変換済みUSD（`--reference`、原点合わせ用）の
両方を渡す。

```bash
uv run ifc2usd space-voxelize files/ToyodaLab.ifc \
    --reference output/model.usda --size 0.5 -o output/spaces.json
```

隣接する部屋の境界セルは体積の小さい空間へ決定的に帰属させるため、
同じ入力からは常に同じ出力が得られる。

## デジタルツイン表示モード

GUTPビルOSのREST APIと連携し、実際のセンサー計測値を3Dモデル上へ可視化する
（仕様は [`docs/viewer/digital-twin-spec.md`](docs/viewer/digital-twin-spec.md)）。

```bash
uv run ifc2usd serve output/model.usda --twin twin-config.json --space-voxels output/spaces.json
```

- **Live** — メトリック（温度・CO2など）を選び、`/api/twin/values` のポーリングで
  バインド済み要素をturboカラーマップで着色。ポーリング間隔×3より古い値は彩度を落として
  「止まっているのに動いて見える」事故を防ぐ
- **空間ヒートマップ** — `--space-voxels` 指定時、部屋単位の集計値（平均）でボクセルを着色。
  IfcSpaceジオメトリが無いモデルではStorey配下の要素メッシュ着色へフォールバック
- **Playback** — `/api/twin/history` を一括取得してフレーム列へ整形し、スライダー/自動再生で
  過去の値をスクラブ。再生中の逐次fetchはしない。色計算はLiveと完全に同一の関数を通る
- **GUID↔ポイントのマッピング** — ビルOSのデータモデルはIFC GUIDを持たないため、
  `mapping.json` が結合層になる。手動記述・IFCプロパティからの自動生成・ビルOS `customTags`
  逆引きの3経路を `ifc2usd/mapping.py` が提供する
- **セキュリティ** — ビルOSのURL・認証情報は `twin-config.json`（サーバー側）にのみ存在。
  ブラウザへ配信される `twin.json` はメトリック定義とバインディングのみで、プロキシの
  エラー応答も上流URLを含まない

## テスト

小さな合成フィクスチャ（Site/Building/Storeyに色付きの壁2枚）を変換し、座標系・階層・
ジオメトリ・マテリアル・ボクセル化・glTFエクスポート・ビューワー・デジタルツイン連携を
検証するテストを同梱している。外部データ不要で動き、Webビューワー関連はPlaywright
（`uv sync` のdevグループで導入済み）による実ブラウザE2Eテスト
（レンダリング画素の実サンプリングまで行う）。ビルOSはモックHTTPサーバーで代替する。

```bash
uv run pytest                              # 全テストの実行
uv run python tests/generate_fixture.py    # tests/fixtures/minimal.ifc の再生成
```

## リポジトリ構成

```
ifc2usd/                 本体パッケージ / CLI
├── cli.py               CLIエントリポイント（convert / voxelize / export-gltf / serve / space-voxelize）
├── ifc.py               IFCジオメトリ・プロパティ抽出（ifcopenshell 0.8）、IfcSpace抽出
├── usd.py               USDステージ構築、変換済みUSDからの要素抽出
├── voxel.py             占有ボクセル化・Morton符号化・JSON/PointInstancerレイヤー出力
├── sdf.py               narrow-band SDF（符号付き距離場）構築
├── sdf_slice.py         SDFの水平断面グリッド化（ビューワーオーバーレイ用）
├── gltf.py              USD→glTF(GLB)エクスポート
├── scene_index.py       USD→scene.json（ビューワー用の階層・customData抽出）
├── serve.py             静的アセット組み立て + ローカルHTTPサーバー + twinプロキシ
├── twin.py              GUTPビルOS REST APIアダプタ + twin.jsonスキーマ
├── mapping.py           GUID↔ポイントのmapping.json（検証 + 3生成経路）
├── twin_proxy.py        メトリック単位TTLキャッシュ付き同一オリジンプロキシ
├── space_heatmap.py     IfcSpaceボクセル帰属マップ + 空間/Storey単位の値集計
└── viewer/              three.js Webビューワー（ビルド不要、three.js同梱）

docs/
├── overview.html        本システムの解説ページ（ブラウザで直接開ける）
└── viewer/              調査・アーキテクチャ・仕様・バックログ・デジタルツイン仕様

tests/                   pytest + Playwright E2E（モックビルOS含む）
files/                   サンプルIFCモデル
IFC_to_USD.ipynb         変換ロジックのもとになったノートブック（参照用に保持）
```

`IFC_to_GLTF.ipynb` / `IFC_to_RDF.ipynb` / `GLTF_to_Voxel.ipynb` は関連する別系統の
ノートブックパイプラインで、本パッケージの対象外。

## 動作要件

`pyproject.toml` に定義（`uv sync` で解決）:

- Python >= 3.10
- [usd-core](https://pypi.org/project/usd-core/) >= 25.5（OpenUSD）
- [ifcopenshell](https://pypi.org/project/ifcopenshell/) >= 0.8
- [numpy](https://numpy.org/) / [tqdm](https://tqdm.github.io/)
- [trimesh](https://trimesh.org/)（glTFエクスポート）
- [rtree](https://pypi.org/project/rtree/)（ボクセル化の空間判定）
- 開発用: pytest / [Playwright](https://playwright.dev/python/)（ブラウザE2E）

生成されたUSDは usdview（[OpenUSDツール](https://openusd.org/release/toolset.html)）・
Blender（USDインポート）・NVIDIA Omniverse でそのまま開ける。シーン単位はメートル
（`metersPerUnit = 1.0`）。
