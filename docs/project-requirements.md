# NovaMart capstone: project requirements

Udacity School of AI, Course 3.3 (*Multi-Agent Systems and Protocol Integration on AWS*), Capstone 3.3.18.

**Authoritative starter:** https://github.com/udacity/cd14764-aws-agentic-c3-classroom/tree/main/project
(`project/starter/`). This file restates the brief, then maps every deliverable to the exact function,
test and AWS resource it depends on, verified against that repository on 2026-11-29.

> **Revision note.** The starter first dropped into this repo (2026-11-28) was an older revision:
> a plain S3 bucket for vectors, a direct `create_agent_runtime()` deploy with a placeholder zip,
> MCP protocol, a "compatibility patch" that faked the Task 4/6 test responses, and no
> `agentcore_cli.py` / `agent_observability.py`. The lesson text and the GitHub repo describe the newer
> revision documented here. On 2026-11-29 the repo was re-based onto upstream; the foundation stack
> deployed from the old template must be redeployed with the new one (see section 6).

---

## 1. Context

**Role:** Enterprise AI Solutions Architect at NovaMart, a fictional e-commerce company.

**Problem:** The support team handles thousands of daily requests (order status, returns and refunds,
policy questions). Agents manually look up orders, cross-reference policies and draft responses; the
process is slow, inconsistent and error-prone.

**Challenge:** Build the AI layer that, without human intervention: understands the request, gathers
information from multiple data sources, decides according to company policy and composes a professional
response, while routing each request type to the right specialist, enforcing safety guardrails and giving
full observability into every decision.

## 2. Product

Five Strands agents on Amazon Bedrock AgentCore in an Orchestrator -> Workers hierarchy, deployed to
AgentCore Runtime with Bedrock Guardrails, AgentCore Memory and CloudWatch/X-Ray.

| Agent | Model (`config.py`) | Temp | Role | Tools |
| --- | --- | --- | --- | --- |
| OrchestratorAgent | `ORCHESTRATOR_MODEL_ID` = Claude Haiku 4.5 | 0.0 | Routes requests, owns session lifecycle, never decides eligibility, never writes the final reply | `initialize_session`, `route_to_inventory_agent`, `route_to_policy_agent`, `route_to_refund_agent`, `route_to_communication_agent` |
| InventoryAgent | `WORKER_MODEL_ID` = Claude Sonnet 4.5 | 0.1 | Order and customer facts from DynamoDB; data gatherer only | `check_order_status`, `get_customer_tier`, `list_customer_orders` |
| PolicyAgent | Sonnet 4.5 | 0.2 | Multi-agent RAG coordinator; three retriever sub-agents (temp 0.0) in parallel via `ThreadPoolExecutor`, merged and deduplicated | `search_all_policies` (internally `retrieve_returns_policy`, `retrieve_shipping_policy`, `retrieve_warranty_policy`) |
| RefundAgent | Sonnet 4.5 | 0.1 | Return eligibility: Standard 30-day window, Premium 60-day window | `get_inventory_context`, `initiate_refund` |
| CommunicationAgent | Sonnet 4.5 | 0.3 | Always last; reads full WorkflowState, writes the customer-facing text | `get_full_workflow_context` |

The diagrams say "Claude 3 Haiku / Sonnet"; `config.py` pins Haiku 4.5 and Sonnet 4.5 and the tests only
check the substrings `haiku` / `sonnet`. Use the `config.py` constants.

### Orchestrator routing rules (enforced in its system prompt)

| # | Trigger | Action |
| --- | --- | --- |
| 1 | Every request | `initialize_session` first |
| 2 | Order status / return / refund | `route_to_inventory_agent` then `route_to_refund_agent` |
| 3 | Policy meaning (windows, rates, terms) | `route_to_policy_agent` |
| 4 | Account questions ("what is my tier?") | `route_to_inventory_agent` only, never Policy |
| 5 | Math / calculation | No specialist; Orchestrator -> Communication |
| 6 | Every request, last | `route_to_communication_agent`; Orchestrator never writes the reply itself |

