"""Manage the dedicated Harness for the chapter 4 exercise.

Use preflight before create. Creation is intentionally single-shot: if a write
has an ambiguous outcome, reconcile its exact resource read-only before doing
anything else. Cleanup only deletes resources recorded by this helper.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import uuid
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

REGION = "ap-northeast-1"
HARNESS = "s04_498_harness"
ROLE = "s04-498-harness-exec"
GATEWAY = "s04-498-gateway"
DEFAULT_MODEL_ID = "amazon.nova-lite-v1:0"
MODEL_IDS = (DEFAULT_MODEL_ID, "qwen.qwen3-coder-480b-a35b-v1:0")
TOOL = "read_request_log"
ALIAS = "gw"
POLICY_NAME = "s04-498-harness-exec"
CEDAR_POLICY_NAME = "s04_498_harness_read_request_log"
TAGS = {"Issue": "498", "Course": "amazon-bedrock-agentcore-operations", "Purpose": "s04-harness-gate"}
STATE = Path(__file__).with_name("harness-state.json")
CFG = Config(connect_timeout=10, read_timeout=120, retries={"total_max_attempts": 1})
HARNESS_ENVIRONMENT = {"agentCoreRuntimeEnvironment": {"lifecycleConfiguration": {
    "idleRuntimeSessionTimeout": 60, "maxLifetime": 600,
}}}


class Stop(RuntimeError):
    pass


def save(value: dict) -> None:
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(STATE)


def load() -> dict:
    if STATE.is_symlink() or STATE.with_suffix(".tmp").exists():
        raise Stop("Check the original Harness state file; interrupted save or symbolic link")
    try:
        value = json.loads(STATE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise Stop("Harness state is unreadable; preserve it and reconcile read-only") from exc
    if not isinstance(value, dict):
        raise Stop("Harness state is not an object; preserve it and reconcile read-only")
    return value


def clients() -> dict:
    session = boto3.Session(region_name=REGION)
    return {name: session.client(name, config=CFG) for name in (
        "sts", "iam", "bedrock", "bedrock-agentcore-control", "logs")}


def gateway(control: object) -> dict:
    matches = []
    pager = control.get_paginator("list_gateways")
    for page in pager.paginate():
        matches.extend(g for g in page.get("items", []) if g.get("name") == GATEWAY)
    if len(matches) != 1:
        raise Stop(f"Expected exactly one {GATEWAY}; found {len(matches)}")
    item = matches[0]
    if item.get("status") != "READY" or not item.get("gatewayId"):
        raise Stop("Dedicated Gateway is not READY or lacks its exact ARN/ID")
    found = control.get_gateway(gatewayIdentifier=item["gatewayId"])
    if (found.get("gatewayId") != item.get("gatewayId") or not found.get("gatewayArn")
            or found.get("name") != GATEWAY):
        raise Stop("GetGateway did not return the exact dedicated Gateway ARN/name")
    return {**item, **found}


def attached_engine(control: object, gateway_info: dict, account: str) -> dict:
    """Read the Gateway's own engine reference and verify ARN/ID identity."""
    cfg = gateway_info.get("policyEngineConfiguration") or {}
    engine_arn = cfg.get("arn")
    mode = cfg.get("mode")
    arn_re = rf"^arn:aws:bedrock-agentcore:{re.escape(REGION)}:{re.escape(account)}:policy-engine/([^/]+)$"
    match = re.fullmatch(arn_re, engine_arn or "")
    if mode != "ENFORCE" or not match:
        raise Stop("Exact Gateway must reference a same-account Tokyo policy engine in ENFORCE mode")
    engine_id = match.group(1)
    engine = control.get_policy_engine(policyEngineId=engine_id)
    if (engine.get("policyEngineId") != engine_id or engine.get("policyEngineArn") != engine_arn
            or engine.get("status") != "ACTIVE"):
        raise Stop("Gateway policy engine ARN/ID readback does not match or is not ACTIVE")
    return {"arn": engine_arn, "id": engine_id, "mode": mode}


def verify_recorded_gateway(control: object, state: dict) -> dict:
    current = control.get_gateway(gatewayIdentifier=state["gateway_id"])
    if (current.get("status") != "READY" or current.get("gatewayId") != state.get("gateway_id")
            or current.get("name") != GATEWAY
            or current.get("gatewayArn") != state.get("gateway_arn")):
        raise Stop("Current exact Gateway ID/name/ARN differs from Harness ownership state")
    engine = attached_engine(control, current, state["account"])
    if (engine["arn"] != state.get("policy_engine_arn")
            or engine["id"] != state.get("policy_engine_id")
            or engine["mode"] != "ENFORCE"):
        raise Stop("Current Gateway policy-engine config differs from recorded ENFORCE engine")
    return {**current, "verifiedPolicyEngine": engine}


