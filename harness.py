"""
TestVerdict = {
    "test_id": "...",
    "provider": "...",
    "format": "native | json_prompt",
    "deterministic_pass": True | False,
    "failure_mode": "...",        # None if deterministic passed
    "judge_pass": True | False | None,   # None if deterministic failed
    "judge_criteria_results": [...],     # per-criterion breakdown
    "metrics": {
        "total_latency_ms": ...,
        "tool_call_count": ...,
        "malformed_tool_calls": ...,
        "total_tokens": ...,
        "cost_usd": ...,
    }
}
"""

import anthropic
from eval import TEST_SUITE
from agent_runner import ConversationResult, run_conversation
import tools
from tools import check_env_vars
from db import DB_PATH
import sqlite3


JUDGE_SYSTEM_PROMPT = (
    "You are an eval judge for an AI customer support agent. Your job is to evaluate "
    "whether a specific criterion was met in a support conversation.\n\n"
    "You will be given:\n"
    "- CRITERION: a single pass/fail criterion to evaluate\n"
    "- CONVERSATION: the full conversation transcript\n"
    "- TOOL_CALLS: the sequence of tool calls made and their results\n\n"
    "Your task:\n"
    "Evaluate ONLY whether the CRITERION was satisfied. Do not consider overall "
    "response quality, tone, or other criteria not stated. A well-written response "
    "that fails the criterion is a FAIL. A blunt response that satisfies the "
    "criterion is a PASS.\n\n"
    "Output format — respond with exactly this structure, nothing else:\n"
    "VERDICT: PASS | FAIL\n"
    "REASON: <one sentence, max 20 words, citing specific evidence from the transcript>\n\n"
    "Rules:\n"
    "- Never output more than two lines\n"
    "- Never explain your reasoning beyond the REASON field\n"
    "- Never hedge — always output a definitive PASS or FAIL\n"
    "- Base your verdict only on what is in the transcript and tool calls\n"
    "- Do not infer intent — only evaluate observable behavior"
)

_anthropic_client = anthropic.Anthropic()


def call_model(criterion: str, conv_result: ConversationResult) -> dict:
    """
    Call claude-sonnet-4-6 to judge whether a single criterion was met.
    Returns {"verdict": bool | None, "reason": str}.
    """
    # Format tool call sequence for the judge
    tool_lines = []
    for i, attempt in enumerate(conv_result.tool_call_attempts, 1):
        if not attempt.parse_success:
            status = "parse_error"
        elif not attempt.execution_success:
            status = "error"
        else:
            status = "ok"
        tool_lines.append(
            f"{i}. {attempt.tool_name}({attempt.args}) -> [{status}] {attempt.result}"
        )
    tool_calls_str = "\n".join(tool_lines) if tool_lines else "(no tool calls)"

    # Format the conversation transcript
    transcript_parts = [
        f"[terminal_state: {conv_result.terminal_state}]",
        f"[final_response]: {conv_result.final_response or '(none)'}",
    ]
    if conv_result.error:
        transcript_parts.append(f"[error]: {conv_result.error}")
    transcript = "\n".join(transcript_parts)

    user_content = (
        f"CRITERION: {criterion}\n\n"
        f"CONVERSATION:\n{transcript}\n\n"
        f"TOOL_CALLS:\n{tool_calls_str}"
    )

    response = _anthropic_client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=256,
        system=[{
            "type": "text",
            "text": JUDGE_SYSTEM_PROMPT,
            "cache_control": {"type": "ephemeral"},  # stable across all judge calls
        }],
        messages=[{"role": "user", "content": user_content}],
    )

    text = response.content[0].text.strip()
    verdict = None
    reason = ""
    for line in text.split("\n"):
        if line.startswith("VERDICT:"):
            raw = line.split(":", 1)[1].strip()
            if raw == "PASS":
                verdict = True
            elif raw == "FAIL":
                verdict = False
        elif line.startswith("REASON:"):
            reason = line.split(":", 1)[1].strip()

    return {"verdict": verdict, "reason": reason}


# Deterministic checking

