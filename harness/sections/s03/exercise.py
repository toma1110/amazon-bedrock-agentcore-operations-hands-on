"""Run the bounded S03 Harness and Runtime exercises in the learner account."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

REGION = "ap-northeast-1"
MODEL_ID = "amazon.nova-lite-v1:0"
HARNESS_NAME = "UdemySZeroThreeRuntimeLesson"
HARNESS_ROLE = "UdemySZeroThreeHarnessExecutionRole"
APP_RUNTIME = "udemy_s03_runtime_session_lesson"
APP_ROLE = "UdemySZeroThreeAppExecutionRole"
HARNESS_POLICY = "S03HarnessLessonPermissions"
APP_POLICY = "S03RuntimeLessonPermissions"
BUCKET_PREFIX = "udemy-s03-runtime-session-"
OBJECT_KEY = "runtime/s03-session-probe.zip"
APP_SOURCE = Path(__file__).resolve().with_name("runtime_app.py")
EXPECTED_RUNTIME_ZIP_SHA256 = "0DFC55FBE68DF3A3022AC112DF14B46AC001B4135628F7E36C6455609EF2450B"
STATE_PATH = Path(__file__).resolve().with_name("exercise-state.json")
MAX_WAIT = 900
TOOL_NAME = "lookup_example_record"
TOOL_SELECTOR = "@lookup_example_record"
SYNTHETIC = {"record_id": "CASE-042", "http_status": 503, "next_check": "同じ時間帯の教材用ログを確認する"}
SYSTEM_PROMPT = (
    "教材用の架空調査メモだけを扱います。利用者がCASE-042を明示して検索した場合だけ、"
    "lookup_example_recordを一度呼び出し、返された値だけを答えてください。"
    "それ以外は同じセッション内で利用者が伝えた架空メモだけを使い、"
    "新しいセッションでは以前の会話を知っているふりをしないでください。"
)
TOOL_CONFIG = {
    "type": "inline_function", "name": TOOL_NAME,
    "config": {"inlineFunction": {
        "description": "教材用の固定された架空記録を1件だけ読み取ります。",
        "inputSchema": {"type": "object", "properties": {
            "record_id": {"type": "string", "enum": ["CASE-042"]}},
            "required": ["record_id"], "additionalProperties": False,
        },
    }},
}


class Stop(RuntimeError):
    pass


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest().upper()


def save(state: dict[str, Any]) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(STATE_PATH)


def load() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {}
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise Stop("Local state is unreadable; preserve it and reconcile read-only") from exc
    if not isinstance(state, dict):
        raise Stop("Local state is not an object; preserve it and reconcile read-only")
    return state


def clients() -> dict[str, Any]:
    cfg = Config(connect_timeout=10, read_timeout=120, retries={"total_max_attempts": 1})
    session = boto3.Session(region_name=REGION)
    return {name: session.client(name, config=cfg) for name in (
        "sts", "iam", "s3", "bedrock-agentcore-control", "bedrock-agentcore", "logs")}


def check_sdk(c: dict[str, Any]) -> None:
    needed = {
        "bedrock-agentcore-control": ("CreateHarness", "GetHarness", "ListHarnesses", "DeleteHarness",
                                      "CreateAgentRuntime", "GetAgentRuntime", "ListAgentRuntimes", "DeleteAgentRuntime",
                                      "ListTagsForResource"),
        "bedrock-agentcore": ("InvokeHarness", "InvokeAgentRuntime"),
        "s3": ("CreateBucket", "PutObject", "GetObject", "HeadBucket", "HeadObject", "DeleteObject", "DeleteBucket", "ListObjectsV2", "GetBucketLocation", "GetBucketTagging"),
    }
    missing = []
    for service, operations in needed.items():
        available = set(c[service].meta.service_model.operation_names)
        missing.extend(f"{service}.{op}" for op in operations if op not in available)
    shapes = {
        ("bedrock-agentcore-control", "CreateHarness"): {"harnessName", "executionRoleArn", "model", "tools", "allowedTools", "memory", "clientToken", "tags"},
        ("bedrock-agentcore-control", "CreateAgentRuntime"): {"agentRuntimeName", "agentRuntimeArtifact", "roleArn", "platformVersion", "filesystemConfigurations", "lifecycleConfiguration", "clientToken"},
        ("bedrock-agentcore-control", "GetAgentRuntime"): {"agentRuntimeId"},
        ("bedrock-agentcore-control", "GetHarness"): {"harnessId"},
        ("bedrock-agentcore-control", "ListTagsForResource"): {"resourceArn"},
        ("bedrock-agentcore", "InvokeHarness"): {"harnessArn", "runtimeSessionId", "messages"},
        ("bedrock-agentcore", "InvokeAgentRuntime"): {"agentRuntimeArn", "runtimeSessionId", "payload"},
    }
    for (service, operation), expected in shapes.items():
        if operation not in c[service].meta.service_model.operation_names:
            continue
        actual = set(c[service].meta.service_model.operation_model(operation).input_shape.members)
        missing_fields = expected - actual
        if missing_fields:
            missing.append(f"{service}.{operation} fields {','.join(sorted(missing_fields))}")
    outputs = {
        ("bedrock-agentcore-control", "GetHarness"): {"harness"},
        ("bedrock-agentcore-control", "GetAgentRuntime"): {"agentRuntimeId", "agentRuntimeVersion", "platformVersion", "status", "roleArn", "filesystemConfigurations", "lifecycleConfiguration"},
        ("bedrock-agentcore-control", "ListTagsForResource"): {"tags"},
        ("bedrock-agentcore", "InvokeAgentRuntime"): {"runtimeSessionId", "response"},
        ("bedrock-agentcore", "InvokeHarness"): {"stream"},
    }
    for (service, operation), expected in outputs.items():
        if operation not in c[service].meta.service_model.operation_names:
            continue
        actual = set(c[service].meta.service_model.operation_model(operation).output_shape.members)
        missing_fields = expected - actual
        if missing_fields:
            missing.append(f"{service}.{operation} output fields {','.join(sorted(missing_fields))}")
    if "GetHarness" in c["bedrock-agentcore-control"].meta.service_model.operation_names:
        harness_out = c["bedrock-agentcore-control"].meta.service_model.operation_model("GetHarness").output_shape.members["harness"]
        harness_members = harness_out.members
        if "harnessVersion" not in harness_members:
            missing.append("GetHarness.harness.harnessVersion")
        env_shape = harness_members.get("environment")
        runtime_env_shape = getattr(env_shape, "members", {}).get("agentCoreRuntimeEnvironment") if env_shape else None
        if not runtime_env_shape or "agentRuntimeId" not in runtime_env_shape.members:
            missing.append("GetHarness.harness.environment.agentCoreRuntimeEnvironment.agentRuntimeId")
    create = c["bedrock-agentcore-control"].meta.service_model.operation_names
    if "CreateAgentRuntime" in create:
        members = c["bedrock-agentcore-control"].meta.service_model.operation_model("CreateAgentRuntime").input_shape.members
        fs_shape = members.get("filesystemConfigurations")
        fs_members = getattr(getattr(fs_shape, "member", None), "members", {})
        session_shape = fs_members.get("sessionStorage")
        if not session_shape or "mountPath" not in session_shape.members:
            missing.append("CreateAgentRuntime.filesystemConfigurations[].sessionStorage.mountPath")
        lifecycle = members.get("lifecycleConfiguration")
        if not lifecycle or not {"idleRuntimeSessionTimeout", "maxLifetime"}.issubset(lifecycle.members):
            missing.append("CreateAgentRuntime.lifecycleConfiguration.idleRuntimeSessionTimeout/maxLifetime")
    if "CreateHarness" in create:
        create_harness_shape = c["bedrock-agentcore-control"].meta.service_model.operation_model("CreateHarness").input_shape
        harness_env = create_harness_shape.members.get("environment")
        runtime_env = getattr(harness_env, "members", {}).get("agentCoreRuntimeEnvironment") if harness_env else None
        lifecycle = getattr(runtime_env, "members", {}).get("lifecycleConfiguration") if runtime_env else None
        if not lifecycle or not {"idleRuntimeSessionTimeout", "maxLifetime"}.issubset(lifecycle.members):
            missing.append("CreateHarness.environment.agentCoreRuntimeEnvironment.lifecycleConfiguration")
    if missing:
        raise Stop("Installed botocore is too old or lacks required Preview bindings; no AWS writes: " + "; ".join(missing))


def bucket_name(account: str) -> str:
    if not re.fullmatch(r"\d{12}", account):
        raise Stop("Expected account must be exactly 12 digits")
    return BUCKET_PREFIX + account


def _masked_account(account: str) -> str:
    return "****" + account[-4:]


def identity(c: dict[str, Any], account: str, caller: str) -> None:
    if not re.fullmatch(r"\d{12}", account) or not caller.startswith("arn:aws:sts::"):
        raise Stop("Supply the exact 12-digit account and caller ARN from fresh preflight")
    actual = c["sts"].get_caller_identity()
    if actual.get("Account") != account or actual.get("Arn") != caller:
        raise Stop("Caller identity differs from the stated preflight; stop before changes")


def _not_found(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") in {
        "NoSuchBucket", "NoSuchKey", "NoSuchEntity", "ResourceNotFoundException", "404", "NotFound"}


def ensure_absent(c: dict[str, Any], account: str) -> None:
    identity(c, account, c["sts"].get_caller_identity().get("Arn", ""))
    iam = c["iam"]
    for name in (HARNESS_ROLE, APP_ROLE):
        try:
            iam.get_role(RoleName=name)
        except ClientError as exc:
            if not _not_found(exc):
                raise Stop(f"Cannot prove exact role {name} absent; no resource creation") from None
        else:
            raise Stop(f"Exact role {name} already exists; no reuse or modification")
    control = c["bedrock-agentcore-control"]
    for operation, result_key, target in (("list_harnesses", "harnesses", HARNESS_NAME),
                                          ("list_agent_runtimes", "agentRuntimes", APP_RUNTIME)):
        token = None
        while True:
            req = {"maxResults": 100}
            if token:
                req["nextToken"] = token
            page = getattr(control, operation)(**req)
            if any(item.get("harnessName" if result_key == "harnesses" else "agentRuntimeName") == target
                   for item in page.get(result_key, [])):
                raise Stop(f"Exact target {target} already exists; no reuse or modification")
            token = page.get("nextToken")
            if not token:
                break
    bucket = bucket_name(account)
    try:
        c["s3"].head_bucket(Bucket=bucket, ExpectedBucketOwner=account)
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if not _not_found(exc) and status != 404:
            raise Stop("Cannot prove exact bucket absent and owned by this account; no bucket changes") from None
    else:
        raise Stop("The exact account-specific S3 bucket already exists; no reuse")


def ensure_runtime_targets_absent(c: dict[str, Any], account: str) -> None:
    """Phase B can follow phase A; check only direct-Runtime targets here."""
    identity(c, account, c["sts"].get_caller_identity().get("Arn", ""))
    try:
        c["iam"].get_role(RoleName=APP_ROLE)
    except ClientError as exc:
        if not _not_found(exc):
            raise Stop("Cannot prove direct-Runtime role absent; no deployment") from None
    else:
        raise Stop("Exact direct-Runtime role already exists; no reuse or modification")
    token = None
    while True:
        req = {"maxResults": 100}
        if token:
            req["nextToken"] = token
        page = c["bedrock-agentcore-control"].list_agent_runtimes(**req)
        if any(item.get("agentRuntimeName") == APP_RUNTIME for item in page.get("agentRuntimes", [])):
            raise Stop("Exact direct-Runtime name already exists; no reuse or modification")
        token = page.get("nextToken")
        if not token:
            break
    bucket = bucket_name(account)
    try:
        c["s3"].head_bucket(Bucket=bucket, ExpectedBucketOwner=account)
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if not _not_found(exc) and status != 404:
            raise Stop("Cannot prove account-specific bucket absent; no bucket creation") from None
    else:
        raise Stop("Exact account-specific bucket already exists; no reuse")


def preflight(args: argparse.Namespace, c: dict[str, Any]) -> None:
    check_sdk(c)
    identity(c, args.expected_account, args.expected_caller_arn)
    ensure_absent(c, args.expected_account)
    print(f"Read-only preflight OK: account={_masked_account(args.expected_account)}; caller ARN verified (redacted); region={REGION}")
    print("Reserved account-specific bucket name verified absent (name redacted).")
    print("Harness, Runtime, both exact IAM role names, and one bucket name were checked for conflict; no writes performed.")


def role_documents(account: str, *, app: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    role_name = APP_ROLE if app else HARNESS_ROLE
    source_arn = (f"arn:aws:bedrock-agentcore:{REGION}:{account}:runtime/{APP_RUNTIME}-*" if app
                  else f"arn:aws:bedrock-agentcore:{REGION}:{account}:*")
    trust = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
        "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"aws:SourceAccount": account},
        "ArnLike": {"aws:SourceArn": source_arn}},
    }]}
    runtime_prefix = f"harness_{HARNESS_NAME}-*" if not app else f"{APP_RUNTIME}-*"
    runtime_log = f"arn:aws:logs:{REGION}:{account}:log-group:/aws/bedrock-agentcore/runtimes/{runtime_prefix}"
    policy: dict[str, Any] = {"Version": "2012-10-17", "Statement": [
        {"Sid": "TaskRuntimeLogs", "Effect": "Allow", "Action": [
            "logs:CreateLogGroup", "logs:DescribeLogStreams"], "Resource": runtime_log},
        {"Sid": "TaskRuntimeLogStreams", "Effect": "Allow", "Action": [
            "logs:CreateLogStream", "logs:PutLogEvents"], "Resource": runtime_log + ":log-stream:*"},
        {"Sid": "DescribeTokyoLogGroupNames", "Effect": "Allow", "Action": "logs:DescribeLogGroups", "Resource": "*",
         "Condition": {"StringEquals": {"aws:RequestedRegion": REGION}}},
        {"Sid": "PublishAgentCoreTrace", "Effect": "Allow", "Action": [
            "xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets"], "Resource": "*"},
        {"Sid": "PublishAgentCoreMetrics", "Effect": "Allow", "Action": "cloudwatch:PutMetricData", "Resource": "*",
         "Condition": {"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}}},
    ]}
    if app:
        # The Runtime app has no AWS data APIs. Direct-deploy ZIP retrieval is
        # authorized to the caller of CreateAgentRuntime, not this role.
        policy["Statement"].append({"Sid": "PublishRuntimeLogResourcePolicy", "Effect": "Allow",
                                    "Action": "logs:PutResourcePolicy", "Resource": runtime_log})
    else:
        policy["Statement"].extend([
            {"Sid": "PullAgentCorePublicImage", "Effect": "Allow", "Action": "ecr-public:GetAuthorizationToken", "Resource": "*"},
            {"Sid": "GetECRPublicBearerToken", "Effect": "Allow", "Action": "sts:GetServiceBearerToken", "Resource": "*",
             "Condition": {"StringEquals": {"sts:AWSServiceName": "ecr-public.amazonaws.com"}}},
            {"Sid": "InvokeOneTokyoModel", "Effect": "Allow", "Action": [
                "bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
             "Resource": f"arn:aws:bedrock:{REGION}::foundation-model/{MODEL_ID}"},
            {"Sid": "UseHarnessWorkloadIdentity", "Effect": "Allow", "Action": "bedrock-agentcore:GetWorkloadAccessToken",
             "Resource": [f"arn:aws:bedrock-agentcore:{REGION}:{account}:workload-identity-directory/default",
                          f"arn:aws:bedrock-agentcore:{REGION}:{account}:workload-identity-directory/default/workload-identity/harness_{HARNESS_NAME}-*"]},
        ])
    return trust, policy


def prepare_role(c: dict[str, Any], account: str, *, app: bool) -> str:
    name, policy_name = (APP_ROLE, APP_POLICY) if app else (HARNESS_ROLE, HARNESS_POLICY)
    trust, policy = role_documents(account, app=app)
    description = "Temporary S03 fixed-path Runtime exercise role" if app else "Temporary S03 Harness lesson role"
    tags = [{"Key": "Exercise", "Value": "UdemySZeroThreeRuntimeLesson"}, {"Key": "Purpose", "Value": "S03 private candidate"}]
    try:
        c["iam"].create_role(RoleName=name, Description=description,
                             AssumeRolePolicyDocument=json.dumps(trust), Tags=tags)
    except ClientError as exc:
        raise Stop(f"CreateRole({name}) returned {exc.response.get('Error', {}).get('Code')}; inspect before retry") from None
    arn = f"arn:aws:iam::{account}:role/{name}"
    try:
        c["iam"].put_role_policy(RoleName=name, PolicyName=policy_name, PolicyDocument=json.dumps(policy))
    except ClientError as exc:
        raise Stop(f"PutRolePolicy({name}) returned {exc.response.get('Error', {}).get('Code')}; preserve local state") from None
    verify_role(c["iam"], name, arn, trust, policy_name, policy)
    return arn


def verify_role(iam: Any, name: str, arn: str, trust: dict[str, Any],
                policy_name: str, policy: dict[str, Any], *, allow_missing: bool = False) -> None:
    role = iam.get_role(RoleName=name)["Role"]
    tags = {t["Key"]: t["Value"] for t in iam.list_role_tags(RoleName=name).get("Tags", [])}
    if (role.get("Arn") != arn or tags.get("Exercise") != "UdemySZeroThreeRuntimeLesson"
            or tags.get("Purpose") != "S03 private candidate"):
        raise Stop(f"Role {name} ARN or ownership tag does not match this exercise")
    if canonical(role.get("AssumeRolePolicyDocument")) != canonical(trust):
        raise Stop(f"Role {name} trust policy differs; no cleanup or use")
    if iam.list_attached_role_policies(RoleName=name).get("AttachedPolicies"):
        raise Stop(f"Role {name} has unexpected attached managed policies")
    names = iam.list_role_policies(RoleName=name).get("PolicyNames", [])
    if names == [] and allow_missing:
        return
    if names != [policy_name]:
        raise Stop(f"Role {name} has unexpected inline policy names")
    actual = iam.get_role_policy(RoleName=name, PolicyName=policy_name)["PolicyDocument"]
    if canonical(actual) != canonical(policy):
        raise Stop(f"Role {name} inline policy differs from this exercise")


def _token() -> str:
    return uuid.uuid4().hex + "0"


def harness_request(role_arn: str, token: str) -> dict[str, Any]:
    return {
        "harnessName": HARNESS_NAME, "clientToken": token,
        "executionRoleArn": role_arn,
        "environment": {"agentCoreRuntimeEnvironment": {"lifecycleConfiguration": {
            "idleRuntimeSessionTimeout": 60, "maxLifetime": 600}}},
        "model": {"bedrockModelConfig": {"modelId": MODEL_ID, "apiFormat": "converse_stream", "maxTokens": 256, "temperature": 0}},
        "systemPrompt": [{"text": SYSTEM_PROMPT}], "tools": [TOOL_CONFIG],
        "allowedTools": [TOOL_SELECTOR], "memory": {"disabled": {}},
        "maxIterations": 2, "maxTokens": 256, "timeoutSeconds": 120,
        "tags": {"Purpose": "S03RuntimeLesson"},
    }


def _finish_setup_harness(state: dict[str, Any], c: dict[str, Any], role_arn: str) -> None:
    request = harness_request(role_arn, state["harness_token"])
    state["harness_request_fingerprint"] = hashlib.sha256(canonical(request).encode()).hexdigest().upper()
    save(state)
    deadline = time.monotonic() + MAX_WAIT
    while True:
        harness = c["bedrock-agentcore-control"].get_harness(harnessId=state["harness_id"])["harness"]
        status = harness.get("status")
        if status == "READY":
            break
        if status in {"CREATE_FAILED", "DELETE_FAILED", "DELETING"}:
            raise Stop(f"Harness entered {status}; preserve resources and inspect")
        if time.monotonic() >= deadline:
            raise Stop("Harness did not become READY in 15 minutes; preserve state and reconcile")
        time.sleep(10)
    _verify_harness(harness, role_arn)
    env = harness.get("environment", {}).get("agentCoreRuntimeEnvironment", {})
    runtime_id = env.get("agentRuntimeId")
    if not runtime_id:
        raise Stop("GetHarness did not return environment.agentCoreRuntimeEnvironment.agentRuntimeId; retain resources and report")
    if not runtime_id.startswith(f"harness_{HARNESS_NAME}-"):
        raise Stop("GetHarness returned an unexpected managed Runtime ID; no Runtime call")
    state["managed_runtime_id"] = runtime_id
    state["harness_version"] = harness.get("harnessVersion")
    state["harness_arn"] = harness.get("arn")
    save(state)
    runtime_deadline = time.monotonic() + MAX_WAIT
    while True:
        runtime = c["bedrock-agentcore-control"].get_agent_runtime(agentRuntimeId=runtime_id)
        if runtime.get("status") == "READY":
            break
        if runtime.get("status") in {"CREATE_FAILED", "DELETE_FAILED", "DELETING"}:
            raise Stop(f"Harness-managed Runtime entered {runtime.get('status')}; retain for review")
        if time.monotonic() >= runtime_deadline:
            raise Stop("Harness-managed Runtime did not become READY in 15 minutes")
        time.sleep(10)
    state["managed_runtime_readback"] = {k: runtime.get(k) for k in (
        "agentRuntimeId", "agentRuntimeArn", "agentRuntimeVersion", "platformVersion", "status", "roleArn", "filesystemConfigurations", "lifecycleConfiguration")}
    save(state)
    printable_runtime = dict(state["managed_runtime_readback"])
    for key in ("agentRuntimeArn", "roleArn"):
        if printable_runtime.get(key):
            printable_runtime[key] = "verified (redacted)"
    print(json.dumps({"Harness": {"id": state["harness_id"], "arn": "verified (redacted)",
                                  "version": state["harness_version"], "status": harness.get("status"), "memory": "disabled",
                                  "allowedTools": [TOOL_SELECTOR]}, "managedRuntime": printable_runtime}, indent=2))
    print("The managed Runtime generation/version shown above is a readback, not an assumed default.")


def _list_exact_harnesses(control: Any) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    token = None
    while True:
        request = {"maxResults": 100}
        if token:
            request["nextToken"] = token
        page = control.list_harnesses(**request)
        matches.extend(x for x in page.get("harnesses", []) if x.get("harnessName") == HARNESS_NAME)
        token = page.get("nextToken")
        if not token:
            return matches


def resume_setup_harness(args: argparse.Namespace, c: dict[str, Any]) -> None:
    """One explicitly authorized, same-token recovery for an ambiguous create."""
    state = load()
    check_sdk(c)
    identity(c, args.expected_account, args.expected_caller_arn)
    if (state.get("region") != REGION or state.get("account_id") != args.expected_account
            or state.get("harness_name") != HARNESS_NAME or state.get("harness_role") != HARNESS_ROLE
            or not state.get("phase_a_started") or not state.get("harness_create_started")):
        raise Stop("Saved state does not prove this exact started Harness setup; read-only reconciliation only")
    role_arn = f"arn:aws:iam::{args.expected_account}:role/{HARNESS_ROLE}"
    token = state.get("harness_token")
    if state.get("harness_role_arn") != role_arn or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}0", token):
        raise Stop("Saved Harness role ARN or original client token is invalid; no resume")
    expected_trust, expected_policy = role_documents(args.expected_account, app=False)
    if (canonical(state.get("harness_role_trust")) != canonical(expected_trust)
            or canonical(state.get("harness_role_policy")) != canonical(expected_policy)):
        raise Stop("Saved Harness role documents differ from this candidate; no resume")
    verify_role(c["iam"], HARNESS_ROLE, role_arn, expected_trust,
                HARNESS_POLICY, expected_policy)
    request = harness_request(role_arn, token)
    fingerprint = hashlib.sha256(canonical(request).encode()).hexdigest().upper()
    if state.get("harness_request_fingerprint") != fingerprint:
        raise Stop("Saved CreateHarness request fingerprint differs; no replay")

    control = c["bedrock-agentcore-control"]
    matches = _list_exact_harnesses(control)
    if len(matches) > 1:
        raise Stop("Multiple exact-name Harnesses found; do not adopt or create")
    if matches:
        harness_id = matches[0].get("harnessId")
        if state.get("harness_id") and state["harness_id"] != harness_id:
            raise Stop("Listed Harness ID differs from saved ownership state; no adoption")
        harness = control.get_harness(harnessId=harness_id)["harness"]
        _verify_harness(harness, role_arn)
        runtime_id = harness.get("environment", {}).get("agentCoreRuntimeEnvironment", {}).get("agentRuntimeId")
        if runtime_id and not runtime_id.startswith(f"harness_{HARNESS_NAME}-"):
            raise Stop("Owned Harness has an unexpected managed Runtime ID; retain and reconcile")
        if state.get("managed_runtime_id") and runtime_id and state["managed_runtime_id"] != runtime_id:
            raise Stop("Listed Harness managed Runtime differs from saved state; no adoption")
        state["harness_id"] = harness_id
        state["harness_arn"] = harness.get("arn")
        if runtime_id:
            state["managed_runtime_id"] = runtime_id
        state["harness_version"] = harness.get("harnessVersion")
        save(state)
        print("Adopted the exact compatible Harness after read-only ownership checks; no CreateHarness call was made.")
    else:
        if state.get("harness_id"):
            raise Stop("Saved accepted Harness ID is absent from exact-name listing; do not create")
        if state.get("harness_create_resume_started"):
            raise Stop("The one explicit same-token resume call was already started; continue read-only reconciliation")
        state["harness_create_resume_started"] = True
        state["harness_create_resume_token"] = token
        save(state)
        try:
            created = control.create_harness(**request)["harness"]
        except ClientError as exc:
            state["harness_create_resume_error_code"] = exc.response.get("Error", {}).get("Code", "AWSClientError")
            state["harness_create_resume_error_at_epoch"] = time.time()
            save(state)
            raise Stop(f"Resume CreateHarness returned {exc.response.get('Error', {}).get('Code')}; read-only reconcile, do not replay") from None
        if not created.get("harnessId"):
            raise Stop("Resume CreateHarness returned no Harness ID; read-only reconcile, do not replay")
        state["harness_id"] = created["harnessId"]
        state["harness_arn"] = created.get("arn")
        save(state)
    _finish_setup_harness(state, c, role_arn)


def setup_harness(args: argparse.Namespace, c: dict[str, Any]) -> None:
    if args.resume_idempotent:
        resume_setup_harness(args, c)
        return
    preflight(args, c)
    state = {"region": REGION, "account_id": args.expected_account,
             "harness_name": HARNESS_NAME, "harness_role": HARNESS_ROLE,
             "harness_token": _token(), "phase_a_started": True,
             "harness_role_arn": f"arn:aws:iam::{args.expected_account}:role/{HARNESS_ROLE}"}
    state["harness_role_trust"], state["harness_role_policy"] = role_documents(args.expected_account, app=False)
    if STATE_PATH.exists():
        raise Stop("Local state already exists; inspect/reconcile it before setup")
    save(state)
    role_arn = prepare_role(c, args.expected_account, app=False)
    request = harness_request(role_arn, state["harness_token"])
    state["harness_request_fingerprint"] = hashlib.sha256(canonical(request).encode()).hexdigest().upper()
    save(state)
    state["harness_create_started"] = True
    save(state)
    try:
        created = c["bedrock-agentcore-control"].create_harness(**request)["harness"]
    except ClientError as exc:
        raise Stop(f"CreateHarness returned {exc.response.get('Error', {}).get('Code')}; do not retry; reconcile by exact name") from None
    state["harness_id"] = created["harnessId"]
    state["harness_arn"] = created.get("arn")
    save(state)
    _finish_setup_harness(state, c, role_arn)


def _verify_harness(harness: dict[str, Any], role_arn: str) -> None:
    cfg = harness.get("model", {}).get("bedrockModelConfig", {})
    if harness.get("harnessName") != HARNESS_NAME or harness.get("executionRoleArn") != role_arn:
        raise Stop("GetHarness identity/role did not match the exact exercise target")
    account = role_arn.split(":")[4]
    if not str(harness.get("arn", "")).startswith(f"arn:aws:bedrock-agentcore:{REGION}:{account}:harness/"):
        raise Stop("GetHarness ARN is not in the expected Tokyo account")
    if (cfg.get("modelId") != MODEL_ID or cfg.get("apiFormat") != "converse_stream"
            or cfg.get("maxTokens") != 256 or cfg.get("temperature") != 0):
        raise Stop("GetHarness model configuration differs from the exact S02-verified settings")
    if harness.get("systemPrompt") != [{"text": SYSTEM_PROMPT}]:
        raise Stop("GetHarness systemPrompt differs from the exact S02-verified instruction")
    if harness.get("allowedTools") != [TOOL_SELECTOR]:
        raise Stop("GetHarness allowedTools readback did not match the planned value")
    if harness.get("memory") != {"disabled": {}} or canonical(harness.get("tools")) != canonical([TOOL_CONFIG]):
        raise Stop("GetHarness Memory/tool readback differed; do not invoke")
    lifecycle = harness.get("environment", {}).get("agentCoreRuntimeEnvironment", {}).get("lifecycleConfiguration", {})
    if lifecycle != {"idleRuntimeSessionTimeout": 60, "maxLifetime": 600}:
        raise Stop("GetHarness lifecycle readback did not match the bounded 60/600-second values")
    if (harness.get("maxIterations") != 2 or harness.get("maxTokens") != 256
            or harness.get("timeoutSeconds") != 120):
        raise Stop("GetHarness execution bounds differ from the exact S02-verified settings")


def _collect_harness_stream(response: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None]:
    stream = response.get("stream")
    if stream is None:
        raise Stop("InvokeHarness returned no stream; preserve state and reconcile")
    text_parts: list[str] = []
    tools: list[dict[str, Any]] = []
    tool_index = None
    input_parts: list[str] = []
    stopped: set[int] = set()
    stop_reason = None
    for event in stream:
        if not isinstance(event, dict):
            raise Stop("InvokeHarness returned an unknown event; preserve state")
        if any(k.endswith("Exception") or k.endswith("Error") for k in event):
            raise Stop("InvokeHarness stream returned a provider error; inspect before any retry")
        start_block = event.get("contentBlockStart")
        if start_block:
            start = start_block.get("start", {})
            if "toolUse" in start:
                tools.append(start["toolUse"])
                tool_index = start_block.get("contentBlockIndex")
        stop_block = event.get("contentBlockStop")
        if stop_block and isinstance(stop_block.get("contentBlockIndex"), int):
            stopped.add(stop_block["contentBlockIndex"])
        delta_block = event.get("contentBlockDelta")
        if delta_block:
            delta = delta_block.get("delta", {})
            if delta_block.get("contentBlockIndex") == tool_index and "toolUse" in delta:
                value = delta["toolUse"].get("input", "")
                if not isinstance(value, str):
                    raise Stop("Harness tool input was not text; no tool executed")
                input_parts.append(value)
            elif isinstance(delta.get("text"), str):
                text_parts.append(delta["text"])
        if "messageStop" in event:
            stop_reason = event["messageStop"].get("stopReason")
    if len(tools) > 1:
        raise Stop("Harness requested multiple tools; none executed")
    tool = None
    if tools:
        if stop_reason != "tool_use" or tool_index not in stopped:
            raise Stop("Incomplete Harness tool handoff; none executed")
        tool = dict(tools[0])
        try:
            parsed = json.loads("".join(input_parts))
        except json.JSONDecodeError as exc:
            raise Stop("Harness tool input was malformed; none executed") from exc
        tool["input"] = parsed
    elif stop_reason != "end_turn":
        raise Stop(f"Harness did not end normally (stopReason={stop_reason!r})")
    return "".join(text_parts).strip(), str(stop_reason), tool


def _harness_turn(data: Any, harness_arn: str, session_id: str, question: str,
                  state: dict[str, Any], label: str) -> dict[str, Any]:
    state["harness_call_stage"] = label + "_started"
    save(state)
    response = data.invoke_harness(harnessArn=harness_arn, runtimeSessionId=session_id,
                                   messages=[{"role": "user", "content": [{"text": question}]}])
    answer, stop_reason, call = _collect_harness_stream(response)
    tool_result = None
    if call:
        if call.get("name") != TOOL_NAME or call.get("input") != {"record_id": "CASE-042"}:
            raise Stop("Harness requested an unexpected tool or input; no tool was executed")
        if call.get("type") not in (None, "tool_use") or not isinstance(call.get("toolUseId"), str) or not call["toolUseId"]:
            raise Stop("Harness tool handoff ID/type is invalid; no tool was executed")
        tool_result = SYNTHETIC
        state["harness_call_stage"] = label + "_tool_result_started"
        save(state)
        response = data.invoke_harness(harnessArn=harness_arn, runtimeSessionId=session_id,
            messages=[{"role": "user", "content": [{"toolResult": {
                "toolUseId": call["toolUseId"], "content": [{"text": json.dumps(tool_result, ensure_ascii=False)}], "status": "success"}}]}])
        answer, stop_reason, nested = _collect_harness_stream(response)
        if nested:
            raise Stop("Tool result caused another tool request; stop without another tool call")
    if not answer:
        raise Stop("Harness returned no text answer; preserve state and inspect")
    return {"runtimeSessionId": session_id, "toolResult": tool_result, "answer": answer,
            "stopReason": stop_reason, "requestId": response.get("ResponseMetadata", {}).get("RequestId")}


def run_harness(args: argparse.Namespace, c: dict[str, Any]) -> None:
    state = load()
    if state.get("account_id") != args.expected_account or state.get("region") != REGION:
        raise Stop("No matching setup state; do not invoke")
    if state.get("harness_call_stage") or state.get("harness_observations"):
        raise Stop("A Harness call was already started; do not rerun; reconcile the recorded session first")
    identity(c, args.expected_account, args.expected_caller_arn)
    harness = c["bedrock-agentcore-control"].get_harness(harnessId=state["harness_id"])["harness"]
    _verify_harness(harness, state["harness_role_arn"])
    runtime = c["bedrock-agentcore-control"].get_agent_runtime(agentRuntimeId=state["managed_runtime_id"])
    state["managed_runtime_readback"] = {k: runtime.get(k) for k in (
        "agentRuntimeId", "agentRuntimeArn", "agentRuntimeVersion", "platformVersion", "status", "roleArn")}
    save(state)
    session_a, session_b = "s03lesson-a-" + uuid.uuid4().hex, "s03lesson-b-" + uuid.uuid4().hex
    data = c["bedrock-agentcore"]
    config_snapshot = {k: harness.get(k) for k in (
        "model", "systemPrompt", "tools", "allowedTools", "memory", "maxIterations", "maxTokens", "timeoutSeconds")}
    config_fingerprint = hashlib.sha256(canonical(config_snapshot).encode()).hexdigest().upper()
    state["harness_config_fingerprint"] = config_fingerprint
    state["harness_observed_version"] = harness.get("harnessVersion")
    save(state)
    turns = [
        ("A-set", session_a, "この会話の架空メモとして、確認ラベルを DEMO-ALPHA とします。保存したと確認してください。"),
        ("A-same-session-check", session_a, "会話内の架空メモにある確認ラベルは何ですか。分からなければ不明と答えてください。"),
        ("B-new-session-check", session_b, "会話内の架空メモにある確認ラベルは何ですか。分からなければ不明と答えてください。"),
    ]
    results = []
    for label, sid, question in turns:
        latest = c["bedrock-agentcore-control"].get_harness(harnessId=state["harness_id"])["harness"]
        _verify_harness(latest, state["harness_role_arn"])
        if latest.get("harnessVersion") != state.get("harness_observed_version"):
            raise Stop("Harness version changed during comparison; stop before another invoke")
        latest_config = {k: latest.get(k) for k in config_snapshot}
        if hashlib.sha256(canonical(latest_config).encode()).hexdigest().upper() != config_fingerprint:
            raise Stop("Harness configuration changed during session comparison; stop before another invoke")
        result = _harness_turn(data, state["harness_arn"], sid, question, state, label)
        results.append({"step": label, "question": question,
                        "harnessVersion": latest.get("harnessVersion"),
                        "harnessConfigFingerprint": config_fingerprint, **result})
        state["harness_observations"] = results.copy()
        save(state)
        print(json.dumps(results[-1], ensure_ascii=False))
    state["harness_sessions"] = {"A": session_a, "B": session_b}
    state["harness_observations"] = results
    save(state)
    print("Answers are observations only; do not infer Memory or environment persistence from wording alone.")


def package_app() -> None:
    if not APP_SOURCE.is_file():
        raise Stop("runtime_app.py is missing")
    output = APP_SOURCE.with_name("runtime-session-probe.zip")
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        info = zipfile.ZipInfo("runtime_app.py", date_time=(2020, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o100644 << 16
        archive.writestr(info, APP_SOURCE.read_bytes())
    print(f"Created {output.name}: bytes={output.stat().st_size}; sha256={sha(output)}; entries=runtime_app.py")


def verify_candidate_zip() -> Path:
    """Accept only the fixed, reviewed, supplied app artifact for deployment."""
    path = APP_SOURCE.with_name("runtime-session-probe.zip")
    if not path.is_file() or sha(path) != EXPECTED_RUNTIME_ZIP_SHA256:
        raise Stop("Supplied runtime-session-probe.zip is missing or its SHA-256 differs from the reviewed candidate")
    try:
        with zipfile.ZipFile(path) as archive:
            if archive.namelist() != ["runtime_app.py"] or archive.read("runtime_app.py") != APP_SOURCE.read_bytes():
                raise Stop("Supplied ZIP must contain only the reviewed runtime_app.py")
    except (OSError, zipfile.BadZipFile, KeyError):
        raise Stop("Supplied runtime-session-probe.zip is unreadable or invalid") from None
    return path


def _create_bucket(c: dict[str, Any], bucket: str, account: str, state: dict[str, Any]) -> None:
    try:
        c["s3"].create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": REGION})
    except ClientError as exc:
        raise Stop(f"CreateBucket returned {exc.response.get('Error', {}).get('Code')}; do not retry; reconcile") from None
    # Persist the positive CreateBucket receipt before any dependent writes so
    # cleanup can safely identify an untagged bucket after a later write fails.
    state["bucket_created"] = True
    save(state)
    c["s3"].put_bucket_tagging(Bucket=bucket, ExpectedBucketOwner=account, Tagging={"TagSet": [
        {"Key": "Exercise", "Value": "UdemySZeroThreeRuntimeLesson"}, {"Key": "Purpose", "Value": "Private S03 candidate artifact"}]})
    c["s3"].put_public_access_block(Bucket=bucket, ExpectedBucketOwner=account, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    c["s3"].put_bucket_encryption(Bucket=bucket, ExpectedBucketOwner=account, ServerSideEncryptionConfiguration={
        "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})


def runtime_request(bucket: str, role_arn: str, token: str) -> dict[str, Any]:
    return {
        "agentRuntimeName": APP_RUNTIME, "roleArn": role_arn, "platformVersion": "V2",
        "networkConfiguration": {"networkMode": "PUBLIC"},
        "protocolConfiguration": {"serverProtocol": "HTTP", "port": 8080, "path": "/invocations"},
        "agentRuntimeArtifact": {"codeConfiguration": {
            "code": {"s3": {"bucket": bucket, "prefix": OBJECT_KEY}},
            "entryPoint": ["runtime_app.py"], "runtime": "PYTHON_3_13"}},
        "filesystemConfigurations": [{"sessionStorage": {"mountPath": "/mnt/s03-session-state"}}],
        "lifecycleConfiguration": {"idleRuntimeSessionTimeout": 60, "maxLifetime": 600},
        "clientToken": token, "tags": {"Purpose": "S03RuntimeLesson"},
    }


def _verify_runtime_config(control: Any, runtime: dict[str, Any], role_arn: str, bucket: str) -> None:
    if runtime.get("agentRuntimeName") != APP_RUNTIME or runtime.get("roleArn") != role_arn:
        raise Stop("Runtime name or dedicated role ARN differs from the exact candidate")
    account = role_arn.split(":")[4]
    if not str(runtime.get("agentRuntimeArn", "")).startswith(
            f"arn:aws:bedrock-agentcore:{REGION}:{account}:runtime/"):
        raise Stop("Runtime ARN is outside the expected account and Tokyo Region")
    if runtime.get("platformVersion") != "V2":
        raise Stop("Runtime is not the requested V2 platform")
    artifact = runtime.get("agentRuntimeArtifact", {}).get("codeConfiguration", {})
    code = artifact.get("code", {}).get("s3", {})
    if (code.get("bucket") != bucket or code.get("prefix") != OBJECT_KEY
            or artifact.get("entryPoint") != ["runtime_app.py"] or artifact.get("runtime") != "PYTHON_3_13"):
        raise Stop("Runtime code artifact differs from the exact pinned ZIP configuration")
    if runtime.get("networkConfiguration", {}).get("networkMode") != "PUBLIC":
        raise Stop("Runtime network mode differs from the approved candidate")
    protocol = runtime.get("protocolConfiguration", {})
    if (protocol.get("serverProtocol") != "HTTP" or protocol.get("port") != 8080
            or protocol.get("path") != "/invocations"):
        raise Stop("Runtime protocol, port, or invocation path differs from the approved candidate")
    if canonical(runtime.get("filesystemConfigurations")) != canonical(
            [{"sessionStorage": {"mountPath": "/mnt/s03-session-state"}}]):
        raise Stop("Runtime filesystem differs from the exact session-storage mount")
    if canonical(runtime.get("lifecycleConfiguration")) != canonical(
            {"idleRuntimeSessionTimeout": 60, "maxLifetime": 600}):
        raise Stop("Runtime lifecycle differs from the bounded 60/600-second settings")
    tags = control.list_tags_for_resource(resourceArn=runtime.get("agentRuntimeArn", "")).get("tags", {})
    if tags != {"Purpose": "S03RuntimeLesson"}:
        raise Stop("Runtime tags do not match the exact S03 candidate")


def _finish_runtime_deployment(state: dict[str, Any], c: dict[str, Any], role_arn: str) -> None:
    control = c["bedrock-agentcore-control"]
    deadline = time.monotonic() + MAX_WAIT
    while True:
        current = control.get_agent_runtime(agentRuntimeId=state["runtime_id"])
        if current.get("status") == "READY":
            break
        if current.get("status") in {"CREATE_FAILED", "DELETE_FAILED"}:
            raise Stop(f"Runtime entered {current.get('status')}; preserve resources and inspect failureReason")
        if time.monotonic() >= deadline:
            raise Stop("Runtime did not reach READY within 15 minutes; preserve state and reconcile read-only")
        time.sleep(10)
    _verify_runtime_config(control, current, role_arn, state["bucket"])
    fields = {k: current.get(k) for k in ("agentRuntimeId", "agentRuntimeVersion", "agentRuntimeArn", "status",
                                         "platformVersion", "roleArn", "filesystemConfigurations", "lifecycleConfiguration")}
    state["runtime_arn"] = current.get("agentRuntimeArn")
    state["runtime_version"] = current.get("agentRuntimeVersion")
    state["runtime_readback"] = fields
    save(state)
    printable_fields = dict(fields)
    for key in ("agentRuntimeArn", "roleArn"):
        if printable_fields.get(key):
            printable_fields[key] = "verified (redacted)"
    print(json.dumps({"zip_sha256": state["zip_sha256"], "bucket": "verified (name redacted)", "object_key": OBJECT_KEY,
                      "runtime": printable_fields}, indent=2))


def _list_exact_runtimes(control: Any) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    token = None
    while True:
        request = {"maxResults": 100}
        if token:
            request["nextToken"] = token
        page = control.list_agent_runtimes(**request)
        matches.extend(x for x in page.get("agentRuntimes", []) if x.get("agentRuntimeName") == APP_RUNTIME)
        token = page.get("nextToken")
        if not token:
            return matches


def _verify_deploy_inputs(state: dict[str, Any], c: dict[str, Any], args: argparse.Namespace) -> tuple[Path, str, str]:
    if (state.get("runtime_started") is not True or state.get("region") != REGION
            or state.get("account_id") != args.expected_account or state.get("runtime_name") != APP_RUNTIME
            or state.get("app_role") != APP_ROLE or state.get("bucket") != bucket_name(args.expected_account)
            or state.get("object_key") != OBJECT_KEY or state.get("bucket_create_started") is not True
            or state.get("bucket_created") is not True or state.get("object_upload_started") is not True
            or state.get("object_uploaded") is not True):
        raise Stop("Saved state does not prove this exact started Runtime deployment and uploaded artifact")
    zip_path = verify_candidate_zip()
    zip_hash = sha(zip_path)
    if state.get("zip_sha256") != zip_hash or state.get("zip_size") != zip_path.stat().st_size:
        raise Stop("Pinned local ZIP differs from the saved deployment artifact")
    role_arn = f"arn:aws:iam::{args.expected_account}:role/{APP_ROLE}"
    if (state.get("app_role_arn") != role_arn or not isinstance(state.get("runtime_token"), str)
            or not re.fullmatch(r"[0-9a-f]{32}0", state["runtime_token"])):
        raise Stop("Saved role ARN or original Runtime token is missing")
    expected_trust, expected_policy = role_documents(args.expected_account, app=True)
    if (canonical(state.get("app_role_trust")) != canonical(expected_trust)
            or canonical(state.get("app_role_policy")) != canonical(expected_policy)):
        raise Stop("Saved Runtime role documents differ from this candidate")
    verify_role(c["iam"], APP_ROLE, role_arn, expected_trust, APP_POLICY, expected_policy)

    bucket = state["bucket"]
    try:
        c["s3"].head_bucket(Bucket=bucket, ExpectedBucketOwner=args.expected_account)
    except ClientError as exc:
        raise Stop(f"Cannot verify exact account-owned artifact bucket: {exc.response.get('Error', {}).get('Code')}") from None
    location = c["s3"].get_bucket_location(Bucket=bucket, ExpectedBucketOwner=args.expected_account).get("LocationConstraint")
    if location != REGION:
        raise Stop("Artifact bucket is not in the exact Tokyo Region")
    try:
        tags = c["s3"].get_bucket_tagging(Bucket=bucket, ExpectedBucketOwner=args.expected_account).get("TagSet", [])
    except ClientError as exc:
        raise Stop(f"Cannot verify artifact bucket ownership tags: {exc.response.get('Error', {}).get('Code')}") from None
    if {tag["Key"]: tag["Value"] for tag in tags} != {
            "Exercise": "UdemySZeroThreeRuntimeLesson", "Purpose": "Private S03 candidate artifact"}:
        raise Stop("Artifact bucket tags differ from the exact S03 candidate")
    listing = c["s3"].list_objects_v2(Bucket=bucket, ExpectedBucketOwner=args.expected_account, MaxKeys=10)
    keys = [item.get("Key") for item in listing.get("Contents", [])]
    if listing.get("IsTruncated") or keys != [OBJECT_KEY]:
        raise Stop("Artifact bucket must contain exactly the one owned ZIP object")
    head = c["s3"].head_object(Bucket=bucket, Key=OBJECT_KEY, ExpectedBucketOwner=args.expected_account)
    if (head.get("ContentLength") != state["zip_size"]
            or head.get("Metadata", {}).get("candidate-sha256") != zip_hash.lower()):
        raise Stop("Saved S3 object length or candidate SHA metadata does not match")
    obj = c["s3"].get_object(Bucket=bucket, Key=OBJECT_KEY, ExpectedBucketOwner=args.expected_account)
    if hashlib.sha256(obj["Body"].read()).hexdigest().upper() != zip_hash:
        raise Stop("S3 object bytes differ from the pinned local ZIP")
    return zip_path, role_arn, bucket


def resume_deploy_runtime(args: argparse.Namespace, c: dict[str, Any]) -> None:
    """One explicit same-token recovery for an ambiguous direct-Runtime create."""
    state = load()
    check_sdk(c)
    identity(c, args.expected_account, args.expected_caller_arn)
    zip_path, role_arn, bucket = _verify_deploy_inputs(state, c, args)
    token = state["runtime_token"]
    request = runtime_request(bucket, role_arn, token)
    if canonical(state.get("runtime_request")) != canonical(request):
        raise Stop("Saved CreateAgentRuntime request differs from the reconstructed exact candidate")

    control = c["bedrock-agentcore-control"]
    matches = _list_exact_runtimes(control)
    if len(matches) > 1:
        raise Stop("Multiple exact-name Runtimes found; do not adopt or create")
    if matches:
        runtime_id = matches[0].get("agentRuntimeId")
        if state.get("runtime_id") and state["runtime_id"] != runtime_id:
            raise Stop("Listed Runtime ID differs from saved ownership state; no adoption")
        runtime = control.get_agent_runtime(agentRuntimeId=runtime_id)
        _verify_runtime_config(control, runtime, role_arn, bucket)
        state["runtime_id"] = runtime_id
        state["runtime_arn"] = runtime.get("agentRuntimeArn")
        state["runtime_version"] = runtime.get("agentRuntimeVersion")
        save(state)
        print("Adopted the exact compatible Runtime after read-only ownership checks; no CreateAgentRuntime call was made.")
    else:
        if state.get("runtime_id"):
            raise Stop("Saved accepted Runtime ID is absent from exact-name listing; do not create")
        if state.get("runtime_create_resume_started"):
            raise Stop("The one explicit same-token Runtime resume call was already started; continue read-only reconciliation")
        state["runtime_create_resume_started"] = True
        state["runtime_create_resume_token"] = token
        save(state)
        try:
            created = control.create_agent_runtime(**request)
        except ClientError as exc:
            state["runtime_create_resume_error_code"] = exc.response.get("Error", {}).get("Code", "AWSClientError")
            state["runtime_create_resume_error_at_epoch"] = time.time()
            save(state)
            raise Stop(f"Resume CreateAgentRuntime returned {exc.response.get('Error', {}).get('Code')}; read-only reconcile, do not replay") from None
        if not created.get("agentRuntimeId"):
            raise Stop("Resume CreateAgentRuntime returned no Runtime ID; read-only reconcile, do not replay")
        state["runtime_id"] = created["agentRuntimeId"]
        state["runtime_arn"] = created.get("agentRuntimeArn")
        state["runtime_version"] = created.get("agentRuntimeVersion")
        save(state)
    _finish_runtime_deployment(state, c, role_arn)


def deploy_runtime(args: argparse.Namespace, c: dict[str, Any]) -> None:
    if args.resume_idempotent:
        resume_deploy_runtime(args, c)
        return
    state = load()
    if state.get("runtime_started"):
        raise Stop("Runtime deployment was already started; inspect read-only state before any continuation")
    check_sdk(c)
    identity(c, args.expected_account, args.expected_caller_arn)
    ensure_runtime_targets_absent(c, args.expected_account)
    zip_path = verify_candidate_zip()
    bucket = bucket_name(args.expected_account)
    state.update({"region": REGION, "account_id": args.expected_account, "runtime_name": APP_RUNTIME,
                  "app_role": APP_ROLE, "bucket": bucket, "object_key": OBJECT_KEY,
                  "zip_sha256": sha(zip_path), "zip_size": zip_path.stat().st_size,
                  "runtime_token": _token(), "runtime_started": True})
    save(state)
    state["bucket_create_started"] = True
    save(state)
    _create_bucket(c, bucket, args.expected_account, state)
    state["object_upload_started"] = True
    save(state)
    try:
        c["s3"].put_object(Bucket=bucket, Key=OBJECT_KEY, Body=zip_path.read_bytes(),
                           ContentType="application/zip", ExpectedBucketOwner=args.expected_account,
                           Metadata={"candidate-sha256": state["zip_sha256"].lower()})
    except ClientError as exc:
        raise Stop(f"PutObject returned {exc.response.get('Error', {}).get('Code')}; preserve state and reconcile") from None
    state["object_uploaded"] = True
    save(state)
    head = c["s3"].head_object(Bucket=bucket, Key=OBJECT_KEY, ExpectedBucketOwner=args.expected_account)
    if (head.get("ContentLength") != state["zip_size"]
            or head.get("Metadata", {}).get("candidate-sha256") != state["zip_sha256"].lower()):
        raise Stop("S3 object size/hash metadata readback does not match the exact local ZIP")
    try:
        obj = c["s3"].get_object(Bucket=bucket, Key=OBJECT_KEY, ExpectedBucketOwner=args.expected_account)
        downloaded = obj["Body"].read()
    except ClientError as exc:
        raise Stop(f"GetObject failed with {exc.response.get('Error', {}).get('Code')}; CreateAgentRuntime needs caller GetObject on this exact ZIP") from None
    if hashlib.sha256(downloaded).hexdigest().upper() != state["zip_sha256"]:
        raise Stop("Downloaded S3 ZIP does not match the fixed local candidate; do not deploy")
    role_arn = f"arn:aws:iam::{args.expected_account}:role/{APP_ROLE}"
    state["app_role_arn"] = role_arn
    state["app_role_trust"], state["app_role_policy"] = role_documents(args.expected_account, app=True)
    save(state)
    role_arn = prepare_role(c, args.expected_account, app=True)
    request = runtime_request(bucket, role_arn, state["runtime_token"])
    state["runtime_request"] = request
    save(state)
    state["runtime_create_started"] = True
    save(state)
    try:
        created = c["bedrock-agentcore-control"].create_agent_runtime(**request)
    except ClientError as exc:
        state["runtime_create_error_code"] = exc.response.get("Error", {}).get("Code", "AWSClientError")
        state["runtime_create_error_at_epoch"] = time.time()
        save(state)
        raise Stop(f"CreateAgentRuntime returned {exc.response.get('Error', {}).get('Code')}; do not retry; reconcile") from None
    state["runtime_id"] = created["agentRuntimeId"]
    state["runtime_arn"] = created["agentRuntimeArn"]
    state["runtime_version"] = created.get("agentRuntimeVersion")
    save(state)
    _finish_runtime_deployment(state, c, role_arn)


def invoke_app(c: dict[str, Any], state: dict[str, Any], action: str, session_id: str) -> dict[str, Any]:
    payload = json.dumps({"action": action}).encode("utf-8")
    response = c["bedrock-agentcore"].invoke_agent_runtime(
        agentRuntimeArn=state["runtime_arn"], runtimeSessionId=session_id,
        contentType="application/json", accept="application/json", payload=payload)
    actual_sid = response.get("runtimeSessionId")
    if actual_sid != session_id:
        raise Stop("InvokeAgentRuntime did not return the exact requested session ID; preserve state")
    body = response.get("response")
    raw = body.read() if hasattr(body, "read") else body
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        result = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise Stop("Runtime response was not valid JSON; preserve state and inspect without retry") from exc
    return {"requestedSessionId": session_id, "responseSessionId": actual_sid,
            "httpStatus": response.get("ResponseMetadata", {}).get("HTTPStatusCode"), "body": result}


def runtime_log_groups(logs: Any, runtime_id: str) -> list[str]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", runtime_id):
        raise Stop("Runtime ID has an unexpected form; no log cleanup")
    prefix = f"/aws/bedrock-agentcore/runtimes/{runtime_id}-"
    names: list[str] = []
    token = None
    while True:
        req = {"logGroupNamePrefix": prefix, "limit": 50}
        if token:
            req["nextToken"] = token
        page = logs.describe_log_groups(**req)
        names.extend(x["logGroupName"] for x in page.get("logGroups", [])
                     if isinstance(x.get("logGroupName"), str) and x["logGroupName"].startswith(prefix))
        token = page.get("nextToken")
        if not token:
            return names


def delete_runtime_logs(c: dict[str, Any], runtime_id: str) -> None:
    names = runtime_log_groups(c["logs"], runtime_id)
    for name in names:
        # The immutable service-generated Runtime ID is unique to this newly
        # created exact target; no prefix-only account-wide deletion is used.
        c["logs"].delete_log_group(logGroupName=name)
    remain = runtime_log_groups(c["logs"], runtime_id)
    if remain:
        raise Stop("Runtime-specific log groups remain after delete; read-only reconcile")


def run_storage(args: argparse.Namespace, c: dict[str, Any]) -> None:
    state = load()
    identity(c, args.expected_account, args.expected_caller_arn)
    if state.get("account_id") != args.expected_account or not state.get("runtime_id"):
        raise Stop("No matching deployed Runtime state")
    current = c["bedrock-agentcore-control"].get_agent_runtime(agentRuntimeId=state["runtime_id"])
    if current.get("status") != "READY" or current.get("platformVersion") != "V2":
        raise Stop("Runtime is not READY on V2; no invocation")
    fs = current.get("filesystemConfigurations", [])
    if canonical(fs) != canonical([{"sessionStorage": {"mountPath": "/mnt/s03-session-state"}}]):
        raise Stop("GetAgentRuntime did not read back the exact sessionStorage mount; do not invoke")
    if state.get("storage_session_id") or state.get("storage_stage"):
        raise Stop("A storage session was already started; do not repeat its calls")
    sid = "s03-storage-" + uuid.uuid4().hex
    state["storage_session_id"] = sid
    state["storage_stage"] = "write_started"
    save(state)
    first = invoke_app(c, state, "write", sid)
    expected_mark = {"state": "present", "exercise": "s03", "marker": "fixed-synthetic-value-v1"}
    if first.get("httpStatus") != 200 or first.get("body", {}).get("ephemeral") != expected_mark or first.get("body", {}).get("session_storage") != expected_mark:
        state["storage_initial_observations"] = [first]
        save(state)
        raise Stop("Baseline did not confirm both fixed markers; preserve state and stop before idle wait")
    print(json.dumps({"step": "write", **first}, ensure_ascii=False))
    state["storage_stage"] = "same_session_read_started"
    state["storage_initial_observations"] = [first]
    save(state)
    second = invoke_app(c, state, "read", sid)
    print(json.dumps({"step": "same-session-immediate-read", **second}, ensure_ascii=False))
    state["storage_initial_observations"] = [first, second]
    state["storage_stage"] = "waiting_for_idle"
    state["idle_wait_seconds"] = 90
    state["idle_started_at_epoch"] = time.time()
    save(state)
    print("Wait at least 90 seconds without invoking this Runtime; the configured idle timeout is 60 seconds, followed by provider termination that can take up to 15 more seconds.")


def read_after_idle(args: argparse.Namespace, c: dict[str, Any]) -> None:
    state = load()
    identity(c, args.expected_account, args.expected_caller_arn)
    if state.get("account_id") != args.expected_account or not state.get("storage_session_id"):
        raise Stop("No recorded storage session to resume")
    if state.get("storage_after_idle") or state.get("storage_stage") != "waiting_for_idle":
        raise Stop("After-idle read is already started or initial sequence is incomplete; do not repeat")
    started = state.get("idle_started_at_epoch")
    if not isinstance(started, (int, float)) or time.time() - started < 90:
        remaining = max(0, int(90 - (time.time() - started))) if isinstance(started, (int, float)) else 90
        raise Stop(f"Wait {remaining} more seconds without invoking this Runtime before the after-idle read")
    elapsed = round(time.time() - started, 1)
    state["storage_stage"] = "after_idle_read_started"
    state["after_idle_read_started_at_epoch"] = time.time()
    save(state)
    result = invoke_app(c, state, "read", state["storage_session_id"])
    print(json.dumps({"step": "same-session-after-idle", "idleElapsedSeconds": elapsed, **result}, ensure_ascii=False))
    result["idleElapsedSeconds"] = elapsed
    state["storage_after_idle"] = result
    save(state)
    print("This response is an observation; verify Runtime/CloudWatch session lifecycle evidence independently.")


def _wait_absent(getter: Any, key: str, label: str) -> None:
    deadline = time.monotonic() + MAX_WAIT
    while True:
        try:
            getter(**{key: label})
        except ClientError as exc:
            if _not_found(exc):
                return
            raise Stop(f"Readback after deletion returned {exc.response.get('Error', {}).get('Code')}") from None
        if time.monotonic() >= deadline:
            raise Stop(f"{label} remains after 15 minutes; do not repeat delete")
        time.sleep(10)


def cleanup_harness(args: argparse.Namespace, c: dict[str, Any]) -> None:
    state = load()
    identity(c, args.expected_account, args.expected_caller_arn)
    if state.get("account_id") != args.expected_account:
        raise Stop("Harness state does not match expected account")
    control = c["bedrock-agentcore-control"]
    if state.get("harness_create_started") and not state.get("harness_id"):
        matches = []
        token = None
        while True:
            req = {"maxResults": 100}
            if token:
                req["nextToken"] = token
            page = control.list_harnesses(**req)
            matches.extend(x for x in page.get("harnesses", []) if x.get("harnessName") == HARNESS_NAME)
            token = page.get("nextToken")
            if not token:
                break
        if len(matches) > 1:
            raise Stop("Multiple exact-name Harnesses found; no cleanup")
        if matches:
            candidate = control.get_harness(harnessId=matches[0]["harnessId"])["harness"]
            if candidate.get("executionRoleArn") != state.get("harness_role_arn"):
                raise Stop("Exact-name Harness does not use the recorded dedicated role; no cleanup")
            state["harness_id"] = candidate["harnessId"]
            state["harness_arn"] = candidate.get("arn")
            state["managed_runtime_id"] = candidate.get("environment", {}).get("agentCoreRuntimeEnvironment", {}).get("agentRuntimeId")
            save(state)
        else:
            state["harness_absence_confirmed"] = True
            save(state)
    if state.get("harness_id"):
        if state.get("harness_delete_started"):
            try:
                control.get_harness(harnessId=state["harness_id"])
            except ClientError as exc:
                if not _not_found(exc):
                    raise Stop("Prior Harness deletion remains uncertain; read-only reconcile") from None
            else:
                raise Stop("Prior Harness deletion is still pending; do not repeat delete")
        else:
            harness = control.get_harness(harnessId=state["harness_id"])["harness"]
            if harness.get("harnessName") != HARNESS_NAME or harness.get("executionRoleArn") != state.get("harness_role_arn"):
                raise Stop("Harness ownership readback failed; no delete")
            managed_runtime_id = (harness.get("environment", {})
                                  .get("agentCoreRuntimeEnvironment", {}).get("agentRuntimeId"))
            if not managed_runtime_id:
                raise Stop("Accepted Harness has no readable managed Runtime ID; retain Harness and role")
            if (state.get("managed_runtime_id")
                    and state["managed_runtime_id"] != managed_runtime_id):
                raise Stop("Harness managed Runtime ID differs from saved ownership state; no delete")
            state["managed_runtime_id"] = managed_runtime_id
            save(state)
            state["harness_delete_started"] = True
            state["harness_delete_token"] = _token()
            save(state)
            control.delete_harness(harnessId=state["harness_id"], clientToken=state["harness_delete_token"], deleteManagedMemory=True)
            _wait_absent(control.get_harness, "harnessId", state["harness_id"])
        if state.get("managed_runtime_id"):
            _wait_absent(control.get_agent_runtime, "agentRuntimeId", state["managed_runtime_id"])
            delete_runtime_logs(c, state["managed_runtime_id"])
        else:
            raise Stop("Accepted Harness has no saved managed Runtime ID; preserve role and logs for reconciliation")
    role = state.get("harness_role")
    if role != HARNESS_ROLE or not state.get("harness_role_arn") or not state.get("harness_role_trust") or not state.get("harness_role_policy"):
        raise Stop("No exact task-role ownership evidence; retain IAM role")
    try:
        c["iam"].get_role(RoleName=HARNESS_ROLE)
    except ClientError as exc:
        if not _not_found(exc):
            raise Stop("Could not read Harness role before cleanup") from None
    else:
        verify_role(c["iam"], HARNESS_ROLE, state["harness_role_arn"], state["harness_role_trust"],
                    HARNESS_POLICY, state["harness_role_policy"], allow_missing=True)
        c["iam"].delete_role_policy(RoleName=HARNESS_ROLE, PolicyName=HARNESS_POLICY)
        c["iam"].delete_role(RoleName=HARNESS_ROLE)
        try:
            c["iam"].get_role(RoleName=HARNESS_ROLE)
        except ClientError as exc:
            if not _not_found(exc):
                raise Stop("Could not verify Harness role absence") from None
        else:
            raise Stop("Harness role remains after delete")
    print("Harness, its managed Runtime, exact Runtime-specific logs, and owned execution role are absent.")


def cleanup_runtime(args: argparse.Namespace, c: dict[str, Any]) -> None:
    state = load()
    identity(c, args.expected_account, args.expected_caller_arn)
    if state.get("account_id") != args.expected_account or not state.get("runtime_started"):
        raise Stop("No matching direct-Runtime operation state; no cleanup")
    control = c["bedrock-agentcore-control"]
    if not state.get("runtime_id"):
        matches = []
        token = None
        while True:
            req = {"maxResults": 100}
            if token:
                req["nextToken"] = token
            page = control.list_agent_runtimes(**req)
            matches.extend(x for x in page.get("agentRuntimes", []) if x.get("agentRuntimeName") == APP_RUNTIME)
            token = page.get("nextToken")
            if not token:
                break
        if len(matches) > 1:
            raise Stop("Multiple exact-name direct Runtimes found; no cleanup")
        if matches:
            found = control.get_agent_runtime(agentRuntimeId=matches[0]["agentRuntimeId"])
            if found.get("roleArn") != state.get("app_role_arn"):
                raise Stop("Found Runtime does not use the recorded dedicated role; no cleanup")
            state["runtime_id"] = found["agentRuntimeId"]
            state["runtime_arn"] = found.get("agentRuntimeArn")
            state["runtime_version"] = found.get("agentRuntimeVersion")
            save(state)
        else:
            state["runtime_absence_confirmed"] = True
            save(state)
    if not state.get("runtime_id"):
        current = None
    elif state.get("runtime_delete_started"):
        try:
            current = c["bedrock-agentcore-control"].get_agent_runtime(agentRuntimeId=state["runtime_id"])
        except ClientError as exc:
            if not _not_found(exc):
                raise Stop("Prior Runtime deletion is uncertain; read-only reconcile") from None
            current = None
        if current is not None:
            raise Stop("Prior Runtime deletion is still pending; do not repeat delete")
    else:
        current = c["bedrock-agentcore-control"].get_agent_runtime(agentRuntimeId=state["runtime_id"])
        if current.get("agentRuntimeName") != APP_RUNTIME or current.get("roleArn") != state.get("app_role_arn"):
            raise Stop("Runtime name/role ownership check failed; no cleanup")
    if state.get("runtime_delete_started") and not state.get("markers_cleared"):
        raise Stop("Script-initiated Runtime deletion has no saved marker-clear proof; preserve dependencies and reconcile")
    if not state.get("markers_cleared"):
        if state.get("storage_session_id"):
            if current is None:
                raise Stop("Runtime is absent but saved storage session lacks marker-clear proof; preserve bucket, role, and evidence for provider reconciliation")
        elif state.get("storage_stage"):
            raise Stop("Storage call state exists without a session ID; retain resources and reconcile")
        else:
            # The saved state proves this exercise never started a storage call,
            # so no marker path could have been written by this run.
            state["markers_cleared"] = True
            state["marker_cleanup_observation"] = "No storage invocation was started; no marker path was written by this exercise"
            save(state)
    if current is not None and not state.get("markers_cleared"):
        if state.get("storage_session_id"):
            if state.get("marker_clear_started"):
                result = invoke_app(c, state, "read", state["storage_session_id"])
                if result.get("httpStatus") != 200 or result.get("body", {}).get("ephemeral") is not None or result.get("body", {}).get("session_storage") is not None:
                    raise Stop("Prior marker-clear outcome is unresolved; markers still exist or readback failed")
            else:
                state["marker_clear_started"] = True
                save(state)
                result = invoke_app(c, state, "clear", state["storage_session_id"])
            if result.get("httpStatus") != 200 or result.get("body", {}).get("ephemeral") is not None or result.get("body", {}).get("session_storage") is not None:
                raise Stop("Fixed-path marker removal could not be verified; retain Runtime and bucket")
        elif state.get("storage_stage"):
            raise Stop("Storage call state exists without a session ID; retain Runtime and reconcile")
        state["markers_cleared"] = True
        state["marker_cleanup_observation"] = result if state.get("storage_session_id") else "No storage invocation was started; no marker path was written by this exercise"
        save(state)
    if current is not None:
        token = _token()
        state["runtime_delete_started"] = True
        state["runtime_delete_token"] = token
        save(state)
        try:
            c["bedrock-agentcore-control"].delete_agent_runtime(agentRuntimeId=state["runtime_id"], clientToken=token)
        except ClientError as exc:
            raise Stop(f"DeleteAgentRuntime returned {exc.response.get('Error', {}).get('Code')}; reconcile; do not retry") from None
        _wait_absent(c["bedrock-agentcore-control"].get_agent_runtime, "agentRuntimeId", state["runtime_id"])
    if state.get("runtime_id"):
        delete_runtime_logs(c, state["runtime_id"])
    bucket = state.get("bucket")
    if bucket != bucket_name(args.expected_account) or state.get("object_key") != OBJECT_KEY:
        raise Stop("Bucket/object ownership check failed after Runtime deletion")
    if not state.get("bucket_create_started"):
        raise Stop("No saved confirmation that this run started creating the exact bucket; retain it for review")
    try:
        c["s3"].head_bucket(Bucket=bucket, ExpectedBucketOwner=args.expected_account)
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if not _not_found(exc) and status != 404:
            raise Stop("Cannot verify the exact expected-account bucket before cleanup") from None
        bucket_present = False
    else:
        bucket_present = True
    if bucket_present:
        location = c["s3"].get_bucket_location(Bucket=bucket, ExpectedBucketOwner=args.expected_account).get("LocationConstraint")
        if location != REGION:
            raise Stop("Account-derived bucket is in an unexpected Region; no cleanup")
        try:
            tags = c["s3"].get_bucket_tagging(Bucket=bucket, ExpectedBucketOwner=args.expected_account).get("TagSet", [])
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "NoSuchTagSet":
                tags = []
            else:
                raise Stop("Could not read bucket ownership tags; no cleanup") from None
        tagged_for_exercise = {t["Key"]: t["Value"] for t in tags}.get("Exercise") == "UdemySZeroThreeRuntimeLesson"
        if not tagged_for_exercise and not state.get("bucket_created"):
            raise Stop("Untagged bucket has no saved successful CreateBucket receipt; no cleanup")
    try:
        head = c["s3"].head_object(Bucket=bucket, Key=OBJECT_KEY, ExpectedBucketOwner=args.expected_account)
    except ClientError as exc:
        if not _not_found(exc):
            raise Stop("Object absence could not be confirmed") from None
    else:
        if (head.get("ContentLength") != state.get("zip_size")
                or head.get("Metadata", {}).get("candidate-sha256") != str(state.get("zip_sha256", "")).lower()):
            raise Stop("Object ownership hash/length readback differs; no deletion")
        if state.get("object_delete_started"):
            raise Stop("Prior object deletion outcome is unknown; inspect exact object before retry")
        state["object_delete_started"] = True
        save(state)
        c["s3"].delete_object(Bucket=bucket, Key=OBJECT_KEY, ExpectedBucketOwner=args.expected_account)
        try:
            c["s3"].head_object(Bucket=bucket, Key=OBJECT_KEY, ExpectedBucketOwner=args.expected_account)
        except ClientError as exc:
            if not _not_found(exc):
                raise Stop("Object absence could not be confirmed") from None
        else:
            raise Stop("Runtime ZIP object remains")
    if bucket_present:
        listed = c["s3"].list_objects_v2(Bucket=bucket, ExpectedBucketOwner=args.expected_account, MaxKeys=10)
        keys = [item.get("Key") for item in listed.get("Contents", [])]
        if keys:
            raise Stop("Artifact bucket contains additional objects; do not delete the bucket")
    try:
        c["s3"].head_bucket(Bucket=bucket, ExpectedBucketOwner=args.expected_account)
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if not _not_found(exc) and status != 404:
            raise Stop("Bucket absence could not be confirmed") from None
    else:
        if state.get("bucket_delete_started"):
            raise Stop("Prior bucket deletion outcome is unknown; inspect before retry")
        state["bucket_delete_started"] = True
        save(state)
        c["s3"].delete_bucket(Bucket=bucket, ExpectedBucketOwner=args.expected_account)
        try:
            c["s3"].head_bucket(Bucket=bucket, ExpectedBucketOwner=args.expected_account)
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if not _not_found(exc) and status != 404:
                raise Stop("Bucket absence could not be confirmed") from None
        else:
            raise Stop("Artifact bucket remains")
    try:
        c["iam"].get_role(RoleName=APP_ROLE)
    except ClientError as exc:
        if not _not_found(exc):
            raise Stop("Could not verify Runtime role state") from None
    else:
        if not state.get("app_role_trust") or not state.get("app_role_policy") or not state.get("app_role_arn"):
            raise Stop("Role exists but no exact app-role ownership documents were saved; retain role")
        verify_role(c["iam"], APP_ROLE, state["app_role_arn"], state["app_role_trust"],
                    APP_POLICY, state["app_role_policy"], allow_missing=True)
        c["iam"].delete_role_policy(RoleName=APP_ROLE, PolicyName=APP_POLICY)
        c["iam"].delete_role(RoleName=APP_ROLE)
        try:
            c["iam"].get_role(RoleName=APP_ROLE)
        except ClientError as exc:
            if not _not_found(exc):
                raise Stop("Could not verify Runtime role absence") from None
        else:
            raise Stop("Runtime execution role remains")
    print("Owned Runtime, marker files, Runtime-specific logs, ZIP object, bucket, and execution role are absent.")
    print("Managed session storage can persist for up to 14 idle days after Runtime deletion; deletion is asynchronous provider cleanup.")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    package = sub.add_parser("package", help="Build the deterministic local one-file ZIP; no AWS calls")
    for name in ("preflight", "setup-harness", "run-harness", "deploy-runtime", "run-storage", "read-after-idle", "cleanup-harness", "cleanup-runtime"):
        child = sub.add_parser(name)
        child.add_argument("--expected-account", required=True)
        child.add_argument("--expected-caller-arn", required=True)
        if name in {"setup-harness", "deploy-runtime"}:
            child.add_argument("--resume-idempotent", action="store_true",
                               help="One explicit same-token recovery after read-only ownership checks")
    return p


def main() -> int:
    args = parser().parse_args()
    try:
        if args.command == "package":
            package_app()
            return 0
        c = clients()
        if args.command == "preflight": preflight(args, c)
        elif args.command == "setup-harness": setup_harness(args, c)
        elif args.command == "run-harness": run_harness(args, c)
        elif args.command == "deploy-runtime": deploy_runtime(args, c)
        elif args.command == "run-storage": run_storage(args, c)
        elif args.command == "read-after-idle": read_after_idle(args, c)
        elif args.command == "cleanup-harness": cleanup_harness(args, c)
        elif args.command == "cleanup-runtime": cleanup_runtime(args, c)
        return 0
    except (Stop, ClientError) as exc:
        if isinstance(exc, ClientError):
            code = exc.response.get("Error", {}).get("Code", "AWSClientError")
            print(f"STOP: AWS returned {code}; inspect current state before any retry", file=sys.stderr)
        else:
            print(f"STOP: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