def expected(account: str, gateway_arn: str, model_id: str) -> tuple[dict, dict]:
    # AWS Harness managed sessions execute as runtime resources named
    # harness_<harnessName>-<generated suffix>; scope the service trust to that
    # runtime family, not every AgentCore resource in the account.
    trust = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
        "Action": "sts:AssumeRole", "Condition": {
            "StringEquals": {"aws:SourceAccount": account},
            "ArnLike": {"aws:SourceArn": [
                f"arn:aws:bedrock-agentcore:{REGION}:{account}:harness/{HARNESS}-*",
                f"arn:aws:bedrock-agentcore:{REGION}:{account}:runtime/harness_{HARNESS}-*",
            ]},
        },
    }]}
    log_group = f"arn:aws:logs:{REGION}:{account}:log-group:/aws/bedrock-agentcore/runtimes/harness_{HARNESS}-*"
    policy = {"Version": "2012-10-17", "Statement": [
        {"Sid": "InvokeOnlyIssue498Gateway", "Effect": "Allow",
         "Action": "bedrock-agentcore:InvokeGateway", "Resource": gateway_arn},
        {"Sid": "InvokeOnlyVerifiedNovaLite" if model_id == DEFAULT_MODEL_ID else "InvokeOnlyQwen3Coder", "Effect": "Allow",
         "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
         "Resource": f"arn:aws:bedrock:{REGION}::foundation-model/{model_id}"},
        {"Sid": "HarnessLogs", "Effect": "Allow",
         "Action": ["logs:CreateLogGroup", "logs:DescribeLogStreams"], "Resource": log_group},
        {"Sid": "HarnessLogStreams", "Effect": "Allow",
         "Action": ["logs:CreateLogStream", "logs:PutLogEvents"], "Resource": log_group + ":log-stream:*"},
        {"Sid": "HarnessLogGroupNamesInTokyo", "Effect": "Allow", "Action": "logs:DescribeLogGroups",
         "Resource": "*", "Condition": {"StringEquals": {"aws:RequestedRegion": REGION}}},
        {"Sid": "HarnessMetrics", "Effect": "Allow", "Action": "cloudwatch:PutMetricData", "Resource": "*",
         "Condition": {"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}}},
        {"Sid": "EcrPublicTokenAccess", "Effect": "Allow",
         "Action": "ecr-public:GetAuthorizationToken", "Resource": "*"},
        {"Sid": "StsForEcrPublicPull", "Effect": "Allow", "Action": "sts:GetServiceBearerToken", "Resource": "*",
         "Condition": {"StringEquals": {"sts:AWSServiceName": "ecr-public.amazonaws.com"}}},
        {"Sid": "HarnessWorkloadIdentityToken", "Effect": "Allow",
         "Action": "bedrock-agentcore:GetWorkloadAccessToken", "Resource": [
             f"arn:aws:bedrock-agentcore:{REGION}:{account}:workload-identity-directory/default",
             f"arn:aws:bedrock-agentcore:{REGION}:{account}:workload-identity-directory/default/workload-identity/harness_{HARNESS}-*",
         ]},
    ]}
    return trust, policy


def harness_request(state: dict) -> dict:
    """Rebuild the single approved #498 CreateHarness payload deterministically."""
    if (state.get("harness_name") != HARNESS or state.get("role_name") != ROLE
            or state.get("model_id") not in MODEL_IDS or not state.get("gateway_arn")
            or not state.get("allowed_tool", "").startswith("@gw/s04-498-reader___")
            or not state.get("allowed_tool", "").endswith(TOOL)):
        raise Stop("Saved Harness request inputs differ from the fixed #498 target")
    token = state.get("client_token")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}0", token):
        raise Stop("Saved original CreateHarness client token is missing or malformed")
    return {
        "harnessName": HARNESS,
        "clientToken": token,
        "executionRoleArn": state["role_arn"],
        "environment": HARNESS_ENVIRONMENT,
        "model": {"bedrockModelConfig": {
            "modelId": state["model_id"], "apiFormat": "converse_stream", "maxTokens": 256, "temperature": 0,
        }},
        "tools": [{"type": "agentcore_gateway", "name": ALIAS,
                   "config": {"agentCoreGateway": {"gatewayArn": state["gateway_arn"]}}}],
        "allowedTools": [state["allowed_tool"]],
        "memory": {"disabled": {}},
        "maxIterations": 2,
        "maxTokens": 256,
        "timeoutSeconds": 60,
        "tags": TAGS,
    }


def request_fingerprint(request: dict) -> str:
    encoded = json.dumps(request, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest().upper()


def verify_harness_readback(harness: dict, request: dict, harness_id: str, arn: str) -> None:
    expected_lifecycle = request["environment"]["agentCoreRuntimeEnvironment"]["lifecycleConfiguration"]
    lifecycle = harness.get("environment", {}).get("agentCoreRuntimeEnvironment", {}).get("lifecycleConfiguration")
    if (harness.get("harnessId") != harness_id or harness.get("arn") != arn
            or harness.get("harnessName") != request["harnessName"]
            or harness.get("executionRoleArn") != request["executionRoleArn"]
            or lifecycle != expected_lifecycle
            or harness.get("model") != request["model"]
            or harness.get("tools") != request["tools"]
            or harness.get("allowedTools") != request["allowedTools"]
            or harness.get("memory") != request["memory"]
            or harness.get("maxIterations") != request["maxIterations"]
            or harness.get("maxTokens") != request["maxTokens"]
            or harness.get("timeoutSeconds") != request["timeoutSeconds"]):
        raise Stop("GetHarness config readback differs from the exact #498 CreateHarness request")


def record_create_error(state: dict, exc: ClientError, operation: str) -> None:
    response = exc.response
    error = response.get("Error", {})
    record = {
        "operation": operation,
        "code": error.get("Code", "Unknown"),
        "message": error.get("Message", ""),
        "request_id": response.get("ResponseMetadata", {}).get("RequestId"),
    }
    state["last_create_error"] = record
    state["phase"] = f"{operation.lower()}-error"
    save(state)
    # Provider error metadata only; never print the Harness request payload.
    raise Stop(json.dumps(record, ensure_ascii=False, sort_keys=True)) from None


def preflight(args: argparse.Namespace, c: dict) -> None:
    ident = c["sts"].get_caller_identity()
    if (ident.get("Account") != args.expected_account or ident.get("Arn") != args.expected_caller_arn
            or args.expected_caller_arn.split(":")[4] != args.expected_account):
        raise Stop("Account or exact caller ARN differs from the approved #498 preflight")
    if args.model_id not in MODEL_IDS:
        raise Stop("Model ID is outside the constrained #498 candidate set")
    availability = c["bedrock"].get_foundation_model_availability(modelId=args.model_id)
    canonical_model_id = args.model_id.rsplit(":", 1)[0]
    if availability.get("modelId") not in {args.model_id, canonical_model_id}:
        raise Stop("Model availability response did not match the selected version or its canonical base ID")
    readiness = {key: availability.get(key) for key in (
        "regionAvailability", "entitlementAvailability", "authorizationStatus")}
    readiness["agreementStatus"] = (availability.get("agreementAvailability") or {}).get("status")
    if readiness != {"regionAvailability": "AVAILABLE", "entitlementAvailability": "AVAILABLE",
                     "authorizationStatus": "AUTHORIZED", "agreementStatus": "AVAILABLE"}:
        raise Stop(f"Current caller/account model readiness is not available/authorized: {readiness}")
    details = c["bedrock"].get_foundation_model(modelIdentifier=args.model_id).get("modelDetails", {})
    lifecycle = details.get("modelLifecycle", {}).get("status")
    if details.get("modelId") != args.model_id or lifecycle != "ACTIVE":
        raise Stop(f"Exact selected model version is not ACTIVE for this account/region (modelId={details.get('modelId')!r}, status={lifecycle!r})")
    inference_types = details.get("inferenceTypesSupported")
    if not inference_types or "ON_DEMAND" not in inference_types:
        raise Stop(f"Exact selected model version does not support ON_DEMAND inference: {inference_types}")
    if details.get("responseStreamingSupported") is not True:
        raise Stop("Exact selected model version does not advertise response streaming support")
    gw = gateway(c["bedrock-agentcore-control"])
    engine = attached_engine(c["bedrock-agentcore-control"], gw, args.expected_account)
    try:
        c["iam"].get_role(RoleName=ROLE)
    except c["iam"].exceptions.NoSuchEntityException:
        pass
    else:
        raise Stop(f"Exact dedicated role {ROLE} already exists; reconcile before proceeding")
    control = c["bedrock-agentcore-control"]
    existing = []
    token = None
    while True:
        request = {"maxResults": 100}
        if token:
            request["nextToken"] = token
        page = control.list_harnesses(**request)
        existing.extend(x for x in page.get("harnesses", []) if x.get("harnessName") == HARNESS)
        token = page.get("nextToken")
        if not token:
            break
    if existing:
        raise Stop(f"Exact Harness {HARNESS} already exists; reconcile before proceeding")
    if load():
        raise Stop("Owned Harness state already exists; reconcile it before a new create")
    selector = args.tool_selector
    if (not selector.startswith("@gw/s04-498-reader___") or not selector.endswith(TOOL)
            or len(selector) > 64 or "/" in selector[len("@gw/"):]):
        raise Stop("Supply the exact discovered @gw/s04-498-reader___...read_request_log selector (<=64 chars)")
    print(json.dumps({"readOnly": True, "account": args.expected_account, "callerArn": ident["Arn"],
                      "region": REGION, "modelId": args.model_id, "modelStatus": lifecycle,
                      "modelReadiness": readiness,
                      "modelReadinessScope": "current caller/account; not proof of future Harness runtime access",
                      "gatewayArn": gw["gatewayArn"], "gatewayId": gw["gatewayId"],
                      "policyEngineArn": engine["arn"], "policyEngineId": engine["id"],
                      "policyMode": engine["mode"],
                      "harnessName": HARNESS, "roleName": ROLE, "toolSelector": selector,
                      "memory": "disabled", "writes": 0}, indent=2))


def create(args: argparse.Namespace, c: dict) -> None:
    # Fresh identity/resource/model checks immediately precede the first write.
    preflight(args, c)
    gw = gateway(c["bedrock-agentcore-control"])
    engine = attached_engine(c["bedrock-agentcore-control"], gw, args.expected_account)
    role_arn = f"arn:aws:iam::{args.expected_account}:role/{ROLE}"
    trust, policy = expected(args.expected_account, gw["gatewayArn"], args.model_id)
    state = {"issue": "498", "account": args.expected_account, "region": REGION, "caller_arn": args.expected_caller_arn,
             "gateway_arn": gw["gatewayArn"], "gateway_id": gw["gatewayId"], "harness_name": HARNESS,
             "policy_engine_arn": engine["arn"], "policy_engine_id": engine["id"],
             "policy_mode": engine["mode"],
             "role_name": ROLE, "role_arn": role_arn, "allowed_tool": args.tool_selector, "model_id": args.model_id,
             "client_token": uuid.uuid4().hex + "0", "harness_create_submitted": False,
             "role_create_submitted": False, "cedar_policy": None, "phase": "preflight-complete"}
    save(state)
    state["role_create_submitted"] = True
    state["phase"] = "role-create-submitted"
    save(state)
    try:
        role_response = c["iam"].create_role(
            RoleName=ROLE, Description="Temporary #498 managed Harness gate role",
            AssumeRolePolicyDocument=json.dumps(trust), Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()])
    except ClientError as exc:
        raise Stop(f"CreateRole returned {exc.response.get('Error', {}).get('Code')}; do not retry") from None
    created_role = role_response.get("Role", {})
    if created_role.get("Arn") != role_arn or not created_role.get("RoleId"):
        raise Stop("CreateRole returned no matching exact ARN/RoleId; preserve state and reconcile read-only")
    state["role_id"] = created_role["RoleId"]
    state["role_created"] = True
    state["phase"] = "role-created"
    save(state)
    for attempt in range(7):
        try:
            verify_role_id(c["iam"], state)
            break
        except c["iam"].exceptions.NoSuchEntityException:
            if attempt == 6:
                raise Stop("New role not yet visible; preserve state") from None
            time.sleep(5)
    state["role_policy_put_submitted"] = True
    state["phase"] = "role-policy-put-submitted"
    save(state)
    c["iam"].put_role_policy(RoleName=ROLE, PolicyName=POLICY_NAME, PolicyDocument=json.dumps(policy))
    print("Waiting 30 seconds for IAM propagation.", file=sys.stderr)
    time.sleep(30)
    verify_owned_role_for_resume(c["iam"], state)
    state["phase"] = "role-ready"
    save(state)
    request = harness_request(state)
    state["create_request_fingerprint"] = request_fingerprint(request)
    state["harness_create_submitted"] = True
    state["submitted_ms"] = int(time.time() * 1000)
    state["phase"] = "harness-create-submitted"
    save(state)
    try:
        response = c["bedrock-agentcore-control"].create_harness(**request)
    except ClientError as exc:
        record_create_error(state, exc, "CreateHarness")
    obj = response.get("harness", {})
    if not obj.get("harnessId") or not obj.get("arn"):
        raise Stop("CreateHarness response lacks exact ID/ARN; reconcile by exact name")
    state.update({"harness_id": obj["harnessId"], "harness_arn": obj["arn"],
                  "phase": "harness-awaiting-ready"})
    save(state)
    readback = wait_harness_ready(c["bedrock-agentcore-control"], obj["harnessId"], obj["arn"], role_arn)
    verify_harness_readback(readback, request, obj["harnessId"], obj["arn"])
    remember_runtime(state, readback)
    lifecycle = readback["environment"]["agentCoreRuntimeEnvironment"]["lifecycleConfiguration"]
    state["harness_readback_verified"] = True
    state["managed_runtime_lifecycle"] = lifecycle
    state["phase"] = "harness-ready-for-policy"
    save(state)
    print(json.dumps({"created": True, "harnessId": obj["harnessId"], "harnessArn": obj["arn"],
                      "gatewayArn": gw["gatewayArn"], "allowedTool": args.tool_selector,
                      "managedRuntimeLifecycle": lifecycle,
                      "memory": "disabled", "maxIterations": 2, "maxTokens": 256,
                      "timeoutSeconds": 60, "next": "independently verify direct IAM/Cedar proof before inserting the dedicated Harness Cedar permit and invoking once"}, indent=2))


def wait_harness_ready(control: object, harness_id: str, harness_arn: str, role_arn: str,
                       *, timeout_seconds: int = 240, interval_seconds: int = 4) -> dict:
    """Poll bounded GetHarness reads; retain ownership state on every failure."""
    started = time.monotonic()
    deadline = started + timeout_seconds
    reads = 0
    terminal_failures = {"CREATE_FAILED", "UPDATE_FAILED", "DELETE_FAILED"}
    while True:
        if reads and time.monotonic() >= deadline:
            raise Stop(f"Timed out after {timeout_seconds} seconds waiting for Harness READY; preserve accepted state")
        try:
            harness = control.get_harness(harnessId=harness_id)["harness"]
        except ClientError as exc:
            raise Stop(f"GetHarness polling failed with {exc.response.get('Error', {}).get('Code')}; preserve accepted state") from None
        reads += 1
        if (harness.get("harnessId") != harness_id or harness.get("arn") != harness_arn
                or harness.get("harnessName") != HARNESS or harness.get("executionRoleArn") != role_arn):
            raise Stop("GetHarness ID/ARN/name/role changed while waiting; preserve accepted state")
        status = harness.get("status")
        if status == "READY":
            if time.monotonic() > deadline:
                raise Stop(f"Harness became READY after the {timeout_seconds}-second deadline; preserve accepted state")
            return harness
        if status in terminal_failures:
            raise Stop(f"Harness entered terminal {status}; preserve accepted state for reconciliation")
        if status != "CREATING":
            raise Stop(f"Harness entered unexpected status {status!r}; preserve accepted state")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Stop(f"Timed out after {timeout_seconds} seconds waiting for Harness READY; preserve accepted state")
        time.sleep(min(interval_seconds, remaining))


def exact_harnesses(control: object) -> list[dict]:
    matches = []
    token = None
    while True:
        request = {"maxResults": 100}
        if token:
            request["nextToken"] = token
        page = control.list_harnesses(**request)
        matches.extend(x for x in page.get("harnesses", []) if x.get("harnessName") == HARNESS)
        token = page.get("nextToken")
        if not token:
            return matches


def verify_role_id(iam: object, state: dict) -> None:
    role = iam.get_role(RoleName=ROLE)["Role"]
    arn = f"arn:aws:iam::{state['account']}:role/{ROLE}"
    if (not state.get("role_created") or not state.get("role_id") or state.get("role_arn") != arn
            or role.get("RoleId") != state["role_id"] or role.get("Arn") != arn):
        raise Stop("RoleId or ARN no longer matches the original CreateRole response")


def runtime_binding(state: dict) -> str:
    return request_fingerprint({key: state.get(key) for key in (
        "account", "region", "caller_arn", "gateway_id", "policy_engine_id", "role_id",
        "harness_id", "harness_arn", "managed_runtime_id", "create_request_fingerprint")})


def remember_runtime(state: dict, harness: dict) -> None:
    runtime_id = harness.get("environment", {}).get("agentCoreRuntimeEnvironment", {}).get("agentRuntimeId")
    if (not isinstance(runtime_id, str) or not re.fullmatch(rf"harness_{HARNESS}-[a-zA-Z0-9]+", runtime_id)
            or state.get("managed_runtime_id", runtime_id) != runtime_id):
        raise Stop("Missing or changed managed Runtime ID; preserve the original state")
    state["managed_runtime_id"] = runtime_id
    binding = runtime_binding(state)
    if state.get("runtime_binding", binding) != binding:
        raise Stop("Saved Runtime no longer matches the original Harness")
    state["runtime_binding"] = binding


def verify_owned_role_for_resume(iam: object, state: dict) -> None:
    if not state.get("role_created") or not state.get("role_id"):
        raise Stop("State does not contain an accepted CreateRole RoleId; refusing resume")
    role = iam.get_role(RoleName=ROLE)["Role"]
    tags = {item["Key"]: item["Value"] for item in iam.list_role_tags(RoleName=ROLE).get("Tags", [])}
    trust, policy = expected(state["account"], state["gateway_arn"], state["model_id"])
    inline_names = iam.list_role_policies(RoleName=ROLE).get("PolicyNames", [])
    attached = iam.list_attached_role_policies(RoleName=ROLE).get("AttachedPolicies", [])
    if (role.get("Arn") != state.get("role_arn") or role.get("RoleId") != state.get("role_id")
            or tags != TAGS or role.get("AssumeRolePolicyDocument") != trust
            or inline_names != [POLICY_NAME] or attached):
        raise Stop("Exact saved role identity/tags/trust/sole-inline-policy check failed; no resume")
    actual = iam.get_role_policy(RoleName=ROLE, PolicyName=POLICY_NAME)["PolicyDocument"]
    if json.dumps(actual, sort_keys=True) != json.dumps(policy, sort_keys=True):
        raise Stop("Saved role inline permissions differ from the approved exact policy; no resume")


def resume_create(args: argparse.Namespace, c: dict) -> None:
    state = load()
    if (state.get("phase") not in ("harness-awaiting-ready", "createharness-error")
            or state.get("cleanup_started") or state.get("cedar_create_submitted")):
        raise Stop("Not an interrupted initial creation; no resume")
    if (not state or state.get("issue") != "498" or state.get("account") != args.expected_account
            or state.get("region") != REGION or state.get("caller_arn") != args.expected_caller_arn
            or state.get("gateway_name", GATEWAY) != GATEWAY
            or state.get("harness_name") != HARNESS or state.get("role_name") != ROLE
            or state.get("model_id") != args.model_id or args.model_id not in MODEL_IDS
            or state.get("allowed_tool") != args.tool_selector):
        raise Stop("Saved state does not match exact #498 Harness, caller, Gateway and tool")
    ident = c["sts"].get_caller_identity()
    if (ident.get("Account") != args.expected_account or ident.get("Arn") != args.expected_caller_arn
            or args.expected_caller_arn.split(":")[4] != args.expected_account):
        raise Stop("Current exact account/caller preflight failed; no resume")

    control = c["bedrock-agentcore-control"]
    current_gateway = gateway(control)
    engine = attached_engine(control, current_gateway, args.expected_account)
    if (current_gateway.get("gatewayId") != state.get("gateway_id")
            or current_gateway.get("gatewayArn") != state.get("gateway_arn")
            or engine.get("id") != state.get("policy_engine_id")
            or engine.get("arn") != state.get("policy_engine_arn") or engine.get("mode") != "ENFORCE"):
        raise Stop("Current exact Gateway or ENFORCE Policy Engine differs from saved CreateHarness request")

    request = harness_request(state)
    fingerprint = request_fingerprint(request)
    if fingerprint != state.get("create_request_fingerprint"):
        raise Stop("Missing or changed original request fingerprint; do not resume")
    # First reconcile the exact name read-only. Any existing resource blocks
    # another create, including after an ambiguous previous CreateHarness.
    saved_id, saved_arn = state.get("harness_id"), state.get("harness_arn")
    before_acceptance = state.get("phase") in {
        "harness-create-submitted", "createharness-error", "harness-resume-submitted", "resumecreateharness-error",
    }
    if bool(saved_id) != bool(saved_arn) or (not saved_id and not before_acceptance):
        raise Stop("Incomplete accepted Harness ID/ARN; preserve state and reconcile read-only")
    existing = exact_harnesses(control)
    if len(existing) > 1:
        raise Stop("Multiple exact-name Harnesses exist; preserve all and reconcile read-only")
    if existing:
        harness_id = existing[0].get("harnessId")
        if not saved_id or not saved_arn:
            raise Stop("No accepted Harness ID and ARN; do not adopt a matching name")
        if not harness_id:
            raise Stop("Listed exact-name Harness has no ID; preserve state and reconcile")
        harness = control.get_harness(harnessId=harness_id)["harness"]
        arn = harness.get("arn")
        if not arn:
            raise Stop("GetHarness for the existing exact-name resource lacks ARN; do not submit")
        if saved_id and (harness_id != saved_id or arn != saved_arn):
            raise Stop("Existing Harness ID or ARN differs from the accepted one; preserve state")
        verify_harness_readback(harness, request, harness_id, arn)
        verify_owned_role_for_resume(c["iam"], state)
        if harness.get("status") != "READY":
            raise Stop(f"Prior Harness exists in status {harness.get('status')!r}; no CreateHarness submitted")
        if state.get("submitted_ms") or harness["environment"]["agentCoreRuntimeEnvironment"].get("agentRuntimeId"):
            remember_runtime(state, harness)
        state["phase"] = "harness-existing-reconciled"
        state["harness_readback_verified"] = True
        state["managed_runtime_lifecycle"] = HARNESS_ENVIRONMENT["agentCoreRuntimeEnvironment"]["lifecycleConfiguration"]
        save(state)
        print(json.dumps({"existingHarnessPreserved": True, "harnessId": harness_id,
                          "harnessArn": arn, "status": "READY", "createSubmitted": False}, indent=2))
        return

    if state.get("harness_id"):
        raise Stop("Saved accepted Harness ID is absent from exact-name listing; never resubmit CreateHarness")
    if not state.get("harness_create_submitted"):
        raise Stop("State does not prove an original CreateHarness submission; no resume")
    if state.get("resume_create_submitted"):
        raise Stop("The one explicit same-token resume was already submitted; reconcile read-only")
    token = state.get("client_token")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}0", token):
        raise Stop("Original CreateHarness client token is missing or malformed; no resume")
    verify_owned_role_for_resume(c["iam"], state)
    err = state.get("last_create_error") or {}
    message = (f"Role validation failed for '{state['role_arn']}'. Please verify that the role exists "
               "and its trust policy allows assumption by this service")
    if (not state.get("submitted_ms") or state.get("phase") != "createharness-error"
            or err.get("operation") != "CreateHarness" or err.get("code") != "ValidationException"
            or err.get("message") not in (message, message + ".")):
        raise Stop("Not the approved initial role validation failure; no new request")
    state["resume_create_submitted"] = True
    state["phase"] = "harness-resume-submitted"
    save(state)
    try:
        response = control.create_harness(**request)
    except ClientError as exc:
        record_create_error(state, exc, "ResumeCreateHarness")
    obj = response.get("harness", {})
    if not obj.get("harnessId") or not obj.get("arn"):
        raise Stop("Resume CreateHarness response lacks exact ID/ARN; do not resubmit")
    state.update({"harness_id": obj["harnessId"], "harness_arn": obj["arn"],
                  "phase": "harness-awaiting-ready"})
    save(state)
    harness = wait_harness_ready(control, obj["harnessId"], obj["arn"], state["role_arn"])
    verify_harness_readback(harness, request, obj["harnessId"], obj["arn"])
    remember_runtime(state, harness)
    state["harness_readback_verified"] = True
    state["managed_runtime_lifecycle"] = HARNESS_ENVIRONMENT["agentCoreRuntimeEnvironment"]["lifecycleConfiguration"]
    state["phase"] = "harness-ready-for-policy"
    save(state)
    print(json.dumps({"resumedOnce": True, "harnessId": obj["harnessId"],
                      "harnessArn": obj["arn"], "status": "READY",
                      "createRequestFingerprint": fingerprint}, indent=2))


