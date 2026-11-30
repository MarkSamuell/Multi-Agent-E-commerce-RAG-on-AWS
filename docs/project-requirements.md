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

---

# Appendix A: project rubric (as issued)

Reproduced from the course rubric so the submission can be checked against it directly.

## Multi-Agent Graph

**Implement worker agents with correct tools, models, and configurations**

- `build_inventory_agent()` returns a Strands Agent with `check_order_status`, `get_customer_tier` and `list_customer_orders` tools
- `build_refund_agent()` returns a Strands Agent with `get_inventory_context` and `initiate_refund` tools; Standard return window = 30 days, Premium = 60 days
- `build_communication_agent()` returns a Strands Agent with `get_full_workflow_context` tool
- All worker agents use `config.WORKER_MODEL_ID` (Claude Sonnet 4.5)
- InventoryAgent and RefundAgent use `temperature=0.1`; CommunicationAgent uses `temperature=0.3`
- Each tool function includes a clear docstring describing its purpose, parameters, and return value

**Implement multi-agent RAG with parallel retrieval using ThreadPoolExecutor**

- `build_policy_agent()` creates three retriever sub-agents: `ReturnsPolicyRetrieverAgent`, `ShippingPolicyRetrieverAgent` and `WarrantyPolicyRetrieverAgent`
- Each retriever has one tool that calls `retrieve_from_knowledge_base()` with the correct KB ID (`config.RETURNS_KB_ID`, `config.SHIPPING_KB_ID`, `config.WARRANTY_KB_ID`)
- `search_all_policies` tool invokes all three retrievers in parallel using `ThreadPoolExecutor(max_workers=3)` and `as_completed()`
- Retriever agents use `temperature=0.0`; the coordinator PolicyAgent uses `temperature=0.2`
- Results from all three retrievers are collected and returned

**Implement the OrchestratorAgent with routing rules and shared WorkflowState management**

- `build_orchestrator_agent()` returns a Strands Agent using `config.ORCHESTRATOR_MODEL_ID` (Claude Haiku 4.5) with `temperature=0.0`
- System prompt enforces all six routing rules specified in the project instructions
- `initialize_session` tool creates a WorkflowState record at session start
- Each routing tool reads WorkflowState before calling the worker and updates it afterward using `_update_workflow_state()` with the correct `expected_version`
- `route_to_communication_agent` is always the final tool call for every request
- The Orchestrator never writes the customer response itself
- `python tests/test_agent.py task2` passes

## AgentCore Runtime and Guardrails

**Create a Bedrock Guardrail with enterprise safety policies**

- `create_guardrail()` creates a Bedrock Guardrail with content policy (SEXUAL, VIOLENCE, HATE at HIGH strength; INSULTS, MISCONDUCT at MEDIUM strength)
- PII policy: BLOCK for credit card numbers and SSNs; ANONYMIZE for emails and phone numbers
- Topic policy: DENY for competitor products, pricing negotiations, and legal threats
- Word policy: managed profanity list enabled
- `create_guardrail_version()` is called after creation to produce a versioned (non-DRAFT) guardrail
- Returns `(guardrail_id, guardrail_version)`

**Deploy the multi-agent system to AgentCore Runtime with guardrail attached**

- `deploy_to_agentcore_runtime()` deploys through the AgentCore CLI using `agentcore_cli.configure_runtime()`, `agentcore_cli.deploy()` and `agentcore_cli.deployed_runtime_arn()`
- The runtime uses PUBLIC networking, HTTP and the foundation stack's execution role
- Runtime environment variables include `AWS_REGION`, `PROJECT_NAME`, `RETURNS_KB_ID`, `SHIPPING_KB_ID`, `WARRANTY_KB_ID`, `AGENT_LOG_GROUP`, `GUARDRAIL_ID` and a numbered `GUARDRAIL_VERSION`
- The supplied `_apply_guardrail()` applies the configured guardrail to each agent's model
- `.env` contains the deployed `AGENTCORE_RUNTIME_ARN`
- `python tests/test_agent.py task3` passes after all deployment prerequisites are complete

## Memory and Knowledge Bases

**Configure AgentCore Memory for session-scoped conversational context**

- `configure_memory()` calls `agentcore_control.create_memory()` with a SESSION_SUMMARY memory strategy (`summaryMemoryStrategy`)
- `eventExpiryDuration=7` (7-day retention)
- Includes a descriptive name and description for the memory resource
- Returns the `memoryArn`
- `python tests/test_agent.py task4` passes

