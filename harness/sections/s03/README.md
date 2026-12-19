# 第3章 AgentCore Runtimeとセッションを管理する

この実習では、東京リージョン（`ap-northeast-1`）でHarnessが管理するRuntimeと、直接作成するRuntimeを確認します。前半は同一セッションと新しいセッションの観測、後半は一時ファイルとRuntimeセッションストレージの読み戻しです。

## どの実習を行うか

| 動画 | 実習 | 内容 |
| --- | --- | --- |
| 第10講（L04） | A　Harness | 同じセッションと新しいセッションを比べる |
| 第11講（L05）・第12講（L06） | B　直接作成するRuntime | 一時ファイルとセッションストレージを比べる |

第11講は結果を、第12講はその環境を作る手順を説明します。実習Bの環境は一度だけ作ります。第10講に出てくるセッションA・Bは、どちらも実習Aの中で比較するものです。

すでに作成を始めた方は「端末を開き直したとき」を先に確認してください。旧版の状態ファイルを使って新版を実行しないでください。

初めて実行する方は、どちらの実習でも先に教材を準備し、認証先の確認まで進めてください。`preflight` が正常に終わったら、次のように進みます。

- **実習Aだけ**を行う方は、実習Aを終えたら実習Bを飛ばして「後片付け」のHarnessの手順に進みます。
- **実習Bだけ**を行う方は、実習Aを飛ばして実習Bの `deploy-runtime` から始めます。
- **両方**を行う方は、同じ端末・同じ作業フォルダーで実習A、実習Bの順に進みます。途中で教材の取得や初回の事前確認をやり直す必要はありません。

## 講義との対応

- **L04**: Harnessの設定とセッションを観測します。最初の入力で確認ラベル `DEMO-ALPHA` を架空メモに設定し、同じセッションと新しいセッションで確認します。表示されたセッションID（`runtimeSessionId`）、Harnessのバージョン（`harnessVersion`）、設定指紋（`harnessConfigFingerprint`）、実際の応答を対応づけて記録してください。合成ツールの固定データは `CASE-042`、HTTP 503、次の手順です。出力で確認できなかった内容や、回答文から推測したMemory・会話履歴の保持は結論にしません。
- **L06**: 配布済みの `runtime-session-probe.zip` を使います。受講者がZIPを再生成する工程はありません。2つの固定マーカーを同じセッションで直後に読み、呼び出しを行わず90秒以上待ってから再度読みます。

## 前提と注意

