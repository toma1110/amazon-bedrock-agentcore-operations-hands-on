# 第17講｜同じ注文ログをHarnessから確かめる

[Gatewayの実習](gateway.md)で、Caller A が `ENFORCE` のときに取得した注文ログを使います。今回は Harness の専用実行ロールに、同じ Gateway の読み取りツールを使う許可を追加します。**注文を作り直さず、Qwen3-Coder を使った Harness 呼び出しを1回だけ行います。** 動画の別モデルでの試行は省きます。

## 1. 呼び出し先と入力を確認する

Gateway の4回の比較と判定メトリクスの記録を終え、同じ Bash 端末、仮想環境、作業フォルダーで続けます。次の出力で、保存した直接呼び出しの結果が対象の注文1件であることと、注文のリクエストID・検索期間が前の実習と同じことを確認します。

```bash
cd "$EXERCISE_DIR"
umask 077
jq -s '.[-1]' enforce-a.json
printf '%s %s %s\n' "$REQUEST_ID" "$START_TIME_MS" "$END_TIME_MS"
H_MODEL=qwen.qwen3-coder-480b-a35b-v1:0
H_TOOL="@gw/${TOOL_NAME:?}"
H_ARGS=(--expected-account "$EXPECTED_ACCOUNT" --expected-caller-arn "$EXPECTED_CALLER_ARN"
        --tool-selector "$H_TOOL" --model-id "$H_MODEL")
python harness_lifecycle.py preflight "${H_ARGS[@]}"
```

出力で次の点を確認してから、次へ進んでください。

- アカウントと呼び出し元は最初に確認したもの、リージョンは東京です。Gateway と Policy Engine の ID・ARN は前の実習と一致し、モードは `ENFORCE` です。
- モデルは Qwen3-Coder で `ACTIVE`、Memory は `disabled` です。`toolSelector` は Gateway の一覧で見つけたツール名に `@gw/` を付けたものです。Cedar の許可には元のツール名を使います。

**想定外の表示やエラーが出たら**、作成・呼び出し・削除を繰り返さず、次の操作も止めます。作業フォルダーと `harness-state.json` などの記録を残し、どの手順で止まったかを講師に伝えてください。同名のものが既にある場合も、流用や削除はしません。状態ファイル、実行結果、アカウント番号や ARN は共有しないでください。

## 2. 実行ロールとHarnessを作る

ここからは AWS 上にリソースを作ります。Harness の稼働、モデル利用、ログなどに料金がかかります。以下を1回実行します。実行ロールの設定が反映されるよう、Harness の初回作成前に30秒待ちます。

```bash
python harness_lifecycle.py create "${H_ARGS[@]}" || printf '終了コード %s\n' "$?"
```

出力を見て、次のどれに当たるか確認します。終了コードが表示されたら、`create` を繰り返しません。