### Request flow scenarios (Task 7)

| Scenario | Example | Path |
| --- | --- | --- |
| Order / return | `I want to return my order ORD-27176` (CUST-001) | Orchestrator -> Inventory -> Refund -> Communication |
| Policy question | `What is the return policy for premium customers?` | Orchestrator -> Policy (3 parallel KB retrievers) -> Communication |
| Math | `How much are 5 items at $29.99 with 10% off?` | Orchestrator -> Communication only |

### Shared WorkflowState (DynamoDB `udacity-agentcore-workflow-state`, PK `session_id`, TTL 24 h)

Fields: `session_id`, `customer_id`, `version` (optimistic-locking counter), `created_at`, `ttl`, then one
column per agent (`inventory_agent`, `policy_agent`, `refund_agent`, `communication_agent`) written by the
matching `route_to_*` tool. Pre-written helpers, not to be modified: `_create_workflow_state`,
`_read_workflow_state`, `_update_workflow_state(session_id, updates, expected_version)` (conditional write
on `version`, retried after a fresh read on conflict).

## 3. Deliverables

| # | Deliverable | Verified by |
| --- | --- | --- |
| 1 | `src/agent_orchestrator.py` with every TODO implemented (Tasks 2, 3, 4, 6) | `python tests/test_agent.py all` = 120/120 |
| 2 | Three Bedrock Knowledge Bases on the stack's S3 Vectors indexes, data sources synced (Task 5) | `task5` |
| 3 | Populated `.env`: KB IDs, `AGENTCORE_RUNTIME_ARN`, `GUARDRAIL_ID`, `GUARDRAIL_VERSION` | `python config.py` |
| 4 | Screenshot: `test_agent.py all` showing 120 points | manual |
| 5 | Screenshot: X-Ray Service Map after `python src/agent_orchestrator.py test`, showing `NovaMart-Orchestrator` -> workers (-> Knowledge Base) | manual |

## 4. Tasks, mapped to code and tests

Task numbering follows the starter README; there is no Task 1 in the student scope. Point values are
from `tests/test_agent.py` (total 120).

### Task 2: multi-agent graph (40 pts)

Implement the five `build_*_agent()` functions. The `@tool` decorator is imported from
`agent_observability`, not `strands`: it is Strands' `@tool` wrapped so each call becomes an X-Ray
subsegment. `build_agent_graph()` (pre-written) builds all five and calls `_apply_guardrail()`.

| Test | Pts | Assertion |
| --- | --- | --- |
| 2.1 / 2.3 / 2.5 | 5 each | Inventory, Policy, Orchestrator builders return an `Agent` |
| 2.2 / 2.4 / 2.6 | 5 each | exactly 3 / 1 / 5 tools |
| 2.7 | 10 | Orchestrator model id contains `haiku`, Inventory `sonnet` |
| 2.8 | 0 | static check: `search_all_policies` uses `ThreadPoolExecutor` |

### Task 3: guardrail and runtime (20 pts)

`create_guardrail()` via `bedrock.create_guardrail()`: content filters SEXUAL/VIOLENCE/HATE HIGH,
INSULTS/MISCONDUCT MEDIUM (input and output); PII CREDIT_DEBIT_CARD_NUMBER + US_SOCIAL_SECURITY_NUMBER
BLOCK, EMAIL + PHONE ANONYMIZE; three DENY topics covering `config.GUARDRAIL_BLOCKED_TOPICS` with
`tierConfig={'tierName': 'STANDARD'}` and top-level `crossRegionConfig={'guardrailProfileIdentifier':
'us.guardrail.v1:0'}`; "pricing negotiations" defined as haggling / changing an advertised price and
explicitly excluding arithmetic on a stated price and discount (the Classic tier blocked the math
scenario); managed PROFANITY list; blocked input/output messages. Then `create_guardrail_version()` and
return `(id, numbered_version)`.

`deploy_to_agentcore_runtime()`: pre-written code stages `src/*.py` + `config.py` + `pyproject.toml` into
`build/runtime/`. Student part: build `runtime_env` (AWS_REGION, PROJECT_NAME, RETURNS_KB_ID,
SHIPPING_KB_ID, WARRANTY_KB_ID, AGENT_LOG_GROUP, GUARDRAIL_ID, GUARDRAIL_VERSION) ->
`agentcore_cli.configure_runtime(env_vars=..., network_mode='PUBLIC', protocol='HTTP',
execution_role_arn=config.AGENTCORE_ROLE_ARN)` -> `agentcore_cli.deploy()` (runs `agentcore deploy -y`,
CDK stack `AgentCore-udacity-default`) -> `agentcore_cli.deployed_runtime_arn()`. Pre-written code then
waits for READY. The same `agent_orchestrator.py` is the runtime's HTTP entry point (`serve` mode); the
guardrail is attached by `_apply_guardrail()` reading the two env vars. **No direct
`create_agent_runtime()` call.**

| Test | Pts | Assertion |
| --- | --- | --- |
| 3.1 | 5 | guardrail named `config.GUARDRAIL_NAME` exists |
| 3.2 | 5 | `get_guardrail` shows the exact strengths, PII actions, 3 DENY topics (name+definition contain `competitor`, `pricing`, `legal`), PROFANITY list |
| 3.3 | 3 | `GUARDRAIL_VERSION` is numeric, not DRAFT |
| 3.4 | 7 | runtime READY, `networkMode PUBLIC`, `serverProtocol HTTP`, all 8 env vars present, `GUARDRAIL_ID` matches `.env` |

### Task 4: memory (15 pts)

`configure_memory()`: `agentcore_control.create_memory(name=config.MEMORY_NAME, description=...,
eventExpiryDuration=7, memoryStrategies=[{'summaryMemoryStrategy': {'name': 'SessionSummary',
'namespaces': ['/summaries/{actorId}/{sessionId}']}}], clientToken=uuid4)`. Pre-written code polls
`get_memory` until ACTIVE (5-minute deadline) and returns the ARN.

| Test | Pts | Assertion |
| --- | --- | --- |
| 4.1 | 5+5+5 | memory whose id starts with `config.MEMORY_NAME` is ACTIVE, has a `SUMMARIZATION` strategy, `eventExpiryDuration == 7` |

### Task 5: Knowledge Bases (5 pts) — done as a CloudFormation stack here

The brief says console; this repo does it as infrastructure-as-code (`infrastructure/knowledge_bases_stack.yaml`
+ `scripts/sync_knowledge_bases.py`), which the rubric accepts because every Task 5 check reads live KB
state (`get_knowledge_base`, `list_ingestion_jobs`, `retrieve`), not how it was created. Same three KBs,
same names (`novamart-*-policy-kb`, so `cleanup.py` still finds them), same data bucket and S3 Vectors
bucket, differing only in prefix and index.

| Setting | Returns | Shipping | Warranty |
| --- | --- | --- | --- |
| Data bucket / prefix | Policy Bucket, `policies/returns/` | `policies/shipping/` | `policies/warranty/` |
| Embedding model | `amazon.titan-embed-text-v2:0`, 1024-dim FLOAT32 | same | same |
| Vector store | `S3_VECTORS` on the stack's bucket ARN | same | same |
| Vector index (imported) | `returns-policy-index` | `shipping-policy-index` | `warranty-policy-index` |
| Export | `udacity-agentcore-ReturnsKbId` | `-ShippingKbId` | `-WarrantyKbId` |