def cedar_statement(state: dict) -> str:
    account = state["account"]
    principal = f"arn:aws:sts::{account}:assumed-role/{ROLE}"
    tool_name = state["allowed_tool"].split("/", 1)[1]
    return (f'permit (principal == AgentCore::IamEntity::"{principal}", '
            f'action == AgentCore::Action::"{tool_name}", '
            f'resource == AgentCore::Gateway::"{state["gateway_arn"]}");')


def record_permit(args: argparse.Namespace, c: dict) -> None:
    state = load()
    if (not state or state.get("account") != args.expected_account or state.get("region") != REGION
            or state.get("model_id") not in MODEL_IDS or state.get("model_id") != args.model_id
            or state.get("caller_arn") != args.expected_caller_arn or not state.get("harness_arn")
            or not state.get("harness_readback_verified")
            or state.get("managed_runtime_lifecycle") != HARNESS_ENVIRONMENT["agentCoreRuntimeEnvironment"]["lifecycleConfiguration"]):
        raise Stop("No matching created #498 Harness state; refusing to record a policy")
    ident = c["sts"].get_caller_identity()
    if ident.get("Account") != args.expected_account or ident.get("Arn") != args.expected_caller_arn:
        raise Stop("Account or exact caller ARN differs from policy-recording preflight")
    if (state.get("cedar_policy") or state.get("cleanup_started") or not state.get("cedar_create_submitted")
            or state.get("cedar_created_id") != args.policy_id):
        raise Stop("Policy ID differs from the original CreatePolicy receipt or is already recorded")
    control = c["bedrock-agentcore-control"]
    if args.policy_engine_id != state.get("policy_engine_id"):
        raise Stop("Supplied Policy Engine ID is not the exact ID captured from this Gateway")
    verify_recorded_gateway(control, state)
    policy = control.get_policy(policyEngineId=args.policy_engine_id, policyId=args.policy_id)
    if (policy.get("policyId") != args.policy_id or policy.get("policyEngineId") != state["policy_engine_id"]
            or policy.get("name") != CEDAR_POLICY_NAME or policy.get("status") != "ACTIVE"
            or policy.get("definition", {}).get("cedar", {}).get("statement") != cedar_statement(state)):
        raise Stop("Cedar policy name/status/statement does not exactly match the dedicated Harness permit")
    state["cedar_policy"] = {"engine_id": args.policy_engine_id, "policy_id": args.policy_id,
                             "name": CEDAR_POLICY_NAME, "statement": cedar_statement(state)}
    save(state)
    print(json.dumps({"recorded": True, "policyEngineId": args.policy_engine_id,
                      "policyId": args.policy_id, "policyName": CEDAR_POLICY_NAME}, indent=2))


