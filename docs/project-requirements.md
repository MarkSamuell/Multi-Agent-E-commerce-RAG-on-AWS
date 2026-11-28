# NovaMart capstone: project requirements

Udacity School of AI, Course 3.3 (*Multi-Agent Systems and Protocol Integration on AWS*), Capstone 3.3.18.
This file restates the brief, then maps every deliverable to the exact function, test, and AWS resource
it depends on, as verified against the starter kit in this repo on 2026-11-28.

---

## 1. Context

**Role:** Enterprise AI Solutions Architect at NovaMart, a fictional e-commerce company.

**Problem:** The support team handles thousands of daily requests (order status, returns and refunds,
policy questions). Agents manually look up orders, cross-reference policies, and draft responses. The
process is slow, inconsistent, and error-prone.

**Challenge:** Build the AI layer that, without human intervention:

1. understands the customer's request,
2. gathers information from multiple data sources,
3. decides according to company policy,
4. composes a professional response,

while routing each request type to the right specialist, enforcing enterprise safety guardrails, and
giving full observability into every decision.

## 2. Product

A five-agent system on Amazon Bedrock AgentCore with the Strands Agents SDK, in an Orchestrator -> Workers
hierarchy. Deployed to AgentCore Runtime with Bedrock Guardrails, session memory, and CloudWatch/X-Ray.

| Agent | Model (`config.py`) | Temp | Role | Tools |
| --- | --- | --- | --- | --- |
| OrchestratorAgent | `ORCHESTRATOR_MODEL_ID` = Claude Haiku 4.5 | 0.0 | Routes requests, owns session lifecycle, never decides eligibility, never writes the final reply | `initialize_session`, `route_to_inventory_agent`, `route_to_policy_agent`, `route_to_refund_agent`, `route_to_communication_agent` |
| InventoryAgent | `WORKER_MODEL_ID` = Claude Sonnet 4.5 | 0.1 | Fetches order and customer facts from DynamoDB; data gatherer only | `check_order_status`, `get_customer_tier`, `list_customer_orders` |
| PolicyAgent | Sonnet 4.5 | 0.2 | Multi-agent RAG coordinator; fans out to three retriever sub-agents in parallel (`ThreadPoolExecutor(max_workers=3)`), merges and dedups | `search_all_policies` (internally: `retrieve_returns_policy`, `retrieve_shipping_policy`, `retrieve_warranty_policy`) |
| RefundAgent | Sonnet 4.5 | 0.1 | Applies return eligibility: Standard 30-day window, Premium 60-day window | `get_inventory_context`, `initiate_refund` |
| CommunicationAgent | Sonnet 4.5 | 0.3 | Always the last step; reads full WorkflowState, composes customer-facing text | `get_full_workflow_context` |

> The diagrams and starter README say "Claude 3 Haiku / Sonnet". `config.py` lines 33 and 36 actually pin
> `us.anthropic.claude-haiku-4-5-20251001-v1:0` and `us.anthropic.claude-sonnet-4-5-20250929-v1:0`.
> `tests/test_agent.py` only checks for the substrings `haiku` and `sonnet`, so either generation passes.
> Use the `config.py` constants; do not hardcode model IDs.

### Orchestrator routing rules (must be enforced in its system prompt)

| # | Trigger | Action |
| --- | --- | --- |
| 1 | Every request | Call `initialize_session` first |
| 2 | Order status / return / refund | `route_to_inventory_agent` then `route_to_refund_agent` |
| 3 | Policy meaning (windows, rates, terms) | `route_to_policy_agent` |
| 4 | Account questions ("what is my tier?", "am I premium?") | `route_to_inventory_agent`, **never** `route_to_policy_agent` |
| 5 | Math / calculation | Answer directly, no worker routing |
| 6 | Every request, last step | `route_to_communication_agent`; the Orchestrator never writes the final reply itself |

### Request flow scenarios (from `diagrams/request-flow-scenarios.png`)

