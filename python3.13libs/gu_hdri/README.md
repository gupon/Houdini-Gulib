# GU HDRI Browser

HDRI をサムネイルで一覧し、クリックでライトのテクスチャに設定するブラウザ。
AI モデルや重い依存ライブラリは使わず、Houdini 22 に同梱の Python(OpenImageIO、numpy、Pillow、PySide6)だけで動く。

- パネル:`Gulib/python_panels/gu_hdri_browser.pypanel`(ペインタブのメニューから GU HDRI Browser)
- ライブラリの構成と build スクリプトの仕様は、ライブラリの root にある `README_hdri_library.md` を参照。要約すると次のとおり。
  ```
  <root>/<ライブラリ名>/full|low|thumb/<名前>.<拡張子>
  <root>/<ライブラリ名>/hdri_library.json   (メタデータ)
  ```
- ライブラリの更新(PowerShell から):`hython -m gu_hdri.build "<root>"`

## モジュールの分け方

| モジュール | 役割 | 依存 |
|---|---|---|
| `core.py` | 構成の決まり、ライブラリの読み込み(読むだけ)、ユーザー設定 | 標準ライブラリだけ |
| `build.py` | low / thumb / メタデータの生成、CLI | OpenImageIO、numpy、Pillow |
| `widget.py` | ブラウザの UI(どの DCC でも使える) | PySide6、core |
| `houdini.py` | Houdini 用の部分(ライトへの設定、パネルの入口) | hou、widget |

- ブラウザ(core と widget)はライブラリに一切書き込まない。生成は build の役目。
- ユーザー設定は `%APPDATA%\gu_hdri\config.json`(root の一覧、Use Full Size)。環境変数 `GU_HDRI_CONFIG` でフォルダを変えられる。UI の状態(並べ替え、サムネイルの大きさなど)は QSettings に保存する。

## ブラウザの挙動

- Add Library:ライブラリ群の一番上のフォルダ(root)を足したり外したりする(複数可)。root 自体が 1 つのライブラリでもよい。
- ライブラリのプルダウン:All Libraries か、1 つのライブラリに絞る。
- 名前の絞り込み:空白区切りの語をすべて含むものを残す。名前の `_` を空白にした形でも一致する。
- Filters:色温度、ダイナミックレンジ、平均 EV、キーライトの割合、幅を範囲で絞る。Warm / Neutral / Cool / Strong key / Soft のプリセット付き。メタデータのない項目は、範囲フィルタを使っている間は隠れる。
- Sort と Group by Library:
  - Group by Library がオンで All Libraries のときは、ライブラリごとに見出し(名前、枚数、水平線)を入れて区切り、並べ替えはライブラリの中で効く。ライブラリの順は常に A→Z。
  - Sort を Name にすると Group by Library が自動でオンになり、それ以外(Temperature など)にすると自動でオフになって、ライブラリをまたいで並ぶ。そのあと手で切り替えてもよい。
  - ライブラリを 1 つに絞っているときは、Group by Library は効かない。
  - パネルを開いたときは、常に Group by Library オンで始まる(前回の状態は持ち越さない)。
  - 見出しをダブルクリックすると、そのライブラリに絞り込む(プルダウンがそのライブラリ名に変わる)。
- 配置:上の段は Add Library / Rescan。下の段は、左にライブラリ / 名前の絞り込み / Filters / Group by Library、右に Sort / 昇順・降順。Filters を押すと、その下に範囲フィルタが開く。ステータスバーは、左に件数と Use Full Size、中央に適用先、右端にサイズのスライダー。
- サイズのスライダー:だいたいの大きさを決める。実際の幅は、列数が横幅にぴったり収まるようにスナップする(項目の間隔と左右の余白で端数を吸収する)。
- 表示:名前の `_` は空白で表示する。サムネイルの下に色温度の丸(6500K を中心に、暖色はオレンジ、寒色は青。中心から離れるほど濃くしてある)、色温度、ダイナミックレンジを出し、キーライトの割合が 10% 以上なら `key NN%` も出す。
- クリック:選択中のライトに設定する。既定では low のパスを渡し、Use Full Size がオンなら full のパスを渡す(ない方は、ある方にフォールバックする)。
- 右クリック:Apply Low / Apply Full / Copy Path / Show in Explorer。
- サムネイルは裏のスレッドで読み込む(NAS 越しでも UI が止まらない)。表示中のものから先に読む。

### Houdini 用の部分(`houdini.py`)

- 選択中の LOP Dome Light には `xn__inputstexturefile_r3ah`、OBJ の Environment Light には `env_map` を設定する。
- 何も選んでいなければ、今のネットワークエディタの LOP ネットワーク(なければ `/stage`)に `domelight::3.0` を作って設定する。
- 操作は 1 回の undo にまとめる。
- ステータスバーの中央に、設定先を `Target: /stage/domelight1` の形で表示する(狭いときは中ほどを省略)。

## ほかの DCC へ移すとき

- Qt を使う DCC(Maya、Nuke、3ds Max、Katana など)は、`widget.HdriBrowser(on_apply=..., target_text=...)` をそのまま使える。書くのは次の 2 つだけ。
  - `on_apply(item, path)`:`path` を DCC のライトに設定し、ステータスに出す文字列を返す。
  - `target_text()`:設定先を表す文字列を返す(省略可)。
- Qt を使わない DCC(Cinema 4D、Blender など)は、UI をその DCC の仕組みで作り直す。そのときも次のものは使い回せる。
  - `core.py`:標準ライブラリだけなので、そのまま読み込める。`core.scan(roots)` で `Item` の一覧(name / library / full / low / thumb / meta、`item.path(use_full)`)が取れる。
  - ライブラリの構成と `hdri_library.json`:DCC によらない決まりなので、別の言語で読んでもよい。
  - 表示の決まり:名前の `_` を空白にする。色温度の丸は `widget.cct_swatch_color`(ミレッドで 6500K からの差を取り、暖色側は色相 30°・150 ミレッドで最大、寒色側は色相 210°・100 ミレッドで最大、彩度は差^0.7 × 0.9)。
  - 生成(build)は Houdini の hython で行えば済むので、ほかの DCC に移す必要はない。
- 単独のアプリとして動かすこともできる:`widget.run_standalone()`(クリックするとパスを表示するだけ)。
