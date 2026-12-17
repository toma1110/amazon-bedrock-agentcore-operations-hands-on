# S02 実習：モデルとHarnessの応答を照合する

## どこから始めるか

この実習は第3〜5講で共通です。L02〜L04は第2章の中での講義番号です。手順3で作ったHarnessを手順4で呼び出し、手順6で片付けます。端末を開き直したら、教材を取り直さずに[再開する手順](#第4講のあとで端末を開き直したとき)へ進んでください。

| 講座の講義 | この手順書で行うこと |
| --- | --- |
| 第3講（L02） | 実演を見て、モデルへの質問と回答を確認します。自分で試すときは手順2で同じ質問を送ります。 |
| 第4講（L03） | 手順3で専用の実行ロールとHarnessを作り、設定を確認します。 |
| 第5講（L04） | 手順4でツールの結果と回答を照合し、手順6で片付けます。 |

- **初めて実習する方**は、第4講や第5講から始める場合も「用意するもの」から読み、教材と実行環境を準備して、手順1から順に進めます。
- **同じ端末で続ける方**は、完了した操作を繰り返しません。手順2まで終えたら手順3へ、手順3でHarnessが `READY` になり設定が一致したら手順4へ進みます。`invoke` コマンドは1回だけ実行します。質問の送信とツール結果の返送は、その中で実習プログラムが行います。
- **照合を終えた方**は手順6へ進みます。片付け済みなら削除を繰り返さず、残っているものがないかだけ確認します。
- **エラーが出たときや、どこまで実行できたか分からないとき**は、再実行せず手順5を確認してください。

作業を中断する予定なら、教材の準備前に区切るか、作った分を手順6で片付けてください。端末を閉じてもAWSのリソースは消えません。

## この実習で確かめること

同じ質問を東京リージョンのAmazon Bedrockモデルへ直接送り、次にAgentCore Harnessへ送ります。モデル単体の応答と、Harnessが許可された教材用ツールを使う実行を比べ、設定・ツール要求・合成データの返却値・最終回答を同じ実行の記録で照合します。

- **L02**：モデルへ直接送った質問と応答を記録します。応答文だけでは外部データを調べた証拠にならないことを確認します。
- **L03**：モデル、指示、専用実行ロール、個別の`allowedTools`、Memory無効を設定し、作成後の値を読み戻します。
- **L04**：同じ質問でHarnessを呼び出し、ツール要求・入力・結果と、結果を受け取った後の回答を照合します。

両方に使う質問は次のとおりです。

> 教材用の架空記録 CASE-042 を確認し、記録されているHTTP状態と次の確認項目を答えてください。記録が確認できなければ不明としてください。

ツールが読むのは`exercise.py`に含まれる1件の架空データだけです。実際のAWSリソースや障害は調べません。HTTP 503も実習用に固定した合成値です。

## 用意するもの

- 講座用AWSアカウントにサインインできること
- 東京リージョン（`ap-northeast-1`）の標準のCloudShell環境。[VPC環境にはホームディレクトリーの永続ストレージがありません](https://docs.aws.amazon.com/cloudshell/latest/userguide/limits.html)
- CloudShellで使えるAWS CLI、Python 3、`unzip`、`sha256sum`
- `boto3`と`botocore`。必要なAPIモデルが不足する場合に限り、この手順で作る仮想環境へ固定版`boto3==1.43.69`を導入します
- `amazon.nova-lite-v1:0`の利用契約・利用資格と、モデル呼び出し権限
- CloudShellの呼び出し元には、モデル利用可否を読む権限、モデル単体呼び出し権限、実習専用IAMロールの作成・読み取り・削除権限、Harnessの作成・読み取り・実行・削除権限、対象ロググループの読み取り・削除権限が必要です。組織の権限境界やサービスコントロールポリシーも適用されます

権限不足、モデル利用条件の未完了、またはアカウント・呼び出し元の不一致があれば、書き込み操作へ進まず停止します。管理者権限を追加して解決しようとせず、講座用環境の管理者に不足している権限名を確認してください。

## CloudShellで配布ファイルを取得・検証する

ZIPはCloudShellの中で直接ダウンロードします。PCからのアップロードは不要です。READMEとZIPには同じ`PUBLIC_REF`を使います。初期値は`main`です。講師から固定コミットSHAの案内がある場合は、`main`をそのSHAに置き換えてください。 [ZIPを開く](./s02-harness-exercise.zip)

AWSコンソールで講座用アカウントと東京リージョンを選び、CloudShellを開きます。以下は初回だけ実行します。前の実習が残っている場合は、新しいフォルダーを作らないでください。

先に次のコマンドだけを実行し、今回の作業フォルダーを作ります。

```bash
EXERCISE_DIR=$(mktemp -d "$HOME/s02-harness.XXXXXX") && echo "$EXERCISE_DIR"
```

ホームの下に `s02-harness.` で始まる新しいフォルダーのパスが表示された場合だけ進みます。`No space left on device` などのエラーが出たら、取得や展開をせずに止めます。`df -h "$HOME"` で空き容量を確認し、以前の実習の記録を残したまま空きを確保してから、このフォルダー作成をやり直します。

同じ端末でREADMEとZIPを取得します。

```bash
PUBLIC_REF=main
BASE_URL="https://raw.githubusercontent.com/toma1110/amazon-bedrock-agentcore-operations-hands-on/${PUBLIC_REF}/harness/sections/s02"
curl -fL "${BASE_URL}/README.md" -o "$EXERCISE_DIR/s02-README.md"
curl -fL "${BASE_URL}/s02-harness-exercise.zip" -o "$EXERCISE_DIR/s02-harness-exercise.zip"
EXPECTED_ARCHIVE_SHA256=28DC3FFCE8E59000444FE27A1148E126E0AAB624B30F9C58CCBE8217FBD1AFFF
printf '%s  %s\n' "$EXPECTED_ARCHIVE_SHA256" "$EXERCISE_DIR/s02-harness-exercise.zip" | sha256sum -c -
```

チェックサムが`OK`にならない場合は展開・実行せず、CloudShell内のZIPを削除して講師に確認してください。続けて同じCloudShell端末で展開し、3ファイルのSHA-256を照合します。

```bash
mkdir "$EXERCISE_DIR/exercise"
unzip -q "$EXERCISE_DIR/s02-harness-exercise.zip" -d "$EXERCISE_DIR/exercise"
cd "$EXERCISE_DIR/exercise"
pwd
sha256sum exercise.py execution-role-trust.json execution-role-policy.json
```

3ファイルのSHA-256がすべて次と一致し、ZIPにこの3ファイル以外が含まれないことを確認してください。

| ファイル | SHA-256 |
| --- | --- |
| `exercise.py` | `F9280A16B1A3C2E60551B62D6A908E5EF86A753D615FE80013EE59CF17E897E4` |
| `execution-role-trust.json` | `57B29E00444B97980066CFDB60995AD8F9EC63AEA0188E07802DF4AB57BE8138` |
| `execution-role-policy.json` | `E2FA41B6EFB4C79A7836731755ED4CE5CE0A3504D769EA9C04975F9202461F29` |

不一致、ファイル不足、予期しないファイルがあれば続行しません。

`pwd` で表示した、末尾が `/exercise` のパスを自分の手元に控えます。端末を開き直すときに必要です。

## PythonとSDKを確認する

```bash
aws --version
python3 --version
python3 -c 'import boto3, botocore; print("boto3", boto3.__version__); print("botocore", botocore.__version__)'
```

`boto3`または`botocore`の読み込みに失敗する場合は後続のAWS操作へ進みません。CloudShell標準のSDKで後述の`preflight`が必要なAPIモデルを確認します。不足している場合だけ、作業フォルダー内に仮想環境を作り、固定版を導入します。システムPythonは変更しません。

```bash
python3 -m venv "$EXERCISE_DIR/.venv"
source "$EXERCISE_DIR/.venv/bin/activate"
python -m pip install 'boto3==1.43.69'
python3 -c 'import boto3, botocore; print("boto3", boto3.__version__); print("botocore", botocore.__version__)'
```

以降も仮想環境を有効にした同じ端末で実行します。固定版でも`preflight`に必要なAPIモデルがなければ、SDKをさらに新しいバージョンへ更新せず停止してください。

## 作成するものと料金

この演習は、専用Harness、専用IAM実行ロールとインラインポリシー、Harness Runtimeのロググループを使います。実行ロールの権限とHarnessの`allowedTools`は別の境界です。

- **Harness起動・AWS認証**：CloudShellのログイン済みセッションからCLIを実行します。Harness用ロールの信頼ポリシーはAgentCoreサービスからの引き受けを、このアカウントと東京リージョンのAgentCoreリソースに制限します。Harness実行時のECR Public認証トークンとWorkload Identity token取得もこの用途です。
- **モデル呼び出し**：専用ロールは東京の`amazon.nova-lite-v1:0`に対するモデル呼び出しだけを許可します。
- **記録・テレメトリー**：専用ロールは今回のHarness Runtimeに対応するロググループへの記録、AgentCoreのトレース送信と`bedrock-agentcore`名前空間のメトリクス送信を許可します。
- **教材用ツール**：`lookup_example_record`はローカルの合成データを読むPython関数です。AWS API、ネットワーク、ファイルを呼び出さず、IAM権限も必要としません。`allowedTools`はこのツール1つだけです。

この実習ではモデル呼び出しと、Harnessの短時間稼働・ログ・テレメトリーにAWS利用料が発生します。見込みは少額（数セント程度）ですが、処理時間やトークン、記録量により変動し、上限を保証しません。モデル単体の呼び出しは1回、Harnessはツール要求と結果返送の一連の呼び出しです。

## 1. アカウント・リージョン・呼び出し元を確認する

画面上で選択したAWSアカウントとリージョンが講座用のものと一致するか確認します。次の1行だけを実行します。入力中の数字は画面に表示されません。認証情報や環境変数一覧を表示・共有しないでください。

```bash
read -rs -p '確認済みの講座用AWSアカウントID: ' EXPECTED_ACCOUNT
```

講座用アカウントIDを12桁で入力し、Enter を押します。プロンプトに戻ってから、次の欄で呼び出し元を照合します。

```bash
printf '\n'
unset COMMON_ARGS CURRENT_ACCOUNT CURRENT_CALLER_ARN CURRENT_IDENTITY
if [[ "$EXPECTED_ACCOUNT" =~ ^[0-9]{12}$ ]] && CURRENT_IDENTITY=$(aws sts get-caller-identity --query '[Account,Arn]' --output text); then
  IFS=$'\t' read -r CURRENT_ACCOUNT CURRENT_CALLER_ARN <<< "$CURRENT_IDENTITY"
fi
if [[ "${CURRENT_ACCOUNT:-}" == "$EXPECTED_ACCOUNT" && -n "${CURRENT_CALLER_ARN:-}" && "$EXPECTED_ACCOUNT" =~ ^[0-9]{12}$ ]]; then
  COMMON_ARGS=(--expected-account "$EXPECTED_ACCOUNT" --expected-caller-arn "$CURRENT_CALLER_ARN")
  printf '%s\n' 'アカウントが一致しました。'
else
  unset COMMON_ARGS
  printf '%s\n' '入力または呼び出し元を確認できません。実習を中止してください。'
fi
```

一致しない場合や呼び出し元を取得できない場合は、先へ進まないでください。

アカウントID、ロールARN、Harness IDなど環境固有値を、README・Issue・共有ログへ貼らないでください。画面出力を共有する場合は、環境固有値を伏せます。

## 2. 利用条件を読み、モデル単体で質問する（L02）

```bash
aws bedrock get-foundation-model-availability --region ap-northeast-1 --model-id amazon.nova-lite-v1:0
```

利用契約と権限が`AVAILABLE` / `AUTHORIZED`、利用資格とリージョンが`AVAILABLE`であることを確認します。値が異なる、または権限エラーの場合はモデルを呼び出さず停止してください。

```bash
python3 exercise.py preflight "${COMMON_ARGS[@]}"
```

利用条件と事前確認の両方に問題がなければ、初回だけ質問を送ります。

```bash
python3 exercise.py baseline "${COMMON_ARGS[@]}"
```

`preflight`はアカウント、呼び出し元、リージョン、SDKの対応を確認します。リソース名の競合とモデル利用条件は確認しません。`baseline`は同一質問をモデルへ直接1回送ります。回答の文章は生成ごとに変わるため、決まった文面を期待しません。回答だけで合成記録を読んだとは判断しないでください。

## 3. 専用ロールとHarnessを作る（L03）

実行ロールには用途別の権限を設定します。アカウントIDはテンプレート内のプレースホルダーから、この実行で確認した値に置き換えます。Harnessの設定では`allowedTools`に`@lookup_example_record`だけを指定し、Memoryを明示的に無効にします。

```bash
python3 exercise.py prepare-role "${COMMON_ARGS[@]}"
```

専用ロールとポリシーの確認が終わったら、次に進みます。すでに同名のロールがあっても、今回の作成時に保存したロール固有のIDと一致しなければ使えません。名前の競合や確認エラーが出た場合は、作成も削除もせず手順5へ進んでください。

```bash
python3 exercise.py create "${COMMON_ARGS[@]}"
```

コマンドは作成前に予約名の既存リソースを読み取ります。この演習の所有物と確認できない同名リソースがある場合は変更せず停止します。作成後の読み戻しで次を確認します。

- モデルが`amazon.nova-lite-v1:0`、API形式が`converse_stream`である。
- 指示が合成データの範囲を守り、記録にある事実だけを返す。
- 専用実行ロールと信頼ポリシー、インラインポリシーが配布ファイルの内容に一致する。
- `allowedTools`が`@lookup_example_record`の1つだけである。
- Memoryが省略でなく明示的に無効である。

設定が一致しない、読み戻せない、Harnessが`READY`にならない場合は呼び出しへ進みません。指示は応答方針、`allowedTools`はHarnessが使えるツール、IAMロールはAWS APIの認可を定めます。それぞれ別に確認します。

## 第4講のあとで端末を開き直したとき

**同じ端末で作業中なら、この節は飛ばします。** 別の端末で処理が続いている間は、その結果を待ちます。複数の端末から同じ実習を同時に操作しないでください。 第4講の作成を終えていた方は、同じアカウントと利用者で東京の同じCloudShell環境を開きます。片付けが済んでいる場合は手順1でアカウントを確認し、手順6の残存確認だけを行います。

1. 次の1行だけを実行します。`pwd` で控えたパス（末尾の `/exercise` まで）を入力して前回の作業フォルダーに戻ります。新しいフォルダーには作成時の記録がありません。

```bash
read -r -p '前回控えた作業フォルダーのパスを入力してください ' WORK_DIR
```

控えたパスを入力して Enter を押します。プロンプトに戻ってから、次の欄で移動先を確認します。

```bash
[[ -n "$WORK_DIR" ]] && cd -- "$WORK_DIR" && pwd && ls -l exercise.py exercise-state.json
```

表示が控えと違う、どちらかのファイルがない、どのフォルダーか分からない場合は、ここで止めます。ファイルのコピーや書き換えはせず、手順5を確認してください。旧版で始めた場合も、新版を上書きしたり、記録にないロールのIDを後から書き足したりせず、元のファイルを保持して実習の管理者に相談してください。

2. 初回に仮想環境を使った方だけ `source ../.venv/bin/activate` で元の環境を有効にします。**手順1を最後まで**行い、今の端末で `COMMON_ARGS` を設定します。手順2からは次の事前確認だけを実行します。

```bash
python3 exercise.py preflight "${COMMON_ARGS[@]}"
```

3. 事前確認が通ったら、次のコマンドで作業の進み具合だけを表示します。事前確認だけでは、前回の処理がどこまで進んだかは分かりません。

```bash
python3 - <<'PY'
import json
from pathlib import Path
state = json.loads(Path("exercise-state.json").read_text())
print("作成", state.get("create_status", "記録なし"))
print("呼び出し", state.get("harness_run", {}).get("stage", "記録なし"))
print("削除開始", bool(state.get("harness_delete_started") or state.get("harness_deleted") or state.get("role_deleted")))
PY
```

| 前回の操作と表示が一致した場合 | 次に行うこと |
| --- | --- |
| 設定の照合を終え、作成 `ready`、呼び出し「記録なし」、削除開始 `False` | 初めて呼び出すなら手順4へ。片付けだけなら、呼び出さずに手順6へ。 |
| 作成 `ready`、呼び出し `complete`、削除開始 `False` | 呼び出しは終わっています。再送せず手順6へ。 |
| それ以外、エラー、前回の記録と違う場合 | 操作を止めて手順5へ。作成や削除を最初からやり直さないでください。 |

## 4. Harnessの実行とツール結果を照合する（L04）

```bash
python3 exercise.py invoke "${COMMON_ARGS[@]}"
```

出力を同一実行の記録として読みます。

1. 質問がL02と同じである。
2. ツール名が`lookup_example_record`で、入力が`CASE-042`だけである。
3. ツール結果が合成データ`http_status=503`と次の確認項目である。
4. 同じセッションで結果を返した後の最終回答が、その結果に基づいている。

結果は教材内に固定した架空データで、実際のAWSや障害の状態を示しません。ツール要求・入力・結果・最終回答が一つの実行に結び付かない場合や、想定外のツールが現れた場合は成功と扱わず停止します。

回答が英語になることもあります。ツールが返した `503` と「同じ時間帯のアプリケーションログで依存先の応答を確認する」の両方が、最終回答にも含まれるかを確かめます。言語や言い回しが違うだけで再送する必要はありません。

照合できたら手順5を飛ばし、手順6で片付けます。

## 5. エラー時は再送せず状態を確認する

通信が切れても、AWS側で操作を受け付けていることがあります。`baseline` や `invoke` は繰り返しません。`exercise-state.json` と隠しファイル `.harness-*-token` を元の場所に残してください。内容は共有しません。所有者や実行結果が分からない、作成したロールの固有IDを記録できなかった、必要なトークンがない場合は、手動で補わず実習の管理者に相談します。

**Harnessの作成中に端末が閉じた場合**は、まず上の再開手順で元のフォルダーと呼び出し元を確認し、作成と削除の表示を読みます。次の作成用コマンドは、呼び出しが「記録なし」で削除開始が `False` の場合に限って使います。

- 作成 `accepted` で今回のHarness IDが保存されている場合は、手順3の `create` だけでそのIDの準備状況を読み直せます。`prepare-role` は実行しません。設定の一致を確認してください。
- 作成 `started` なら、次の一覧で同名のHarnessがあるか確認します。1件でもあれば、IDを自分で書き込んだり削除したりせず、管理者に相談します。

```bash
aws bedrock-agentcore-control list-harnesses --region ap-northeast-1 --query "harnesses[?harnessName=='UdemySZeroTwoIssueFourNineThree'].[harnessName,status]" --output table
```

一覧が正常に取得でき、該当なしで、前回の作成記録とトークンが残っている場合だけ、次のどちらか一方を選びます。一覧の取得エラーは「該当なし」ではありません。

**作成を続ける**場合は、前回と同じトークンで再開します。

```bash
python3 exercise.py create "${COMMON_ARGS[@]}" --resume-idempotent
```

**作成を取りやめて片付ける**場合は、Harnessがないことを確認した上で、今回作ったロールを片付けます。その後は手順6の残存確認だけを行います。

```bash
python3 exercise.py cleanup "${COMMON_ARGS[@]}" --confirm-no-harness
```

**削除の応答が分からない場合**は、保存したIDとAWS上の対象が一致し、今回の所有物だと確認できたときだけ、元の削除トークンで再開します。すでに削除中なら再送しません。

```bash
python3 exercise.py cleanup "${COMMON_ARGS[@]}" --resume-delete
```

準備や削除が5分で終わらない場合は、何度も実行したり権限を広げたりせず、記録を残して管理者に相談します。

## 6. 作成したリソースを片付け、残存を確認する

手順4を終えた場合も、手順3までで片付ける場合も、まずHarnessが管理するRuntimeを確認します。通常は、この演習のHarness名に対応するRuntimeが1件表示されます。`list-agent-runtimes`は一覧を読むだけです。このコマンドではリソースを変更・削除しません。

```bash
aws bedrock-agentcore-control list-agent-runtimes --region ap-northeast-1 --query "agentRuntimes[?starts_with(agentRuntimeId, 'harness_UdemySZeroTwoIssueFourNineThree-')].[agentRuntimeName,status]" --output table
```

表示がちょうど1件ならRuntimeの名前と状態を確認し、通常の片付けへ進みます。0件または複数件の場合は、作成が完了しなかった場合や既に片付け済みの場合もあり得ます。空の一覧だけで「リソースがない」と決めつけず、`exercise-state.json`、Harness一覧、作成結果と照合してください。所有と状態を確認できなければ、状態ファイルを保持して担当者に相談し、`create`、`invoke`、削除を繰り返しません。既にCleanupが完了している場合は再度Cleanupせず、以下の残存確認へ進みます。

```bash
python3 exercise.py cleanup "${COMMON_ARGS[@]}"
```

実習プログラムは、保存したHarnessとRuntimeの組み合わせに対して、ロググループの名前がそのRuntimeの `-DEFAULT` まで一致する場合だけ削除します。別の名前も見つかった場合は手動でまとめて削除せず、残っているものを確認して管理者に相談します。

正常終了時には、作業フォルダーの状態ファイルと作成・削除トークンが消えます。ファイルがないだけでは、片付けが済んだかは判断できません。

**残存確認**　次の読み取りを行います。Harness一覧・Runtime一覧・ロググループ一覧は空、IAMの`get-role`は`NoSuchEntity`であることを確認します。Runtime IDの接頭辞は絞り込みにだけ使い、一覧ではRuntime名と状態だけを表示します。接頭辞だけを根拠に削除しません。出力に含まれるIDやARNを共有しないでください。

```bash
aws bedrock-agentcore-control list-harnesses --region ap-northeast-1 --query "harnesses[?harnessName=='UdemySZeroTwoIssueFourNineThree'].[harnessName,status]" --output table
aws iam get-role --role-name UdemySZeroTwoIssueFourNineThreeRole --query 'Role.RoleName' --output text
aws bedrock-agentcore-control list-agent-runtimes --region ap-northeast-1 --query "agentRuntimes[?starts_with(agentRuntimeId, 'harness_UdemySZeroTwoIssueFourNineThree-')].[agentRuntimeName,status]" --output table
aws logs describe-log-groups --log-group-name-prefix "/aws/bedrock-agentcore/runtimes/harness_UdemySZeroTwoIssueFourNineThree-" --query 'logGroups[].{name:logGroupName,created:creationTime}' --output table --region ap-northeast-1
```

Cleanup後に1件でも表示される、IAMが`NoSuchEntity`でない、または所有・状態が不明な場合は成功と扱わず、IDやARNを共有せず担当者に相談してください。既にCleanup済みで一覧が空なら、その状態を確認結果として記録します。

## ローカル状態と情報の扱い

`exercise-state.json`と`.harness-*-token`は作業フォルダー内に一時作成され、アカウントID、Harness ID、ロールARN、実行状態などを含むことがあります。共有したり、配布物へ含めたりしません。Cleanupと不在確認が終わったらCloudShellの作業フォルダーを閉じてください。認証情報、個人情報、実環境の記録を教材や共有ログに貼り付けないでください。

## 公式資料

- [Harnessのモデルと指示](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-models.html)
- [Harnessのツールと`allowedTools`](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-tools.html)
- [Harnessの提供リージョン](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agentcore-regions.html)
- [Harnessの実行、記録、料金](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-operations.html)