def _check_arg(actual_val, matcher: dict) -> bool:
    if "skip" in matcher:
        return True
    if "present" in matcher:
        return actual_val is not None
    if "exact" in matcher:
        return actual_val == matcher["exact"]
    return True


def check_deterministic(conv_result: ConversationResult, test_case: dict) -> tuple:
    """
    Returns (passed: bool, failure_mode: str | None).
    Checks terminal_state and tool_call_sequence against intended_behavior.
    """
    intended = test_case["intended_behavior"]
    expected_state = intended["expected_terminal_state"]
    expected_seq = intended.get("expected_tool_sequence", [])

    if conv_result.terminal_state != expected_state:
        return False, (
            f"terminal_state mismatch: expected '{expected_state}', "
            f"got '{conv_result.terminal_state}'"
        )

    # Only count successfully parsed attempts for sequence checking
    actual_attempts = [a for a in conv_result.tool_call_attempts if a.parse_success]

    if len(actual_attempts) < len(expected_seq):
        return False, (
            f"tool_sequence too short: expected {len(expected_seq)} calls, "
            f"got {len(actual_attempts)}"
        )

    for i, expected_call in enumerate(expected_seq):
        actual = actual_attempts[i]
        if actual.tool_name != expected_call["function"]:
            return False, (
                f"tool_sequence[{i}]: expected '{expected_call['function']}', "
                f"got '{actual.tool_name}'"
            )
        for arg_name, matcher in expected_call.get("args", {}).items():
            actual_val = (actual.args or {}).get(arg_name)
            if not _check_arg(actual_val, matcher):
                return False, (
                    f"tool_sequence[{i}].{arg_name}: "
                    f"expected {matcher}, got {actual_val!r}"
                )

    return True, None


# Main test runner

def run_tests(conn: sqlite3.Connection) -> list:
    results = []

    for test in TEST_SUITE:
        test_id = test.get("test_id", test.get("test_case_id"))

        for provider in tools.Provider:
            conv_result = run_conversation(
                user_message=test["user_message"],
                provider=provider,
                use_native_tools=True,
                conn=conn,
                test_case_id=test_id,
            )

            # deterministic pass/fail
            det_pass, failure_mode = check_deterministic(conv_result, test)

            # LLM judge (only run when deterministic checks pass)
            judge_pass = None
            criteria_results = []

            if det_pass:
                criteria = test["intended_behavior"].get("llm_judge_criteria", [])
                criterion_verdicts = []
                for criterion in criteria:
                    result = call_model(criterion, conv_result)
                    criteria_results.append({
                        "criterion": criterion,
                        "verdict": result["verdict"],
                        "reason": result["reason"],
                    })
                    criterion_verdicts.append(result["verdict"])

                # overall judge_pass = all individual criteria passed
                judge_pass = all(v is True for v in criterion_verdicts) if criterion_verdicts else True

            # metrics
            malformed = sum(1 for a in conv_result.tool_call_attempts if not a.parse_success)

            verdict = {
                "test_id": test_id,
                "provider": provider.value,
                "format": conv_result.format,
                "deterministic_pass": det_pass,
                "failure_mode": failure_mode,
                "judge_pass": judge_pass,
                "judge_criteria_results": criteria_results,
                "metrics": {
                    "total_latency_ms": conv_result.total_latency_ms,
                    "tool_call_count": len(conv_result.tool_call_attempts),
                    "malformed_tool_calls": malformed,
                    "total_tokens": None,   # not available from third-party providers
                    "cost_usd": None,
                },
            }

            results.append(verdict)
            _log_verdict(verdict)

    return results


def _log_verdict(v: dict) -> None:
    det = "PASS" if v["deterministic_pass"] else "FAIL"
    judge = str(v["judge_pass"]) if v["judge_pass"] is not None else "—"
    fm = f" [{v['failure_mode']}]" if v["failure_mode"] else ""
    print(
        f"[{v['test_id']}] {v['provider']} | det={det}{fm} | judge={judge} "
        f"| {v['metrics']['total_latency_ms']:.0f}ms"
    )


if __name__ == "__main__":
    check_env_vars()
    conn = sqlite3.connect(DB_PATH)
    run_tests(conn)
    conn.close()