def cleanup_context(args: argparse.Namespace, c: dict) -> dict:
    state = load()
    if (not state or state.get("issue") != "498" or state.get("account") != args.expected_account
            or state.get("region") != REGION or state.get("caller_arn") != args.expected_caller_arn
            or state.get("model_id") not in MODEL_IDS or state.get("model_id") != args.model_id
            or state.get("allowed_tool") != args.tool_selector or not state.get("harness_readback_verified")
            or not state.get("submitted_ms") or not state.get("role_id") or not state.get("harness_id")
            or not state.get("harness_arn") or not state.get("managed_runtime_id")
            or state.get("managed_runtime_id") != args.runtime_id or state.get("gateway_id") != args.gateway_id
            or state.get("policy_engine_id") != args.policy_engine_id
            or state.get("runtime_binding") != runtime_binding(state)
            or state.get("create_request_fingerprint") != request_fingerprint(harness_request(state))):
        raise Stop("Missing or different original caller, Gateway, Harness or Runtime; no cleanup")
    ident = c["sts"].get_caller_identity()
    if (ident.get("Account") != args.expected_account or ident.get("Arn") != args.expected_caller_arn
            or args.expected_caller_arn.split(":")[4] != args.expected_account):
        raise Stop("Cleanup caller differs from the create preflight")
    verify_recorded_gateway(c["bedrock-agentcore-control"], state)
    return state