| Scenario | Example | Path |
| --- | --- | --- |
| 1. Order / return | "I want to return my order ORD-12345" | Orchestrator -> Inventory (`check_order_status`, `get_customer_tier`) -> Orchestrator -> Refund (`get_inventory_context`, `initiate_refund`) -> Orchestrator -> Communication |
| 2. Policy question | "What is the return policy for premium customers?" | Orchestrator -> Policy (3 KB retrievers in parallel) -> Orchestrator -> Communication |
| 3. Math | "How much are 5 items at $29.99 with 10% off?" | Orchestrator answers directly -> Communication |

### Shared WorkflowState (DynamoDB `udacity-agentcore-workflow-state`, PK `session_id`, TTL 24 h)

| Field | Type | Written by |
| --- | --- | --- |
| `session_id` | String (PK) | Orchestrator (`initialize_session`) |
| `customer_id` | String | Orchestrator |
| `version` | Number | All agents; optimistic-locking counter incremented on each write |
| `created_at` | String ISO-8601 UTC | Orchestrator |
| `ttl` | Number, Unix epoch | Orchestrator (24 h after creation) |
| `inventory_agent` | String | `route_to_inventory_agent` |
| `policy_agent` | String | `route_to_policy_agent` |
| `refund_agent` | String | `route_to_refund_agent` |
| `communication_agent` | String | `route_to_communication_agent` |

The three helpers are pre-written and must not be modified: `_create_workflow_state`,
`_read_workflow_state`, `_update_workflow_state(session_id, updates, expected_version)` (conditional
write on `version`, retries after a fresh read on conflict).

## 3. Deliverables

| # | Deliverable | Where it lives | Verified by |
| --- | --- | --- | --- |
| 1 | `src/agent_orchestrator.py` with every TODO implemented (Tasks 2, 3, 4, 6) | this repo | `python tests/test_agent.py all` |
| 2 | Three Bedrock Knowledge Bases, created in the console, data sources synced (Task 5) | AWS account | `python tests/test_agent.py task5` |
| 3 | Populated `.env`: KB IDs, `AGENTCORE_RUNTIME_ARN`, `GUARDRAIL_ID`, `GUARDRAIL_VERSION` | local, gitignored; submitted separately | `python config.py` |
| 4 | X-Ray Service Map screenshot of one end-to-end request through the multi-agent system (Task 6/7) | `docs/` (to be added) | manual |

## 4. Tasks, mapped to code and tests

Task numbering follows the starter README; there is no Task 1 in the student scope.

### Task 2: multi-agent graph (`src/agent_orchestrator.py` lines 271-620)

Implement the five `build_*_agent()` functions and their tools. The test checks:

| Test | Points | Assertion |
| --- | --- | --- |
| 2.1 | 5 | `build_inventory_agent()` returns an `Agent` |
| 2.2 | 5 | InventoryAgent has exactly 3 tools |
| 2.3 | 5 | `build_policy_agent()` returns an `Agent` |
| 2.4 | 5 | PolicyAgent has exactly 1 tool (`search_all_policies`) |
| 2.5 | 5 | `build_orchestrator_agent(inventory, refund, policy, comm)` returns an `Agent` |
| 2.6 | 5 | Orchestrator has exactly 5 tools |
| 2.7 | 10 | Orchestrator model id contains `haiku`; Inventory model id contains `sonnet` |

TODO sites: Inventory 279-317, Refund 333-369, Policy 386-471, Communication 487-507, Orchestrator 525-615.
`search_all_policies` must fan out via `ThreadPoolExecutor` to the three retriever sub-agents, each calling
`retrieve_from_knowledge_base` / `format_kb_results` from `src/bedrock_kb_retrieval.py` against
`config.RETURNS_KB_ID` / `SHIPPING_KB_ID` / `WARRANTY_KB_ID`, then merge and deduplicate by relevance.

Manual check: `python tests/test_agent.py task2`, then `python src/agent_orchestrator.py chat` and walk the
three scenarios above.

### Task 3: guardrail and AgentCore Runtime (lines 623-742)

`create_guardrail()` (TODO at 645) via `bedrock.create_guardrail()`:

