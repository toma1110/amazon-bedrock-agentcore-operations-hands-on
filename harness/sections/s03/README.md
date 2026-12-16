# 第3章 AgentCore Runtimeとセッションを管理する

この実習では、東京リージョン（`ap-northeast-1`）でHarnessが管理するRuntimeと、直接作成するRuntimeを確認します。前半は同一セッションと新しいセッションの観測、後半は一時ファイルとRuntimeセッションストレージの読み戻しです。

## どの実習を行うか

| 動画 | 実習 | 内容 |
| --- | --- | --- |
| 第10講（L04） | A　Harness | 同じセッションと新しいセッションを比べる |
| 第11講（L05）・第12講（L06） | B　直接作成するRuntime | 一時ファイルとセッションストレージを比べる |

第11講は結果を、第12講はその環境を作る手順を説明します。実習Bの環境は一度だけ作ります。第10講に出てくるセッションA・Bは、どちらも実習Aの中で比較するものです。

初めて実行する方は、どちらの実習でも先に教材を準備し、認証先の確認まで進めてください。`preflight` が正常に終わったら、次のように進みます。

- **実習Aだけ**を行う方は、実習Aを終えたら実習Bを飛ばして「後片付け」のHarnessの手順に進みます。
- **実習Bだけ**を行う方は、実習Aを飛ばして実習Bの `deploy-runtime` から始めます。
- **両方**を行う方は、同じ端末・同じ作業フォルダーで実習A、実習Bの順に進みます。途中で教材の取得や初回の事前確認をやり直す必要はありません。

## 講義との対応

- **L04**: Harnessの設定とセッションを観測します。最初の入力で確認ラベル `DEMO-ALPHA` を架空メモに設定し、同じセッションと新しいセッションで確認します。表示されたセッションID（`runtimeSessionId`）、Harnessのバージョン（`harnessVersion`）、設定指紋（`harnessConfigFingerprint`）、実際の応答を対応づけて記録してください。合成ツールの固定データは `CASE-042`、HTTP 503、次の手順です。出力で確認できなかった内容や、回答文から推測したMemory・会話履歴の保持は結論にしません。
- **L06**: 配布済みの `runtime-session-probe.zip` を使います。受講者がZIPを再生成する工程はありません。2つの固定マーカーを同じセッションで直後に読み、呼び出しを行わず90秒以上待ってから再度読みます。

## 前提と注意

- AWS CloudShellなど、受講用に承認された環境を使います。この手順は東京リージョンに固定されています。
- AWS CLI、Python 3.13、`boto3` と `botocore` が利用できることを確認してください。スクリプトは依存関係をインストール・更新しません。
- 実行前に受講環境の権限と料金を確認してください。Harness、Runtime、モデル呼び出し、ログ、S3には料金が発生する場合があります。実際の請求額はこの演習で測定していません。
- セッションストレージはAWSのPreview機能です。以下の結果は特定の実行で観測した内容であり、一般的な保持保証やLifecycle動作の確認ではありません。
- 操作が失敗または不明になった場合、同じ作成・呼び出しをそのまま繰り返さず、ローカルの `exercise-state.json` を保持して出力の手順に従ってください。この状態ファイルには環境固有の情報や回答が含まれることがあります。共有・公開・Gitへの追加はしないでください。

### 第2章から続けて実習する場合

第2章用の仮想環境を有効にした方は、`deactivate` で抜けてから第3章を始めてください。第2章で使用できた `botocore` 1.43.69 には、Runtimeの世代を指定・取得する `platformVersion` の定義がありません。

```bash
python3 --version
python3 -c 'import boto3, botocore; print("boto3", boto3.__version__); print("botocore", botocore.__version__)'
```

実習で確認した組み合わせはPython 3.13、`boto3` 1.43.108、`botocore` 1.43.123 です。バージョンが異なる場合も、このあと実行する `preflight` で必要な項目がそろっているか確認できます。SDKの読み込みや検査で止まった場合は、リソースを作らず、使用したバージョンと不足した項目名を講師にお知らせください。

## 配布ファイルを取得する

Udemyの配布URLにある固定GitHub URLから、そのURLの `/blob/` の直後にある40桁のコミットIDを使います。READMEと3つの配布ファイルを、この固定コミットから取得します。`main` などの可変ブランチ名は使いません。毎回新しい作業ディレクトリを作るため、以前のダウンロードと混ざりません。

```bash
set -euo pipefail
WORK_DIR="$(mktemp -d)"
cd "$WORK_DIR"
read -r -p 'Udemy配布URLの /blob/ 直後にある40桁のコミットID: ' PUBLIC_REF
[[ "$PUBLIC_REF" =~ ^[0-9a-f]{40}$ ]] || { echo 'コミットIDが不正です'; exit 1; }
BASE="https://raw.githubusercontent.com/toma1110/amazon-bedrock-agentcore-operations-hands-on/${PUBLIC_REF}/harness/sections/s03"
curl -fL "$BASE/README.md" -o README.md
curl -fL "$BASE/exercise.py" -o exercise.py
curl -fL "$BASE/runtime_app.py" -o runtime_app.py
curl -fL "$BASE/runtime-session-probe.zip" -o runtime-session-probe.zip
echo '0DFC55FBE68DF3A3022AC112DF14B46AC001B4135628F7E36C6455609EF2450B  runtime-session-probe.zip' | sha256sum -c -
```