def verify_absence(control: object, state: dict) -> None:
    if exact_harnesses(control):
        raise Stop("Same-name Harness still present; retain role and logs")
    try:
        control.get_agent_runtime(agentRuntimeId=state["managed_runtime_id"])
    except control.exceptions.ResourceNotFoundException:
        return
    raise Stop("Managed Runtime still present; retain role and logs")


def cleanup(args: argparse.Namespace, c: dict) -> None:
    state = cleanup_context(args, c)
    control = c["bedrock-agentcore-control"]
    if state.get("phase") == "role-absent":
        raise Stop("Execution role already absent; continue with cleanup-logs")
    if state.get("cedar_create_submitted") and not state.get("cedar_policy") and not state.get("cedar_delete_submitted"):
        raise Stop("Unconfirmed permit creation; reconcile before cleanup")
    if not state.get("cleanup_started"):
        verify_owned_role_for_resume(c["iam"], state)
        harness = control.get_harness(harnessId=state["harness_id"])["harness"]
        verify_harness_readback(harness, harness_request(state), state["harness_id"], state["harness_arn"])
        remember_runtime(state, harness)
        state["cleanup_started"] = True
        save(state)
    if state.get("cedar_policy"):
        engine_id, policy_id = state["cedar_policy"].get("engine_id"), state["cedar_policy"].get("policy_id")
        if not engine_id or not policy_id or policy_id != state.get("cedar_created_id"):
            raise Stop("Recorded Harness Cedar policy identity is incomplete")
        if engine_id != state.get("policy_engine_id"):
            raise Stop("Recorded Cedar policy engine ID differs from the exact Gateway engine")
        try:
            policy = control.get_policy(policyEngineId=engine_id, policyId=policy_id)
        except control.exceptions.ResourceNotFoundException:
            if not state.get("cedar_delete_submitted"):
                raise Stop("Recorded Cedar permit is absent without a recorded delete; reconcile ownership")
            state["cedar_policy"] = None
            state["phase"] = "cedar-permit-absent"
            save(state)
            policy = None
        if policy is None:
            pass
        elif (policy.get("policyId") != policy_id or policy.get("policyEngineId") != state.get("policy_engine_id")
                or policy.get("name") != CEDAR_POLICY_NAME
                or policy.get("definition", {}).get("cedar", {}).get("statement") != state["cedar_policy"].get("statement")
                or state["cedar_policy"].get("statement") != cedar_statement(state)):
            raise Stop("Cedar policy no longer matches recorded exact permit; refusing deletion")
        elif state.get("cedar_delete_submitted"):
            raise Stop("Cedar policy delete was already submitted and policy remains; reconcile read-only")
        else:
            state["cedar_delete_submitted"] = True
            save(state)
            control.delete_policy(policyEngineId=engine_id, policyId=policy_id)
            raise Stop("Cedar policy delete submitted once; confirm exact policy absence before resuming Harness cleanup")
    pages = control.get_paginator("list_policies").paginate(policyEngineId=state["policy_engine_id"])
    if any(p["name"] == CEDAR_POLICY_NAME for page in pages for p in page["policies"]):
        raise Stop("An unconfirmed or remaining Harness permit exists; retain Harness and role")
    try:
        harness = control.get_harness(harnessId=state["harness_id"])["harness"]
    except control.exceptions.ResourceNotFoundException:
        if not state.get("harness_delete_submitted"):
            raise Stop("Harness absent without a saved delete request; reconcile read-only")
    else:
        if state.get("harness_delete_submitted"):
            raise Stop("DeleteHarness was already submitted; reconcile read-only")
        verify_owned_role_for_resume(c["iam"], state)
        verify_harness_readback(harness, harness_request(state), state["harness_id"], state["harness_arn"])
        remember_runtime(state, harness)
        state["harness_delete_submitted"] = True
        state["phase"] = "harness-delete-submitted"
        save(state)
        control.delete_harness(harnessId=state["harness_id"], clientToken=uuid.uuid4().hex + "0",
                               deleteManagedMemory=False)
        raise Stop("DeleteHarness submitted once; confirm Harness and Runtime absence before resuming")
    verify_absence(control, state)
    if state.get("role_create_submitted"):
        try:
            role = c["iam"].get_role(RoleName=ROLE)["Role"]
        except c["iam"].exceptions.NoSuchEntityException:
            role = None
        if role:
            if not state.get("role_created") or not state.get("role_id"):
                raise Stop("Existing role has no recorded CreateRole RoleId; cannot prove this helper owns it")
            tags = {x["Key"]: x["Value"] for x in c["iam"].list_role_tags(RoleName=ROLE).get("Tags", [])}
            trust, policy = expected(args.expected_account, state["gateway_arn"], state["model_id"])
            inline_names = c["iam"].list_role_policies(RoleName=ROLE).get("PolicyNames", [])
            if (role.get("Arn") != state.get("role_arn") or role.get("RoleId") != state.get("role_id")
                    or tags != TAGS
                    or role.get("AssumeRolePolicyDocument") != trust or inline_names not in ([POLICY_NAME], [])
                    or c["iam"].list_attached_role_policies(RoleName=ROLE).get("AttachedPolicies")):
                raise Stop("Role identity, tags, trust, or policy inventory differs; refusing deletion")
            if inline_names == [POLICY_NAME]:
                actual = c["iam"].get_role_policy(RoleName=ROLE, PolicyName=POLICY_NAME)["PolicyDocument"]
                if json.dumps(actual, sort_keys=True) != json.dumps(policy, sort_keys=True):
                    raise Stop("Role inline policy differs from this candidate; refusing deletion")
            if inline_names == [POLICY_NAME] and not state.get("role_policy_delete_submitted"):
                state["role_policy_delete_submitted"] = True
                save(state)
                verify_role_id(c["iam"], state)
                c["iam"].delete_role_policy(RoleName=ROLE, PolicyName=POLICY_NAME)
                raise Stop("Inline role policy delete submitted once; confirm absence before resuming")
            if inline_names == [POLICY_NAME] and state.get("role_policy_delete_submitted"):
                raise Stop("Inline policy delete was already submitted and policy remains; reconcile read-only")
            if not state.get("role_policy_delete_submitted"):
                raise Stop("Inline policy absent without a recorded delete request; retain role")
            if not state.get("role_delete_submitted"):
                state["role_delete_submitted"] = True
                save(state)
                verify_role_id(c["iam"], state)
                c["iam"].delete_role(RoleName=ROLE)
                raise Stop("Role delete submitted once; confirm exact role absence before resuming")
            raise Stop("Role delete already submitted; confirm exact absence read-only")
    if not state.get("role_delete_submitted"):
        raise Stop("Role absent without a recorded delete request; preserve state")
    state["phase"] = "role-absent"
    save(state)
    print("Owned Harness, Cedar permit, and execution role are absent; retain state for cleanup-logs.")


def _groups(logs: object, prefix: str) -> list[dict]:
    pages = logs.get_paginator("describe_log_groups").paginate(logGroupNamePrefix=prefix)
    return [group for page in pages for group in page["logGroups"]]


def check_streams(state: dict, streams: set[str], no_invocation: bool) -> None:
    event_file = STATE.with_name("harness-events.jsonl")
    uuid_pattern = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    builds = {s for s in streams if re.fullmatch("build-logs-" + uuid_pattern, s)}
    if len(builds) > 1:
        raise Stop("Several build streams in this group; retain logs")
    remaining = streams - builds - {"otel-rt-logs", "spans"}
    if no_invocation:
        if remaining or event_file.exists() or event_file.is_symlink():
            raise Stop("Invocation record or unexpected stream present; retain logs")
        return
    try:
        lines = event_file.read_text(encoding="utf-8").splitlines()
        events = [json.loads(line) for line in lines]
    except (OSError, ValueError) as exc:
        raise Stop("Original Harness event record unavailable; retain logs") from exc
    starts = [e for e in events if isinstance(e, dict) and e.get("event") == "invoke_started"]
    if (len(starts) != 1 or starts[0].get("harnessArn") != state["harness_arn"]
            or starts[0].get("region") != REGION or starts[0].get("allowedTools") != [state["allowed_tool"]]):
        raise Stop("Invocation does not match this Harness; retain logs")
    session = starts[0].get("runtimeSessionId")
    if not isinstance(session, str) or not re.fullmatch(uuid_pattern, session):
        raise Stop("Missing invocation session ID; retain logs")
    if remaining != {"runtime-logs-" + session}:
        raise Stop("Log streams do not match the recorded session; retain logs")