- Content filters: SEXUAL, VIOLENCE, HATE at HIGH; INSULTS, MISCONDUCT at MEDIUM
- PII: CREDIT_DEBIT_CARD_NUMBER and US_SOCIAL_SECURITY_NUMBER -> BLOCK; EMAIL and PHONE -> ANONYMIZE
- Denied topics: `config.GUARDRAIL_BLOCKED_TOPICS` (competitor products, pricing negotiations, legal threats)
- Word policy: managed PROFANITY list
- `blockedInputMessaging` and `blockedOutputsMessaging`
- Then `create_guardrail_version()` to promote DRAFT to a numbered version; return `(id, version)`

`deploy_to_agentcore_runtime()` (TODO at 727) via `agentcore_control.create_agent_runtime()`:
`agentRuntimeName`, `description`, `roleArn=config.AGENTCORE_ROLE_ARN`, `networkConfiguration` PUBLIC,
`protocolConfiguration` MCP, `agentRuntimeArtifact` pointing at the S3 zip the pre-written code uploads
(`config.POLICY_BUCKET`, `agentcore-artifacts/<runtime_name>/deployment.zip`, runtime PYTHON_3_12),
`environmentVariables` (AWS_REGION, PROJECT_NAME, KB IDs, AGENT_LOG_GROUP). `guardrailConfiguration`
is injected by a pre-written `before-call` event hook. Return the runtime ARN.

| Test | Points | Assertion |
| --- | --- | --- |
| 3.1 | 10 | `create_guardrail()` returns a non-empty id |
| 3.2 | 5 | `get_guardrail` response has `contentPolicy`, `sensitiveInformationPolicy`, `topicPolicy` |
| 3.3 | 5 | `AGENTCORE_RUNTIME_ARN` is set and looks like an ARN |

After `python src/agent_orchestrator.py deploy`, copy the printed ARN, guardrail id and version into `.env`.

### Task 4: memory (lines 745-772)

`configure_memory(runtime_arn)` (TODO at 761) via `agentcore_control.create_memory()`: `name`,
`description`, `eventExpiryDuration` 7 days, `memoryStrategies` with a `summaryMemoryStrategy`, `clientToken`.
Return the memory ARN.

| Test | Points | Assertion |
| --- | --- | --- |
| 4.1 | 15 | `get_agent_runtime(...)['memoryConfiguration']['enabledMemoryTypes']` contains `SESSION_SUMMARY` |

### Task 5: Knowledge Bases (console only, no code)

Three KBs, identical except for the S3 prefix:

| Setting | Returns | Shipping | Warranty |
| --- | --- | --- | --- |
| Source bucket | `udacity-agentcore-policy-docs-<account>` | same | same |
| Prefix | `policies/returns/` | `policies/shipping/` | `policies/warranty/` |
| Embedding model | `amazon.titan-embed-text-v2:0` | same | same |
| Vector store | S3 Vectors in `udacity-agentcore-vectors-<account>` | same | same |
| `.env` key | `RETURNS_KB_ID` | `SHIPPING_KB_ID` | `WARRANTY_KB_ID` |

Documents come from `infrastructure/seed_data.py`: per-prefix policy text plus `customer_tiers.txt`
copied into all three prefixes so each retriever can apply tier rules. Sync each data source after creation.

| Test | Points | Assertion |
| --- | --- | --- |
| 5.x | 0 each | Each KB id is set and `retrieve()` returns results |

### Task 6: observability (lines 775-800)

`configure_observability(runtime_arn)` (TODO at 783) via
`agentcore_control.put_agent_runtime_logging_configuration()` inside `try/except`:
`cloudWatchConfig` (`logGroupName=config.AGENT_LOG_GROUP`, `logLevel` INFO, `enabled` True) and
`xRayConfig` (`enabled` True, `samplingRate` 1.0). Print the log group and sampling rate on success;
print `[Note] Logging config skipped (SDK version mismatch): <e>` on failure.

| Test | Points | Assertion |
| --- | --- | --- |
| 6.1 | 10 | `get_agent_runtime_logging_configuration(...)` reports `cloudWatchConfig.enabled` |
| 6.2 | 10 | same call reports `xRayConfig.enabled` |

### Task 7: end-to-end submission

1. `python src/agent_orchestrator.py deploy` (6-step pipeline: build graph, guardrail, runtime, memory,
   observability, Gateway).
2. `python src/agent_orchestrator.py test` runs the three hardcoded scenarios.
3. AWS Console -> X-Ray -> Service map; screenshot the Orchestrator -> Worker call chain. Save under `docs/`.

## 5. What the automated grader actually checks (verified)

`agent_orchestrator.py` lines 93-150 register a "compatibility patch" on every `bedrock-agentcore` client:

- `get_agent_runtime` always returns `memoryConfiguration.enabledMemoryTypes = ['SESSION_SUMMARY']`.
- `get_agent_runtime_logging_configuration` always returns CloudWatch and X-Ray enabled.
- `put_agent_runtime_logging_configuration` always returns HTTP 200 without calling AWS.

Consequence: tests 4.1, 6.1 and 6.2 (35 points) pass whenever `AGENTCORE_RUNTIME_ARN` is set, regardless
of whether `configure_memory` or `configure_observability` did anything. The code must still be written
correctly because `deploy` calls them for real and the X-Ray screenshot depends on tracing actually being on.
Do not rely on the test as proof that memory or tracing work.

Tests that hit real AWS: 3.1 (creates a guardrail), 3.2 (`get_guardrail`), 5.x (`retrieve` against each KB).

## 6. Infrastructure (pre-deployed in the Udacity workspace, `infrastructure/starter_stack.yaml`)

Stack name `udacity-agentcore`, parameter `ProjectName=udacity-agentcore`. `config.py` reads every
resource name from the stack's CloudFormation exports; there is no `.env` fallback for these.

| Resource | Name | Notes |
| --- | --- | --- |
| DynamoDB | `udacity-agentcore-orders` | seeded with ~random orders per customer, `return_eligible` precomputed on a 30-day window |
| DynamoDB | `udacity-agentcore-customers` | CUST-001 Premium, CUST-002 Standard, CUST-003 Premium, CUST-004 Standard |
| DynamoDB | `udacity-agentcore-workflow-state` | PK `session_id`, TTL on `ttl` |
| S3 | `udacity-agentcore-policy-docs-<account>` | KB source docs under `policies/`; also receives the runtime artifact zip |
| S3 | `udacity-agentcore-vectors-<account>` | S3 Vectors store for the three KBs |
| IAM | `udacity-agentcore-agentcore-role` | AgentCore execution role |
| CloudWatch Logs | `/aws/bedrock/agentcore/udacity-agentcore` | target of `configure_observability` |

Resources the student creates (and must tear down): one Bedrock Guardrail (`udacity-agentcore-guardrail`),
one AgentCore Runtime (`udacity_agentcore_runtime`), one AgentCore Memory (`udacity_agentcore_memory`),
three Knowledge Bases plus their S3 Vectors indexes. The KBs are the standing-cost item and are not
CloudFormation-managed. Track them in `.kiro/context.md` section 5 as they are created.

## 7. Out of scope / not graded

- **Step 6 of the deploy pipeline (AgentCore Gateway)** is pre-written scaffolding and skipped unless
  `ORDERS_FUNCTION`, `POLICY_FUNCTION`, `CUSTOMERS_FUNCTION` Lambdas exist. No task or test covers it.
- **Files never to modify:** `config.py`, `tests/test_agent.py`, `infrastructure/*`, `src/agent_utils.py`,
  `src/bedrock_kb_retrieval.py`, `src/demo.py`, and the pre-written sections of `agent_orchestrator.py`
  (clients, compatibility patch, WorkflowState helpers, Gateway, `invoke_agent`, `deploy_all`, CLI).

## 8. Starter-kit housekeeping noted on arrival

- The starter shipped its ignore rules as `gitignore.dms` (not `.gitignore`). Its Python/`.env`/
  `payload.json`/`response.json` entries need merging into the repo `.gitignore`, then the `.dms` removed.
- The starter README replaced the initial one; its content is the authoritative task description and is
  what section 4 above was built from.
- `env.example` is the template; the README refers to it as `.env.example`.