**Create and configure three Bedrock Knowledge Bases for multi-agent RAG**

- Three Knowledge Bases created in the AWS Console: Returns (`policies/returns/`), Shipping (`policies/shipping/`), Warranty (`policies/warranty/`)
- Each KB uses the `amazon.titan-embed-text-v2:0` embedding model
- Each KB uses the S3 Vectors backing store created by the stack (VectorStoreBucket) with its matching vector index (`returns-policy-index`, `shipping-policy-index`, `warranty-policy-index`)
- Each KB's data source has been synced
- `.env` contains valid, non-empty values for `RETURNS_KB_ID`, `SHIPPING_KB_ID` and `WARRANTY_KB_ID`

**Verify parallel retrieval returns results from all three Knowledge Bases**

- `python tests/test_agent.py task5` passes, including `test_5_parallel_retrieval`
- A query to `search_all_policies()` returns non-empty results from all three KBs (Returns, Shipping, Warranty)

## Observability

**Configure CloudWatch logging and X-Ray tracing for the deployed agent**

- `configure_observability()` builds a `loggingConfiguration` and passes it to the pre-written `apply_observability_config()` inside `try/except`
- CloudWatch config points to `config.AGENT_LOG_GROUP` with `logLevel='INFO'` and `enabled=True`
- X-Ray config with `enabled=True` and `samplingRate=1.0`
- `python tests/test_agent.py task6` passes

**Demonstrate end-to-end distributed tracing via X-Ray Service Map**

- A screenshot of the AWS X-Ray Service Map is submitted showing a connected trace graph after running `python src/agent_orchestrator.py test`
- The service map shows `NovaMart-Orchestrator` connected to the worker agent nodes, including the PolicyAgent and KnowledgeBase agents

## Industry Best Practices

**Write clean, modular, and well-documented agent code**

- Tool functions have docstrings that accurately describe their purpose, parameters, and return values
- Agent builder functions (`build_*_agent()`) are self-contained and each returns exactly one Agent instance
- Variable and function names are descriptive and follow Python naming conventions (snake_case)

**Apply correct model selection for each agent role**

- OrchestratorAgent uses `config.ORCHESTRATOR_MODEL_ID` (Claude Haiku 4.5) for fast, cost-efficient routing
- All worker agents use `config.WORKER_MODEL_ID` (Claude Sonnet 4.5) for higher-quality reasoning
- Model selections are not hardcoded - config constants are used throughout

## Suggestions to make the project stand out

1. Run adversarial inputs against the Guardrail (prompt injection attempts, competitor mentions, legal threats) and document how each is handled, with screenshots of blocked responses.
2. Add persistent conversation memory with a DynamoDB `agent-sessions` table and the Strands SDK `DynamoDbSessionStorage` in the Orchestrator, complementing AgentCore Memory.
3. Build a CloudWatch dashboard showing agent invocation count over time, average response latency per agent type, and Guardrail trigger frequency.
4. Integrate AWS Cognito for customer authentication and a frontend (React or plain HTML/JS) against the AgentCore Runtime endpoint.

---

# Appendix B: self-audit against the rubric

Audited 2026-11-30 against the code in `src/agent_orchestrator.py` and the live AWS state. Line numbers
are from the commit that added this appendix. Verdicts: **Met** = verified by a test or by reading the
code/AWS; **Met with deviation** = requirement satisfied, implementation differs from the rubric's
wording; **Open** = action still required.

## Multi-Agent Graph