`config.py` reads those exports when the `.env` keys are blank, so `.env` needs no KB entries. One
service role (`udacity-agentcore-kb-role`): `bedrock:InvokeModel` on Titan v2, `s3:ListBucket/GetObject`
on the policy bucket, `s3vectors:*Vectors/GetIndex/...` on the vector bucket and its indexes, trust policy
scoped with `aws:SourceAccount` + `aws:SourceArn`. Data sources use `DataDeletionPolicy: DELETE` so the
vectors go when the stack does. CloudFormation cannot start an ingestion job, so after deploy run the sync
script once; it starts one job per data source and polls to COMPLETE.

Deploy order: foundation stack -> `knowledge_bases_stack.yaml` (stack `udacity-agentcore-kbs`) -> sync ->
`task5`. Teardown order reverses it; `cleanup.py` would also delete the KBs by name, so delete the KB
stack first to keep CloudFormation's view consistent.

| Test | Pts | Assertion |
| --- | --- | --- |
| 5.1-5.3 | 0 | each KB id set, KB ACTIVE, embedding model contains `titan-embed-text-v2`, at least one COMPLETE ingestion job |
| 5.4 | 5 | `retrieve` returns non-empty results from all three KBs |

### Task 6: observability (20 pts)

`configure_observability()`: build `logging_configuration = {'cloudWatchConfig': {'logGroupName':
config.AGENT_LOG_GROUP, 'logLevel': 'INFO', 'enabled': True}, 'xRayConfig': {'enabled': True,
'samplingRate': 1.0}}` and pass it to the pre-written `apply_observability_config(runtime_arn,
logging_configuration)` inside `try/except`. That helper enables CloudWatch Transaction Search at the
sampling percentage, creates the log group, and stores `AGENT_LOG_GROUP`, `AGENT_LOG_LEVEL`,
`AGENT_LOG_TO_CLOUDWATCH`, `AGENT_TRACING_ENABLED`, `AGENT_TRACE_SAMPLING_RATE` as runtime env vars
(applied by a second `agentcore deploy -y` in pipeline step 5).

| Test | Pts | Assertion |
| --- | --- | --- |
| 6.1 | 10 | runtime env `AGENT_LOG_GROUP` == config, `AGENT_LOG_LEVEL` INFO, `AGENT_LOG_TO_CLOUDWATCH` true; log group exists |
| 6.2 | 10 | runtime env `AGENT_TRACING_ENABLED` true, `AGENT_TRACE_SAMPLING_RATE` 1.0; X-Ray `get_trace_segment_destination` == CloudWatchLogs; indexing rule at 100% |
| 6.3 | 0 | informational: recent traces present |

### Task 7: end-to-end submission

`python src/agent_orchestrator.py deploy` (6 steps: graph, guardrail, CLI deploy, memory, observability +
second deploy, optional Gateway) -> `python tests/test_agent.py all` screenshot (120) -> `python
src/agent_orchestrator.py test` (prints a trace id per scenario) -> CloudWatch -> X-Ray traces -> Service
map, "Last 5 minutes", screenshot of `NovaMart-Orchestrator` -> workers chain.

### Task 8: clean up (after submission)

`python infrastructure/cleanup.py` (dry run) then `--yes`. Deletes KBs + their data sources and console
roles, the `AgentCore-udacity-default` stack (runtime + memory), the guardrail, policy bucket contents,
the foundation stack (tables, buckets, S3 Vectors bucket and indexes, role, log group), runtime log
groups. Run twice; `--disable-transaction-search` to switch Transaction Search back off.

## 5. Grading notes (verified against upstream tests)

Every Task 3-6 check reads real state from AWS: `get_guardrail`, `get_agent_runtime` (status, network,
protocol, env vars), `list_memories`/`get_memory`, `retrieve` per KB, `describe_log_groups`,
`xray.get_trace_segment_destination` / `get_indexing_rules`. The old revision's compatibility patch that
faked Task 4/6 responses is gone. Consequence: Tasks 3, 4 and 6 (55 pts) cannot pass until the runtime is
deployed with the CLI and all three KB IDs are set, which is why the README says deploy only after Tasks
2-6 and Task 5 are complete.

