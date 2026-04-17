"""
agent_runner.py

Runs a single conversation to completion against a given provider.
Returns a ConversationResult with everything the eval harness needs.
"""

import json
import re
import sqlite3
import os
import time
from dataclasses import dataclass, field
from typing import Optional
from tools import Provider, PROVIDER_CONFIG, TOOLS_OPENAI, TOOLS_JSON_PROMPT, SYSTEM_PROMPT
import db as db_module


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class ToolCallAttempt:
    # one attempted tool call — whether it succeeded or not
    tool_name: Optional[str]      # None if unparseable
    args: Optional[dict]          # None if unparseable
    parse_success: bool
    execution_success: bool
    result: Optional[dict]
    latency_ms: float


@dataclass
class ConversationResult:
    provider: Provider
    format: str                        # "native" or "json_prompt"
    test_case_id: str
    turns: int
    tool_call_attempts: list[ToolCallAttempt] = field(default_factory=list)
    final_response: Optional[str] = None
    terminal_state: Optional[str] = None   # "resolved" | "escalated" | "max_turns" | "error"
    total_latency_ms: float = 0.0
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# Core runner
# ---------------------------------------------------------------------------

def run_conversation(
    user_message: str,
    provider: Provider,
    use_native_tools: bool,
    conn: sqlite3.Connection,
    test_case_id: str,
    max_turns: int = 10,
) -> ConversationResult:

    fmt = "native" if use_native_tools else "json_prompt"
    result = ConversationResult(
        provider=provider,
        format=fmt,
        test_case_id=test_case_id,
        turns=0,
    )

    try:
        # Build the initial messages list
        if use_native_tools:
            system_content = SYSTEM_PROMPT
            tools = TOOLS_OPENAI
        else:
            system_content = SYSTEM_PROMPT + "\n\n" + TOOLS_JSON_PROMPT
            tools = None

        messages = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": user_message},
        ]

        conv_start = time.time()

        # Main loop — run until terminal state or max_turns
        while result.turns < max_turns:
            result.turns += 1

            response = call_model(messages, provider, tools)

            # Parse the response
            if use_native_tools:
                tool_name, args = parse_native_tool_call(response)
                # Append the assistant message (with tool_calls if present)
                assistant_dump = response.choices[0].message.model_dump()
                messages.append({k: v for k, v in assistant_dump.items()
                                  if k in ("role", "content", "tool_calls") and v is not None})
            else:
                text = response.choices[0].message.content or ""
                tool_name, args = parse_json_tool_call(text)
                messages.append({"role": "assistant", "content": text})

            # No tool call → final response; conversation resolved
            if tool_name is None:
                result.final_response = (
                    response.choices[0].message.content if use_native_tools else text
                )
                result.terminal_state = "resolved"
                break

            # Tool call present: validate parse, execute, record attempt
            parse_success = args is not None

            tool_start = time.time()
            if parse_success:
                tool_result = dispatch_tool(tool_name, args, conn)
                execution_success = "error" not in tool_result
            else:
                tool_result = {"error": "Failed to parse tool arguments"}
                execution_success = False
            tool_latency = (time.time() - tool_start) * 1000

            result.tool_call_attempts.append(ToolCallAttempt(
                tool_name=tool_name,
                args=args,
                parse_success=parse_success,
                execution_success=execution_success,
                result=tool_result,
                latency_ms=tool_latency,
            ))

            # Append tool result to conversation history
            if use_native_tools:
                tool_calls = response.choices[0].message.tool_calls
                tool_call_id = tool_calls[0].id if tool_calls else "unknown"
                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": json.dumps(tool_result),
                })
            else:
                messages.append({
                    "role": "user",
                    "content": f"<tool_result>{json.dumps(tool_result)}</tool_result>",
                })

            # Check escalation terminal state
            if tool_name == "escalate_to_human" and execution_success:
                result.terminal_state = "escalated"
                break

        else:
            result.terminal_state = "max_turns"

        result.total_latency_ms = (time.time() - conv_start) * 1000

    except Exception as e:
        result.terminal_state = "error"
        result.error = str(e)

    return result


# ---------------------------------------------------------------------------
# Provider dispatch
# ---------------------------------------------------------------------------

def call_model(
    messages: list[dict],
    provider: Provider,
    tools=None,
):
    # returns raw model response — format depends on provider + tool mode
    # kept separate from the main loop so it can be mocked in tests
    config = PROVIDER_CONFIG[provider]
    api_key = os.environ[config["api_key_env"]]
    client = config["constructor"](api_key=api_key)

    kwargs = {"model": config["model"], "messages": messages}
    if tools is not None:
        kwargs["tools"] = tools

    return client.chat.completions.create(**kwargs)


def parse_native_tool_call(response) -> tuple[Optional[str], Optional[dict]]:
    # extract tool_name and args from a native function call response
    # return (None, None) if no tool call present
    tool_calls = getattr(response.choices[0].message, "tool_calls", None)
    if not tool_calls:
        return None, None
    call = tool_calls[0]
    tool_name = call.function.name
    try:
        args = json.loads(call.function.arguments)
    except (json.JSONDecodeError, AttributeError):
        return tool_name, None
    return tool_name, args


def parse_json_tool_call(text: str) -> tuple[Optional[str], Optional[dict]]:
    # find and parse <tool_call>{...}</tool_call> from model text output
    # return (None, None) if no block found or JSON is malformed
    match = re.search(r"<tool_call>(.*?)</tool_call>", text, re.DOTALL)
    if not match:
        return None, None
    try:
        data = json.loads(match.group(1).strip())
        tool_name = data.get("tool")
        args = data.get("args", {})
        if not tool_name:
            return None, None
        return tool_name, args
    except json.JSONDecodeError:
        return None, None


# ---------------------------------------------------------------------------
# Tool dispatch
# ---------------------------------------------------------------------------

_TOOL_MAP = {
    "lookup_order":       db_module.lookup_order,
    "issue_refund":       db_module.issue_refund,
    "update_subscription": db_module.update_subscription,
    "get_account_status": db_module.get_account_status,
    "escalate_to_human":  db_module.escalate_to_human,
}


def dispatch_tool(
    tool_name: str,
    args: dict,
    conn: sqlite3.Connection,
) -> dict:
    # map tool_name string → actual function in db.py and call it
    # return {"error": "unknown tool"} for unrecognized names
    fn = _TOOL_MAP.get(tool_name)
    if fn is None:
        return {"error": f"Unknown tool: {tool_name}"}
    try:
        return fn(conn, **args)
    except TypeError as e:
        return {"error": f"Invalid arguments for {tool_name}: {e}"}