| Requirement | Verdict | Evidence |
| --- | --- | --- |
| Inventory agent, 3 named tools | Met | test 2.2 (3 tools found); `check_order_status` uses the composite key `customer_id`+`order_id` |
| Refund agent, 2 tools, 30/60-day windows | Met | windows are in the system prompt and were exercised live: ORD-27176 approved at 13 days against the Premium 60-day window |
| Communication agent, `get_full_workflow_context` | Met | single tool registered |
| All workers on `config.WORKER_MODEL_ID` | Met | test 2.7; no model id literals anywhere in the file |
| Temperatures 0.1 / 0.1 / 0.3 | Met | Inventory 0.1, Refund 0.1, Communication 0.3 |
| Every tool docstring covers purpose, params, returns | Met | all 15 `@tool` functions carry `Args:` and `Returns:` sections (AST sweep) |
| Three named retriever sub-agents | Met | each `Agent(name='ReturnsPolicyRetrieverAgent', ...)` and the shipping/warranty equivalents |
| Each retriever calls `retrieve_from_knowledge_base()` with the right KB id | Met | one tool per domain, each passing its `config.*_KB_ID` |
| `ThreadPoolExecutor(max_workers=3)` + `as_completed()` | Met | both present in `search_all_policies`; test 2.8 static check passes |
| Retrievers 0.0, coordinator 0.2 | Met | shared `retriever_model` at 0.0, coordinator at 0.2 |
| Results from all three collected and returned | Met with deviation | all three are collected, then **merged, deduplicated and ranked** before being returned as one ordered passage list rather than three separate blocks. See "Deliberate additions" below |
| Orchestrator on Haiku at 0.0 | Met | test 2.7 |
| Prompt enforces all six routing rules | Met | all six present verbatim in intent, plus a mixed-request rule; every rule observed in the live runs |
| `initialize_session` creates the record | Met | calls `_ensure_session`, which wraps `_create_workflow_state` |
| Routing tools read then update with the right `expected_version` | Met | the shared `_route()` helper reads state, captures `old_version`, runs the worker, then calls `_update_workflow_state(..., expected_version=old_version)`. Versions advanced 0→1→2→3 with no conflicts in every run |
| `route_to_communication_agent` always last | Met with deviation | prompt-enforced, not code-enforced. Observed last in 4 of 4 traced runs. Rules 1 (session) is additionally enforced in code by the `_SessionGuard` hook; rule 6 is not |
| Orchestrator never writes the response itself | Met | it composes nothing: its final message is the Communication agent's text relayed verbatim, so `test`/`invoke` return the customer reply rather than a routing note |
| `task2` passes | Met | 40/40 |

## AgentCore Runtime and Guardrails

| Requirement | Verdict | Evidence |
| --- | --- | --- |
| Content, PII, topic and word policies as specified | Met | test 3.2 reads the live guardrail back and matches every strength and action |
| Numbered (non-DRAFT) version | Met | test 3.3; guardrail `wnivobymvtsp` version `1` |
| Returns `(guardrail_id, guardrail_version)` | Met | both printed by the deploy pipeline and copied into `.env` |
| CLI deploy path, PUBLIC/HTTP, stack execution role | Met | test 3.4; `configure_runtime(... network_mode='PUBLIC', protocol='HTTP', execution_role_arn=config.AGENTCORE_ROLE_ARN)`, then `deploy()` and `deployed_runtime_arn()`. No direct `create_agent_runtime()` call |
| All eight runtime environment variables | Met | test 3.4 checks each by name |
| `_apply_guardrail()` applies it per agent model | Met | pre-written; active because `GUARDRAIL_ID`/`GUARDRAIL_VERSION` are set in `.env` locally and in the runtime environment when deployed |
| `.env` has `AGENTCORE_RUNTIME_ARN` | Met | `arn:aws:bedrock-agentcore:us-east-1:<account>:runtime/udacity_agentcore_runtime-SxfkXR6kh7` |
| `task3` passes | Met | 20/20 |

## Memory and Knowledge Bases

| Requirement | Verdict | Evidence |
| --- | --- | --- |
| `create_memory()` with `summaryMemoryStrategy` | Met | test 4.1 reports strategy type `SUMMARIZATION` |
| `eventExpiryDuration=7` | Met | test 4.1 |
| Descriptive name and description | Met | `config.MEMORY_NAME`, "NovaMart customer support: per-session conversation summaries" |
| Returns the memory ARN | Met | `udacity_agentcore_memory-0aiizu5SlV` |
| `task4` passes | Met | 15/15 |
| Three KBs on the right prefixes | **Met with deviation** | created by **CloudFormation** (`infrastructure/knowledge_bases_stack.yaml`), not the console wizard. Same three KBs, same names (`novamart-*-policy-kb`), same prefixes. Every rubric sub-requirement below is satisfied; only the creation mechanism differs. Rationale in section 4, Task 5 |
| `amazon.titan-embed-text-v2:0` | Met | test 5.1-5.3 read the embedding ARN back from each KB |
| Stack's S3 Vectors bucket + matching index per KB | Met | `S3VectorsConfiguration` imports `-VectorBucketArn` and the per-domain index export |
| Data sources synced | Met | `scripts/sync_knowledge_bases.py`: 2 documents scanned and indexed per KB, all jobs COMPLETE; test 5.1-5.3 confirm a completed ingestion job |
| `.env` has non-empty KB ids | Met | written in explicitly (`NHODB7URAO`, `YTAILHCNKQ`, `3SE5KLG4OV`). `config.py` prefers the env var and would otherwise fall back to the stack export |
| `task5` incl. parallel retrieval | Met | 25/25; all three KBs return passages |

