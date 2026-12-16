"""Run one bounded, single-tool managed-Harness gate invocation.

The caller must supply the exact tool selector discovered from the dedicated
Gateway (for example ``@alias/full_tool_name``). This script never retries.
"""
import argparse
import json
import os
import re
import uuid

import boto3
from botocore.config import Config

REGION = "ap-northeast-1"
DEFAULT_MODEL_ID = "amazon.nova-lite-v1:0"
MODEL_IDS = (DEFAULT_MODEL_ID, "qwen.qwen3-coder-480b-a35b-v1:0")
MAX_TOKENS = 3000


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--harness-arn", default=os.environ.get("HARNESS_ARN"), required=not bool(os.environ.get("HARNESS_ARN")))
    p.add_argument("--request-id", default=os.environ.get("REQUEST_ID"), required=not bool(os.environ.get("REQUEST_ID")))
    p.add_argument("--start-time-ms", type=int, default=os.environ.get("START_TIME_MS"), required=not bool(os.environ.get("START_TIME_MS")))
    p.add_argument("--end-time-ms", type=int, default=os.environ.get("END_TIME_MS"), required=not bool(os.environ.get("END_TIME_MS")))
    p.add_argument("--allowed-tool", required=True, help="One exact @alias/tool_name selector discovered from the dedicated Gateway")
    p.add_argument("--expected-account", required=True)
    p.add_argument("--expected-caller-arn", required=True, help="Exact caller ARN recorded by the fresh preflight")
    p.add_argument("--gateway-arn", required=True, help="Exact dedicated Gateway ARN recorded by the fresh preflight")
    p.add_argument("--model-id", choices=MODEL_IDS, default=DEFAULT_MODEL_ID)
    p.add_argument("--state-file", default=os.path.join(os.path.dirname(__file__), "harness-state.json"))
    args = p.parse_args()
    if (not re.fullmatch(r"@gw/s04-498-reader___[^/\s]+", args.allowed_tool)
            or not args.allowed_tool.endswith("read_request_log") or len(args.allowed_tool) > 64):
        p.error("--allowed-tool must be the exact discovered @gw/s04-498-reader___...read_request_log selector (<=64 chars)")
    if args.start_time_ms <= 0 or args.end_time_ms <= args.start_time_ms:
        p.error("time range must be positive and end after start")
    try:
        uuid.UUID(args.request_id)
    except ValueError:
        p.error("--request-id must be the exact observed UUID")

    try:
        state = json.load(open(args.state_file, encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        p.error("owned Harness state is missing or unreadable; reconcile read-only")
    if (state.get("account") != args.expected_account or state.get("region") != REGION
            or state.get("harness_arn") != args.harness_arn
            or state.get("gateway_arn") != args.gateway_arn
            or state.get("model_id") != args.model_id
            or state.get("allowed_tool") != args.allowed_tool
            or state.get("harness_name") != "s04_498_harness"):
        p.error("arguments do not exactly match the recorded #498 Harness ownership state")
    if not args.harness_arn.startswith(f"arn:aws:bedrock-agentcore:{REGION}:{args.expected_account}:harness/"):
        p.error("Harness ARN is outside the exact expected account and region")
    policy = state.get("cedar_policy") or {}
    engine_id = state.get("policy_engine_id")
    engine_arn = state.get("policy_engine_arn", "")
    principal = f"arn:aws:sts::{args.expected_account}:assumed-role/{state.get('role_name', '')}"
    tool_name = args.allowed_tool.split("/", 1)[1]
    expected_statement = (
        f'permit (principal == AgentCore::IamEntity::"{principal}", '
        f'action == AgentCore::Action::"{tool_name}", '
        f'resource == AgentCore::Gateway::"{args.gateway_arn}");'
    )
    if (state.get("role_name") != "s04-498-harness-exec"
            or state.get("policy_mode") != "ENFORCE" or not engine_id
            or not engine_arn.startswith(f"arn:aws:bedrock-agentcore:{REGION}:{args.expected_account}:policy-engine/")
            or not engine_arn.endswith(f"/{engine_id}")
            or policy.get("name") != "s04_498_harness_read_request_log"
            or not policy.get("policy_id") or policy.get("engine_id") != engine_id
            or policy.get("statement") != expected_statement):
        p.error("exact ENFORCE Cedar permit is not recorded for this Harness, Gateway and tool; no invoke sent")

    session = boto3.Session(region_name=REGION)
    caller = session.client("sts", config=Config(retries={"total_max_attempts": 1})).get_caller_identity()["Arn"]
    if (caller != args.expected_caller_arn or args.expected_caller_arn.split(":")[4] != args.expected_account):
        p.error("current caller ARN differs from the exact preflight value")
    client = session.client("bedrock-agentcore", config=Config(retries={"total_max_attempts": 1}))
    session_id = str(uuid.uuid4())
    model_override = {"bedrockModelConfig": {
        "modelId": args.model_id, "apiFormat": "converse_stream",
        "maxTokens": MAX_TOKENS, "temperature": 0,
    }}
    print(json.dumps({"event": "invoke_started", "region": REGION,
                      "harnessArn": args.harness_arn, "runtimeSessionId": session_id,
                      "allowedTools": [args.allowed_tool], "maxIterations": 2,
                      "maxTokens": MAX_TOKENS, "model": model_override, "timeoutSeconds": 60}, sort_keys=True))
    response = client.invoke_harness(
        harnessArn=args.harness_arn,
        runtimeSessionId=session_id,
        allowedTools=[args.allowed_tool],
        timeoutSeconds=60,
        maxIterations=2,
        maxTokens=MAX_TOKENS,
        model=model_override,
        messages=[{
            "role": "user",
            "content": [{"text": (
                "Use only the configured read_request_log MCP tool. Call it exactly once with "
                f"request_id={args.request_id}, start_time_ms={args.start_time_ms}, "
                f"end_time_ms={args.end_time_ms}. Do not call any other tool. "
                "Return only the tool's factual result as JSON. Do not infer or add fields."
            )}],
        }],
    )
    for event in response["stream"]:
        print(json.dumps(event, default=str))


if __name__ == "__main__":
    main()