- 受講用に承認された標準のAWS CloudShellを使います。この手順は東京リージョンに固定されています。
- AWS CLI、Python 3.13、`boto3` と `botocore` が利用できることを確認してください。スクリプトは依存関係をインストール・更新しません。
- 実行前に受講環境の権限と[料金](https://aws.amazon.com/bedrock/agentcore/pricing/)を確認してください。実習では専用のIAMロールとポリシーの作成・確認・削除、ロールの引き渡し、実習対象の作成・実行・削除、ログの確認・削除が必要です。Bでは専用のS3バケットとZIPの操作も必要です。Harness、Runtime、モデル呼び出し、ログ、S3には料金が発生する場合があります。実際の請求額はこの演習で測定していません。
- セッションストレージはAWSのPreview機能です。以下の結果は特定の実行で観測した内容であり、一般的な保持保証やLifecycle動作の確認ではありません。
- 操作が失敗または不明になった場合、同じ作成・呼び出しをそのまま繰り返さず、ローカルの `exercise-state.json` を保持して出力の手順に従ってください。この状態ファイルには環境固有の情報や回答が含まれることがあります。共有・公開・Gitへの追加はしないでください。

### 第2章から続けて実習する場合

第2章用の仮想環境を有効にした方は、`deactivate` で抜けてから第3章を始めてください。第2章で使用できた `botocore` 1.43.69 には、Runtimeの世代を指定・取得する `platformVersion` の定義がありません。

```bash
python3 --version
python3 -c 'import boto3, botocore; print("boto3", boto3.__version__); print("botocore", botocore.__version__)'
```

実習で確認した組み合わせはPython 3.13、`boto3` 1.43.108、`botocore` 1.43.123 です。バージョンが異なる場合も、このあと実行する `preflight` で必要な項目がそろっているか確認できます。SDKの読み込みや検査で止まった場合は、リソースを作らず、使用したバージョンと不足した項目名を講師にお知らせください。

## 初回だけ、教材を取得する

東京リージョンの標準のCloudShellを使います。[VPC環境ではホームのファイルが残りません](https://docs.aws.amazon.com/cloudshell/latest/userguide/limits.html)。作業は1人ずつ行い、同じアカウントでこの実習を同時に進めないでください。

まず、Udemyで開いたこのページのURLから、`/blob/` の直後にある40桁のコミットIDをコピーします。次の1行を実行し、入力を求められたら貼り付けます。

```bash
read -r -p '40桁のコミットID: ' PUBLIC_REF
```

次にホームの下に専用のフォルダーを作り、このページと同じ版の4ファイルを取得します。

```bash
WORK_DIR="$(mktemp -d "$HOME/s03-runtime.XXXXXX")" && (
  set -euo pipefail
  cd "$WORK_DIR" || exit 1
  [[ "$PUBLIC_REF" =~ ^[0-9a-f]{40}$ ]] || { echo 'コミットIDを確認してください'; exit 1; }
  BASE="https://raw.githubusercontent.com/toma1110/amazon-bedrock-agentcore-operations-hands-on/${PUBLIC_REF}/harness/sections/s03"
  for file in README.md exercise.py runtime_app.py runtime-session-probe.zip; do
    curl -fsSL "$BASE/$file" -o "$file" || exit 1
  done
  echo '0DFC55FBE68DF3A3022AC112DF14B46AC001B4135628F7E36C6455609EF2450B  runtime-session-probe.zip' | sha256sum -c -
) && cd "$WORK_DIR" && pwd
```

`runtime-session-probe.zip: OK` と、`s03-runtime.` で始まる名前の**フォルダーのパス**が表示されたら、そのパスとコミットIDを手元に控えます。ZIPは展開しません。中の `runtime_app.py` と取得したファイルの一致は実習プログラムが確認します。エラーが出た場合はAWSの操作へ進まず、配布URLとホームの空き容量（`df -h "$HOME"`）を確かめてください。

## 端末を開き直したとき

**初回は「認証先を確認する」に進みます。** 端末を閉じても、作成済みのAWSリソースは消えません。元の端末で実行中の処理がないことを確認し、最初と同じアカウントと呼び出し元ARNを使って東京の標準CloudShellを開きます。教材の再取得や、新しいフォルダーへの状態ファイルのコピーはしません。

1. 下の1行を実行し、控えておいた元のフォルダーのパスを入力します。
2. 続くコマンドで、表示されたパスとファイル名を確認します。違う場所が表示された場合やファイルが見つからない場合は、先に進まないでください。
3. 次の「認証先を確認する」で変数を設定し直します。初回用の `preflight` は、作成済みのリソースを名前の重複として扱うため省略します。

```bash
read -r -p '元のフォルダーのパス: ' WORK_DIR
```

```bash
cd -- "$WORK_DIR" && pwd && ls exercise.py exercise-state.json runtime_app.py runtime-session-probe.zip
```

最後に**正常に終わった**操作から次の手順を選びます。作成に成功した後、実習を続けずに終えるときは、質問や書き込みを省いて「後片付け」に進み、作成済みの対象だけを片付けます。状態ファイルには作成した環境と実行結果の記録があります。編集・公開・共有はしません。

| 正常に終わった操作 | 次の手順 |
| --- | --- |
| Aの `setup-harness` で設定を確認した | まだ質問していなければ `run-harness` |
| Aの3回の応答を確認した | Bも行うなら `deploy-runtime`、Aだけなら後片付け |
| Bの `deploy-runtime` で設定を確認した | まだ書き込んでいなければ `run-storage` |
| Bの `run-storage` で直後の読み取りまで確認した | 呼び出さずに90秒以上待ってから、未実施の `read-after-idle` を1回だけ実行 |
| Bの待機後の結果を確認した | 後片付け。Bが済んでいれば、残っているAだけを片付ける |

**途中で通信が切れた、前のコマンドの結果が分からない、旧版で始めた、元の記録がない**場合は、作り直しも削除もせず、講師に実習名と止まった手順を知らせてください。アカウント番号、ARN、状態ファイルは送らないでください。旧版には、同名の別の作業と区別するための記録がありません。

## 認証先を確認する

事前に受講用に指定されたアカウント番号と呼び出し元ARNを用意します。次の結果の `Account` と `Arn` を、それぞれ指定された値と照らしてください。現在値だけを根拠にしないでください。

```bash
aws sts get-caller-identity
```

この実習プログラムが受け付けるのは、`arn:aws:sts::` で始まる呼び出し元の `Arn` です。実行ロールのARNや、エージェントのセッションIDとは異なります。値が違う、または確認できない場合は、ここで止めてください。

一致したら、次の1行を実行します。受講用の12桁のアカウント番号を入力して Enter を押してください。

```bash
read -r -p '受講用の12桁アカウント番号: ' EXPECTED_ACCOUNT
```

プロンプトに戻ってから、次の1行を実行します。指定された呼び出し元ARN全体を入力して Enter を押します。

```bash
read -r -p '受講用の呼び出し元ARN: ' EXPECTED_CALLER_ARN
```

再開する方は、作成時に指定された値と現在の `Account`・`Arn` が一致したら、上の表で選んだ手順に進んでください。初回用の `preflight` は省きます。選んだ操作の開始時に、実習プログラムが呼び出し元ARNを作成時の記録と照合します。同じロールでも、末尾のロールセッション名が変わると一致しません。

不一致や不明な場合は、設定や記録を変更せず、再送や削除を止めてください。講師には講義と止まった手順だけを知らせます。アカウント番号、ARN、状態ファイルは送らないでください。

### 初回だけ、リソース名の重複とSDKを確認する

```bash
python3 exercise.py preflight \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

`Read-only preflight OK` と競合がなかったことを確認してから進みます。ここでは何も作成しません。AとBの作成時は、それぞれ専用ロールを準備した後に約30秒待つため、出力がなくても同じコマンドを重ねて実行しないでください。

## A: HarnessのRuntimeとセッションを確認する（L04）

専用Harnessと実行ロールを作成し、設定を読み戻します。

```bash
python3 exercise.py setup-harness \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

設定読み戻しが一致したら、固定の合成データを使う3回の実行を行います。

```bash
python3 exercise.py run-harness \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

実習AのセッションA（同じID）とセッションB（新しいID）に同じ質問をしたときの結果を比べます。各出力のセッションID（`runtimeSessionId`）、Harnessのバージョン（`harnessVersion`）・設定指紋（`harnessConfigFingerprint`）、表示された応答を照合します。AgentCore Runtimeの世代（`platformVersion`）と、Runtimeに登録したエージェントのバージョン（設定更新で作られる`agentRuntimeVersion`）は、Runtimeの設定の読み戻し結果として別に保存されます。実際に見えた観測だけを記録し、推論や未表示の内容を補いません。

作成したHarnessのIDが不明な状態で同名のHarnessが見つかっても、引き継いだり削除したりしません。作成要求が曖昧な結果になったときは、コマンドを繰り返さず、まず現在の認証先、保存状態、対象名のリソース有無、専用ロールのタグ・信頼ポリシー・権限を読み取りで照合します。講師が元の要求・fingerprint・ロール・アカウントの完全一致と対象が未作成であることを確認し、適切な検証エラー後に指定された待機時間を経たと判断した場合に限り、同じ保存済みtokenを使う再開を一度だけ案内できます。その場合だけ `setup-harness --resume-idempotent` を実行します。再開が一度開始された後や、どれか一つでも照合できない場合は再送せず、読み取りで調査します。

## B: Runtimeの一時ファイルとセッションストレージを比べる（L05・L06）

配布済みZIPで専用Runtime、実行ロール、バケットを作成します。

```bash
python3 exercise.py deploy-runtime \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

出力されたZIPのSHA-256と設定の読み戻しを確認します。想定した値と一致しない場合はRuntimeを呼び出さず停止してください。

`CreateAgentRuntime` の応答が曖昧な場合も、同じコマンドをそのまま再実行しません。アカウントと呼び出し元、保存済み要求fingerprintとtoken、専用ロールのタグ・信頼ポリシー・権限、専用バケットとZIPオブジェクトの所有・サイズ・SHA-256・内容、対象Runtimeの有無を読み取りで照合してください。適切な検証エラー後に指定の待機時間を経て、講師がすべての照合を確認した場合に限り、保存済みの同じtokenによる再開を一度だけ案内できます。その場合だけ `deploy-runtime --resume-idempotent` を実行します。IDが不明なまま同名のRuntimeが見つかった場合や、すでに再開を試した場合、または照合できない場合は再送せず、読み取りで調査します。

```bash
python3 exercise.py run-storage \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

出力の `write`（書き込み）と `same-session-immediate-read`（直後の読み取り）を見比べます。どちらも同じセッションIDで `httpStatus` が `200` になり、`ephemeral`（一時フォルダー）と `session_storage`（保存先）の両方に `"state": "present"` と同じ目印があれば、待機前の比較ができました。

片方でも目印を確認できない場合は、いつ消えたか判断できません。`run-storage` を繰り返したり、次の `read-after-idle` を実行したりせず、作業フォルダーと状態ファイルを残してください。講師には「実習Bの書き込み直後」と、どちらの目印を確認できなかったかだけをお知らせください。IDや状態ファイルは送らないでください。

両方を確認できたら、直後の読み取りからRuntimeを呼び出さずに90秒以上待ち、同じセッションIDで一度だけ読み戻します。

```bash
python3 exercise.py read-after-idle \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

呼び出しに使ったセッションIDと返されたID、`/tmp` と `/mnt/s03-session-state` の結果を対応づけます。マウント、設定、応答が想定と異なる場合は、再試行や別方式への切り替えをせず、結果を記録して講師へ相談してください。

## 後片付け

消去するのは、このフォルダーで作成したリソースです。名前の一致だけでは判断しません。専用ロールは作成時の固有ID、BのバケットとZIPは作業ごとの印を照合します。ログは該当Runtimeの標準ログ（末尾 `-DEFAULT`）だけが対象です。記録が合わない場合は手動で削除しないでください。

元の作業フォルダーに今回の `exercise-state.json` があることを確認します。**実際に作成した対象のコマンドだけ**を選んでください。

| 実施した実習 | 実行するコマンド |
| --- | --- |
| A（Harness）だけ | 下の `cleanup-harness` だけ |
| B（直接作成したRuntime）だけ | 下の `cleanup-runtime` だけ |
| 同じ作業フォルダーでAとBの両方 | `cleanup-runtime` の完了を確認してから `cleanup-harness` |

別々のフォルダーで実習した場合は、それぞれのフォルダーに戻り、その場所で作成した対象だけを片付けます。作成結果や所有者が分からない場合は、削除を始めずに講師に相談してください。

### 実習Bで直接作成したRuntimeを片付ける

実習Aだけを行った方は、このコマンドを飛ばしてください。

```bash
python3 exercise.py cleanup-runtime \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

書き込んだ目印を同じセッションIDで消し、両方の保存先から消えたことを確かめてからRuntimeを削除します。`Owned Runtime` で始まる完了メッセージで、Runtime、目印、ログ、ZIPオブジェクト、バケット、実行ロールが残っていないことを確認します。実習Bだけを行った方は、次のHarnessの手順を飛ばして「完了の確認」に進んでください。

### 実習Aで作成したHarnessを片付ける

実習AではHarnessと、そのHarnessが管理するRuntimeをまとめて片付けます。

```bash
python3 exercise.py cleanup-harness \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

`Harness, its managed Runtime` で始まる完了メッセージで、Harness、管理されていたRuntime、ログ、専用の実行ロールが残っていないことを確認します。

### 完了の確認

実習Bの完了メッセージにある `14 idle days` は、[セッションを呼び出さない期間](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html)を指します。Runtimeを削除した後に14日間待つ必要はありません。AWSが管理するストレージ内部の削除完了は、この手順では確認できません。

どちらの手順でも、途中で停止したり応答が返らなかったりしたら、同じ操作を繰り返さず、次の削除にも進まないでください。両方を実施してBの片付けで止まった場合、Aのリソースも残っている可能性があります。元の作業フォルダーと `exercise-state.json` を保持し、どの手順で止まったかを講師にお知らせください。ファイルの中身やアカウント番号、ARNは共有しないでください。

片付けが完了した実習のコマンドは繰り返しません。実施したすべての実習で完了を確認した後、ローカルの状態ファイルを安全に削除してください。

## この演習で観測された範囲

- **実習A**　東京で端末を開き直し、元のフォルダーに戻って実行した例です。管理Runtimeは `READY`、V2、バージョン1でした。3回ともHarnessのバージョンと設定指紋は同じで、最初の2回は同じセッションID、3回目は別のIDでした。3回とも回答があり、2回目にツールの結果も得られました。以前の実行では回答文を確認できないこともありました。回答の違いだけから、会話の保持やMemoryの利用を判断しないでください。
- **実習B**　東京でV2、バージョン1、保存先 `/mnt/s03-session-state`、アイドル60秒、最長600秒を確認しました。同じIDで書き込み、直後に読むと両方に目印がありました。103.7秒後に同じIDで読み直すと、`/tmp` 側は `null` で、セッションストレージには書き込んだ目印が残っていました。3回ともHTTP 200で、要求と応答のセッションIDは一致しました。
- ここでの観測は、AWSサービスの一般的な保持保証、Lifecycleイベントの発生時刻、最長稼働時間の動作を示すものではありません。AWS請求額も測定していません。