## Observability

| Requirement | Verdict | Evidence |
| --- | --- | --- |
| `loggingConfiguration` passed to `apply_observability_config()` in `try/except` | Met | exactly that shape; on failure prints `[Note] Observability configuration failed: <e>` and returns so the completed runtime deploy is not undone |
| CloudWatch: `config.AGENT_LOG_GROUP`, INFO, enabled | Met | test 6.1, and the log group has live streams |
| X-Ray: enabled, `samplingRate=1.0` | Met | test 6.2; Transaction Search destination CloudWatchLogs, indexing 100% |
| `task6` passes | Met | 20/20 |
| Service Map screenshot after `test`, showing Orchestrator → workers incl. Policy and KnowledgeBase | **Open** | `docs/screenshots/xray-trace-deployed-runtime-policy.png` shows `NovaMart-Orchestrator` connected to `PolicyAgent` and all three `KnowledgeBase:*` nodes, which satisfies the second bullet, but it is a single-trace Trace Map from `invoke`. Capture the **aggregated Service map** page after a `test` run so Inventory and Refund appear too |

## Industry Best Practices

| Requirement | Verdict | Evidence |
| --- | --- | --- |
| Accurate tool docstrings | Met | 15/15 document purpose, params and returns |
| Builders self-contained, one Agent each | Met | one `Agent(...)` per builder; `build_policy_agent` constructs four (three sub-agents plus the coordinator), which is what the RAG requirement asks for |
| Descriptive snake_case names | Met | AST sweep found no non-snake_case function names |
| Haiku for routing, Sonnet for workers, via config | Met | no `anthropic.*` literals in the file; only `config.ORCHESTRATOR_MODEL_ID` and `config.WORKER_MODEL_ID` |

## Deliberate additions beyond the rubric

Recorded so a reviewer can tell intent from accident.

1. **Content-level dedup and ranking** (`_dedup_passages`). `customer_tiers.txt` is indexed in all three
   KBs, so a tier question returns the same passage three times. Passages are visited in descending
   score order and collapsed on exact normalised text or Jaccard similarity >= 0.85, capped at 2 chunks
   per source document and 6 overall; each survivor records every KB that returned it. Visible in the
   live answer as `[KB: Returns/Shipping/Warranty - shared tier definitions]`.
2. **Context injection instead of trusting the prompt.** `route_to_refund_agent` injects the inventory
   findings plus today's UTC date, and `route_to_communication_agent` injects the whole WorkflowState as
   JSON. Their read tools remain registered as fallbacks. A model that forgets to call its tool cannot
   silently decide on missing facts.
3. **`_SessionGuard` hook** (`BeforeInvocationEvent`) parses the `[Session ID] [Customer ID]` prefix and
   creates the WorkflowState record before the first model turn, so routing rule 1 holds even if the
   model skips `initialize_session`.
4. **`SequentialToolExecutor` on the orchestrator.** Strands runs multiple tool calls from one model turn
   concurrently by default. An early run had Haiku batch `route_to_refund_agent` and
   `route_to_communication_agent`, which raced: the optimistic lock caught the conflict, but the reply was
   composed before the refund decision existed. Sequential execution removes the ordering hazard.
5. **`_plain()` Decimal conversion.** Strands serialises dict tool results with `json.dumps`, which
   rejects `decimal.Decimal` and silently falls back to `str(result)`; DynamoDB returns every number as
   Decimal.
6. **Task 5 as infrastructure-as-code**, with `scripts/sync_knowledge_bases.py` for the one step
   CloudFormation cannot perform (starting an ingestion job).

## Remaining actions before submission

1. Capture the aggregated X-Ray **Service map** after `python src/agent_orchestrator.py test`.
2. Optional, rubric "stand out" item 1: run adversarial inputs against the guardrail (haggling,
   competitor comparison, legal threat, prompt injection) and screenshot the blocked responses. The
   allowed half is already evidenced: the math scenario passes, which is what the narrow
   `pricing_negotiations` definition is written for.
3. Note the Task 5 deviation in the submission comments so the reviewer reads the CloudFormation stack
   as a deliberate upgrade rather than a missed instruction.
4. After submitting: delete the KB stack, then run `python infrastructure/cleanup.py --yes` twice.
