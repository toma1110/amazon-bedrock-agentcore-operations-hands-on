import json
import os
import re
import time

import boto3

REGION = os.environ["AWS_REGION"]
LOG_GROUP = os.environ["APP_LOG_GROUP"]
MAX_WINDOW_MS = 10 * 60 * 1000
MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000
REQUEST_ID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
logs = boto3.client("logs", region_name=REGION)


def response(status, body):
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(body, separators=(",", ":")),
    }


def handler(event, context):
    query = event.get("queryStringParameters") or {}
    request_id = query.get("request_id", "")
    if not REQUEST_ID_RE.fullmatch(request_id):
        return response(400, {"error": "request_id must be a UUID-shaped identifier"})
    try:
        start_ms = int(query["start_time_ms"])
        end_ms = int(query["end_time_ms"])
    except (KeyError, TypeError, ValueError):
        return response(400, {"error": "start_time_ms and end_time_ms are required integers"})
    now_ms = int(time.time() * 1000)
    if not (0 <= start_ms < end_ms <= now_ms):
        return response(400, {"error": "time range must be ordered and in the past"})
    if end_ms - start_ms > MAX_WINDOW_MS or start_ms < now_ms - MAX_AGE_MS:
        return response(400, {"error": "time range exceeds the 10-minute/7-day bound"})

    pattern = '{ $.event = "request_complete" && $.requestId = "' + request_id + '" }'
    try:
        matches = []
        next_token = None
        pages_read = 0
        # A tiny page size lets us detect duplicate completion events early;
        # pagination is still bounded so a noisy log cannot cause unbounded work.
        while pages_read < 10 and len(matches) < 2:
            request = {
                "logGroupName": LOG_GROUP,
                "startTime": start_ms,
                "endTime": end_ms,
                "filterPattern": pattern,
                "limit": 2,
            }
            if next_token:
                request["nextToken"] = next_token
            page = logs.filter_log_events(**request)
            pages_read += 1
            for item in page.get("events", []):
                try:
                    decoded = json.loads(item.get("message", ""))
                except (TypeError, json.JSONDecodeError):
                    continue
                if decoded.get("event") == "request_complete" and decoded.get("requestId") == request_id:
                    matches.append({
                        "timestamp": item.get("timestamp"),
                        "message": item.get("message"),
                        "logStreamName": item.get("logStreamName"),
                    })
                    if len(matches) >= 2:
                        break
            next_token = page.get("nextToken")
            if not next_token:
                break
    except Exception:
        return response(502, {"error": "CloudWatch Logs query failed"})

    if len(matches) > 1:
        return response(409, {"error": "multiple matching completion events; request is ambiguous"})
    if next_token:
        return response(503, {"error": "matching-event scan exceeded its bounded page limit"})
    if not matches:
        return response(404, {"error": "no matching completion event"})
    return response(200, {
        "requestId": request_id,
        "startTimeMs": start_ms,
        "endTimeMs": end_ms,
        "events": matches,
    })