def cleanup_logs(args: argparse.Namespace, c: dict) -> None:
    state = cleanup_context(args, c)
    if state.get("phase") != "role-absent" or not state.get("role_delete_submitted"):
        raise Stop("Finish Harness and execution role cleanup before cleanup-logs")
    verify_absence(c["bedrock-agentcore-control"], state)
    prefix = "/aws/bedrock-agentcore/runtimes/" + state["managed_runtime_id"] + "-"
    group = prefix + "DEFAULT"
    logs = c["logs"]
    groups = _groups(logs, prefix)
    if groups:
        if state.get("log_delete_submitted"):
            raise Stop("Log deletion already submitted; reconcile read-only")
        if (len(groups) != 1 or groups[0].get("logGroupName") != group
                or groups[0].get("creationTime") != args.log_created_ms
                or not args.log_created_ms or args.log_created_ms < state["submitted_ms"]):
            raise Stop("Check exact log group count, name and creation time; retain all logs")
        pages = logs.get_paginator("describe_log_streams").paginate(logGroupName=group)
        streams = {s["logStreamName"] for page in pages for s in page["logStreams"]}
        check_streams(state, streams, args.no_invocation)
        state["log_delete_submitted"] = True
        save(state)
        logs.delete_log_group(logGroupName=group)
        if _groups(logs, prefix):
            raise Stop("Log group still present; read-only review, do not resubmit")
    STATE.unlink()
    print("Verified no Runtime-specific log group remains; local ownership state removed.")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=("preflight", "create", "resume-create", "record-permit", "cleanup", "cleanup-logs"))
    p.add_argument("--expected-account", required=True)
    p.add_argument("--expected-caller-arn", required=True)
    p.add_argument("--tool-selector", required=True)
    p.add_argument("--model-id", choices=MODEL_IDS, default=DEFAULT_MODEL_ID)
    p.add_argument("--policy-engine-id")
    p.add_argument("--policy-id")
    p.add_argument("--gateway-id")
    p.add_argument("--runtime-id")
    p.add_argument("--log-created-ms", type=int)
    p.add_argument("--no-invocation", action="store_true", help="Only for cleanup-logs before the first invocation")
    args = p.parse_args()
    c = clients()
    try:
        if args.action == "record-permit" and not (args.policy_engine_id and args.policy_id):
            raise Stop("record-permit requires exact --policy-engine-id and --policy-id")
        {"preflight": preflight, "create": create, "resume-create": resume_create,
         "record-permit": record_permit,
         "cleanup": cleanup, "cleanup-logs": cleanup_logs}[args.action](args, c)
    except Stop as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
