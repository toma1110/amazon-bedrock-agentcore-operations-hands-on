"""Direct, signed MCP probe for the S04 #498 Gateway."""
import argparse
import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit

import boto3
from botocore.credentials import Credentials
from mcp import ClientSession
from mcp_proxy_for_aws.client import aws_iam_streamablehttp_client

REGION = "ap-northeast-1"
GATEWAY_HOST_SUFFIX = ".gateway.bedrock-agentcore.ap-northeast-1.amazonaws.com"


def validate_gateway_url(value):
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.endswith(GATEWAY_HOST_SUFFIX)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/mcp")
    ):
        raise ValueError(
            "Gateway URL must be an HTTPS Tokyo AgentCore Gateway URL with no userinfo, "
            "port, query, or fragment, and an empty or /mcp path"
        )
    return value if parsed.path == "/mcp" else value.rstrip("/") + "/mcp"


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def main(args):
    endpoint = validate_gateway_url(args.gateway_url)
    if args.tool_name and not args.tool_name.endswith("___read_request_log"):
        raise ValueError("--tool-name must be the exact name ending in ___read_request_log")
    if not args.list_only:
        missing = [
            name
            for name in ("request_id", "start_time_ms", "end_time_ms")
            if getattr(args, name) is None
        ]
        if missing:
            raise ValueError("Missing call arguments: " + ", ".join("--" + name.replace("_", "-") for name in missing))

    sts = boto3.client("sts", region_name=REGION)
    assumed = sts.assume_role(
        RoleArn=args.role_arn,
        RoleSessionName="s04-498-probe-" + uuid.uuid4().hex[:8],
        DurationSeconds=900,
    )
    details = assumed["Credentials"]
    creds = Credentials(
        details["AccessKeyId"], details["SecretAccessKey"], details["SessionToken"]
    )
    session = boto3.Session(
        aws_access_key_id=details["AccessKeyId"],
        aws_secret_access_key=details["SecretAccessKey"],
        aws_session_token=details["SessionToken"],
        region_name=REGION,
    )
    caller = session.client("sts").get_caller_identity()
    print(json.dumps({"callerArn": caller["Arn"], "roleArn": args.role_arn}, indent=2))

    async with aws_iam_streamablehttp_client(
        endpoint=endpoint,
        aws_region=REGION,
        aws_service="bedrock-agentcore",
        credentials=creds,
    ) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as mcp:
            await mcp.initialize()
            if args.list_only:
                listed = await mcp.list_tools()
                tools = [tool.model_dump(mode="json") for tool in listed.tools]
                print(json.dumps({"tools": tools}, indent=2))
                return

            if args.tool_name:
                tool_name = args.tool_name
            else:
                listed = await mcp.list_tools()
                tools = [tool.model_dump(mode="json") for tool in listed.tools]
                matches = [t for t in listed.tools if t.name.endswith("___read_request_log")]
                if len(matches) != 1:
                    print(json.dumps({"tools": tools}, indent=2))
                    raise RuntimeError("Expected exactly one discovered read_request_log tool")
                tool = matches[0]
                tool_name = tool.name
                print(json.dumps({"toolName": tool.name, "inputSchema": tool.inputSchema}, indent=2))
            arguments = {
                "request_id": args.request_id,
                "start_time_ms": args.start_time_ms,
                "end_time_ms": args.end_time_ms,
            }
            call_context = {
                "callerArn": caller["Arn"],
                "roleArn": args.role_arn,
                "toolName": tool_name,
                "arguments": arguments,
            }
            print(json.dumps({**call_context, "toolCallStartedUtc": utc_now()}, indent=2), flush=True)
            try:
                result = await mcp.call_tool(tool_name, arguments=arguments)
            finally:
                print(json.dumps({**call_context, "toolCallFinishedUtc": utc_now()}, indent=2), flush=True)
            print(json.dumps(result.model_dump(mode="json"), indent=2, default=str))


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--role-arn", required=True)
    parser.add_argument("--gateway-url", default=os.environ.get("GATEWAY_URL"), required=not bool(os.environ.get("GATEWAY_URL")))
    parser.add_argument("--request-id", default=os.environ.get("REQUEST_ID"))
    parser.add_argument("--start-time-ms", type=int, default=os.environ.get("START_TIME_MS"))
    parser.add_argument("--end-time-ms", type=int, default=os.environ.get("END_TIME_MS"))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--list-only", action="store_true", help="List available tools without calling one")
    modes.add_argument("--tool-name", help="Call this exact discovered tool name without tools/list")
    args = parser.parse_args()
    if args.start_time_ms is not None:
        args.start_time_ms = int(args.start_time_ms)
    if args.end_time_ms is not None:
        args.end_time_ms = int(args.end_time_ms)
    return args


if __name__ == "__main__":
    try:
        asyncio.run(main(parse_args()))
    except Exception as exc:
        print(f"Probe stopped: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise
