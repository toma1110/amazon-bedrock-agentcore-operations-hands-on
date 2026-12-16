# 第4章　Gateway・Identity・Policyでツールへのアクセスを管理する

架空の注文を1件送り、その注文のログを読むツールを作ります。誰が呼び出したか、ポリシーの判定を実際に適用したかによって、同じ注文のログが返る場合と返らない場合を確かめます。

**第16・17・19講は同じ実習環境を使います。** どの講義から開いた方も、初めてならこのページの「教材を取得する」から始めてください。第18講のOAuthの実演は、ここで作る環境を使いません。

前回の作業を片付ける方は、教材を取得し直さず、作成時に控えた版の[中断したときの手順](student-guide.md#interrupted)を使います。

## 教材を取得する

[準備する環境と料金](student-guide.md)を読み、東京リージョンを使える演習用のAWSアカウントと、Gitが使えるLinuxのBashを用意します。前の章の仮想環境を引き継がず、ここで新しい端末を開きます。準備手順の「新しい端末」はこの端末です。以下の教材取得ではAWSリソースは作成しません。

1. Udemyから開いたこのページのURLをコピーします。`/blob/` の直後にある40文字が教材の版を示します。`main` と表示されているときは、講義の教材リンクから開き直してください。
2. 空き容量のある作業場所で次の1行を実行し、入力を求められたらコピーしたURLを貼り付けてEnterを押します。

```bash
read -r -p '第4章のREADMEのURLを貼り付けてください: ' S04_URL
```

3. 次の枠を実行します。同じ名前のフォルダーがある場合は上書きせずに止まります。取得に失敗してフォルダーが残った場合も、別の空き作業場所でやり直してください。

```bash
s04_materials() {
  local base='https://github.com/toma1110/amazon-bedrock-agentcore-operations-hands-on'
  local folder='agentcore-s04' rev
  [[ "$S04_URL" == "$base/blob/"* ]] || return 1
  rev=${S04_URL#"$base/blob/"}
  rev=${rev%%/*}
  [[ "$rev" =~ ^[0-9a-f]{40}$ && "${S04_URL%%[?#]*}" == "$base/blob/$rev/harness/sections/s04/README.md" ]] || return 1
  mkdir "$folder" &&
    git -C "$folder" init -q &&
    git -C "$folder" fetch --depth=1 "$base.git" "$rev" &&
    git -C "$folder" checkout --detach "$rev" &&
    test "$(git -C "$folder" rev-parse HEAD)" = "$rev" &&
    test -f "$folder/harness/sections/s04/student-guide.md" &&
    cd "$folder" &&
    printf '教材の取得完了 %s\n' "$rev"
}
s04_materials || printf '%s\n' '取得できませんでした。URL、作業場所、Gitの出力を確認してください。'
```

「教材の取得完了」とURLにある40文字が表示されたら、**同じ端末で、今いるフォルダーのまま** [注文とログ取得APIを準備する](student-guide.md) の手順1へ進みます。教材の中で使うのは `harness/sections/s04/` です。別の場所にある `sections/s04/` は旧版です。

## 講義と実習の対応

実習では同じ呼び出しを比較しやすいように、MCPクライアントでの確認に続けて第19講の比較を行い、その後でHarnessを接続します。

| 実習順 | 講義 | 確かめること |
| --- | --- | --- |
| 1 | 第16講　ログ取得APIをMCPツールとして登録する | [注文のリクエストIDを控え](student-guide.md)、[Gatewayに登録したツール](gateway.md)を一覧で探します。 |
| 2 | 第17講の直接呼び出し・第19講のCedar Policy | [Gatewayの手順2〜4](gateway.md)で、2つのロールと2つのモードを組み合わせ、ポリシーの判定とログの有無を比べます。 |
| 3 | 第17講　MCPクライアントとHarnessからツールを呼び出す | [Harnessの専用ロール](harness.md)で、直接呼び出したときと同じ注文を調べます。 |

## 終了するとき

第16講でツールの一覧まで確認して終える場合は、許可を追加せず、[Gatewayの片付け](gateway.md#gateway-cleanup)から始めます。Harnessを作成した方は[Harnessの手順5・6](harness.md#harness-cleanup)で本体と専用ログを片付けます。手順1〜4は繰り返しません。その後、[Gatewayとポリシー](gateway.md#gateway-cleanup)、[Readerと注文アプリ](student-guide.md#stack-cleanup)の順に片付けます。削除の確認が終わるまで作成時のIDや状態ファイルを保管してください。[途中で止まった場合](student-guide.md#interrupted)は、作成を繰り返さずに残っているものを確かめます。

[章一覧に戻る](../../../README.md)