`sha256sum` が `OK` にならない場合はAWS操作へ進まず、ファイルを削除して講義の配布URLを確認してください。ZIPには `runtime_app.py` だけが入っています。`exercise.py` はZIP内のファイル名と内容も照合します。

作業フォルダーの場所を `pwd` で確認して控えておきます。端末を閉じる前に、実習と後片付けを済ませてください。

## 認証先を読み取りで確認する

受講用に指定されたAWS環境から、期待するアカウント番号と呼び出し元ARNを確認します。`aws sts get-caller-identity` の結果も表示して照合しますが、表示された現在値をそのまま期待値として入力しないでください。演習で指定された環境と一致する値を入力します。ここではAWSリソースを作成しません。

```bash
aws sts get-caller-identity
read -r -p '受講用に指定された環境の12桁アカウント番号: ' EXPECTED_ACCOUNT
read -r -p '受講用に指定された環境の呼び出し元ARN: ' EXPECTED_CALLER_ARN
python3 exercise.py preflight \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

アカウント、呼び出し元、対象名の競合、SDKの入力項目などを確認します。想定と違う値や不足があれば停止してください。認証設定や権限を変更せず、講師へ相談します。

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

同じ質問を使ったA（同一セッション）とB（新しいセッション）について、各出力に記録された呼び出し時のセッションID（`runtimeSessionId`）、Harnessのバージョン（`harnessVersion`）・設定指紋（`harnessConfigFingerprint`）、表示された応答を照合します。AgentCore Runtimeの世代（`platformVersion`）と、Runtimeに登録したエージェントのバージョン（設定更新で作られる`agentRuntimeVersion`）は、Runtimeの設定の読み戻し結果として別に保存されます。実際に見えた観測だけを記録し、推論や未表示の内容を補いません。

作成要求が曖昧な結果になったときは、コマンドを繰り返さず、まず現在の認証先、保存状態、対象名のリソース有無、専用ロールのタグ・信頼ポリシー・権限を読み取りで照合します。講師が元の要求・fingerprint・ロール・アカウントの完全一致と対象が未作成であることを確認し、適切な検証エラー後に指定された待機時間を経たと判断した場合に限り、同じ保存済みtokenを使う再開を一度だけ案内できます。その場合だけ `setup-harness --resume-idempotent` を実行します。再開が一度開始された後や、どれか一つでも照合できない場合は再送せず、読み取りで調査します。

## B: Runtimeの一時ファイルとセッションストレージを比べる（L06）

配布済みZIPで専用Runtime、実行ロール、バケットを作成します。

```bash
python3 exercise.py deploy-runtime \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

出力されたZIPのSHA-256と設定の読み戻しを確認します。想定した値と一致しない場合はRuntimeを呼び出さず停止してください。

`CreateAgentRuntime` の応答が曖昧な場合も、同じコマンドをそのまま再実行しません。アカウントと呼び出し元、保存済み要求fingerprintとtoken、専用ロールのタグ・信頼ポリシー・権限、専用バケットとZIPオブジェクトの所有・サイズ・SHA-256・内容、対象Runtimeの有無を読み取りで照合してください。適切な検証エラー後に指定の待機時間を経て、講師がすべての照合を確認した場合に限り、保存済みの同じtokenによる再開を一度だけ案内できます。その場合だけ `deploy-runtime --resume-idempotent` を実行します。既存対象が不整合、再開がすでに開始済み、または照合できない場合は再送せず、読み取りで調査します。

```bash
python3 exercise.py run-storage \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

コマンドの案内に従い、Runtimeを呼び出さず90秒以上待ちます。その後、同じセッションIDで読み戻します。

```bash
python3 exercise.py read-after-idle \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-caller-arn "$EXPECTED_CALLER_ARN"
```

呼び出しに使ったセッションIDと返されたID、`/tmp` と `/mnt/s03-session-state` の結果を対応づけます。マウント、設定、応答が想定と異なる場合は、再試行や別方式への切り替えをせず、結果を記録して講師へ相談してください。

## 後片付け

実習を行った端末で、作業フォルダーに今回の `exercise-state.json` があることを確認します。**実際に作成した対象のコマンドだけ**を選んでください。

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

実施したすべての実習で完了を確認した後、ローカルの状態ファイルを安全に削除してください。

## この演習で観測された範囲

- **Harness**: ある実行では管理Runtimeが `READY`、V2、version 1でした。同一セッションと新しいセッションでの観測から、通常の回答や `DEMO-ALPHA` の保持は結論づけられていません。受講者が回答文として使える出力も確認できませんでした。
- **直接作成Runtime**: ある実行では、東京リージョン、V2、version 1、`/mnt/s03-session-state`、アイドル60秒、最長600秒の設定が読み戻されました。同じセッションでマーカーを書いた後、呼び出しなしで116.1秒待って再読すると、HTTP 200、`/tmp` 側は `null`、セッションストレージ側にはマーカーがありました。同じセッションIDで両マーカーを削除し、不在を確認しています。
- この一回の結果は、AWSサービスの一般的な保持保証、Lifecycleイベントの発生時刻、最長稼働時間の動作を示すものではありません。AWS請求額も測定していません。
