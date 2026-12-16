"""Explicit, issue-scoped AWS_IAM Gateway and Cedar lifecycle for S04 #498.

No AWS requests occur on import. `preflight` is read-only. `deploy` creates
only new s04-498-prefixed resources and writes a credential-free inventory
after each successful creation. `cleanup` deletes only identifiers in that
inventory, then verifies their absence. `resume-deploy` is a narrowly guarded
continuation for the recorded unattached R3 partial only; it does not recreate
the Gateway, Policy Engine, or Gateway role. Calls use the active boto3
credential chain and the pinned exercise region.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlparse

import boto3
from botocore.exceptions import ClientError


REGION = "ap-northeast-1"
PREFIX = "s04-498-"
GATEWAY_NAME = PREFIX + "gateway"
ENGINE_NAME = "s04_498_policy"
CALLER_A_POLICY_NAME = "s04_498_caller_a_read_request_log"
GATEWAY_ROLE = PREFIX + "gateway-exec"
CALLER_A_ROLE = PREFIX + "caller-a"
CALLER_B_ROLE = PREFIX + "caller-b"
GATEWAY_POLICY = PREFIX + "gateway-target-invoke"
CALLER_POLICY = PREFIX + "gateway-invoke"
HERE = Path(__file__).resolve().parent
DEFAULT_STATE = HERE / ".s04-498-gateway-state.json"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "deploy", "resume-deploy", "add-a-policy", "set-mode", "cleanup"))
    parser.add_argument("--expected-account", required=True, help="12-digit account confirmed for Issue 498")
    parser.add_argument("--expected-caller-arn", required=True, help="Exact STS CallerArn recorded by the read-only scope check")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", REGION))
    parser.add_argument("--reader-function-url", help="Exact AWS_IAM Function URL from the reader stack output")
    parser.add_argument("--tool-name", help="Exact action name returned by Gateway tools/list")
    parser.add_argument("--mode", choices=("LOG_ONLY", "ENFORCE"))
    parser.add_argument("--expected-gateway-id", help="Gateway ID recorded when setup finished")
    parser.add_argument("--expected-policy-engine-id", help="Policy Engine ID recorded when setup finished")
    parser.add_argument("--expected-gateway-role-id", help="Exact observed RoleId required only for guarded resume-deploy")
    args = parser.parse_args()
    if args.command == "resume-deploy":
        if not args.reader_function_url:
            parser.error("resume-deploy requires the exact recorded --reader-function-url")
        if not args.expected_gateway_role_id:
            parser.error("resume-deploy requires the exact independently observed --expected-gateway-role-id")
    return args


def aws_call(call, absent_codes: set[str] | None = None):
    try:
        return call()
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in (absent_codes or set()):
            return None
        raise


def write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)


def identity(session: boto3.Session, account: str, expected_caller_arn: str, region: str) -> dict:
    if not account.isdigit() or len(account) != 12:
        raise SystemExit("--expected-account must be a 12-digit AWS account ID")
    if region != REGION:
        raise SystemExit(f"Issue 498 is fixed to {REGION}; refusing region {region}")
    result = session.client("sts", region_name=region).get_caller_identity()
    if result.get("Account") != account:
        raise SystemExit(f"Caller account {result.get('Account')} does not match --expected-account")
    if result.get("Arn") != expected_caller_arn:
        raise SystemExit("Active STS CallerArn does not exactly match --expected-caller-arn")
    return result


def current_principal_arn(caller_arn: str, iam) -> str:
    parts = caller_arn.split(":", 5)
    if len(parts) != 6 or parts[0] != "arn" or parts[1] != "aws":
        raise SystemExit("Expected a standard AWS IAM caller ARN")
    account, resource = parts[4], parts[5]
    if resource.startswith("assumed-role/"):
        role_name = resource[len("assumed-role/"):].split("/", 1)[0]
        role = aws_call(lambda: iam.get_role(RoleName=role_name), {"NoSuchEntity"})
        if role is None:
            raise SystemExit("Could not resolve the active assumed role to its stable IAM role ARN")
        return role["Role"]["Arn"]
    if resource.startswith("user/"):
        return f"arn:aws:iam::{account}:{resource}"
    raise SystemExit("Caller must be an IAM user or assumed IAM role")


def validate_reader_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise SystemExit("Reader URL must be the HTTPS Lambda Function URL origin, without a path/query/fragment")
    return f"https://{parsed.netloc}"


def prepare_openapi(reader_url: str) -> str:
    path = HERE / "openapi.json"
    spec = json.loads(path.read_text(encoding="utf-8"))
    servers = spec.get("servers", [])
    if len(servers) != 1 or servers[0].get("url") != "https://<READER_FUNCTION_URL_HOST>":
        raise SystemExit("Expected the exercise OpenAPI server placeholder; refusing an unexpected schema")
    spec["servers"][0]["url"] = reader_url
    paths = spec.get("paths", {})
    if set(paths) != {"/"} or set(paths["/"].keys()) != {"get"}:
        raise SystemExit("OpenAPI schema must expose only GET / for the read-only reader")
    if paths["/"]["get"].get("operationId") != "read_request_log":
        raise SystemExit("OpenAPI operationId must remain read_request_log")
    return json.dumps(spec, separators=(",", ":"))


def collect_names(client, method: str, key: str) -> set[str]:
    names: set[str] = set()
    token = None
    while True:
        kwargs = {"maxResults": 100}
        if token:
            kwargs["nextToken"] = token
        page = getattr(client, method)(**kwargs)
        for item in page.get(key, []):
            if "name" in item:
                names.add(item["name"])
        token = page.get("nextToken")
        if not token:
            return names


def collect_items(client, method: str, key: str, **fixed) -> list[dict]:
    items: list[dict] = []
    token = None
    while True:
        kwargs = {**fixed, "maxResults": 100}
        if token:
            kwargs["nextToken"] = token
        page = getattr(client, method)(**kwargs)
        items.extend(page.get(key, []))
        token = page.get("nextToken")
        if not token:
            return items


def collision_inventory(control, iam) -> dict:
    gateway_names = collect_names(control, "list_gateways", "items")
    engine_names = collect_names(control, "list_policy_engines", "policyEngines")
    roles = {}
    for name in (GATEWAY_ROLE, CALLER_A_ROLE, CALLER_B_ROLE):
        roles[name] = aws_call(lambda name=name: iam.get_role(RoleName=name), {"NoSuchEntity"}) is not None
    return {
        "gatewayNameExists": GATEWAY_NAME in gateway_names,
        "policyEngineNameExists": ENGINE_NAME in engine_names,
        "roles": roles,
    }


def assert_no_collisions(collision: dict) -> None:
    if collision["gatewayNameExists"] or collision["policyEngineNameExists"] or any(collision["roles"].values()):
        raise SystemExit("Refusing to replace an existing s04-498 Gateway, policy engine, or IAM role: " + json.dumps(collision))


def wait_status(read, wanted: set[str], failed: set[str], label: str, timeout: int = 300) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = read()
        status = item.get("status")
        if status in wanted:
            return item
        if status in failed:
            raise RuntimeError(f"{label} entered {status}: {item.get('statusReasons')}")
        time.sleep(5)
    raise TimeoutError(f"Timed out waiting for {label} status in {sorted(wanted)}")


def create_role(iam, name: str, trust: dict, policy_name: str, policy: dict, state: dict, state_path: Path) -> str:
    response = iam.create_role(
        RoleName=name,
        AssumeRolePolicyDocument=json.dumps(trust),
        Description="Issue 498 dedicated test role; managed only by gateway_lab.py",
        Tags=[{"Key": "Issue", "Value": "498"}, {"Key": "Course", "Value": "amazon-bedrock-agentcore-operations"}],
    )
    arn = response["Role"]["Arn"]
    role_id = response["Role"]["RoleId"]
    state.setdefault("roles", {})[name] = {"arn": arn, "roleId": role_id, "policyName": policy_name}
    write_state(state_path, state)
    iam.put_role_policy(RoleName=name, PolicyName=policy_name, PolicyDocument=json.dumps(policy))
    return arn


def gateway_role_policy_document(region: str, account: str, engine_arn: str | None = None,
                                 gateway_arn: str | None = None) -> dict:
    policy = {"Version": "2012-10-17", "Statement": [
        {"Sid": "InvokeOnlyIssueReaderUrl", "Effect": "Allow", "Action": "lambda:InvokeFunctionUrl",
         "Resource": f"arn:aws:lambda:{region}:{account}:function:s04-498-reader",
         "Condition": {"StringEquals": {"lambda:FunctionUrlAuthType": "AWS_IAM"}}},
        {"Sid": "InvokeOnlyViaIssueReaderUrl", "Effect": "Allow", "Action": "lambda:InvokeFunction",
         "Resource": f"arn:aws:lambda:{region}:{account}:function:s04-498-reader",
         "Condition": {"Bool": {"lambda:InvokedViaFunctionUrl": "true"}}},
    ]}
    if (engine_arn is None) != (gateway_arn is None):
        raise ValueError("Both exact Policy Engine and Gateway ARNs are required for authorization permissions")
    if engine_arn and gateway_arn:
        policy["Statement"].extend([
            {"Sid": "ReadOnlyIssuePolicyEngine", "Effect": "Allow",
             "Action": "bedrock-agentcore:GetPolicyEngine", "Resource": engine_arn},
            {"Sid": "AuthorizeOnlyIssueGateway", "Effect": "Allow",
             "Action": ["bedrock-agentcore:AuthorizeAction", "bedrock-agentcore:PartiallyAuthorizeActions"],
             "Resource": [engine_arn, gateway_arn]},
        ])
    return policy


def caller_policy_document(gateway_arn: str) -> dict:
    return {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Action": "bedrock-agentcore:InvokeGateway", "Resource": gateway_arn
    }]}


def gateway_role_trust_document(account: str, gateway_arn: str,
                                engine_arn: str | None = None) -> dict:
    source_arns = [gateway_arn]
    if engine_arn:
        source_arns.append(engine_arn)
    return {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
        "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": account},
                      "ArnEquals": {"aws:SourceArn": source_arns if engine_arn else gateway_arn}},
    }]}


def canonical_policy_document(document) -> str:
    if isinstance(document, str):
        try:
            document = json.loads(document)
        except json.JSONDecodeError:
            document = json.loads(unquote(document))
    value = json.loads(json.dumps(document))
    statements = value.get("Statement", [])
    if isinstance(statements, dict):
        statements = [statements]
    value["Statement"] = sorted(statements, key=lambda item: item.get("Sid", ""))
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def deploy(args, session, who: dict, state_path: Path) -> None:
    if not args.reader_function_url:
        raise SystemExit("deploy requires --reader-function-url from the dedicated reader stack")
    if state_path.exists():
        raise SystemExit(f"State file already exists: {state_path}; use its recorded resources or a new explicitly reviewed state path")
    control = session.client("bedrock-agentcore-control", region_name=args.region)
    iam = session.client("iam")
    collision = collision_inventory(control, iam)
    assert_no_collisions(collision)
    reader_url = validate_reader_url(args.reader_function_url)
    lambda_client = session.client("lambda", region_name=args.region)
    reader_config = lambda_client.get_function_url_config(FunctionName=PREFIX + "reader")
    if reader_config.get("AuthType") != "AWS_IAM" or validate_reader_url(reader_config.get("FunctionUrl", "")) != reader_url:
        raise SystemExit("Reader Function URL does not match the supplied URL or is not AWS_IAM authenticated")
    if reader_config.get("FunctionArn", "").split(":")[4] != who["Account"]:
        raise SystemExit("Reader Function URL is not in the confirmed Issue 498 account")
    schema = prepare_openapi(reader_url)
    account = who["Account"]
    principal = current_principal_arn(who["Arn"], iam)
    gateway_role_trust = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"}, "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": account},
                      "ArnLike": {"aws:SourceArn": f"arn:aws:bedrock-agentcore:{args.region}:{account}:gateway/{GATEWAY_NAME}-*"}},
    }]}
    state = {"issue": 498, "region": args.region, "account": account, "readerUrl": reader_url,
             "sourceCallerArn": who["Arn"], "gatewayName": GATEWAY_NAME, "engineName": ENGINE_NAME,
             "roles": {}, "policies": []}
    write_state(state_path, state)

    engine = control.create_policy_engine(name=ENGINE_NAME, description="Issue 498 one-tool Cedar evaluation",
                                           clientToken=str(uuid.uuid4()), tags={"Issue": "498"})
    state["policyEngineId"] = engine["policyEngineId"]
    state["policyEngineArn"] = engine["policyEngineArn"]
    write_state(state_path, state)
    control.get_waiter("policy_engine_active").wait(policyEngineId=engine["policyEngineId"])

    gateway_role_arn = create_role(
        iam, GATEWAY_ROLE, gateway_role_trust, GATEWAY_POLICY,
        gateway_role_policy_document(args.region, account), state, state_path,
    )

    gateway = control.create_gateway(
        name=GATEWAY_NAME,
        description="Issue 498 single read-only Lambda Function URL OpenAPI target",
        clientToken=str(uuid.uuid4()),
        roleArn=gateway_role_arn,
        protocolType="MCP",
        authorizerType="AWS_IAM",
        tags={"Issue": "498", "Course": "amazon-bedrock-agentcore-operations"},
    )
    state.update({"gatewayId": gateway["gatewayId"], "gatewayArn": gateway["gatewayArn"], "gatewayUrl": gateway["gatewayUrl"]})
    write_state(state_path, state)
    gateway_ready = wait_status(lambda: control.get_gateway(gatewayIdentifier=gateway["gatewayId"]), {"READY"},
                                {"FAILED", "UPDATE_UNSUCCESSFUL"}, "Gateway")
    if (gateway_ready.get("gatewayArn") != gateway["gatewayArn"]
            or gateway_ready.get("name") != GATEWAY_NAME
            or gateway_ready.get("policyEngineConfiguration")):
        raise RuntimeError("New Gateway READY readback does not match its recorded ARN or is not unattached")

    # Tighten the service trust after the new Gateway ARN is known.
    verify_role(GATEWAY_ROLE, state["roles"][GATEWAY_ROLE], iam.get_role(RoleName=GATEWAY_ROLE)["Role"])
    iam.update_assume_role_policy(
        RoleName=GATEWAY_ROLE,
        PolicyDocument=json.dumps(gateway_role_trust_document(
            account, gateway["gatewayArn"], engine["policyEngineArn"]
        )),
    )
    role = iam.get_role(RoleName=GATEWAY_ROLE)["Role"]
    verify_role(GATEWAY_ROLE, state["roles"][GATEWAY_ROLE], role)
    trust_readback = role.get("AssumeRolePolicyDocument", {})
    if canonical_policy_document(trust_readback) != canonical_policy_document(
        gateway_role_trust_document(account, gateway["gatewayArn"], engine["policyEngineArn"])
    ):
        raise RuntimeError("Gateway role trust readback does not match the exact Gateway and Policy Engine ARNs")
    state["gatewayTrustScoped"] = True
    state["gatewayTrustEngineArnScoped"] = True
    write_state(state_path, state)

    iam.put_role_policy(
        RoleName=GATEWAY_ROLE,
        PolicyName=GATEWAY_POLICY,
        PolicyDocument=json.dumps(gateway_role_policy_document(
            args.region, account, engine["policyEngineArn"], gateway["gatewayArn"]
        )),
    )
    policy_readback = iam.get_role_policy(RoleName=GATEWAY_ROLE, PolicyName=GATEWAY_POLICY)["PolicyDocument"]
    expected_gateway_policy = gateway_role_policy_document(
        args.region, account, engine["policyEngineArn"], gateway["gatewayArn"]
    )
    if canonical_policy_document(policy_readback) != canonical_policy_document(expected_gateway_policy):
        raise RuntimeError("Gateway role inline policy readback does not match the four exact scoped grants")
    state["gatewayPolicyPermissionsScoped"] = True
    write_state(state_path, state)
    # Allow time for the newly scoped IAM permissions to propagate before the first attachment.
    time.sleep(30)
    update_gateway_mode(control, state, "LOG_ONLY", state_path, allow_unattached=True)

    finish_gateway_setup(args, session, state, state_path)


def finish_gateway_setup(args, session, state: dict, state_path: Path) -> None:
    control = session.client("bedrock-agentcore-control", region_name=args.region)
    iam = session.client("iam")
    if (state.get("targetId") or state.get("policies")
            or CALLER_A_ROLE in state.get("roles", {}) or CALLER_B_ROLE in state.get("roles", {})):
        raise SystemExit("Refusing to create target or caller roles when post-attach resources are already recorded")
    attachment = state.get("gatewayAttachment", {})
    if (attachment.get("verified") is not True
            or attachment.get("gatewayArn") != state.get("gatewayArn")
            or attachment.get("policyEngineArn") != state.get("policyEngineArn")
            or attachment.get("mode") != "LOG_ONLY"):
        raise SystemExit("Refusing to create target or caller roles without verified LOG_ONLY attachment state")
    gateway = control.get_gateway(gatewayIdentifier=state["gatewayId"])
    if (gateway.get("gatewayId") != state["gatewayId"]
            or gateway.get("gatewayArn") != state["gatewayArn"]
            or gateway.get("status") != "READY"
            or gateway.get("policyEngineConfiguration", {}).get("arn") != state["policyEngineArn"]
            or gateway.get("policyEngineConfiguration", {}).get("mode") != "LOG_ONLY"):
        raise SystemExit("Refusing to create target or caller roles: attachment readback changed")
    targets = collect_items(control, "list_gateway_targets", "items", gatewayIdentifier=state["gatewayId"])
    if targets:
        raise SystemExit("Refusing to create a duplicate target; reconcile the exact existing target read-only")
    for role_name in (CALLER_A_ROLE, CALLER_B_ROLE):
        if aws_call(lambda role_name=role_name: iam.get_role(RoleName=role_name), {"NoSuchEntity"}) is not None:
            raise SystemExit(f"Refusing to create caller role {role_name}; reconcile the existing role read-only")

    schema = prepare_openapi(validate_reader_url(state["readerUrl"]))

    target = control.create_gateway_target(
        gatewayIdentifier=state["gatewayId"],
        name=PREFIX + "reader",
        description="Read one bounded synthetic request completion event",
        clientToken=str(uuid.uuid4()),
        targetConfiguration={"mcp": {"openApiSchema": {"inlinePayload": schema}}},
        credentialProviderConfigurations=[{
            "credentialProviderType": "GATEWAY_IAM_ROLE",
            "credentialProvider": {"iamCredentialProvider": {"service": "lambda", "region": args.region}},
        }],
    )
    state["targetId"] = target["targetId"]
    write_state(state_path, state)
    wait_status(lambda: control.get_gateway_target(gatewayIdentifier=state["gatewayId"], targetId=target["targetId"]),
                {"READY"}, {"FAILED", "UPDATE_UNSUCCESSFUL", "SYNCHRONIZE_UNSUCCESSFUL"}, "OpenAPI target")

    principal = current_principal_arn(state["sourceCallerArn"], iam)
    account = state["account"]
    trust = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"AWS": f"arn:aws:iam::{account}:root"}, "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:PrincipalArn": principal}},
    }]}
    caller_policy = caller_policy_document(state["gatewayArn"])
    create_role(iam, CALLER_A_ROLE, trust, CALLER_POLICY, caller_policy, state, state_path)
    create_role(iam, CALLER_B_ROLE, trust, CALLER_POLICY, caller_policy, state, state_path)
    state["readyForToolsList"] = True
    write_state(state_path, state)
    print(json.dumps({"stateFile": str(state_path), "gatewayId": state["gatewayId"], "gatewayArn": state["gatewayArn"],
                      "gatewayUrl": state["gatewayUrl"], "policyEngineId": state["policyEngineId"],
                      "targetId": target["targetId"], "callerRoleArns": [state["roles"][CALLER_A_ROLE]["arn"], state["roles"][CALLER_B_ROLE]["arn"]],
                      "mode": "LOG_ONLY", "next": "Discover and record the exact read_request_log tool name, then run add-a-policy."}, indent=2))


def load_state(args, expected_caller_arn: str) -> dict:
    if not DEFAULT_STATE.exists():
        raise SystemExit(f"Issue 498 Gateway inventory not found: {DEFAULT_STATE}")
    state = json.loads(DEFAULT_STATE.read_text(encoding="utf-8"))
    if state.get("issue") != 498 or state.get("region") != args.region or state.get("account") != args.expected_account:
        raise SystemExit("State file Issue/account/region does not match this command")
    if state.get("sourceCallerArn") != expected_caller_arn:
        raise SystemExit("State file source caller ARN does not match --expected-caller-arn")
    if state.get("cleanupStarted"):
        raise SystemExit("Cleanup already started. Reconcile the remaining resources read-only.")
    if args.command in {"add-a-policy", "set-mode", "cleanup"}:
        if (not args.expected_gateway_id or args.expected_gateway_id != state.get("gatewayId")
                or not args.expected_policy_engine_id or args.expected_policy_engine_id != state.get("policyEngineId")):
            raise SystemExit("Supply the original --expected-gateway-id and --expected-policy-engine-id matching this inventory")
        if state.get("readyForToolsList") is not True:
            raise SystemExit("Gateway setup did not finish. Reconcile the inventory read-only.")
    return state


def resume_deploy(args, session, state: dict, state_path: Path) -> None:
    if not args.expected_gateway_role_id:
        raise SystemExit("resume-deploy requires the independently observed --expected-gateway-role-id")
    reader_url = validate_reader_url(args.reader_function_url)
    if reader_url != state.get("readerUrl"):
        raise SystemExit("Reader URL does not match the exact URL recorded in the Issue 498 inventory")
    if (state.get("issue") != 498 or state.get("region") != REGION
            or state.get("account") != args.expected_account
            or state.get("gatewayName") != GATEWAY_NAME
            or state.get("engineName") != ENGINE_NAME
            or set(state.get("roles", {})) != {GATEWAY_ROLE}
            or state.get("policies")
            or state.get("targetId")
            or state.get("gatewayAttachment")):
        raise SystemExit("State is not the expected unattached R3 partial deployment; refusing resume")
    role_record = state["roles"][GATEWAY_ROLE]
    if role_record.get("policyName") != GATEWAY_POLICY:
        raise SystemExit("Recorded Gateway role policy name does not match the fixed Issue 498 name")
    if not (state.get("gatewayTrustScoped") is True
            and state.get("gatewayPolicyPermissionsScoped") is True
            and state.get("gatewayId") and state.get("gatewayArn") and state.get("gatewayUrl")
            and state.get("policyEngineId") and state.get("policyEngineArn")):
        raise SystemExit("State lacks the exact recorded R3 Gateway, Policy Engine, or scoped permissions")

    control = session.client("bedrock-agentcore-control", region_name=args.region)
    iam = session.client("iam")
    lambda_client = session.client("lambda", region_name=args.region)

    reader_config = lambda_client.get_function_url_config(FunctionName=PREFIX + "reader")
    if (reader_config.get("AuthType") != "AWS_IAM"
            or validate_reader_url(reader_config.get("FunctionUrl", "")) != reader_url
            or reader_config.get("FunctionArn", "").split(":")[4] != state["account"]):
        raise SystemExit("Reader Function URL or account no longer matches the exact R3 inventory")

    engine = control.get_policy_engine(policyEngineId=state["policyEngineId"])
    if (engine.get("policyEngineId") != state["policyEngineId"]
            or engine.get("policyEngineArn") != state["policyEngineArn"]
            or engine.get("name") != ENGINE_NAME
            or engine.get("status") != "ACTIVE"
            or resource_tags(control, state["policyEngineArn"]).get("Issue") != "498"):
        raise SystemExit("Policy Engine identity, ACTIVE status, or Issue tag does not match the exact inventory")

    gateway = control.get_gateway(gatewayIdentifier=state["gatewayId"])
    if (gateway.get("gatewayId") != state["gatewayId"]
            or gateway.get("gatewayArn") != state["gatewayArn"]
            or gateway.get("gatewayUrl") != state["gatewayUrl"]
            or gateway.get("name") != GATEWAY_NAME
            or gateway.get("status") != "READY"
            or gateway.get("protocolType") != "MCP"
            or gateway.get("authorizerType") != "AWS_IAM"
            or gateway.get("roleArn") != role_record.get("arn")
            or resource_tags(control, state["gatewayArn"]).get("Issue") != "498"):
        raise SystemExit("Gateway identity, READY status, role, URL, or Issue tag does not match the exact inventory")
    gateway_policy_config = gateway.get("policyEngineConfiguration") or {}
    if gateway_policy_config:
        print(json.dumps({"readOnlyGatewayReadback": {
            "gatewayId": gateway.get("gatewayId"), "gatewayArn": gateway.get("gatewayArn"),
            "status": gateway.get("status"), "policyEngineConfiguration": gateway_policy_config,
        }}, indent=2))
        if gateway_policy_config.get("arn") == state["policyEngineArn"]:
            raise SystemExit("Policy Engine attachment is already visible; no UpdateGateway or resource creation was repeated")
        raise SystemExit("Gateway has an unexpected Policy Engine configuration; refusing resume")
    if (collect_items(control, "list_gateway_targets", "items", gatewayIdentifier=state["gatewayId"])
            or collect_items(control, "list_policies", "policies", policyEngineId=state["policyEngineId"])):
        raise SystemExit("Gateway target or Policy Engine policy already exists; refusing duplicate creation")

    caller_roles = {}
    for name in (CALLER_A_ROLE, CALLER_B_ROLE):
        caller_roles[name] = aws_call(lambda name=name: iam.get_role(RoleName=name), {"NoSuchEntity"})
    if any(caller_roles.values()):
        raise SystemExit("Caller A/B role already exists; refusing to continue the partial deployment")

    role_response = iam.get_role(RoleName=GATEWAY_ROLE)
    role = role_response["Role"]
    verify_role(GATEWAY_ROLE, role_record, role)
    if (role.get("RoleId") != args.expected_gateway_role_id
            or role.get("Arn") != role_record.get("arn")
            or {tag["Key"]: tag["Value"] for tag in role.get("Tags", [])}.get("Issue") != "498"):
        raise SystemExit("Gateway role ID, ARN, or Issue tag does not match the observed R3 role")
    inline_names = iam.list_role_policies(RoleName=GATEWAY_ROLE).get("PolicyNames", [])
    if inline_names != [GATEWAY_POLICY]:
        raise SystemExit("Gateway role does not have exactly the recorded Issue 498 inline policy")
    attached_managed = iam.list_attached_role_policies(RoleName=GATEWAY_ROLE).get("AttachedPolicies", [])
    if attached_managed:
        raise SystemExit("Gateway role has an unexpected attached managed policy; refusing trust update")
    inline = iam.get_role_policy(RoleName=GATEWAY_ROLE, PolicyName=GATEWAY_POLICY)["PolicyDocument"]
    expected_inline = gateway_role_policy_document(
        args.region, state["account"], state["policyEngineArn"], state["gatewayArn"]
    )
    if canonical_policy_document(inline) != canonical_policy_document(expected_inline):
        raise SystemExit("Gateway role's four inline grants differ from the exact reader/engine/Gateway scope")

    old_trust = gateway_role_trust_document(state["account"], state["gatewayArn"])
    exact_resume_trust = gateway_role_trust_document(
        state["account"], state["gatewayArn"], state["policyEngineArn"]
    )
    actual_trust = canonical_policy_document(role.get("AssumeRolePolicyDocument", {}))
    old_trust_json = canonical_policy_document(old_trust)
    exact_trust_json = canonical_policy_document(exact_resume_trust)
    if actual_trust == old_trust_json and not state.get("gatewayTrustEngineArnScoped"):
        update_trust = True
    elif actual_trust == exact_trust_json and state.get("gatewayTrustEngineArnScoped") is True:
        update_trust = False
    else:
        raise SystemExit("Gateway role trust is neither the recorded exact Gateway trust nor the recorded exact two-ARN trust")

    if update_trust:
        iam.update_assume_role_policy(
            RoleName=GATEWAY_ROLE,
            PolicyDocument=json.dumps(exact_resume_trust),
        )
        trust_readback = iam.get_role(RoleName=GATEWAY_ROLE)["Role"].get("AssumeRolePolicyDocument", {})
        if (canonical_policy_document(trust_readback) != exact_trust_json
                or iam.get_role(RoleName=GATEWAY_ROLE)["Role"].get("RoleId") != args.expected_gateway_role_id):
            raise SystemExit("Updated Gateway role trust or RoleId readback does not match the exact two-ARN scope")
        state["gatewayTrustEngineArnScoped"] = True
        write_state(state_path, state)

    update_gateway_mode(control, state, "LOG_ONLY", state_path, allow_unattached=True)
    finish_gateway_setup(args, session, state, state_path)


def caller_a_statement(state: dict, tool: str) -> str:
    acct = state["account"]
    principal_id = f"arn:aws:sts::{acct}:assumed-role/{CALLER_A_ROLE}"
    return (f'permit (principal == AgentCore::IamEntity::"{principal_id}", '
            f'action == AgentCore::Action::"{tool}", '
            f'resource == AgentCore::Gateway::"{state["gatewayArn"]}");')


def add_policy(args, session, state: dict, state_path: Path) -> None:
    tool = args.tool_name or ""
    if tool != PREFIX + "reader___read_request_log":
        raise SystemExit("Supply the s04-498-reader___read_request_log action from tools/list")
    if CALLER_A_ROLE not in state.get("roles", {}) or not state.get("gatewayArn"):
        raise SystemExit("Gateway and caller A role must exist before adding the Cedar policy")
    if state.get("policies"):
        raise SystemExit("A policy is already recorded in this inventory; refusing duplicate policy creation")
    statement = caller_a_statement(state, tool)
    control = session.client("bedrock-agentcore-control", region_name=args.region)
    result = control.create_policy(
        policyEngineId=state["policyEngineId"],
        name=CALLER_A_POLICY_NAME,
        description="Permit only caller A to use the discovered read_request_log action on the Issue 498 Gateway",
        definition={"cedar": {"statement": statement}},
        validationMode="FAIL_ON_ANY_FINDINGS",
        enforcementMode="ACTIVE",
        clientToken=str(uuid.uuid4()),
    )
    state["policies"].append({"policyId": result["policyId"], "policyArn": result["policyArn"], "toolName": tool})
    write_state(state_path, state)
    control.get_waiter("policy_active").wait(policyEngineId=state["policyEngineId"], policyId=result["policyId"])
    print(json.dumps({"policyId": result["policyId"], "status": result.get("status"), "caller": CALLER_A_ROLE,
                      "toolName": tool, "mode": "LOG_ONLY", "cedar": statement,
                      "note": "Caller B has no matching permit; LOG_ONLY records decisions and does not block its target call."}, indent=2))


def update_gateway_mode(control, state: dict, mode: str, state_path: Path,
                        allow_unattached: bool = False) -> None:
    if mode not in {"LOG_ONLY", "ENFORCE"}:
        raise SystemExit("Gateway mode must be LOG_ONLY or ENFORCE")
    current = control.get_gateway(gatewayIdentifier=state["gatewayId"])
    config = current.get("policyEngineConfiguration", {})
    if (current.get("gatewayId") != state["gatewayId"]
            or current.get("gatewayArn") != state.get("gatewayArn")
            or current.get("name") != GATEWAY_NAME
            or current.get("roleArn") != state.get("roles", {}).get(GATEWAY_ROLE, {}).get("arn")
            or current.get("authorizerType") != "AWS_IAM"):
        raise SystemExit("Gateway identity or required update fields do not match the recorded Issue 498 resource")
    if config.get("arn") != state.get("policyEngineArn"):
        if not (allow_unattached and not config
                and state.get("gatewayTrustScoped") is True
                and state.get("gatewayTrustEngineArnScoped") is True
                and state.get("gatewayPolicyPermissionsScoped") is True
                and state.get("policyEngineArn") and state.get("gatewayArn")):
            raise SystemExit("Gateway currently references a different policy engine or is not ready for the one-time attach")
        config = {"arn": state["policyEngineArn"]}
    update = {
        "gatewayIdentifier": state["gatewayId"],
        "name": current["name"],
        "roleArn": current["roleArn"],
        "authorizerType": current["authorizerType"],
    }
    for field in (
        "description", "protocolType", "protocolConfiguration", "authorizerConfiguration",
        "kmsKeyArn", "customTransformConfiguration", "interceptorConfigurations",
        "exceptionLevel", "wafConfiguration",
    ):
        if field in current and current[field] is not None:
            update[field] = current[field]
    update["policyEngineConfiguration"] = {**config, "mode": mode}
    control.update_gateway(**update)
    deadline = time.monotonic() + 300
    updated = None
    while time.monotonic() < deadline:
        updated = control.get_gateway(gatewayIdentifier=state["gatewayId"])
        if updated.get("status") in {"FAILED", "UPDATE_UNSUCCESSFUL"}:
            raise RuntimeError(f"Gateway mode update failed: {updated.get('statusReasons')}")
        if (updated.get("status") == "READY"
                and updated.get("policyEngineConfiguration", {}).get("arn") == state["policyEngineArn"]
                and updated.get("policyEngineConfiguration", {}).get("mode") == mode):
            break
        time.sleep(5)
    else:
        raise TimeoutError("Timed out waiting for Gateway mode readback")
    state["gatewayAttachment"] = {
        "verified": True,
        "gatewayArn": state["gatewayArn"],
        "policyEngineArn": state["policyEngineArn"],
        "mode": mode,
    }
    write_state(state_path, state)
    print(json.dumps({"gatewayArn": state["gatewayArn"], "policyEngineArn": state["policyEngineArn"],
                      "mode": mode, "status": updated["status"]}, indent=2))


def set_mode(args, session, state: dict, state_path: Path) -> None:
    control = session.client("bedrock-agentcore-control", region_name=args.region)
    update_gateway_mode(control, state, args.mode, state_path)


def wait_absent(read, label: str, timeout: int = 300) -> None:
    deadline = time.monotonic() + timeout
    missing = {"ResourceNotFoundException", "ResourceNotFound", "NoSuchEntity"}
    while time.monotonic() < deadline:
        try:
            result = read()
            if result is None:
                return
            status = result.get("status")
            if status == "DELETING":
                time.sleep(5)
                continue
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in missing:
                return
            raise
        time.sleep(5)
    raise TimeoutError(f"Timed out waiting for {label} to disappear")


def verify_role(name: str, record: dict, role: dict) -> None:
    if not record.get("roleId") or role.get("RoleId") != record["roleId"] or role.get("Arn") != record.get("arn"):
        raise SystemExit(f"Refusing to change {name}: ARN or creation RoleId is missing or different")
    if {tag["Key"]: tag["Value"] for tag in role.get("Tags", [])}.get("Issue") != "498":
        raise SystemExit(f"Refusing to change {name}: missing Issue 498 tag")
    expected = GATEWAY_POLICY if name == GATEWAY_ROLE else CALLER_POLICY
    if record.get("policyName") != expected:
        raise SystemExit(f"Refusing to change {name}: unexpected inline policy in inventory")


def check_role_policies(iam, name: str, record: dict, expected: dict | None) -> None:
    inline = iam.list_role_policies(RoleName=name)
    attached = iam.list_attached_role_policies(RoleName=name)
    if (inline.get("IsTruncated") or attached.get("IsTruncated") or attached["AttachedPolicies"]
            or inline["PolicyNames"] != [record["policyName"]]):
        raise SystemExit(f"Refusing to delete {name}: unexpected or incomplete policy inventory")
    if expected is not None:
        actual = iam.get_role_policy(RoleName=name, PolicyName=record["policyName"])["PolicyDocument"]
        if canonical_policy_document(actual) != canonical_policy_document(expected):
            raise SystemExit(f"Refusing to delete {name}: inline policy document changed")


def delete_role(iam, name: str, record: dict, expected: dict | None = None) -> None:
    verify_role(name, record, iam.get_role(RoleName=name)["Role"])
    check_role_policies(iam, name, record, expected)
    verify_role(name, record, iam.get_role(RoleName=name)["Role"])
    iam.delete_role_policy(RoleName=name, PolicyName=record["policyName"])
    verify_role(name, record, iam.get_role(RoleName=name)["Role"])
    iam.delete_role(RoleName=name)
    if aws_call(lambda: iam.get_role(RoleName=name), {"NoSuchEntity"}) is not None:
        raise RuntimeError(f"IAM role still exists after deletion: {name}")


def cleanup(args, session, state: dict, state_path: Path) -> None:
    if (state_path.parent / "harness-state.json").exists():
        raise SystemExit("Confirm Harness cleanup first. Keep harness-state.json.")
    if (set(state["roles"]) != {GATEWAY_ROLE, CALLER_A_ROLE, CALLER_B_ROLE}
            or not state.get("targetId") or not state.get("gatewayAttachment", {}).get("verified")
            or not isinstance(state.get("policies"), list)):
        raise SystemExit("Incomplete inventory. Check Gateway setup and cleanup records read-only.")
    control = session.client("bedrock-agentcore-control", region_name=args.region)
    iam = session.client("iam")
    gateway_id = state.get("gatewayId")
    expected = validate_cleanup_inventory(control, iam, state)
    state["cleanupStarted"] = True
    write_state(state_path, state)
    if gateway_id:
        if state.get("targetId"):
            aws_call(lambda: control.delete_gateway_target(gatewayIdentifier=gateway_id, targetId=state["targetId"]),
                     {"ResourceNotFoundException"})
            wait_absent(lambda: control.get_gateway_target(gatewayIdentifier=gateway_id, targetId=state["targetId"]), "Gateway target")
        aws_call(lambda: control.delete_gateway(gatewayIdentifier=gateway_id), {"ResourceNotFoundException"})
        wait_absent(lambda: control.get_gateway(gatewayIdentifier=gateway_id), "Gateway")

    if state.get("policyEngineId"):
        for policy in state.get("policies", []):
            aws_call(lambda policy=policy: control.delete_policy(policyEngineId=state["policyEngineId"], policyId=policy["policyId"]),
                     {"ResourceNotFoundException"})
            control.get_waiter("policy_deleted").wait(policyEngineId=state["policyEngineId"], policyId=policy["policyId"])
        for name in (CALLER_B_ROLE, CALLER_A_ROLE, GATEWAY_ROLE):
            delete_role(iam, name, state["roles"][name], expected[name])
        aws_call(lambda: control.delete_policy_engine(policyEngineId=state["policyEngineId"]),
                 {"ResourceNotFoundException"})
        control.get_waiter("policy_engine_deleted").wait(policyEngineId=state["policyEngineId"])

    if gateway_id:
        wait_absent(lambda: control.get_gateway(gatewayIdentifier=gateway_id), "Gateway final verification")
    for name in (CALLER_B_ROLE, CALLER_A_ROLE, GATEWAY_ROLE):
        if state.get("roles", {}).get(name):
            if aws_call(lambda name=name: iam.get_role(RoleName=name), {"NoSuchEntity"}) is not None:
                raise RuntimeError(f"IAM role remains after cleanup: {name}")
    leftovers = collision_inventory(control, iam)
    if leftovers["gatewayNameExists"] or leftovers["policyEngineNameExists"] or any(leftovers["roles"].values()):
        raise RuntimeError("Post-cleanup exact-name check found remaining resources: " + json.dumps(leftovers))
    state_path.unlink(missing_ok=True)
    state_path.with_suffix(state_path.suffix + ".tmp").unlink(missing_ok=True)
    print("Post-cleanup exact-name checks confirm the Issue 498 Gateway, policy engine, and roles are absent; reader and app stacks were not touched.")


def resource_tags(control, arn: str) -> dict:
    result = control.list_tags_for_resource(resourceArn=arn)
    return result.get("tags", {})


def validate_cleanup_inventory(control, iam, state: dict) -> dict:
    allowed_roles = {GATEWAY_ROLE, CALLER_A_ROLE, CALLER_B_ROLE}
    if set(state.get("roles", {})) - allowed_roles:
        raise SystemExit("State inventory contains an unexpected IAM role name")
    if state.get("gatewayName") != GATEWAY_NAME or state.get("engineName") != ENGINE_NAME:
        raise SystemExit("State inventory Gateway/policy-engine names do not match the fixed Issue 498 names")
    if len(state.get("policies", [])) > 1:
        raise SystemExit("State inventory contains more than the one expected Cedar policy")
    existing_names = collision_inventory(control, iam)
    if not state.get("gatewayId") and existing_names["gatewayNameExists"]:
        raise SystemExit("Refusing cleanup: an exact-name Gateway exists but is not recorded in the inventory")
    if not state.get("policyEngineId") and existing_names["policyEngineNameExists"]:
        raise SystemExit("Refusing cleanup: an exact-name policy engine exists but is not recorded in the inventory")
    for name, exists in existing_names["roles"].items():
        if exists and name not in state.get("roles", {}):
            raise SystemExit(f"Refusing cleanup: exact-name IAM role {name} is not recorded in the inventory")

    gateway = None
    if state.get("gatewayId"):
        if not state.get("policyEngineId") or not state.get("policyEngineArn"):
            raise SystemExit("Refusing cleanup: a recorded Gateway must have its recorded exact Policy Engine")
        gateway = aws_call(lambda: control.get_gateway(gatewayIdentifier=state["gatewayId"]), {"ResourceNotFoundException"})
        if gateway is None or gateway.get("gatewayId") != state["gatewayId"] or gateway.get("status") != "READY":
            raise SystemExit("Refusing cleanup: recorded Gateway is missing or not READY")
        if gateway is not None:
            if gateway.get("name") != GATEWAY_NAME or gateway.get("gatewayArn") != state.get("gatewayArn"):
                raise SystemExit("Refusing cleanup: Gateway ID does not resolve to the recorded Issue 498 name and ARN")
            if gateway.get("roleArn") != state.get("roles", {}).get(GATEWAY_ROLE, {}).get("arn"):
                raise SystemExit("Refusing cleanup: Gateway uses a role outside the recorded inventory")
            policy_engine_config = gateway.get("policyEngineConfiguration") or {}
            attached_engine_arn = policy_engine_config.get("arn")
            attachment_proof = state.get("gatewayAttachment")
            if attached_engine_arn:
                if attached_engine_arn != state.get("policyEngineArn"):
                    raise SystemExit("Refusing cleanup: Gateway references a different policy engine")
                if attachment_proof and (
                    attachment_proof.get("verified") is not True
                    or attachment_proof.get("gatewayArn") != state.get("gatewayArn")
                    or attachment_proof.get("policyEngineArn") != attached_engine_arn
                    or attachment_proof.get("mode") != policy_engine_config.get("mode")
                ):
                    raise SystemExit("Refusing cleanup: recorded Gateway attachment proof does not match readback")
                if (not attachment_proof
                        and (state.get("targetId") or state.get("policies")
                             or CALLER_A_ROLE in state.get("roles", {})
                             or CALLER_B_ROLE in state.get("roles", {}))):
                    raise SystemExit("Refusing cleanup: post-attach resources lack verified attachment proof")
            else:
                if attachment_proof:
                    raise SystemExit("Refusing cleanup: Gateway lost its recorded Policy Engine attachment")
                if (state.get("targetId") or state.get("policies")
                        or CALLER_A_ROLE in state.get("roles", {})
                        or CALLER_B_ROLE in state.get("roles", {})):
                    raise SystemExit("Refusing cleanup: unattached Gateway state contains post-attach resources")
            if resource_tags(control, gateway["gatewayArn"]).get("Issue") != "498":
                raise SystemExit("Refusing cleanup: Gateway lacks the Issue 498 resource tag")
            targets = collect_items(control, "list_gateway_targets", "items", gatewayIdentifier=state["gatewayId"])
            expected_id = state.get("targetId")
            if not attached_engine_arn and targets:
                raise SystemExit("Refusing cleanup: unattached Gateway unexpectedly has a target")
            if any(item.get("targetId") != expected_id or item.get("name") != PREFIX + "reader" for item in targets):
                raise SystemExit("Refusing cleanup: Gateway contains an unrecorded or unexpectedly named target")
            if expected_id and len(targets) != 1:
                raise SystemExit("Refusing cleanup: Gateway must have its one expected reader target")

    if state.get("policyEngineId"):
        engine = aws_call(lambda: control.get_policy_engine(policyEngineId=state["policyEngineId"]), {"ResourceNotFoundException"})
        if engine is None or engine.get("policyEngineId") != state["policyEngineId"] or engine.get("status") != "ACTIVE":
            raise SystemExit("Refusing cleanup: recorded Policy Engine is missing or not ACTIVE")
        if engine is not None:
            if engine.get("name") != ENGINE_NAME or engine.get("policyEngineArn") != state.get("policyEngineArn"):
                raise SystemExit("Refusing cleanup: policy engine ID does not resolve to the recorded Issue 498 name and ARN")
            if resource_tags(control, engine["policyEngineArn"]).get("Issue") != "498":
                raise SystemExit("Refusing cleanup: policy engine lacks the Issue 498 resource tag")
        policies = collect_items(control, "list_policies", "policies", policyEngineId=state["policyEngineId"])
        expected_policies = {item["policyId"]: item for item in state.get("policies", [])}
        if any(item.get("policyId") not in expected_policies or item.get("name") != CALLER_A_POLICY_NAME for item in policies):
            raise SystemExit("Refusing cleanup: policy engine contains an unrecorded or unexpectedly named policy")
        if len(policies) != len(expected_policies):
            raise SystemExit("Refusing cleanup: policy engine inventory changed")
        for policy in state.get("policies", []):
            existing = aws_call(lambda policy=policy: control.get_policy(policyEngineId=state["policyEngineId"], policyId=policy["policyId"]),
                                {"ResourceNotFoundException"})
            if (not existing or existing.get("name") != CALLER_A_POLICY_NAME
                    or existing.get("policyId") != policy["policyId"]
                    or existing.get("enforcementMode") != "ACTIVE"
                    or policy.get("toolName") != PREFIX + "reader___read_request_log"
                    or existing.get("definition", {}).get("cedar", {}).get("statement") != caller_a_statement(state, policy["toolName"])
                    or existing.get("policyEngineId") != state["policyEngineId"]
                    or existing.get("policyArn") != policy["policyArn"]
                    or existing.get("status") != "ACTIVE"):
                raise SystemExit("Refusing cleanup: policy ID does not match the recorded Issue 498 policy")

    expected = {}
    for name, record in state.get("roles", {}).items():
        existing = aws_call(lambda name=name: iam.get_role(RoleName=name), {"NoSuchEntity"})
        if existing is None:
            raise SystemExit(f"Refusing cleanup: recorded role {name} is missing")
        verify_role(name, record, existing["Role"])
        expected[name] = (gateway_role_policy_document(state["region"], state["account"],
                                                      state["policyEngineArn"], state["gatewayArn"])
                          if name == GATEWAY_ROLE else caller_policy_document(state["gatewayArn"]))
        check_role_policies(iam, name, record, expected[name])
    return expected


def main() -> int:
    args = parse_args()
    if (DEFAULT_STATE.is_symlink() or Path(os.environ.get("STATE_FILE", DEFAULT_STATE)).resolve() != DEFAULT_STATE
            or DEFAULT_STATE.with_suffix(".json.tmp").exists()):
        raise SystemExit("Check the original STATE_FILE and working directory before continuing")
    session = boto3.Session(region_name=args.region)
    who = identity(session, args.expected_account, args.expected_caller_arn, args.region)
    print(json.dumps({"account": who["Account"], "callerArn": who["Arn"], "region": args.region}))
    if args.command == "preflight":
        if DEFAULT_STATE.exists():
            raise SystemExit(f"State file already exists: {DEFAULT_STATE}")
        control = session.client("bedrock-agentcore-control", region_name=args.region)
        iam = session.client("iam")
        collision = collision_inventory(control, iam)
        print(json.dumps(collision, indent=2))
        assert_no_collisions(collision)
        if args.reader_function_url:
            print(json.dumps({"readerUrl": validate_reader_url(args.reader_function_url), "schemaReady": bool(prepare_openapi(validate_reader_url(args.reader_function_url)))}, indent=2))
        print("Read-only preflight passed; no resources changed.")
    elif args.command == "deploy":
        deploy(args, session, who, DEFAULT_STATE)
    else:
        state = load_state(args, args.expected_caller_arn)
        if state.get("sourceCallerArn") != who["Arn"]:
            raise SystemExit("Active caller ARN does not match the inventory creator")
        if args.command == "add-a-policy":
            add_policy(args, session, state, DEFAULT_STATE)
        elif args.command == "set-mode":
            set_mode(args, session, state, DEFAULT_STATE)
        elif args.command == "resume-deploy":
            resume_deploy(args, session, state, DEFAULT_STATE)
        else:
            cleanup(args, session, state, DEFAULT_STATE)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ClientError as exc:
        error = exc.response.get("Error", {})
        print(f"AWS request failed: {error.get('Code', 'Unknown')} — {error.get('Message', 'no message')}", file=sys.stderr)
        raise SystemExit(1)
