# 第4章　注文ログを読むツールを登録し、呼び出せる人を確かめる

架空の注文を1件送り、その注文のログだけを返すAPIを作ります。同じ注文を調べても、呼び出した人とポリシーの設定によって結果がどう変わるでしょうか。次の3講では同じ環境と注文を使います。

| 講義 | 操作 | 見比べるもの |
| --- | --- | --- |
| 第16講　ログ取得APIをMCPツールとして登録する | このページで注文とログ取得APIを用意し、[Gatewayに登録](gateway.md) | 注文を送るURLと、ログを読むURL |
| 第17講　MCPクライアントとHarnessからツールを呼び出す | 直接呼び出した結果を控え、[Harness経由の結果](harness.md)と比較 | 呼び出し元のロール、ツール名、注文のリクエストID |
| 第19講　Cedar Policyでツール呼び出しの許可・拒否を確かめる | [2つのロールで同じ入力を比較](gateway.md) | ポリシーの判定と、実際にログが返ったか |

実習では直接呼び出しと2ロールの比較を続けて行い、それからHarnessを接続します。第18講のOAuthの実演にはこの環境を使いません。後の講義から始める方も、初回はここから進めてください。

## 1　環境を決める

- 東京リージョンを使える演習専用のAWSアカウントを用意します。ほかの方と同じアカウントで同時に行うと、固定の名前が重なります。以前の演習が残っている場合も、名前を変えて続けずに止めてください。
- CloudFormation、Lambda、CloudWatch Logs、IAMの演習用ロールとポリシー、AgentCoreのGateway・Policy・Harnessを作成、確認、削除する権限が必要です。ロールの引き渡しと切り替え、メトリクスの閲覧、東京でのQwen3-Coderの利用可否も先に確認します。組織のアクセス制限やモデルの利用条件は管理者に確認してください。
- Lambdaの呼び出し、ログの記録・検索、Gateway、Policy、Runtime、モデルの推論などに料金がかかる場合があります。[AgentCoreの料金](https://aws.amazon.com/bedrock/agentcore/pricing/)と[モデルの料金](https://aws.amazon.com/bedrock/pricing/)を確認し、終了後は必ず片付けます。
- LinuxのBashで、GNU date、Git、Python 3.13（venvとpipを含む）、AgentCoreの操作に対応するAWS CLI v2、jqを使います。第2・3章の仮想環境を引き継がず、新しい端末で始めます。講義の固定版から取得した教材リポジトリの一番上、つまり `harness` フォルダーが見える場所で始めます。以後は同じ端末と作業場所を使います。
- CloudShellでは `python3.13 --version` と `df -h "$HOME"` を確認します。容量が足りなければ、空き容量と永続的な保存場所を確保してから始めます。作業場所を失うと、作成したリソースを特定できなくなることがあります。

**コードは1枠ずつ実行し、途中でエラーやタイムアウトが出たら、そこで止まります。** 作成や注文の再送はせず、作業フォルダー、作成時のIDと時刻、最後の出力を手元に残します。ログや状態ファイルにはアカウントの情報が含まれます。公開したり、Gitに追加したりしないでください。途中で端末を閉じた場合は[中断したとき](#interrupted)を確認してください。

```bash
umask 077
export REPO_ROOT="$PWD"
export EXERCISE_DIR="$REPO_ROOT/harness/sections/s04"
export SAMPLE_APP_DIR="$REPO_ROOT/aws-observability-sample-app"
export AWS_REGION=ap-northeast-1 AWS_DEFAULT_REGION=ap-northeast-1
export AWS_MAX_ATTEMPTS=1 AWS_PAGER="" AWS_DEFAULT_OUTPUT=json
export APP_STACK=s04-498-app READER_STACK=s04-498-reader
s04_check_cli() {
  local command
  test "$(date -u -d '@0' +%s)" = 0 || return 1
  git --version && jq --version && aws --version || return 1
  for command in get-gateway get-gateway-target get-policy-engine get-policy get-harness get-agent-runtime; do
    aws bedrock-agentcore-control "$command" --generate-cli-skeleton input >/dev/null || return 1
  done
}
s04_check_cli && cd "$EXERCISE_DIR" &&
  test -f provision.py && test -f gateway_lab.py &&
  test ! -e .s04-498-gateway-state.json && test ! -e harness-state.json &&
  test ! -e "$REPO_ROOT/.venv-s04" && test ! -e "$SAMPLE_APP_DIR" &&
  python3.13 -m venv "$REPO_ROOT/.venv-s04" &&
  source "$REPO_ROOT/.venv-s04/bin/activate" &&
  python -m pip install --no-cache-dir -r requirements.txt &&
  python -m pip check &&
  echo "準備完了"
```

CLIの対応状況は入力項目のひな型を表示する機能で調べます。ここではAWSに作成要求を送りません。コマンドが見つからないときは、対応する環境を用意してから始めてください。

「準備完了」が出たら、注文を受ける[サンプルアプリ](https://github.com/toma1110/aws-observability-sample-app/tree/3a3599121537bb83a9b7afd42162a8635aeee59b)を取得します。アプリ付属の `deploy.sh` と `cleanup.sh` は使いません。この章では新しいスタックだけを作り、作成したIDで片付けます。

```bash
git clone https://github.com/toma1110/aws-observability-sample-app.git "$SAMPLE_APP_DIR" &&
  git -C "$SAMPLE_APP_DIR" checkout --detach 3a3599121537bb83a9b7afd42162a8635aeee59b &&
  git -C "$SAMPLE_APP_DIR" rev-parse HEAD
```

最後に表示された40文字が上の番号と一致することを確かめます。続いて、実行先を読み取ります。

```bash
aws sts get-caller-identity --region "$AWS_REGION" --query '[Account,Arn]' --output table
```

表示されたアカウント番号と呼び出し元が、事前に選んだ演習用のアカウント・ロール・セッションに一致することを確認します。以下の空欄を、その12桁の番号と表示されたARN全体で埋めます。アクセスキーやトークンは入力しません。

```bash
export EXPECTED_ACCOUNT=''
export EXPECTED_CALLER_ARN=''
actor=(--expected-account "$EXPECTED_ACCOUNT" --expected-caller-arn "$EXPECTED_CALLER_ARN")
python provision.py preflight-app "${actor[@]}"
```

`Read-only app preflight passed` が出たら、2つのスタックと関連する名前が空いています。この時点では作成していません。

## 2　アプリとログ取得用のReaderを作る

最初にアプリだけを作ります。作成中に表示される `Create-only CloudFormation request accepted:` に続く `arn:aws:cloudformation:` から末尾の識別子までが **今回のアプリのStackId** です。アプリ用と書いて安全な場所に控え、完了まで待ちます。

```bash
python -u provision.py create-app "${actor[@]}" --sample-app-dir "$SAMPLE_APP_DIR"
```

`appStack` の状態が `CREATE_COMPLETE` になったら、空欄に今控えたIDを入れます。次の関数は、保存したIDと現在の同名スタックが一致し、スタックの出力とLambdaの設定が同じURLを指し、認証が `AWS_IAM` のときだけURLを返します。

```bash
export APP_STACK_ID=''
checked_function_url() {
  local name="$1" saved="$2" key="$3" stack config url
  [[ -n "$saved" ]] || return 1
  stack=$(aws cloudformation describe-stacks --stack-name "$name" --query 'Stacks[0]') || return 1
  jq -e --arg id "$saved" '.StackId == $id and .StackStatus == "CREATE_COMPLETE"' <<<"$stack" >/dev/null || return 1
  url=$(jq -er --arg key "$key" '.Outputs[] | select(.OutputKey == $key) | .OutputValue' <<<"$stack") || return 1
  config=$(aws lambda get-function-url-config --function-name "$name") || return 1
  jq -er --arg url "$url" 'select(.AuthType == "AWS_IAM" and .FunctionUrl == $url) | .FunctionUrl' <<<"$config"
}
FUNCTION_URL=$(checked_function_url "$APP_STACK" "$APP_STACK_ID" FunctionUrl) &&
  export FUNCTION_URL && echo 'アプリのURLと認証を確認'
```

確認の表示が出たら、Readerの名前も空いていることを再確認して作ります。Readerはアプリのロググループ `/aws/lambda/s04-498-app` を検索するための関数です。

```bash
python provision.py preflight "${actor[@]}" &&
  python -u provision.py deploy-reader "${actor[@]}"
```

今度は `Create-only CloudFormation request accepted:` の後から `; waiting` の手前までを **ReaderのStackId** として控えます。`readerStack` が `CREATE_COMPLETE` になったら下に入れ、アプリと違うURLであることを確認します。

```bash
export READER_STACK_ID=''
READER_FUNCTION_URL=$(checked_function_url "$READER_STACK" "$READER_STACK_ID" ReaderFunctionUrl) &&
  test -n "$FUNCTION_URL" && test "$FUNCTION_URL" != "$READER_FUNCTION_URL" &&
  export READER_FUNCTION_URL && echo 'ReaderのURLと認証を確認'
```

## 3　注文を1件送り、同じIDのログを見つける

「ReaderのURLと認証を確認」が表示されたら、アプリにだけ架空の注文を1件送ります。注文用のスクリプトにも、作成時のアプリのIDを `STACK_NAME` として渡します。

```bash
test -n "$APP_STACK_ID" && test -n "$READER_FUNCTION_URL" &&
  STACK_NAME="$APP_STACK_ID" python "$SAMPLE_APP_DIR/invoke.py" "$FUNCTION_URL" '{"sku":"SKU-BLUE-02","quantity":1}'
```

`HTTP 200` と `"status": "accepted"` を確認します。次の空欄には応答の **`requestId`** を入れてください。`orderId` は注文番号なので、ここで検索するIDとは異なります。

```bash
export REQUEST_ID=''
find_completion() {
  local pattern
  [[ "$REQUEST_ID" =~ ^[0-9a-fA-F-]{36}$ ]] || return 1
  pattern=$(printf '{ $.event = "request_complete" && $.requestId = "%s" }' "$REQUEST_ID")
  aws logs filter-log-events --log-group-name "/aws/lambda/$APP_STACK" \
    --filter-pattern "$pattern" --query 'events[].{timestamp:timestamp,message:message}' --output json
}
find_completion
```

ログが届くまで時間がかかる場合があります。空の配列なら少し待って `find_completion` だけを実行します。注文は再送しません。1件だけ見つかり、`message` のイベント名が `request_complete`、IDが注文応答の `requestId` と一致し、ステータスが200であることを確かめます。

次の空欄にその行の `timestamp`（ミリ秒）を入れます。実行時間を表す `durationMs` は使いません。前1秒、後2秒の計3秒を検索範囲とします。

```bash
export EVENT_TIMESTAMP_MS=''
if [[ "$EVENT_TIMESTAMP_MS" =~ ^[1-9][0-9]{12}$ ]]; then
  export START_TIME_MS="$((EVENT_TIMESTAMP_MS - 1000))"
  export END_TIME_MS="$((EVENT_TIMESTAMP_MS + 2000))"
  printf '検索範囲 %s ～ %s ミリ秒\n' "$START_TIME_MS" "$END_TIME_MS"
fi
```

検索範囲が表示されたら、[第16講の続き　Gatewayへの登録](gateway.md)に進みます。Readerが探すのは、過去7日以内、10分以内の範囲にある該当ログです。0件なら404、複数なら409、10ページを調べても続きがあり1件と確定できないときは503を返します。後の比較でも同じIDと検索範囲を使ってください。

<a id="stack-cleanup"></a>
## 4　Readerとアプリを片付ける

[Harness](harness.md)と[Gateway](gateway.md#gateway-cleanup)の片付けが済み、作成した2件のStackIdが手元にあることを確認します。手順2で両方を作成し、Gatewayを作る前に終了する場合もここを使えます。削除すると注文のログも消えます。

```bash
(
  test -n "$APP_STACK_ID" && test -n "$READER_STACK_ID" &&
    test "$APP_STACK_ID" != "$READER_STACK_ID" || exit 1
  python provision.py cleanup-reader --expected-account "$EXPECTED_ACCOUNT" \
    --expected-caller-arn "$EXPECTED_CALLER_ARN" --expected-stack-id "$READER_STACK_ID" &&
  python provision.py cleanup-app --expected-account "$EXPECTED_ACCOUNT" \
    --expected-caller-arn "$EXPECTED_CALLER_ARN" --expected-stack-id "$APP_STACK_ID" &&
  python provision.py preflight-app --expected-account "$EXPECTED_ACCOUNT" \
    --expected-caller-arn "$EXPECTED_CALLER_ARN"
)
```

各スタックの削除前に名前、タグ、作成時のIDを照合します。Readerで停止したらアプリの削除には進みません。最後の `Read-only app preflight passed` と、両スタックが `null`、関数・URL・ロググループとReaderのロールの存在がすべて `false`、アプリのロール一覧が `[]` であることを確認します。ここまで確認してから、手元の状態ファイルと控えを安全に片付けます。

<a id="interrupted"></a>
## 中断したとき

- 作成の結果が不明、IDを紛失、同名の別IDが表示される、操作がタイムアウトした、という場合は、再送も削除もしません。スタック名から引き直したIDで控えを置き換えないでください。どこまで進んだか、作業日時とエラーの種類を管理者または講師に伝え、残ったリソースの確認を依頼してください。環境固有の情報は伏せます。
- アプリだけ作ってReader作成前に自分で中止した場合は、アプリの作成完了、作成時のIDと呼び出し元を確認し、ReaderもGatewayも作成していない場合に限り、下のアプリ単独の手順を使います。Readerを作ろうとして失敗した場合には使いません。
- 別の端末から片付ける場合は、元の教材と状態ファイルを保持し、元の作業フォルダーに戻ります。東京と同じ呼び出し元を確認し、元の仮想環境を有効にし、手元に残した作成時の値だけを使います。以前と違う呼び出し元や作業場所しか用意できない場合は止めてください。

**アプリだけを作って中止した場合の専用手順**

```bash
test -n "$APP_STACK_ID" &&
  python provision.py cleanup-app --expected-account "$EXPECTED_ACCOUNT" \
    --expected-caller-arn "$EXPECTED_CALLER_ARN" --expected-stack-id "$APP_STACK_ID" &&
  python provision.py preflight-app --expected-account "$EXPECTED_ACCOUNT" \
    --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

手順4と同じ表示で不在を確認します。
