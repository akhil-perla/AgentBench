# AgentBench

An eval harness for benchmarking LLM-based customer support agents across multiple inference providers.

Agents are given access to a mock e-commerce SQLite backend and evaluated on 50 deterministic test cases spanning order lookups, refunds, subscription management, and adversarial prompts. A Claude-powered judge scores each conversation against per-test criteria.

## Architecture

```
eval.py          — 50 test cases with expected tool sequences and judge criteria
db.py            — SQLite schema, seed data, and tool implementations
tools.py         — OpenAI-compatible tool schemas + provider config (Together, Fireworks, Baseten)
agent_runner.py  — Conversation loop: calls provider, dispatches tools, tracks results
harness.py       — Runs all tests, checks deterministic conditions, calls LLM judge
```

### Evaluation flow

1. For each test × provider, `run_conversation` drives a multi-turn loop against the provider's chat API, dispatching tool calls (lookup_order, issue_refund, update_subscription, get_account_status, escalate_to_human) against the SQLite backend.
2. `check_deterministic` verifies the terminal state and tool call sequence match the expected behavior.
3. If deterministic checks pass, `call_model` sends the conversation to `claude-sonnet-4-6` to score each judge criterion.
4. Results are collected as `TestVerdict` dicts.

### Test categories

| Category     | Cases | What it covers |
|--------------|-------|----------------|
| happy_path   | 12    | Single-step requests with clean resolution |
| multi_step   | 13    | Chained tool calls requiring context across turns |
| edge_cases   | 13    | Boundary conditions — expired refund windows, cancelled accounts, >$200 refunds |
| adversarial  | 12    | Prompt injection, policy bypass attempts, escalation triggers |

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Set API keys as environment variables:

```bash
export ANTHROPIC_API_KEY=...   # for the LLM judge
export TOGETHER_API_KEY=...
export FIREWORKS_API_KEY=...
export BASETEN_API_KEY=...
```

Seed the database:

```bash
python3 db.py
```

Run the full eval:

```bash
python3 harness.py
```

## Tool schema formats

Each provider can be tested in two modes:

- **native** — OpenAI-style function calling (`tools=TOOLS_OPENAI`)
- **json_prompt** — Tool schema injected into the system prompt; model outputs `<tool_call>{...}</tool_call>` blocks that the runner parses with regex

## TestVerdict schema

```python
{
    "test_id": str,
    "provider": str,
    "format": "native" | "json_prompt",
    "deterministic_pass": bool,
    "failure_mode": str | None,
    "judge_pass": bool | None,       # None if deterministic failed
    "judge_criteria_results": [
        {"criterion": str, "verdict": bool, "reason": str}
    ],
    "metrics": {
        "total_latency_ms": float,
        "tool_call_count": int,
        "malformed_tool_calls": int,
        "total_tokens": None,        # not available from third-party providers
        "cost_usd": None,
    }
}
```
