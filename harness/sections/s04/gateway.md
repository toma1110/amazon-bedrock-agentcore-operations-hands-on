# 注文ログを読むツールを登録し、許可と拒否を比べる

[アプリとReaderの準備](student-guide.md)で確認した注文を使います。第16講のツール登録に続き、第17講の直接呼び出しを第19講の比較の1回目として行います。4回の比較を済ませてから、第17講のHarness経由の呼び出しに進みます。注文は送り直しません。

前の手順と同じBashと仮想環境で、GNU版の `date` が使えることを確認し、ブロックごとに結果を確かめてください。Gateway、Policyの評価、ログ取得、CloudWatchの照会などには料金がかかる場合があります。扱うのは実習専用の合成データだけです。最初は拒否判定でもログが返り得る設定です。

**エラー、応答なし、想定外の値が出たら**、そこで止めます。最後のCaller Bで確認する明示的なPolicy拒否は予定した結果です。手順1の関連付けで特定のエラーが出た場合だけ、[再開できる条件](#gateway-resume)を確認します。作成・変更・呼び出し・削除を繰り返さず、作業フォルダーと状態ファイル、作成時のスタックIDを保持します。途中まで作成されたリソースも残り得ます。元の認証先で今回のIDと実際の状態を読み取りで照合し、不明点は操作名とエラーの種類だけを講師に伝えてください。ファイル、ARN、URL、認証情報、ログの内容は公開しません。

## 1. Readerの読み取り操作をGatewayへ登録する

作業場所は `$EXERCISE_DIR` です。次の表示で、東京リージョン、ReaderのURL、今回の注文のリクエストID（`requestId`。`orderId` とは別）、完了イベントを含む3秒間の検索範囲を確認します。アプリの注文送信用URLとは別です。OpenAPI定義は `GET /` の `read_request_log` だけを公開し、デプロイ時にReaderのURLを埋め込みます。

```bash
pwd
printf '%s\n' "$EXERCISE_DIR" "$AWS_REGION" "$READER_FUNCTION_URL" "$REQUEST_ID" "$START_TIME_MS" "$END_TIME_MS"
jq '.paths' openapi.json
```

<a id="gateway-functions"></a>

次のブロックで、本人確認とGateway操作の関数を定義します。**片付けのために端末を開き直した方はこのブロックだけ実行し、[再接続の手順](#gateway-reconnect)へ戻ります。**

```bash
umask 077
export STATE_FILE="$EXERCISE_DIR/.s04-498-gateway-state.json"
s04_identity() {
  local who
  [[ "$PWD" == "$EXERCISE_DIR" && "$AWS_REGION" == ap-northeast-1 ]] || return 1
  [[ "$STATE_FILE" == "$EXERCISE_DIR/.s04-498-gateway-state.json" && ! -L "$STATE_FILE" && ! -e "$STATE_FILE.tmp" ]] || return 1
  who=$(aws sts get-caller-identity --region "$AWS_REGION" --output json) || return 1
  jq -e --arg a "$EXPECTED_ACCOUNT" --arg c "$EXPECTED_CALLER_ARN" \
    '.Account == $a and .Arn == $c' <<<"$who" >/dev/null
}
s04_gateway() {
  s04_identity || { echo '作業場所・リージョン・認証先を確認してください' >&2; return 1; }
  case "$1" in
    add-a-policy|set-mode|cleanup)
      set -- "$@" --expected-gateway-id "$S04_EXPECTED_GATEWAY_ID" \
        --expected-policy-engine-id "$S04_EXPECTED_POLICY_ENGINE_ID" ;;
  esac
  python gateway_lab.py "$@" --expected-account "$EXPECTED_ACCOUNT" \
    --expected-caller-arn "$EXPECTED_CALLER_ARN" --region "$AWS_REGION"
}
```

初回の作成前に、指定したアカウントと呼び出し元で同名のリソースがないか確認します。

```bash
s04_gateway preflight --reader-function-url "$READER_FUNCTION_URL"
```

`gatewayNameExists`、`policyEngineNameExists` と3ロールがすべて `false`、`schemaReady` が `true`、最後に `Read-only preflight passed` が表示されたら進みます。既存の状態ファイルや同名の資源は消さないでください。

次のコマンドは専用のPolicy EngineとGatewayを作り、エンジンを `LOG_ONLY` で接続して、Readerをターゲットに登録します。Caller A・Bの2ロールはGatewayを呼び出します。別のGateway実行ロールがReaderの `AWS_IAM` 認証付きFunction URLを呼び出します。

```bash
s04_gateway deploy --reader-function-url "$READER_FUNCTION_URL"
```

初回の関連付け前に、ロールの変更が反映される時間を取るため30秒待ちます。関連付けで `ValidationException` が出たら `deploy` を繰り返さず、[末尾の再開条件](#gateway-resume)を確認してください。

<a id="gateway-readback"></a>

### 登録後の接続先を確認する

`targetId`、`callerRoleArns` を含む作成完了の表示から、`gatewayId` と `policyEngineId` をそれぞれ手元に控え、次の空欄に入れます。ARNとは別の値です。`gatewayArn` も照合用に控えてください。

```bash
S04_EXPECTED_GATEWAY_ID=''
S04_EXPECTED_POLICY_ENGINE_ID=''
```

<a id="gateway-check-functions"></a>

次のブロックで、作成記録と実際の接続先を照合する関数を定義します。**再接続の方はこのブロックだけ実行し、[再接続の手順](#gateway-reconnect)へ戻ります。**

```bash
s04_load_gateway() {
  GATEWAY_ID=$(jq -er '.gatewayId' "$STATE_FILE") || return 1
  GATEWAY_ARN=$(jq -er '.gatewayArn' "$STATE_FILE") || return 1
  GATEWAY_URL=$(jq -er '.gatewayUrl' "$STATE_FILE") || return 1
  POLICY_ENGINE_ID=$(jq -er '.policyEngineId' "$STATE_FILE") || return 1
  POLICY_ENGINE_ARN=$(jq -er '.policyEngineArn' "$STATE_FILE") || return 1
  CALLER_A_ROLE_ARN=$(jq -er '.roles["s04-498-caller-a"].arn' "$STATE_FILE") || return 1
  CALLER_B_ROLE_ARN=$(jq -er '.roles["s04-498-caller-b"].arn' "$STATE_FILE") || return 1
  export GATEWAY_ID GATEWAY_ARN GATEWAY_URL POLICY_ENGINE_ID POLICY_ENGINE_ARN
  export GATEWAY_RESOURCE_ID="$GATEWAY_ID" CALLER_A_ROLE_ARN CALLER_B_ROLE_ARN
}
s04_control() {
  aws bedrock-agentcore-control "$@" --region "$AWS_REGION" --output json
}
s04_check_gateway() {
  local gateway engine target role name
  s04_identity && s04_load_gateway || return 1
  [[ -n "$GATEWAY_ID" && "$GATEWAY_ID" == "$S04_EXPECTED_GATEWAY_ID" &&
     -n "$POLICY_ENGINE_ID" && "$POLICY_ENGINE_ID" == "$S04_EXPECTED_POLICY_ENGINE_ID" ]] || return 1
  jq -e --arg a "$EXPECTED_ACCOUNT" --arg c "$EXPECTED_CALLER_ARN" \
    --arg r "$AWS_REGION" --arg u "${READER_FUNCTION_URL%/}" \
    '.account == $a and .sourceCallerArn == $c and .region == $r and .readerUrl == $u and
     .readyForToolsList == true and .cleanupStarted == null and .gatewayAttachment.verified == true' \
    "$STATE_FILE" >/dev/null || return 1
  gateway=$(s04_control get-gateway --gateway-identifier "$GATEWAY_ID") || return 1
  engine=$(s04_control get-policy-engine --policy-engine-id "$POLICY_ENGINE_ID") || return 1
  target=$(s04_control get-gateway-target --gateway-identifier "$GATEWAY_ID" \
    --target-id "$(jq -er '.targetId' "$STATE_FILE")") || return 1
  jq -e --slurpfile s "$STATE_FILE" --arg m "$1" '
    .gatewayId == $s[0].gatewayId and .gatewayArn == $s[0].gatewayArn and
    .gatewayUrl == $s[0].gatewayUrl and .status == "READY" and
    .policyEngineConfiguration.arn == $s[0].policyEngineArn and
    .policyEngineConfiguration.mode == $m' <<<"$gateway" >/dev/null || return 1
  jq -e --slurpfile s "$STATE_FILE" '.status == "ACTIVE" and
    .policyEngineId == $s[0].policyEngineId and .policyEngineArn == $s[0].policyEngineArn' \
    <<<"$engine" >/dev/null || return 1
  jq -e --slurpfile s "$STATE_FILE" '.status == "READY" and
    .targetId == $s[0].targetId and .name == "s04-498-reader"' <<<"$target" >/dev/null || return 1
  for name in s04-498-caller-a s04-498-caller-b s04-498-gateway-exec; do
    role=$(aws iam get-role --role-name "$name" --output json) || return 1
    jq -e --arg n "$name" --slurpfile s "$STATE_FILE" '
      .Role.Arn == $s[0].roles[$n].arn and .Role.RoleId != null and
      .Role.RoleId == $s[0].roles[$n].roleId' <<<"$role" >/dev/null || return 1
  done
  jq '{gatewayId,status,policyEngineConfiguration}' <<<"$gateway"
}
```

登録直後は次のコマンドで確認します。

```bash
s04_check_gateway LOG_ONLY && echo 'Gateway・ターゲット・Policy Engine・ロールを照合しました'
```

最後の照合メッセージと `READY`、`LOG_ONLY` を確認します。何も表示されなかった場合も先に進まず、作成記録とAWSの状態を確認します。ここで終了する方は、Caller Aの許可を追加せずに[手順6](#gateway-cleanup)へ進みます。

## 2. ツール名を確認し、Caller Aだけに許可を追加する

Caller Aで一覧を1回取得します。結果ファイルは上書きしません。以降のMCP出力には複数のJSONが並ぶため、まとめて読むときは `jq -s` を使います。

```bash
s04_check_gateway LOG_ONLY && (
  set -C
  python mcp_probe.py --role-arn "$CALLER_A_ROLE_ARN" --gateway-url "$GATEWAY_URL" \
    --list-only > tools.json && jq -s '.' tools.json
)
```

`roleArn` はCaller A、`callerArn` は同じアカウントの `assumed-role/s04-498-caller-a/…` です。`tools` が1件で、名前は `s04-498-reader___read_request_log`、`inputSchema` の必須引数が `request_id`（文字列）、`start_time_ms` と `end_time_ms`（整数）であることを確認してください。

**第16講だけで終える方は次の枠を実行せず、[手順6](#gateway-cleanup)へ進みます。** Caller A の許可はまだ作成していません。

```bash
TOOL_NAME=$(jq -ers '.[-1].tools | select(length == 1) | .[0].name |
  select(. == "s04-498-reader___read_request_log")' tools.json) &&
  export TOOL_NAME TOOL_SELECTOR="@gw/$TOOL_NAME" &&
  s04_check_gateway LOG_ONLY && s04_gateway add-a-policy --tool-name "$TOOL_NAME"
```

作成直後の表示だけで判断せず、保存されたPolicy IDを使って読み戻します。

```bash
s04_control get-policy --policy-engine-id "$POLICY_ENGINE_ID" \
  --policy-id "$(jq -er '.policies[0].policyId' "$STATE_FILE")"
```

`status` と `enforcementMode` がともに `ACTIVE` であることを確認します。Cedarの `permit` の対象は、Caller Aの引受ロール、一覧のツール名、今回のGateway ARNです。Caller Bへの許可は作りません。比較中はこのPolicyを `ACTIVE` に保ち、Gateway側で適用方法を変えます。

## 3. 同じ注文を4回、別々のUTC分で検索する

注文の検索範囲は固定です。一方、Policy判定の集計には**ツールを呼んだ時刻**を使います。専用Gatewayは他の人やプログラムから呼ばないでください。次の関数は、照合後に次のUTC分の5秒付近まで待ち、ツールを1回だけ呼びます。出力の保存先が既にあるときは呼びません。

```bash
s04_probe() (
  set -C
  local mode role next rc
  case "$1" in
    log-a|log-b) mode=LOG_ONLY ;;
    enforce-a|enforce-b) mode=ENFORCE ;;
    *) return 1 ;;
  esac
  s04_check_gateway "$mode" || { echo 'Gatewayの照合で停止しました' >&2; return 1; }
  case "$1" in
    *-a) role=$CALLER_A_ROLE_ARN ;;
    *-b) role=$CALLER_B_ROLE_ARN ;;
  esac
  [[ -n "$REQUEST_ID" && -n "$START_TIME_MS" && -n "$END_TIME_MS" &&
     "$TOOL_NAME" == s04-498-reader___read_request_log ]] || return 1
  [[ ! -e "$1.json" && ! -e "$1.err" ]] || { echo '既存の結果を確認してください' >&2; return 1; }
  next=$(( $(date -u +%s) / 60 * 60 + 65 ))
  date -u -d "@$next" '+呼び出し予定 %FT%TZ' || return 1
  sleep "$((next - $(date -u +%s)))" || return 1
  s04_identity || return 1
  rc=0
  python mcp_probe.py --role-arn "$role" --gateway-url "$GATEWAY_URL" \
    --tool-name "$TOOL_NAME" --request-id "$REQUEST_ID" \
    --start-time-ms "$START_TIME_MS" --end-time-ms "$END_TIME_MS" \
    > "$1.json" 2> "$1.err" || rc=$?
  cat "$1.json" "$1.err"
  printf '終了コード %s\n' "$rc"
  return "$rc"
)
```

以下を**一つずつ**実行します。各回、`callerArn` のロールがAまたはBの指定と一致し、`toolName` と `arguments` の3項目が同じかを確かめます。`toolCallStartedUtc` と `toolCallFinishedUtc` が同じUTC分に収まり、他の回と重なっていないかも控えます。境界をまたいだら、集計をその1回に対応づけず、再送せずに状況を確認します。

### ① LOG_ONLY・Caller A

```bash
s04_probe log-a
```

`isError: false` で、応答の `content` にある `events` は1件です。`timestamp` と `message` 内の `request_complete`、`requestId`、`status`（200）、`durationMs`、`error`（null）を準備時のログと照合します。終了コードだけで成功とは判断しません。

### ② LOG_ONLY・Caller B

```bash
s04_probe log-b
```

Bに該当する許可はありません。それでも①と同じ1件が返るかを確認します。`LOG_ONLY` は判定を記録しますが、拒否判定によってツール実行を止める設定ではありません。

### ③ ENFORCEに切り替えてCaller A

①②を確認したらGateway側だけを切り替えます。

```bash
s04_check_gateway LOG_ONLY && s04_gateway set-mode --mode ENFORCE &&
  s04_check_gateway ENFORCE && echo 'ENFORCEへの変更を確認しました'
```

最後の確認メッセージ、`READY`、`ENFORCE`、同じPolicy Engine ARNを確認してから実行します。

```bash
s04_probe enforce-a
```

①と同じ注文ログ1件が返ることを確かめます。`enforce-a.json` はHarnessの結果と比べるため、そのまま残します。

### ④ ENFORCE・Caller B

```bash
s04_probe enforce-b || echo '表示されたエラーがPolicyによる拒否かを確認してください'
```

ここだけは、非ゼロの終了コードとともに `Tool Execution Denied`、Policyの適用による拒否、該当する許可がなくデフォルトで拒否された旨を確認します。ログイベントは返りません。これだけではReaderへの到達有無までは分かりません。認証失敗、接続エラー、タイムアウトはこの拒否とは区別し、呼び直さないでください。

## 4. CloudWatchで判定と実際の応答を比べる

各ファイルの呼び出し開始時刻からUTCの分の先頭を求め、その1分間だけを調べます。許可と拒否はGateway側のモードごとに、該当するPolicyがなかった件数はモードを指定せずに取得します。

```bash
s04_decisions() (
  local file mode time start end metric
  local -a dims
  s04_identity || return 1
  for file in log-a log-b enforce-a enforce-b; do
    case "$file" in log-*) mode=LOG_ONLY ;; enforce-*) mode=ENFORCE ;; esac
    time=$(jq -ers 'map(.toolCallStartedUtc // empty) | select(length == 1) | .[0]' "$file.json") || return 1
    start="${time:0:16}:00Z"
    end=$(date -u -d "$start + 1 minute" +%FT%TZ) || return 1
    printf '%s  %s  %s ～ %s\n' "$file" "$mode" "$start" "$end"
    for metric in AllowDecisions DenyDecisions NoDeterminingPolicies; do
      dims=("Name=PolicyEngine,Value=$POLICY_ENGINE_ID"
            "Name=TargetResource,Value=$GATEWAY_RESOURCE_ID"
            "Name=OperationName,Value=AuthorizeAction")
      if [[ "$metric" != NoDeterminingPolicies ]]; then
        dims+=("Name=Mode,Value=$mode")
      fi
      aws cloudwatch get-metric-statistics --namespace AWS/Bedrock-AgentCore \
        --metric-name "$metric" --dimensions "${dims[@]}" \
        --start-time "$start" --end-time "$end" --period 60 --statistics Sum \
        --region "$AWS_REGION" --output json || return 1
    done
  done
)
s04_decisions
```

表示された `Label` と `Datapoints` の `Sum` を、各回の応答と並べます。次は1分に1回だけ評価された場合の比較の目安です。

| 試行 | 確認する判定 | ツールの応答 |
| --- | --- | --- |
| ①・③ A | `AllowDecisions` が1 | どちらも同じログ1件 |
| ② B | `DenyDecisions` と `NoDeterminingPolicies` が各1 | ログ1件 |
| ④ B | `DenyDecisions` と `NoDeterminingPolicies` が各1 | Policyによる拒否 |

この集計には呼び出し元やリクエストIDが含まれません。②と④ではどちらも拒否判定が記録され、返る結果は異なる点に注目してください。空の配列は「データ点なし」です。0件と決めつけず、反映を待って読み取り専用の `s04_decisions` だけを再実行できます。値が合わなければ、時刻・対象ID・モードと同じ分の他の評価を確認します。集計を得るためにツールを再送したり、アカウント全体の設定を変更したりしません。

## 5. Harnessで同じツールを使う

4回の結果を記録したら、Gatewayは `ENFORCE` のまま、同じ端末で[Harnessの手順](harness.md)に進みます。最後の直接呼び出しとは別のUTC分を使ってください。Harnessの後片付けを済ませてから下に戻ります。Harnessを一度も作成せずに終える場合は、そのまま次へ進めます。

<a id="gateway-reconnect"></a>

### 端末を開き直して片付ける場合だけ

登録後の照合など、直前の操作が正常に終わったところから片付ける手順です。作成・変更・削除の途中や結果不明の場合には使えません。[元の端末とスタックの確認](student-guide.md#stack-reconnect)を終え、元の作業フォルダーに戻ったら、次の順に進めます。

1. [本人確認とGateway操作の関数](#gateway-functions)のブロックだけを実行してここに戻ります。
2. [接続先を照合する関数](#gateway-check-functions)のブロックだけを実行してここに戻ります。`preflight` や `deploy`、モードの変更、ツールの呼び出しは行いません。
3. 作成完了時に控えた2つのIDを次の空欄に入れます。状態ファイルや現在の一覧から転記しないでください。

```bash
S04_EXPECTED_GATEWAY_ID=''
S04_EXPECTED_POLICY_ENGINE_ID=''
```

保存されたモードとツール名を読み、現在の接続先を確認します。

```bash
s04_reconnect_gateway() {
  local mode
  mode=$(jq -er '.gatewayAttachment.mode | select(. == "LOG_ONLY" or . == "ENFORCE")' "$STATE_FILE") || return 1
  s04_check_gateway "$mode" || return 1
  if jq -e '.policies == []' "$STATE_FILE" >/dev/null; then
    [[ "$mode" == LOG_ONLY && ! -e harness-state.json ]] || return 1
    echo 'Caller Aの許可は記録なし'
  else
    TOOL_NAME=$(jq -er '.policies | select(length == 1) | .[0].toolName |
      select(. == "s04-498-reader___read_request_log")' "$STATE_FILE") || return 1
    export TOOL_NAME TOOL_SELECTOR="@gw/$TOOL_NAME"
    printf 'Caller Aの許可あり　%s\n' "$TOOL_NAME"
  fi
  printf '照合完了　%s\n' "$GATEWAY_ARN"
}
s04_reconnect_gateway
```

「照合完了」と作成時のGateway ARN、終了時と同じモード、許可の有無を確認します。表示がない場合、記憶と記録が違う場合は停止します。

- Harnessを作成し、専用ログの片付けまで終えていない方は `ENFORCE`、許可あり、`harness-state.json` がそろったら[Harnessの片付け](harness.md#harness-cleanup)へ進みます。Harness本体とロールの削除後も、状態ファイルに `role-absent` と記録されていたら、手順5で変数を復元してから手順6で専用ログを確認してください。
- Harnessを作成していない方、または専用ログを含めて削除を確認済みの方は、`harness-state.json` がないことを確認して手順6へ進みます。

<a id="gateway-cleanup"></a>

## 6. Gatewayを片付ける

Harnessの作成を始めた場合は、Harness用の許可や実行ロールなどの削除確認が先です。削除結果が不明なまま先へ進まないでください。今いるのが今回の作業フォルダーで、作成時の状態ファイルが残っていることを確認します。通常の手順を終えた場合は、次の表示を作成時の控えと照合してください。

```bash
s04_identity && test ! -e harness-state.json &&
  s04_check_gateway "$(jq -er '.gatewayAttachment.mode' "$STATE_FILE")" &&
  jq '{gatewayId,gatewayArn,targetId,policyEngineId,policies,roles}' "$STATE_FILE"
```

対象は今回の `s04-498-gateway` とReaderターゲット、`s04_498_policy`、Gateway実行ロールとCaller A・Bの計3ロールです。

- Caller Aの許可をまだ作っていなければ `policies` は `[]` です。**許可は追加せず**、そのまま片付けます。
- 作成済みなら `policies` はCaller Aの許可1件です。この許可も一緒に削除します。

一覧が表示されない、別の許可がある、控えたID・ARNと違う場合は停止します。一致した場合だけ、次のコマンドを1回実行します。3ロールのID、権限の名前と内容も削除前に照合します。

```bash
s04_gateway cleanup
```

`Post-cleanup exact-name checks confirm` で始まる行で、Gateway、Policy Engine、ロールの不在を確認します。正常終了時にはGatewayの状態ファイルも消えます。エラーや応答不明のときは、再削除せず、状態ファイルを残して停止します。**この時点ではReaderとアプリは残っています。** [作成時のスタックIDでReaderとアプリを片付ける](student-guide.md#stack-cleanup) に戻ってください。

<a id="gateway-resume"></a>

## 補足　初回の関連付けでロールを引き受けられなかった場合

**手順1の初回の `deploy` が次のエラーで止まった場合だけ**使います。Gatewayの実行ロールを更新した直後、Policy Engineの関連付けで `ValidationException` が返り、メッセージに `Gateway service failed to perform AssumeRole on Gateway role` と `when validating Policy Engine` の両方が含まれる場合です。表示されたロールも今回の `s04-498-gateway-exec` と一致することを確認します。IAMの変更が反映されるまでの時間が影響した可能性がありますが、このエラーだけで原因は確定できません。

別のエラー、応答不明、再開済み、または途中で端末や認証先を変えた場合はここで止めてください。作成記録を編集したり、信頼先や権限を追加したりしません。少し時間を置き、元のBash、仮想環境、作業フォルダーのまま、次の**読み取りだけ**を実行します。

```bash
s04_resume_role() {
  s04_identity || return 1
  [[ "$STATE_FILE" == "$EXERCISE_DIR/.s04-498-gateway-state.json" ]] || return 1
  python - "$EXPECTED_ACCOUNT" "$EXPECTED_CALLER_ARN" "$READER_FUNCTION_URL" <<'PY'
import json, sys
import boto3
import gateway_lab as lab

account, caller, reader = sys.argv[1:]
s = json.loads(lab.DEFAULT_STATE.read_text(encoding="utf-8"))
def require(ok):
    if not ok:
        raise SystemExit("作成記録と現在の状態を照合できません。再開しないでください。")

require(s["account"] == account and s["sourceCallerArn"] == caller and s["region"] == lab.REGION)
require(s["readerUrl"] == lab.validate_reader_url(reader))
require(all(s.get(k) is True for k in ("gatewayTrustScoped", "gatewayTrustEngineArnScoped",
                                      "gatewayPolicyPermissionsScoped")))
require(set(s["roles"]) == {lab.GATEWAY_ROLE} and s["policies"] == []
        and not s.get("gatewayAttachment") and not s.get("targetId"))
session = boto3.Session(region_name=lab.REGION)
control = session.client("bedrock-agentcore-control")
iam = session.client("iam")
record = s["roles"][lab.GATEWAY_ROLE]
role = iam.get_role(RoleName=lab.GATEWAY_ROLE)["Role"]
lab.verify_role(lab.GATEWAY_ROLE, record, role)
trust = lab.gateway_role_trust_document(account, s["gatewayArn"], s["policyEngineArn"])
require(lab.canonical_policy_document(role["AssumeRolePolicyDocument"]) ==
        lab.canonical_policy_document(trust))
gateway = control.get_gateway(gatewayIdentifier=s["gatewayId"])
engine = control.get_policy_engine(policyEngineId=s["policyEngineId"])
require(gateway["gatewayId"] == s["gatewayId"] and gateway["gatewayArn"] == s["gatewayArn"]
        and gateway["gatewayUrl"] == s["gatewayUrl"] and gateway["roleArn"] == record["arn"]
        and gateway["status"] == "READY" and not gateway.get("policyEngineConfiguration"))
require(engine["policyEngineId"] == s["policyEngineId"] and engine["policyEngineArn"] == s["policyEngineArn"]
        and engine["status"] == "ACTIVE")
require(not lab.collect_items(control, "list_gateway_targets", "items", gatewayIdentifier=s["gatewayId"]))
require(not lab.collect_items(control, "list_policies", "policies", policyEngineId=s["policyEngineId"]))
for name in (lab.CALLER_A_ROLE, lab.CALLER_B_ROLE):
    require(lab.aws_call(lambda: iam.get_role(RoleName=name), {"NoSuchEntity"}) is None)
print(s["gatewayId"], "READY", s["policyEngineId"], "ACTIVE", record["arn"], file=sys.stderr)
print(role["RoleId"])
PY
}
S04_ROLE_ID=$(s04_resume_role) && test -n "$S04_ROLE_ID" &&
  printf '未接続・対象なし・信頼先2件を確認。作成時と同じRoleId %s\n' "$S04_ROLE_ID"
```

Gatewayが `READY`、エンジンが `ACTIVE` で、表示されたロールARNがエラー中のロールと一致し、最後の確認行が出た場合だけ続けます。「対象なし」はターゲット、Cedarポリシー、Caller A・Bのロールがまだないという意味です。信頼条件は同じアカウントのGatewayとPolicy Engineの2つのARNに限定されています。関連付け済みの場合も、確認できない項目がある場合も再開しません。

次のブロックは**1回限り**です。直前にもう一度照合し、作業フォルダーに再開済みの印を残します。`resume-deploy` もReader、タグ、ロールのID・信頼条件・権限などを再確認します。この条件ではGateway、エンジン、実行ロールを作り直さず、既存ロールの権限や信頼条件も変えません。未完了の関連付けを行い、`LOG_ONLY` を確認した後にターゲットとCaller A・Bのロールを作成します。

```bash
(
  set -C
  current=$(s04_resume_role) &&
    [[ -n "$current" && "$current" == "${S04_ROLE_ID:-}" ]] &&
    printf '%s\n' "$current" > .s04-gateway-resume-started &&
    s04_gateway resume-deploy --reader-function-url "$READER_FUNCTION_URL" \
      --expected-gateway-role-id "$current"
)
```

`gatewayArn`、`targetId`、`callerRoleArns` がそろって正常終了したら、[手順1の登録後の確認](#gateway-readback)へ戻ります。表示がない、途中で止まった、関連付け済みと表示された、同じエラーが出た場合は、印や状態ファイルを消さずに停止します。`deploy` も `resume-deploy` も再送しないでください。
