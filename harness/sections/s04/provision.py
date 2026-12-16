"""Explicit, issue-scoped provisioning for the S04 Issue 498 log reader.

This script never deploys on import. It supports a read-only preflight, creation
of a new reader stack, and deletion of that tagged reader stack. AWS credentials
come from the active boto3 credential chain (for example, the confirmed
CloudShell session); credential values are never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import boto3
from botocore.exceptions import ClientError


REGION = "ap-northeast-1"
APP_STACK = "s04-498-app"
APP_FUNCTION = "s04-498-app"
APP_ROLE_PREFIX = APP_STACK + "-FunctionRole-"
APP_SAMPLE_COMMIT = "3a3599121537bb83a9b7afd42162a8635aeee59b"
SAMPLE_OWNER = "aws-observability-sample-app"
READER_STACK = "s04-498-reader"
READER_FUNCTION = "s04-498-reader"
READER_ROLE = "s04-498-reader"
READER_LOG_GROUP = "/aws/lambda/s04-498-reader"
APP_LOG_GROUP = "/aws/lambda/s04-498-app"
ISSUE_TAG = {"Key": "Issue", "Value": "498"}
HERE = Path(__file__).resolve().parent


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight-app", "create-app", "cleanup-app", "preflight", "deploy-reader", "cleanup-reader"))
    parser.add_argument("--expected-account", required=True, help="12-digit account confirmed for Issue 498")
    parser.add_argument("--expected-caller-arn", required=True, help="Exact caller ARN from the independently recorded session")
    parser.add_argument("--expected-stack-id", help="Exact CloudFormation StackId recorded at creation; required for cleanup")
    parser.add_argument("--sample-app-dir", help="Pinned shared sample app checkout (create-app only)")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", REGION))
    return parser.parse_args()


def call_or_none(call, missing_codes: set[str]):
    try:
        return call()
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in missing_codes:
            return None
        raise


def stack_or_none(cfn, name: str):
    result = call_or_none(
        lambda: cfn.describe_stacks(StackName=name),
        {"ValidationError", "ResourceNotFoundException"},
    )
    if not result:
        return None
    stacks = result.get("Stacks", [])
    return stacks[0] if stacks else None


def verify_identity(session: boto3.Session, expected_account: str, expected_caller_arn: str, region: str) -> str:
    if not expected_account.isdigit() or len(expected_account) != 12:
        raise SystemExit("--expected-account must be a 12-digit AWS account ID")
    if region != REGION:
        raise SystemExit(f"Issue 498 is fixed to {REGION}; refusing region {region}")
    identity = session.client("sts", region_name=region).get_caller_identity()
    account = identity.get("Account", "")
    if account != expected_account:
        raise SystemExit(f"Caller account {account} does not match --expected-account")
    caller_arn = identity.get("Arn", "")
    if not expected_caller_arn or caller_arn != expected_caller_arn:
        raise SystemExit("Current caller ARN does not exactly match --expected-caller-arn")
    return caller_arn


def exact_log_group_exists(logs, name: str) -> bool:
    groups = logs.describe_log_groups(logGroupNamePrefix=name).get("logGroups", [])
    return any(item.get("logGroupName") == name for item in groups)


def lambda_or_none(lambda_client, function_name: str):
    return call_or_none(
        lambda: lambda_client.get_function(FunctionName=function_name),
        {"ResourceNotFoundException"},
    )


def function_url_exists(lambda_client, function_name: str, function_exists: bool) -> bool:
    if not function_exists:
        return False
    return call_or_none(
        lambda: lambda_client.get_function_url_config(FunctionName=function_name),
        {"ResourceNotFoundException"},
    ) is not None


def app_role_names(iam) -> list[str]:
    names = set()
    paginator = iam.get_paginator("list_roles")
    for page in paginator.paginate():
        for role in page.get("Roles", []):
            name = role.get("RoleName", "")
            if name.startswith(APP_ROLE_PREFIX):
                names.add(name)
    return sorted(names)


def inspect(cfn, iam, lambda_client, logs) -> dict:
    app = stack_or_none(cfn, APP_STACK)
    reader_stack = stack_or_none(cfn, READER_STACK)
    app_function = lambda_or_none(lambda_client, APP_FUNCTION)
    reader_function = lambda_or_none(lambda_client, READER_FUNCTION)
    app_role_list = app_role_names(iam)
    reader_role = call_or_none(lambda: iam.get_role(RoleName=READER_ROLE), {"NoSuchEntity"})
    return {
        "appStack": None if app is None else {
            "name": app.get("StackName"), "id": app.get("StackId"), "status": app.get("StackStatus"),
            "tags": app.get("Tags", []), "outputs": app.get("Outputs", [])
        },
        "readerStack": None if reader_stack is None else {
            "name": reader_stack.get("StackName"), "id": reader_stack.get("StackId"),
            "status": reader_stack.get("StackStatus"),
            "tags": reader_stack.get("Tags", []),
            "outputs": reader_stack.get("Outputs", []),
        },
        "appFunctionExists": app_function is not None,
        "appFunctionUrlExists": function_url_exists(lambda_client, APP_FUNCTION, app_function is not None),
        "appRoleNames": app_role_list,
        "appLogGroupExists": exact_log_group_exists(logs, APP_LOG_GROUP),
        "readerRoleExists": reader_role is not None,
        "readerFunctionExists": reader_function is not None,
        "readerFunctionUrlExists": function_url_exists(lambda_client, READER_FUNCTION, reader_function is not None),
        "readerLogGroupExists": exact_log_group_exists(logs, READER_LOG_GROUP),
        "reservedNames": {
            "appStack": APP_STACK, "appFunction": APP_FUNCTION, "appLogGroup": APP_LOG_GROUP,
            "appRolePrefix": APP_ROLE_PREFIX, "readerStack": READER_STACK,
            "readerFunction": READER_FUNCTION, "readerRole": READER_ROLE, "readerLogGroup": READER_LOG_GROUP,
        },
    }


def assert_app_names_free(state: dict) -> None:
    occupied = []
    if state["appStack"] is not None: occupied.append("app CloudFormation stack")
    if state["appFunctionExists"]: occupied.append("app Lambda function")
    if state["appFunctionUrlExists"]: occupied.append("app Lambda Function URL")
    if state["appRoleNames"]: occupied.append("app IAM role(s): " + ", ".join(state["appRoleNames"]))
    if state["appLogGroupExists"]: occupied.append("app CloudWatch log group")
    if state["readerStack"] is not None: occupied.append("reader CloudFormation stack")
    if state["readerFunctionExists"]: occupied.append("reader Lambda function")
    if state["readerFunctionUrlExists"]: occupied.append("reader Lambda Function URL")
    if state["readerRoleExists"]: occupied.append("reader IAM role")
    if state["readerLogGroupExists"]: occupied.append("reader CloudWatch log group")
    if occupied:
        raise SystemExit("Refusing app creation; reserved resource(s) already exist: " + "; ".join(occupied))


def assert_app_ready(state: dict) -> None:
    if state["appStack"] is None:
        raise SystemExit(f"Required pinned sample app stack {APP_STACK} is absent")
    if state["appStack"]["status"] != "CREATE_COMPLETE":
        raise SystemExit(f"Sample app stack must be newly created and CREATE_COMPLETE; found {state['appStack']['status']}")
    app_tags = {item.get("Key"): item.get("Value") for item in state["appStack"].get("tags", [])}
    if app_tags.get("SampleOwner") != SAMPLE_OWNER:
        raise SystemExit("Sample app stack does not carry the expected SampleOwner tag")
    if state["appFunctionExists"] is not True or state["appFunctionUrlExists"] is not True:
        raise SystemExit("Pinned app function or AWS_IAM Function URL is absent")
    if state["appLogGroupExists"] is not True or not state["appRoleNames"]:
        raise SystemExit("Pinned app log group or tagged execution role is absent")


def assert_reader_names_free(state: dict) -> None:
    assert_app_ready(state)
    occupied = [
        label for label, exists in (
            ("stack", state["readerStack"] is not None),
            ("IAM role", state["readerRoleExists"]),
            ("Lambda function", state["readerFunctionExists"]),
            ("Lambda Function URL", state["readerFunctionUrlExists"]),
            ("CloudWatch log group", state["readerLogGroupExists"]),
        ) if exists
    ]
    if occupied:
        raise SystemExit("Refusing to replace existing Issue 498 reader resource(s): " + ", ".join(occupied))


def load_template() -> tuple[str, str]:
    template_path = HERE / "reader" / "template.json"
    source_path = HERE / "reader" / "reader.py"
    template = json.loads(template_path.read_text(encoding="utf-8"))
    source = source_path.read_text(encoding="utf-8")
    if len(source) > 4096:
        raise SystemExit("reader/reader.py exceeds the CloudFormation inline-code parameter limit")
    return json.dumps(template, separators=(",", ":")), source


def sample_app_checkout(sample_app_dir: str) -> Path:
    root = Path(sample_app_dir).expanduser().resolve()
    if not root.is_dir():
        raise SystemExit("--sample-app-dir must point to the pinned sample-app checkout")
    revision = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if revision != APP_SAMPLE_COMMIT:
        raise SystemExit(f"Sample app HEAD {revision} is not pinned commit {APP_SAMPLE_COMMIT}")
    remote = subprocess.run(
        ["git", "-C", str(root), "remote", "get-url", "origin"],
        check=True, capture_output=True, text=True,
    ).stdout.strip().rstrip("/").removesuffix(".git")
    if remote.lower() != "https://github.com/toma1110/aws-observability-sample-app":
        raise SystemExit("Sample app origin does not match the approved repository")
    changed = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain", "--", "render_template.py", "template.json", "app.py"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if changed:
        raise SystemExit("Pinned sample app template/render/source files are modified; refusing to deploy")
    for name in ("render_template.py", "template.json", "app.py"):
        if not (root / name).is_file():
            raise SystemExit(f"Pinned sample app file is missing: {name}")
    return root


def render_pinned_sample_template(sample_app_dir: str) -> str:
    root = sample_app_checkout(sample_app_dir)
    with tempfile.TemporaryDirectory(prefix="s04-498-app-") as temporary:
        output = Path(temporary) / "rendered.json"
        result = subprocess.run(
            [sys.executable, str(root / "render_template.py"), str(output)],
            cwd=root, check=True, capture_output=True, text=True,
        )
        body = output.read_text(encoding="utf-8")
        parsed = json.loads(body)
        if parsed.get("Parameters", {}).get("StackPrefix", {}).get("AllowedPattern") != "[a-zA-Z][a-zA-Z0-9-]{2,30}":
            raise SystemExit("Pinned template StackPrefix parameter differs from expected sample-app definition")
        if parsed.get("Resources", {}).get("OrderFunction", {}).get("Properties", {}).get("FunctionName", {}).get("Ref") != "StackPrefix":
            raise SystemExit("Pinned template function-name parameter is unexpected")
        if parsed.get("Resources", {}).get("FunctionLogGroup", {}).get("Properties", {}).get("LogGroupName", {}).get("Fn::Sub") != "/aws/lambda/${StackPrefix}":
            raise SystemExit("Pinned template log-group parameter is unexpected")
        print(result.stdout.strip())
        return body


def app_stack_outputs(stack: dict) -> dict[str, str]:
    return {item["OutputKey"]: item["OutputValue"] for item in stack.get("outputs", [])}


def describe_exact_state(cfn, iam, lambda_client, logs) -> dict:
    return inspect(cfn, iam, lambda_client, logs)


def app_absent(state: dict, role_name: str | None = None) -> bool:
    roles = state["appRoleNames"]
    return (
        state["appStack"] is None
        and not state["appFunctionExists"]
        and not state["appFunctionUrlExists"]
        and not state["appLogGroupExists"]
        and not roles
        and (role_name is None or role_name not in roles)
    )


def reader_absent(state: dict) -> bool:
    return (
        state["readerStack"] is None
        and not state["readerRoleExists"]
        and not state["readerFunctionExists"]
        and not state["readerFunctionUrlExists"]
        and not state["readerLogGroupExists"]
    )


def create_app(cfn, iam, lambda_client, logs, state: dict, sample_app_dir: str) -> None:
    assert_app_names_free(state)
    template_body = render_pinned_sample_template(sample_app_dir)
    try:
        result = cfn.create_stack(
            StackName=APP_STACK,
            TemplateBody=template_body,
            Parameters=[{"ParameterKey": "StackPrefix", "ParameterValue": APP_STACK}],
            Capabilities=["CAPABILITY_IAM"],
            Tags=[{"Key": "SampleOwner", "Value": SAMPLE_OWNER}, ISSUE_TAG],
            OnFailure="ROLLBACK",
        )
        stack_id = result["StackId"]
        print(f"Create-only CloudFormation request accepted: {stack_id}")
        cfn.get_waiter("stack_create_complete").wait(StackName=APP_STACK)
        final_state = describe_exact_state(cfn, iam, lambda_client, logs)
        print(json.dumps(final_state, indent=2))
        assert_app_ready(final_state)
    except Exception as original:
        print(f"Original app creation error: {type(original).__name__}: {original}", file=sys.stderr)
        try:
            print("Exact post-failure resource state:", file=sys.stderr)
            print(json.dumps(describe_exact_state(cfn, iam, lambda_client, logs), indent=2), file=sys.stderr)
        except Exception as inspect_error:
            print(f"Post-failure inspection also failed: {type(inspect_error).__name__}: {inspect_error}", file=sys.stderr)
        print("No automatic retry or orphan deletion was attempted.", file=sys.stderr)
        raise


def cleanup_app(cfn, iam, lambda_client, logs, state: dict, expected_stack_id: str | None) -> None:
    stack = state["appStack"]
    if stack is None:
        if app_absent(state):
            print(f"{APP_STACK} stack and all exact app resources are absent; nothing to delete.")
            return
        raise SystemExit("App stack is absent but exact-name app resource(s) remain; refusing automatic orphan deletion. State: " + json.dumps(state, sort_keys=True))
    tags = {item.get("Key"): item.get("Value") for item in stack.get("tags", [])}
    if (not expected_stack_id or stack.get("id") != expected_stack_id
            or stack.get("name") != APP_STACK or tags.get("SampleOwner") != SAMPLE_OWNER
            or tags.get("Issue") != "498"):
        raise SystemExit("Refusing app deletion: check the recorded StackId, stack name, SampleOwner and Issue tags")
    outputs = app_stack_outputs(stack)
    if stack["status"] in {"CREATE_COMPLETE", "UPDATE_COMPLETE"}:
        expected = {"FunctionName": APP_FUNCTION, "LogGroupName": APP_LOG_GROUP}
        for key, value in expected.items():
            if outputs.get(key) != value:
                raise SystemExit(f"Refusing app deletion: stack output {key} is not the exact reserved name")
        role_name = outputs.get("RoleName", "")
        if not role_name.startswith(APP_ROLE_PREFIX):
            raise SystemExit("Refusing app deletion: execution-role output does not match the reserved app role prefix")
    else:
        role_name = None
    print(f"Deleting only SampleOwner-tagged pinned app stack {APP_STACK}; reader stack is outside this action.")
    try:
        cfn.delete_stack(StackName=stack["id"])
        cfn.get_waiter("stack_delete_complete").wait(StackName=stack["id"])
        final_state = describe_exact_state(cfn, iam, lambda_client, logs)
        print(json.dumps(final_state, indent=2))
        if not app_absent(final_state, role_name):
            raise SystemExit("Stack deletion completed but exact app resource(s) remain; keep evidence and investigate before any manual cleanup")
    except Exception as original:
        print(f"Original app cleanup error: {type(original).__name__}: {original}", file=sys.stderr)
        try:
            print("Exact post-cleanup resource state:", file=sys.stderr)
            print(json.dumps(describe_exact_state(cfn, iam, lambda_client, logs), indent=2), file=sys.stderr)
        except Exception as inspect_error:
            print(f"Post-cleanup inspection also failed: {type(inspect_error).__name__}: {inspect_error}", file=sys.stderr)
        print("No automatic orphan deletion or retry was attempted.", file=sys.stderr)
        raise


def deploy(cfn, iam, lambda_client, logs, state: dict) -> None:
    assert_reader_names_free(state)
    template_body, source = load_template()
    try:
        result = cfn.create_stack(
            StackName=READER_STACK,
            TemplateBody=template_body,
            Parameters=[{"ParameterKey": "ReaderCode", "ParameterValue": source}],
            Capabilities=["CAPABILITY_NAMED_IAM"],
            Tags=[ISSUE_TAG, {"Key": "Course", "Value": "amazon-bedrock-agentcore-operations"}],
            OnFailure="ROLLBACK",
        )
        print(f"Create-only CloudFormation request accepted: {result['StackId']}; waiting for CREATE_COMPLETE.")
        cfn.get_waiter("stack_create_complete").wait(StackName=READER_STACK)
        final_state = describe_exact_state(cfn, iam, lambda_client, logs)
        print(json.dumps(final_state, indent=2))
        if final_state["readerStack"] is None or final_state["readerStack"]["status"] != "CREATE_COMPLETE":
            raise SystemExit("Reader stack did not reach CREATE_COMPLETE")
    except Exception as original:
        print(f"Original reader creation error: {type(original).__name__}: {original}", file=sys.stderr)
        try:
            print("Exact post-failure resource state:", file=sys.stderr)
            print(json.dumps(describe_exact_state(cfn, iam, lambda_client, logs), indent=2), file=sys.stderr)
        except Exception as inspect_error:
            print(f"Post-failure inspection also failed: {type(inspect_error).__name__}: {inspect_error}", file=sys.stderr)
        print("No automatic retry or orphan deletion was attempted.", file=sys.stderr)
        raise


def cleanup_reader(cfn, iam, lambda_client, logs, state: dict, expected_stack_id: str | None) -> None:
    stack = state["readerStack"]
    if stack is None:
        if reader_absent(state):
            print(f"{READER_STACK} stack and all exact reader resources are absent; nothing to delete.")
            return
        raise SystemExit("Reader stack is absent but exact-name reader resource(s) remain; refusing automatic orphan deletion. State: " + json.dumps(state, sort_keys=True))
    tags = {item.get("Key"): item.get("Value") for item in stack.get("tags", [])}
    if (not expected_stack_id or stack.get("id") != expected_stack_id
            or tags.get("Issue") != "498" or stack.get("name") != READER_STACK):
        raise SystemExit("Refusing reader deletion: check the recorded StackId, stack name and Issue tag")
    print(f"Deleting only tagged stack {READER_STACK}; {APP_STACK} and its sample log remain intact.")
    try:
        cfn.delete_stack(StackName=stack["id"])
        cfn.get_waiter("stack_delete_complete").wait(StackName=stack["id"])
        final_state = describe_exact_state(cfn, iam, lambda_client, logs)
        print(json.dumps(final_state, indent=2))
        if not reader_absent(final_state):
            raise SystemExit("Stack deletion completed but exact reader resource(s) remain; retain evidence and investigate before manual cleanup")
    except Exception as original:
        print(f"Original reader cleanup error: {type(original).__name__}: {original}", file=sys.stderr)
        try:
            print("Exact post-cleanup resource state:", file=sys.stderr)
            print(json.dumps(describe_exact_state(cfn, iam, lambda_client, logs), indent=2), file=sys.stderr)
        except Exception as inspect_error:
            print(f"Post-cleanup inspection also failed: {type(inspect_error).__name__}: {inspect_error}", file=sys.stderr)
        print("No automatic orphan deletion or retry was attempted.", file=sys.stderr)
        raise


def main() -> int:
    args = parse_args()
    session = boto3.Session(region_name=args.region)
    caller_arn = verify_identity(session, args.expected_account, args.expected_caller_arn, args.region)
    print(json.dumps({"account": args.expected_account, "callerArn": caller_arn, "region": args.region}))
    cfn = session.client("cloudformation")
    iam = session.client("iam")
    lambda_client = session.client("lambda")
    logs = session.client("logs")
    state = inspect(cfn, iam, lambda_client, logs)
    print(json.dumps(state, indent=2))
    if args.command == "preflight-app":
        assert_app_names_free(state)
        print("Read-only app preflight passed. Both stacks and all exact reserved app/reader names are absent.")
    elif args.command == "create-app":
        if not args.sample_app_dir:
            raise SystemExit("create-app requires --sample-app-dir pointing to the pinned sample-app checkout")
        create_app(cfn, iam, lambda_client, logs, state, args.sample_app_dir)
    elif args.command == "cleanup-app":
        cleanup_app(cfn, iam, lambda_client, logs, state, args.expected_stack_id)
    elif args.command == "preflight":
        assert_reader_names_free(state)
        print("Read-only reader preflight passed. No resources were changed.")
    elif args.command == "deploy-reader":
        deploy(cfn, iam, lambda_client, logs, state)
    else:
        cleanup_reader(cfn, iam, lambda_client, logs, state, args.expected_stack_id)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ClientError as exc:
        error = exc.response.get("Error", {})
        print(f"AWS request failed: {error.get('Code', 'Unknown')} — {error.get('Message', 'no message')}", file=sys.stderr)
        raise SystemExit(1)