## 6. Infrastructure (`infrastructure/starter_stack.yaml`, stack `udacity-agentcore`, us-east-1)

Deploy with `--capabilities CAPABILITY_NAMED_IAM`; stack name is hardcoded in `seed_data.py` and the
`config.py` export prefix. Then `python infrastructure/seed_data.py` (deterministic order ids, so
`ORD-27176` for CUST-001 exists).

| Resource | Name / export | Notes |
| --- | --- | --- |
| DynamoDB | `udacity-agentcore-orders` (PK `customer_id`, SK `order_id`), `-customers`, `-workflow-state` | on-demand |
| S3 | `udacity-agentcore-policy-docs-<acct>-<uuid>` (`-PolicyBucket`) | KB source docs under `policies/` |
| **S3 Vectors** | `AWS::S3Vectors::VectorBucket` `udacity-agentcore-vectors-<acct>-<uuid>` (`-VectorBucket`, `-VectorBucketArn`) + three `AWS::S3Vectors::Index` (`-ReturnsVectorIndex` etc.; 1024-dim float32, cosine, `AMAZON_BEDROCK_TEXT` non-filterable) | selected in the KB wizard |
| IAM | `udacity-agentcore-agentcore-role` (`-AgentCoreRoleArn`) | trusts bedrock + bedrock-agentcore; includes `cloudformation:ListExports/DescribeStacks`, `sts:GetCallerIdentity` (runtime imports `config.py`), `bedrock:GetGuardrail`, X-Ray, AgentCore Memory event APIs |
| CloudWatch Logs | `/aws/bedrock/agentcore/udacity-agentcore` (`-AgentLogGroup`), 14 days | |

Student-created, outside the stack: guardrail `udacity-agentcore-guardrail` (+ version), CDK stacks
`CDKToolkit` and `AgentCore-udacity-default` (runtime), AgentCore Memory `config.MEMORY_NAME`, three KBs
with console-created service roles, CloudWatch Transaction Search (account-level setting). The KBs and
Transaction Search are the standing-cost items. Track in `.kiro/context.md` section 5.

## 7. Prerequisites

Python 3.12 (runtime match); Node.js 20+; `npm install -g @aws/agentcore@0.30.0` (uninstall the Python
`bedrock-agentcore-starter-toolkit` if present, same command name); `uv` (the CLI downloads arm64 wheels
with it); IAM for Bedrock, AgentCore, DynamoDB, S3, S3 Vectors, CloudFormation, CloudWatch, X-Ray, plus
`cloudformation:*`, `iam:PassRole` and CDK bootstrap roles.

## 8. Out of scope / not graded

- Deploy step 6 (AgentCore Gateway): optional extension, skipped unless `ORDERS_FUNCTION` /
  `POLICY_FUNCTION` / `CUSTOMERS_FUNCTION` Lambdas exist; no points.
- Never modify: `config.py`, `tests/test_agent.py`, `infrastructure/*` as shipped (this repo adds its own
  `knowledge_bases_stack.yaml`), `src/agent_utils.py`, `src/agent_observability.py`, `src/agentcore_cli.py`,
  `src/bedrock_kb_retrieval.py`, `src/demo.py`, `agentcore/`, and the pre-written sections of
  `agent_orchestrator.py`.

## 9. Repo hygiene: CLI-written files

`agentcore deploy` writes the AWS account id into `agentcore/agentcore.json` (execution role ARN, env
vars) and `agentcore/aws-targets.json`, and regenerates `agentcore/cdk/package-lock.json`. Those three
are committed at the upstream template values and flagged `git update-index --skip-worktree`, so the
deployed values stay local and never reach GitHub. Consequences:

- `git status` will not show changes to them; `git ls-files -v agentcore | grep '^S'` lists the flag.
- A fresh clone has the templates only; the first `python src/agent_orchestrator.py deploy` regenerates
  the local values.
- To edit the tracked template on purpose: `git update-index --no-skip-worktree <file>`, edit, commit,
  re-apply the flag.