- `created` が `true` なら、下の管理 Runtime の確認に進みます。
- 初回の `CreateHarness` が実行ロールの検証で止まった場合は、[ロール検証エラーの再開条件](#harness-resume)を確認します。
- `Timed out after 240 seconds waiting for Harness READY; preserve accepted state` または `Harness became READY after the 240-second deadline; preserve accepted state` と表示された場合は、[作成が受理された後の確認](#harness-ready-timeout)に進みます。
- それ以外のエラーや応答不明の場合は、作成記録を残して止めます。

<a id="harness-readback"></a>

### 作成したHarnessと管理Runtimeを確認する

Harness が管理する Runtime の ID を取得します。後片付けで元の作業を見分けるため、**表示される ID とロググループ名をこの実習専用の手元のメモに控えてください**。

```bash
h_control() {
  aws bedrock-agentcore-control "$@" --region ap-northeast-1 --output json --no-cli-pager
}
H_ID=$(jq -er '.harness_id' harness-state.json)
H_ARN=$(jq -er '.harness_arn' harness-state.json)
H_ROLE=$(jq -er '.role_name' harness-state.json)
H_INFO=$(h_control get-harness --harness-id "$H_ID")
H_RUNTIME=$(jq -er '.harness.environment.agentCoreRuntimeEnvironment.agentRuntimeId' <<<"$H_INFO")
H_LOG="/aws/bedrock-agentcore/runtimes/${H_RUNTIME}-DEFAULT"
jq -e --arg id "$H_RUNTIME" '.managed_runtime_id == $id' harness-state.json
printf '%s\n' "$H_ID" "$H_RUNTIME" "$H_LOG"
h_control get-agent-runtime --agent-runtime-id "$H_RUNTIME" | jq '{agentRuntimeId,status}'
```

`true` が表示され、Runtime の ID が一致し、状態が `READY` になってから続けます。準備中なら最後の読み取りだけで状態を確認します。

## 3. Harnessの実行ロールにツールの使用を許可する

前の実習の Caller A と Harness の実行ロールは別の呼び出し元です。次の処理は保存した設定と現在の認証先を照合し、今回の実行ロール、読み取り操作、Gateway の組み合わせだけを許可する Cedar ポリシーを1件作ります。作成要求は再送しません。

```bash
export EXPECTED_ACCOUNT EXPECTED_CALLER_ARN GATEWAY_ARN POLICY_ENGINE_ID H_TOOL H_MODEL
python - <<'PY'
import os, uuid
import harness_lifecycle as lab

state = lab.load()
clients = lab.clients()
identity = clients["sts"].get_caller_identity()
control = clients["bedrock-agentcore-control"]
if (identity["Account"] != os.environ["EXPECTED_ACCOUNT"] or
    identity["Arn"] != os.environ["EXPECTED_CALLER_ARN"] or
    state["account"] != identity["Account"] or state["caller_arn"] != identity["Arn"] or
    state["gateway_arn"] != os.environ["GATEWAY_ARN"] or
    state["policy_engine_id"] != os.environ["POLICY_ENGINE_ID"] or
    state["allowed_tool"] != os.environ["H_TOOL"] or state["model_id"] != os.environ["H_MODEL"] or
    state.get("cleanup_started") or state.get("cedar_create_submitted") or
    not state.get("submitted_ms") or state.get("runtime_binding") != lab.runtime_binding(state) or
    state["role_name"] != lab.ROLE or state["cedar_policy"] or not state["harness_readback_verified"]):
    raise SystemExit("保存済みの対象と今回の設定を確認してください")
lab.verify_recorded_gateway(control, state)
lab.verify_owned_role_for_resume(clients["iam"], state)
h = control.get_harness(harnessId=state["harness_id"])["harness"]
lab.verify_harness_readback(h, lab.harness_request(state), state["harness_id"], state["harness_arn"])
lab.remember_runtime(state, h)
if h["status"] != "READY":
    raise SystemExit("Harness が READY ではありません")
engine = state["policy_engine_id"]
pages = control.get_paginator("list_policies").paginate(policyEngineId=engine)
if any(p["name"] == lab.CEDAR_POLICY_NAME for page in pages for p in page["policies"]):
    raise SystemExit("同名のポリシーがあります")
state["cedar_create_submitted"] = True
lab.save(state)
result = control.create_policy(
    policyEngineId=engine, name=lab.CEDAR_POLICY_NAME,
    definition={"cedar": {"statement": lab.cedar_statement(state)}},
    validationMode="FAIL_ON_ANY_FINDINGS", enforcementMode="ACTIVE", clientToken=str(uuid.uuid4()))
pid = result["policyId"]
state["cedar_created_id"] = pid
lab.save(state)
print("作成したポリシーのID", pid, flush=True)
control.get_waiter("policy_active").wait(policyEngineId=engine, policyId=pid)
print("ACTIVE")
PY
```

表示された ID を控え、`ACTIVE` まで進んだ場合だけ、その ID を次の入力欄に貼り付けます。ポリシーの名前、状態、許可の内容を照合し、後で削除する対象を記録します。

```bash
read -r -p '今作成したHarness用ポリシーのID: ' H_POLICY
```

入力を終え、端末のプロンプトが戻ったら実行します。

```bash
python harness_lifecycle.py record-permit "${H_ARGS[@]}" \
  --policy-engine-id "$POLICY_ENGINE_ID" --policy-id "$H_POLICY"
```

## 4. 同じ注文を1回だけ調べる

`recorded` が `true` でポリシー ID が一致することを確認します。直接呼び出しと別の UTC の分に移ってから、ほかの Gateway 操作を止めた状態で実行してください。モデルにはツールを1回使うよう指示します。実際の回数は出力を見て確認します。

```bash
H_START=$(date -u +%FT%TZ)
echo "$H_START"
( set -o noclobber
  python harness_probe.py --expected-account "$EXPECTED_ACCOUNT" \
    --expected-caller-arn "$EXPECTED_CALLER_ARN" --gateway-arn "$GATEWAY_ARN" \
    --harness-arn "$H_ARN" --allowed-tool "$H_TOOL" --model-id "$H_MODEL" \
    --request-id "$REQUEST_ID" --start-time-ms "$START_TIME_MS" \
    --end-time-ms "$END_TIME_MS" > harness-events.jsonl
)
H_FINISH=$(date -u +%FT%TZ)
echo "$H_FINISH"
jq . harness-events.jsonl
jq -s 'map(select(has("arguments"))) + [.[-1]]' enforce-a.json
```

1. `invoke_started` のモデルとツールが手順1のものか確かめます。
2. `tool_use` と `tool_result` が各1件で、同じ `toolUseId` の要求と成功した結果が対応し、最後に `end_turn` まで進んだかを確かめます。要求の `request_id`、`start_time_ms`、`end_time_ms` が直接呼び出しの `arguments` と同じか照合します。
3. 直接呼び出しと Harness の**ツール結果**で、`request_complete` のリクエストID、記録時刻、処理時間、`status`（200）、`error`（null）を見比べます。注文のリクエストIDと Harness のセッションIDは用途が違います。

ツール結果が欠ける場合、最終回答だけで一致と判断しません。呼び出しが失敗しても再送せず、開始と終了の時刻を控えてください。結果の確認が済んだら、今回作成した対象を特定できる状態で片付けます。

### Gatewayの判定も確認する

開始と終了が同じ UTC の分に収まり、ほかの呼び出しがなかった場合だけ、その1分間を調べます。分をまたいだ場合は個別の呼び出しと結び付けず、再送もしません。

```bash
(
  set -eu
  s04_identity
  test "${H_START:0:16}" = "${H_FINISH:0:16}"
  from="${H_START:0:16}:00Z"
  until_time=$(date -u -d "$from + 1 minute" +%FT%TZ)
  for metric in AllowDecisions DenyDecisions NoDeterminingPolicies; do
    dims=("Name=PolicyEngine,Value=$POLICY_ENGINE_ID"
          "Name=TargetResource,Value=$GATEWAY_RESOURCE_ID"
          "Name=OperationName,Value=AuthorizeAction")
    if [[ "$metric" != NoDeterminingPolicies ]]; then
      dims+=("Name=Mode,Value=ENFORCE")
    fi
    aws cloudwatch get-metric-statistics --namespace AWS/Bedrock-AgentCore \
      --metric-name "$metric" --dimensions "${dims[@]}" \
      --start-time "$from" --end-time "$until_time" --period 60 --statistics Sum \
      --region "$AWS_REGION" --output json
  done
)
```

許可が1回なら `AllowDecisions` の `Sum` は1です。値が届いていなければ、時間を置いてこの読み取りだけを行います。空の配列を0件と断定せず、ツールの実行記録と分けて控えます。

<a id="harness-cleanup"></a>

## 5. 許可、Harness、実行ロールを順に片付ける

ここでは Gateway や Caller A 用の許可を残します。**端末を開き直した場合**は、先に[新しい端末から片付ける手順](student-guide.md#stack-reconnect)で元の作業フォルダー、認証先、Gateway の変数と関数を復元します。手順2の管理 Runtime の確認後で許可をまだ作っていない場合、手順3で `recorded` が `true` になった後、手順4の完了後のいずれかから片付けられます。作成・呼び出しはやり直しません。作成や削除の応答が分からない場合、記録が欠けている場合は止めます。

同じ端末を使い続けている場合も、次の読み取りで確認してください。

```bash
h_control() {
  aws bedrock-agentcore-control "$@" --region ap-northeast-1 --output json --no-cli-pager
}
h_restore() {
  H_CLEANUP_ARGS=()
  s04_identity || return 1
  test "$PWD" = "${EXERCISE_DIR:?}" && test -s "${STATE_FILE:?}" || return 1
  H_MODEL=qwen.qwen3-coder-480b-a35b-v1:0
  H_TOOL="@gw/${TOOL_NAME:?}"
  jq -e --arg g "${GATEWAY_ID:?}" --arg a "${GATEWAY_ARN:?}" --arg p "${POLICY_ENGINE_ID:?}" \
    '.gateway_id == $g and .gateway_arn == $a and .policy_engine_id == $p and
     .harness_readback_verified == true and
     (.cedar_create_submitted != true or .cedar_policy.policy_id != null or .cedar_delete_submitted == true)' \
    harness-state.json >/dev/null || return 1
  H_ID=$(jq -er '.harness_id' harness-state.json) || return 1
  H_ROLE=$(jq -er '.role_name' harness-state.json) || return 1
  H_RUNTIME=$(jq -er '.managed_runtime_id' harness-state.json) || return 1
  H_POLICY=$(jq -r '.cedar_created_id // ""' harness-state.json) || return 1
  H_LOG="/aws/bedrock-agentcore/runtimes/${H_RUNTIME}-DEFAULT"
  H_CLEANUP_ARGS=(--expected-account "$EXPECTED_ACCOUNT" --expected-caller-arn "$EXPECTED_CALLER_ARN"
      --tool-selector "$H_TOOL" --model-id "$H_MODEL" --gateway-id "$GATEWAY_ID"
      --policy-engine-id "$POLICY_ENGINE_ID" --runtime-id "$H_RUNTIME")
  printf '許可=%s\nHarness=%s\nRuntime=%s\nログ=%s\nロール=%s\n' "$H_POLICY" "$H_ID" "$H_RUNTIME" "$H_LOG" "$H_ROLE"
  jq '{phase,cedar_delete_submitted,harness_delete_submitted,role_policy_delete_submitted,role_delete_submitted}' harness-state.json
}
h_restore || echo '復元できません。操作を止めてください'
```

手順2の控えと照合し、許可を作成した場合は手順3の ID も照合します。**不一致や復元エラーがあれば進みません。** 許可を作っていない場合だけ `許可=` が空欄になり、表の2行目から始まります。既に削除を送信した段階（`..._delete_submitted` が `true`）では、最後に送信した行の読み取りから続けます。`phase` が `role-absent` なら手順6へ進みます。

**下の片付けコマンドは一段階ずつ止まります。** 表の上から順に、表示と不在の確認結果が両方そろった場合にだけ、同じ片付けコマンドをもう一度実行して次へ進みます。表の読み取りでは不在を示すエラーが出ます。端末で `set -e` が有効なら、この段階だけ `set +e` にして一つずつ表示を確認し、表の最後まで終えたら `set -e` に戻してください。削除の各段階は削除の送信後に終了コード2で止まるため、ここでは表示を確認できるようにしています。

```bash
python harness_lifecycle.py cleanup "${H_CLEANUP_ARGS[@]}" || printf '終了コード %s\n' "$?"
```

| 表示の先頭 | その段階で行う読み取り | 次に進める結果 |
| --- | --- | --- |
| `Cedar policy delete submitted once` | `h_control get-policy --policy-engine-id "$POLICY_ENGINE_ID" --policy-id "$H_POLICY"` | `ResourceNotFoundException` |
| `DeleteHarness submitted once` | `h_control get-harness --harness-id "$H_ID"` と `h_control get-agent-runtime --agent-runtime-id "$H_RUNTIME"` を別々に実行 | **両方**が `ResourceNotFoundException` |
| `Inline role policy delete submitted once` | `aws iam list-role-policies --role-name "$H_ROLE" --output json` | `PolicyNames` が空の配列 |
| `Role delete submitted once` | `aws iam get-role --role-name "$H_ROLE"` | `NoSuchEntity` |
| `Owned Harness, Cedar permit, and execution role are absent` | `jq -r '.phase' harness-state.json` | `role-absent` と表示。状態ファイルを残し手順6へ |

削除中は少し待ち、表の読み取りだけを行います。まだ対象があるときや、権限エラーなど表と違う結果が出たときは次の削除へ進みません。

## 6. このRuntimeのログを確認し、Gatewayの手順へ戻る

元の Runtime のログだけを確認します。手順5で復元した ID とログ名を手元の控えに照らし、次の一覧を見ます。

```bash
h_groups() {
  aws logs describe-log-groups --region ap-northeast-1 \
    --log-group-name-prefix "/aws/bedrock-agentcore/runtimes/${H_RUNTIME:?}-" --output json --no-cli-pager
}
s04_identity && h_groups | jq '[.logGroups[] | {logGroupName,creationTime}]'
```

**正常に `[]` と表示された場合**はログの削除は不要です。次のコマンドで不在を再確認して状態ファイルを片付け、下の「最後の確認」に進みます。

```bash
python harness_lifecycle.py cleanup-logs "${H_CLEANUP_ARGS[@]}"
```

**手順2と同じ名前の1件だけがある場合**は、作成時刻 `creationTime`（ミリ秒）を控え、次の枠でストリーム名を確認します。

```bash
if [[ -f harness-events.jsonl ]]; then
  jq -r 'select(.event == "invoke_started") | .runtimeSessionId' harness-events.jsonl
fi
aws logs describe-log-streams --region ap-northeast-1 --log-group-name "$H_LOG" \
  --query 'logStreams[].logStreamName' --output json
```

呼び出しの前にも、ビルドの記録 `build-logs-〈UUID〉`（最大1件）や `otel-rt-logs`、`spans` が作られることがあります。この3種類以外に表示された名前を、次の表と照らし合わせてください。

| どこまで進めたか | 片付けられる状態 |
| --- | --- |
| 手順4で呼び出した | `runtime-logs-` に今回のセッションIDを続けた名前が1件だけあり、上の枠に表示されたIDと一致する |
| 手順4の呼び出しを一度も始めていない | 実行時のストリームも `harness-events.jsonl` もない |

別のセッションや不明なストリームがある、グループが複数ある、呼び出し結果や記録が不明など、表に当てはまらない場合は削除せずに止めます。確認できたら先ほどの `creationTime` を整数で入力します。

```bash
read -r -p '今回のログの creationTime: ' H_LOG_CREATED
```

該当する枠を**どちらか1回だけ**実行します。削除の前後に一覧を再確認します。結果が不明な場合は再送しません。

**手順4で呼び出した方**

```bash
python harness_lifecycle.py cleanup-logs "${H_CLEANUP_ARGS[@]}" --log-created-ms "$H_LOG_CREATED"
```

**一度も呼び出しを始めていない方**（手順4のエラー時には使えません）

```bash
python harness_lifecycle.py cleanup-logs "${H_CLEANUP_ARGS[@]}" --log-created-ms "$H_LOG_CREATED" --no-invocation
```

**最後の確認**。`Verified no Runtime-specific log group remains` が表示され、次の2つが `[]` と `状態ファイル削除済み` になることを確かめます。

```bash
h_groups | jq '.logGroups'
test ! -e harness-state.json && echo '状態ファイル削除済み'
```

管理 Runtime とログを含めて片付けが済んだら、同じ端末のまま [Gatewayの後片付け](gateway.md#gateway-cleanup) に戻ってください。アプリと Reader の作成時に控えた2つの StackId は最後まで保管します。

<a id="harness-resume"></a>

## 補足　初回のHarness作成で実行ロールの検証に失敗した場合

**手順2の初回の作成で、次の3点がそろったときだけ**使います。

- `operation` が `CreateHarness`、`code` が `ValidationException` です。
- `message` は `Role validation failed for` で始まり、今回の実行ロール `s04-498-harness-exec` の ARN と `Please verify that the role exists and its trust policy allows assumption by this service` が続きます。
- 最初から同じ端末、仮想環境、作業フォルダー、認証先を使い、まだ再開していません。

作成後の [240秒の待機上限](#harness-ready-timeout)に達した場合は、このロール検証エラーの手順を使いません。応答不明や別のエラーの場合はここで止めます。ロールの権限や信頼条件を変更したり、`harness-state.json` を編集・削除したりしないでください。少し時間を置いてから、次の読み取りで作成記録と現在の状態を照合します。

```bash
h_check_first_error() {
  s04_identity || return 1
  python - "$EXPECTED_ACCOUNT" "$EXPECTED_CALLER_ARN" "$GATEWAY_ARN" "$POLICY_ENGINE_ID" "$H_MODEL" "$H_TOOL" <<'PY'
import sys
import harness_lifecycle as lab

def require(ok):
    if not ok:
        raise SystemExit("再開条件を確認できません。ここで止めてください。")

account, caller, gateway, engine, model, tool = sys.argv[1:]
s = lab.load()
role = f"arn:aws:iam::{account}:role/{lab.ROLE}"
message = (f"Role validation failed for '{role}'. Please verify that the role exists "
           "and its trust policy allows assumption by this service")
error = s.get("last_create_error") or {}
require(s.get("phase") == "createharness-error" and error.get("operation") == "CreateHarness"
        and error.get("code") == "ValidationException" and error.get("message") in (message, message + "."))
require(s["account"] == account and s["caller_arn"] == caller and s["region"] == lab.REGION
        and s["role_arn"] == role and s["gateway_arn"] == gateway and s["policy_engine_id"] == engine
        and s["model_id"] == model and s["allowed_tool"] == tool)
require(s["harness_create_submitted"] is True and not s.get("resume_create_submitted")
        and not s.get("harness_id") and not s.get("harness_arn") and not s.get("cedar_policy"))
require(lab.request_fingerprint(lab.harness_request(s)) == s["create_request_fingerprint"])
clients = lab.clients()
who = clients["sts"].get_caller_identity()
require(who["Account"] == account and who["Arn"] == caller)
control = clients["bedrock-agentcore-control"]
lab.verify_recorded_gateway(control, s)
lab.verify_owned_role_for_resume(clients["iam"], s)
require(not lab.exact_harnesses(control))
print("初回のロール検証エラー、作成時のロールと設定の一致、同名Harnessの不在を確認")
PY
}
h_check_first_error
```

最後の確認行が出た場合だけ続けます。作成時の RoleId と権限、信頼先を同じアカウントの演習用 Harness と管理 Runtime に絞る2つの ARN パターン、Gateway の `ENFORCE` 設定を照合しています。保存した要求にはまだ Harness の ID がなく、AWS 側でも同名の Harness が見つからない場合に限ります。

次のブロックは**1回だけ**実行します。直前に条件を再確認し、保存済みの同じトークンと設定で作成を再開します。ロールは作り直しません。

```bash
h_check_first_error && python harness_lifecycle.py resume-create "${H_ARGS[@]}" || printf '終了コード %s\n' "$?"
```

`resumedOnce` が `true` で `status` が `READY` なら、[手順2の管理Runtimeの確認](#harness-readback)に戻ります。下記の240秒の待機上限に達した場合だけ、次の補足に進みます。このロール検証エラーの手順で `existingHarnessPreserved` が出た場合や、それ以外の失敗・応答不明の場合は止めます。作成を再送せず、記録を保管して講師に相談してください。

<a id="harness-ready-timeout"></a>

## 補足　作成が受理された後、READYを待って240秒経過した場合

初回の `create` またはロール検証エラー後の1回の再開で、次のいずれかが表示された場合だけ使います。

> Timed out after 240 seconds waiting for Harness READY; preserve accepted state

> Harness became READY after the 240-second deadline; preserve accepted state

作成要求はすでに受理され、Harness の ID と ARN が保存されています。**作成要求は再送しません。** 同じ端末と作業フォルダーで、まず保存された値を手元に控えます。どちらかが空の場合は操作を止めてください。

```bash
jq '{harness_id,harness_arn}' harness-state.json
```

次のブロックは AWS から現在の状態を読み取ります。保存した ID と同じ Harness が1件だけ見つかり、ARN と設定が一致し、`READY` になったときだけ最後の行に進みます。ここでの `resume-create` は、保存済み ID があるため作成 API を呼びません。既存の Harness を照合し、確認結果を手元の状態ファイルに記録します。

端末で `set -e` が有効なら、準備中の停止で端末が終了しないよう、先に `set +e` を実行してください。確認が終わったら元の設定に戻します。

```bash
(
  set -euo pipefail
  s04_identity
  python - <<'PY'
import harness_lifecycle as lab
s = lab.load()
if (s.get('phase') != 'harness-awaiting-ready' or not s.get('harness_id') or not s.get('harness_arn') or
    s.get('harness_readback_verified') or s.get('cedar_policy') or
    s.get('create_request_fingerprint') != lab.request_fingerprint(lab.harness_request(s))):
    raise SystemExit('保存状態を確認してください')
c = lab.clients()['bedrock-agentcore-control']
if [x.get('harnessId') for x in lab.exact_harnesses(c)] != [s['harness_id']]:
    raise SystemExit('同名の Harness と保存済み ID を確認してください')
h = c.get_harness(harnessId=s['harness_id'])['harness']
lab.verify_harness_readback(h, lab.harness_request(s), s['harness_id'], s['harness_arn'])
print(h['harnessId'], h['status'])
if h['status'] != 'READY':
    raise SystemExit('作成を再送せずに状態を確認してください')
PY
  python harness_lifecycle.py resume-create "${H_ARGS[@]}"
)
```

- `CREATING` なら読み取りだけで止まります。少し待って上のブロック全体で状態を確認します。最後の行だけを実行しないでください。
- **`existingHarnessPreserved` が `true`、`createSubmitted` が `false`、`harnessId` と `harnessArn` が控えと一致し、`status` が `READY`** の場合に限り、[手順2の管理Runtimeの確認](#harness-readback)へ戻ります。
- それ以外の結果、状態の不一致、準備中のまま進まない場合は止めてください。状態ファイルを残し、作成も削除も行わず講師に相談します。
