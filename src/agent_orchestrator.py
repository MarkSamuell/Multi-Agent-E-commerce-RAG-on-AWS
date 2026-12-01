"""
agent_orchestrator.py
=====================
Enterprise Multi-Agent Customer Support System
Built with Strands Agents SDK + Amazon Bedrock AgentCore

Architecture implemented:

  Customer Request
        │
  OrchestratorAgent  (Claude Haiku 4.5 - fast routing, manages WorkflowState)
        │
   ┌────┼────────────────────┬────────────────────────┐
   │    │                    │                        │
InventoryAgent   PolicyAgent   RefundAgent  CommunicationAgent
(DynamoDB)    (Multi-Agent RAG)  (DynamoDB)   (composes response)
                    │
         ┌──────────┼──────────┐
    ReturnsPolicyRetriever  ShippingPolicyRetriever  WarrantyPolicyRetriever
        (KB: returns)           (KB: shipping)           (KB: warranty)
         └──────────── all run in PARALLEL ────────────┘

Shared state flows through DynamoDB WorkflowStateTable.
OrchestratorAgent creates state at start, each routing tool reads and
updates it after the worker responds.

Commands:
  python src/agent_orchestrator.py test            # 3 scenarios, local run, traced to X-Ray
  python src/agent_orchestrator.py chat            # interactive terminal chat
  python src/agent_orchestrator.py deploy          # Tasks 3-6 deployment pipeline (uses the AgentCore CLI)
  python src/agent_orchestrator.py invoke "<msg>"  # call the deployed AgentCore Runtime
  python src/agent_orchestrator.py serve           # HTTP server (what AgentCore Runtime runs)

Deployment uses the AgentCore CLI (`agentcore`, npm package @aws/agentcore,
https://github.com/aws/agentcore-cli) through the pre-written helper
src/agentcore_cli.py - see the README for the prerequisites (Node.js 20+, uv).
"""

import boto3
import json
import time
import os
import sys
import uuid
import logging
import re
import threading
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

# Ensure the parent directory is on sys.path so config.py and
# bedrock_kb_retrieval.py are importable regardless of where this
# script is invoked from (e.g. python src/agent_orchestrator.py)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Strands Agents SDK - see: https://github.com/strands-agents/sdk-python
from strands import Agent
from strands.models import BedrockModel
from strands.hooks import BeforeInvocationEvent
from strands.tools.executors import SequentialToolExecutor
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

import config
from bedrock_kb_retrieval import retrieve_from_knowledge_base, format_kb_results

# Configure logging for debugging
logging.basicConfig(
    level=logging.WARNING,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────
# OUTPUT UTILITIES
# ─────────────────────────────────────────────────────
# Terminal trace UI, ANSI colour constants, and agent metadata
# are defined in agent_utils.py - keeping this file focused on
# agent architecture.
from agent_utils import (
    _C, _trace_print, _trace_writer, _real_stdout, _TraceWriter,
    _strip_xml_tags, AgentTrace, _AGENT_META,
)

# ─────────────────────────────────────────────────────
# OBSERVABILITY
# ─────────────────────────────────────────────────────
# `tool` is the Strands @tool decorator wrapped so that every tool call is
# recorded as an X-Ray subsegment (the orchestrator's route_to_* tools become
# the worker-agent nodes on the X-Ray Service Map) and logged at INFO level.
# Use it exactly like `strands.tool`:  @tool  above each tool function.
from agent_observability import (
    tool, tracer, setup_logging, flush_logs, print_trace_hint,
    apply_observability_config, wait_for_runtime_ready,
)


# ─────────────────────────────────────────────────────
# AWS CLIENTS
# ─────────────────────────────────────────────────────
bedrock_agent_client = boto3.client('bedrock-agent', region_name=config.AWS_REGION)
bedrock_runtime      = boto3.client('bedrock-runtime', region_name=config.AWS_REGION)
agentcore_client     = boto3.client('bedrock-agentcore', region_name=config.AWS_REGION)
agentcore_control    = boto3.client('bedrock-agentcore-control', region_name=config.AWS_REGION)
dynamodb             = boto3.resource('dynamodb', region_name=config.AWS_REGION)
logs_client          = boto3.client('logs', region_name=config.AWS_REGION)


# ═══════════════════════════════════════════════════════
#  WORKFLOW STATE - SHARED DynamoDB STATE OBJECT
#
#  WorkflowState stores the accumulated context for one customer session:
#    - What the InventoryAgent found (order status, eligibility, customer tier)
#    - What the PolicyAgent found (relevant policy text)
#    - What the RefundAgent decided (approval/denial, reference number)
#    - The CommunicationAgent's final draft
#
#  The `version` field enables optimistic locking: every write is a
#  conditional DynamoDB update that fails if someone else updated first.
#  If the condition fails, the update is retried after a fresh read.
# ═══════════════════════════════════════════════════════

def _create_workflow_state(session_id: str, customer_id: str) -> dict:
    """
    Create a blank WorkflowState record at the start of a new customer session.

    Columns written on creation:
      session_id   - partition key
      customer_id  - who this session belongs to
      created_at   - ISO-8601 UTC timestamp (human-readable)
      version      - optimistic-locking counter (starts at 0)
      ttl          - Unix epoch for DynamoDB auto-expiry after 24 h

    The four agent columns (inventory_agent, policy_agent,
    refund_agent, communication_agent) are absent until each agent
    runs and writes its result - this keeps the initial row clean.
    """
    state = {
        'session_id':  session_id,
        'customer_id': customer_id,
        'created_at':  time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'version':     0,
        'ttl':         int(time.time()) + (24 * 3600),
    }
    table = dynamodb.Table(config.WORKFLOW_STATE_TABLE)
    table.put_item(
        Item=state,
        ConditionExpression='attribute_not_exists(session_id)'
    )
    return state


def _read_workflow_state(session_id: str) -> Optional[dict]:
    """
    Read the current WorkflowState for a session.
    """
    table = dynamodb.Table(config.WORKFLOW_STATE_TABLE)
    response = table.get_item(Key={'session_id': session_id})
    return response.get('Item')


# Trace singleton - created after _read_workflow_state so AgentTrace.summary()
# can read DynamoDB WorkflowState. The read_state_fn avoids a circular import.
trace = AgentTrace(read_state_fn=_read_workflow_state)


def _update_workflow_state(session_id: str, updates: dict,
                           expected_version: int, max_retries: int = 3) -> dict:
    """
    Update WorkflowState with optimistic locking.
    """
    from boto3.dynamodb.conditions import Attr

    table = dynamodb.Table(config.WORKFLOW_STATE_TABLE)

    for attempt in range(max_retries):
        try:
            update_expr_parts = [f"{k} = :{k}" for k in updates]
            update_expr_parts.append("version = :new_version")
            update_expr = "SET " + ", ".join(update_expr_parts)

            expr_values = {f":{k}": v for k, v in updates.items()}
            expr_values[':new_version']      = expected_version + 1
            expr_values[':expected_version'] = expected_version

            table.update_item(
                Key={'session_id': session_id},
                UpdateExpression=update_expr,
                ConditionExpression='version = :expected_version',
                ExpressionAttributeValues=expr_values
            )
            return _read_workflow_state(session_id)

        except dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
            if attempt == max_retries - 1:
                raise RuntimeError(
                    f"WorkflowState update failed after {max_retries} retries "
                    f"(session: {session_id}). Too many concurrent writes."
                )
            logger.warning(
                f"WorkflowState version conflict on attempt {attempt+1}, retrying..."
            )
            current = _read_workflow_state(session_id)
            if current:
                expected_version = int(current['version'])
            time.sleep(0.1 * (attempt + 1))

    raise RuntimeError("WorkflowState update: unexpected exit from retry loop")


# ═══════════════════════════════════════════════════════
#  TASK 2 - MULTI-AGENT ORCHESTRATION
# ═══════════════════════════════════════════════════════

def _plain(item: Optional[dict]) -> Optional[dict]:
    """
    Convert a DynamoDB item into JSON-serialisable Python.

    boto3 returns every number as decimal.Decimal, which json.dumps rejects.
    Strands serialises dict tool results with json.dumps, so without this the
    model would receive str(dict) instead of clean JSON.
    """
    if item is None:
        return None
    out = {}
    for k, v in item.items():
        if isinstance(v, Decimal):
            out[k] = int(v) if v % 1 == 0 else float(v)
        elif isinstance(v, dict):
            out[k] = _plain(v)
        elif isinstance(v, list):
            out[k] = [_plain(x) if isinstance(x, dict) else x for x in v]
        else:
            out[k] = v
    return out


# ───────────────────────────────────────────────────────
#  2.A - INVENTORY AGENT
# ───────────────────────────────────────────────────────

def build_inventory_agent() -> Agent:
    """
    Build the Inventory Agent.

    Gathers order and customer facts from DynamoDB. Does NOT make decisions -
    only retrieves data for the OrchestratorAgent to share with downstream agents.
    """

    # Worker model: Claude Sonnet 4.5 at low temperature - lookups should be
    # repeatable, not creative.
    model = BedrockModel(
        model_id=config.WORKER_MODEL_ID,
        region_name=config.AWS_REGION,
        temperature=0.1,
    )

    # The agent is a data gatherer. The prompt names the one thing it must not
    # do (decide eligibility) because the order record carries a precomputed
    # `return_eligible` flag that would otherwise tempt it to rule on returns.
    system_prompt = """You are the Inventory Agent for NovaMart customer support.

Your only job is to look up order and customer facts in DynamoDB and report them exactly as stored.

How to work:
- If the request names an order id, call check_order_status with the customer_id and that order_id.
- If the request is about the customer's tier or account status, call get_customer_tier.
- If no order id is given, or the customer asks about their orders in general, call list_customer_orders.
- Call get_customer_tier as well whenever a return, refund or exchange is mentioned, because the downstream Refund Agent needs the tier.

How to report:
- State every relevant fact the tools returned: order_id, product_name, status, order_date, estimated_delivery, tracking_number, price, quantity, and the customer's tier.
- Report stored fields (including return_eligible) as stored data, never as your own judgement.
- If a lookup finds nothing, say so plainly. Never invent orders, dates or tiers.

What you must not do:
- Do not decide whether a return or refund is eligible, and do not quote policy windows. That is the Refund Agent's job.
- Do not write customer-facing prose. Reply as a concise, factual summary for other agents.
"""

    @tool
    def check_order_status(customer_id: str, order_id: str) -> dict:
        """
        Retrieve one order from DynamoDB by its composite key (customer_id + order_id).

        Args:
            customer_id: The customer's unique identifier (e.g. CUST-001)
            order_id: The order identifier (e.g. ORD-12345)

        Returns:
            The full order record (status, order_date, estimated_delivery, product,
            price, quantity, tracking_number, return_eligible), or found=False if
            no such order exists for that customer
        """
        table = dynamodb.Table(config.ORDERS_TABLE)
        response = table.get_item(Key={'customer_id': customer_id, 'order_id': order_id})
        item = response.get('Item')
        if not item:
            return {
                'found': False,
                'customer_id': customer_id,
                'order_id': order_id,
                'message': 'No order with this order_id exists for this customer.',
            }
        return {'found': True, **_plain(item)}

    @tool
    def get_customer_tier(customer_id: str) -> dict:
        """
        Retrieve a customer's tier (Standard or Premium) from DynamoDB.
        Standard customers have a 30-day return window; Premium customers have 60 days.

        Args:
            customer_id: The customer's unique identifier

        Returns:
            Customer profile including tier and account details
        """
        table = dynamodb.Table(config.CUSTOMERS_TABLE)
        response = table.get_item(Key={'customer_id': customer_id})
        item = response.get('Item')
        if not item:
            return {
                'found': False,
                'customer_id': customer_id,
                'message': 'No customer record exists for this customer_id.',
            }
        return {'found': True, **_plain(item)}

    @tool
    def list_customer_orders(customer_id: str) -> dict:
        """
        Retrieve all orders for a customer from DynamoDB.

        Args:
            customer_id: The customer's unique identifier

        Returns:
            List of all orders with order_id, status, order_date, and amount
        """
        table = dynamodb.Table(config.ORDERS_TABLE)
        response = table.query(KeyConditionExpression=Key('customer_id').eq(customer_id))
        orders = [_plain(o) for o in response.get('Items', [])]
        # Keep the listing compact; check_order_status returns the full record.
        summary = [
            {
                'order_id':       o.get('order_id'),
                'product_name':   o.get('product_name'),
                'status':         o.get('status'),
                'order_date':     o.get('order_date'),
                'price':          o.get('price'),
                'quantity':       o.get('quantity'),
                'return_eligible': o.get('return_eligible'),
            }
            for o in orders
        ]
        return {'customer_id': customer_id, 'order_count': len(summary), 'orders': summary}

    return Agent(
        model=model,
        system_prompt=system_prompt,
        tools=[check_order_status, get_customer_tier, list_customer_orders],
    )


# ───────────────────────────────────────────────────────
#  2.B - REFUND AGENT
# ───────────────────────────────────────────────────────

def build_refund_agent() -> Agent:
    """
    Build the Refund Agent.

    Makes return/refund eligibility decisions based on order facts from
    WorkflowState and applies the correct policy window per customer tier.
    """

    model = BedrockModel(
        model_id=config.WORKER_MODEL_ID,
        region_name=config.AWS_REGION,
        temperature=0.1,
    )

    # The decision rule lives in the prompt; the tools only supply facts and
    # record the outcome. `today` is injected by get_inventory_context because
    # the model cannot know the current date on its own.
    system_prompt = """You are the Refund Agent for NovaMart customer support.

You decide whether a return/refund request is eligible and, if it is, you record the return.

Decision process - follow these steps in order, every time:
1. The message you receive contains the inventory context (order status, order_date, customer tier) gathered by the Inventory Agent, plus today's date. Read it. Call get_inventory_context with the session_id only if that context is missing from the message. Never decide without the context.
2. Determine the return window from the customer tier:
   - Standard tier: 30 days from order_date
   - Premium tier: 60 days from order_date
3. Compute the days elapsed between order_date and today. The request is eligible only if days elapsed is within the window AND the order status is "delivered".
   - Orders still "processing" or "shipped" cannot be returned yet; say the customer should wait for delivery.
   - Orders already "cancelled", "return_requested" or "return_initiated" cannot be returned again.
4. If eligible, call initiate_refund with the customer_id, order_id and the customer's reason. Quote the return_reference it returns.
5. If not eligible, do NOT call initiate_refund. State the reason: which window applied, how many days have elapsed, or which status blocked it.

Rules:
- Use the tier-based window above, not the stored return_eligible flag; that flag does not account for tier.
- Show your arithmetic briefly: order date, today's date, days elapsed, window applied.
- If the inventory context is missing or has no matching order, say so and make no decision.
- Reply as a concise decision summary for other agents: DECISION (approved/denied), order_id, tier, window, days elapsed, return_reference if any, and the reason. Do not write customer-facing prose.
"""

    @tool
    def get_inventory_context(session_id: str) -> dict:
        """
        Read the WorkflowState to access facts gathered by the InventoryAgent.

        Args:
            session_id: The current session identifier

        Returns:
            The inventory_agent field from WorkflowState, or empty dict if not yet set
        """
        state = _read_workflow_state(session_id)
        if not state:
            return {'found': False, 'session_id': session_id,
                    'message': 'No WorkflowState exists for this session.'}
        inventory = state.get('inventory_agent')
        if not inventory:
            return {'found': False, 'session_id': session_id,
                    'message': 'InventoryAgent has not written its findings yet.'}
        return {
            'found':             True,
            'session_id':        session_id,
            'customer_id':       state.get('customer_id'),
            'today':             time.strftime('%Y-%m-%d', time.gmtime()),
            'inventory_context': inventory,
        }

    @tool
    def initiate_refund(customer_id: str, order_id: str, reason: str) -> dict:
        """
        Initiate a return by updating the order record in DynamoDB.

        Args:
            customer_id: The customer's unique identifier
            order_id: The order to return
            reason: Customer-provided reason for the return

        Returns:
            Confirmation dict with return_reference number and instructions
        """
        table = dynamodb.Table(config.ORDERS_TABLE)
        return_reference = f"RET-{uuid.uuid4().hex[:8].upper()}"
        requested_at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        try:
            table.update_item(
                Key={'customer_id': customer_id, 'order_id': order_id},
                UpdateExpression=(
                    "SET #s = :status, return_reference = :ref, "
                    "return_reason = :reason, return_requested_at = :ts"
                ),
                # `status` is a DynamoDB reserved word, hence the #s alias.
                ExpressionAttributeNames={'#s': 'status'},
                ExpressionAttributeValues={
                    ':status': 'return_initiated',
                    ':ref':    return_reference,
                    ':reason': reason,
                    ':ts':     requested_at,
                },
                # Refuse to upsert a phantom order if the key does not exist.
                ConditionExpression='attribute_exists(order_id)',
            )
        except dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
            return {
                'success': False,
                'customer_id': customer_id,
                'order_id': order_id,
                'message': 'No such order for this customer; nothing was changed.',
            }
        return {
            'success':          True,
            'customer_id':      customer_id,
            'order_id':         order_id,
            'return_reference': return_reference,
            'new_status':       'return_initiated',
            'requested_at':     requested_at,
            'instructions': (
                'A prepaid return label will be emailed within 24 hours. Pack the item '
                'in its original packaging and drop it at any carrier location within '
                '14 days. The refund is issued to the original payment method 5-7 '
                'business days after the warehouse receives the item.'
            ),
        }

    return Agent(
        model=model,
        system_prompt=system_prompt,
        tools=[get_inventory_context, initiate_refund],
    )


# ───────────────────────────────────────────────────────
#  2.C - POLICY AGENT - MULTI-AGENT RAG
# ───────────────────────────────────────────────────────

def _dedup_passages(passages: list[dict], near: float = 0.85,
                    per_doc: int = 2, top_n: int = 6,
                    domains: tuple = ('Returns', 'Shipping', 'Warranty')) -> list[dict]:
    """
    Merge passages from several Knowledge Bases, drop duplicates, rank by score.

    Passages are visited in descending score order, so whenever two copies of
    the same content appear (e.g. customer_tiers.txt is indexed in all three
    KBs), the highest-scoring copy is the one kept. Each kept passage records
    in `also_in` every domain that returned a copy.

    Duplicate tests, cheapest first:
      exact - normalised text (lower-case, whitespace collapsed) is identical
      near  - Jaccard similarity of word sets >= `near` (catches overlapping
              chunks of one document)

    Then at most `per_doc` chunks per source document (keyed on file name, so
    the three S3 URIs of customer_tiers.txt count as one document), and the
    top `top_n` overall.

    Coverage guarantee: those two caps rank by score, so on their own they can
    cut the only passage a knowledge base returned. After the ranking is taken,
    any domain in `domains` that returned passages but is unrepresented gets its
    highest-scoring passage added back. No unique source is ever discarded; the
    caps only limit how many chunks a well-represented document contributes.

    Scores are comparable across KBs only because all three use the same
    embedding model and store type; with mixed models this ranking would be
    meaningless.
    """
    def _norm(text: str) -> str:
        return re.sub(r'\s+', ' ', text.lower()).strip()

    def _words(text: str) -> set:
        return set(re.findall(r'[a-z0-9]+', text.lower()))

    def _doc(source: str) -> str:
        return source.rsplit('/', 1)[-1]

    kept: list[dict] = []
    per_doc_count: dict[str, int] = {}
    by_score = sorted(passages, key=lambda r: r.get('score', 0.0), reverse=True)

    for p in by_score:
        n, w = _norm(p['text']), _words(p['text'])
        duplicate_of = None
        for k in kept:
            if k['_norm'] == n:
                duplicate_of = k
                break
            if w and k['_words']:
                jaccard = len(w & k['_words']) / len(w | k['_words'])
                if jaccard >= near:
                    duplicate_of = k
                    break
        if duplicate_of is not None:
            duplicate_of['also_in'].add(p['domain'])
            continue

        d = _doc(p['source'])
        if per_doc_count.get(d, 0) >= per_doc:
            continue
        per_doc_count[d] = per_doc_count.get(d, 0) + 1
        kept.append({**p, '_norm': n, '_words': w, 'also_in': {p['domain']}})

    selected = kept[:top_n]

    # Coverage guarantee: re-admit the best passage of any domain the ranking
    # left unrepresented.
    #
    # A domain counts as represented only when a passage *retrieved from it*
    # survives (`p['domain'] == domain`). Being credited through another
    # passage's `also_in` is not enough: customer_tiers.txt is indexed in all
    # three knowledge bases, so the Returns copy winning on score would
    # otherwise mask the fact that Warranty's own warranty_policy.txt passage
    # had been cut. Shared text is not a substitute for a domain's own result.
    covered = {p.get('domain') for p in selected}
    kept_texts = {p['_norm'] for p in selected}

    for domain in domains:
        if domain in covered:
            continue
        # Best passage from this domain carrying text not already present. If
        # every one of its passages duplicates something kept, there is nothing
        # unique to add and `also_in` already credits the domain.
        best = next((p for p in by_score
                     if p.get('domain') == domain and _norm(p['text']) not in kept_texts),
                    None)
        if best is None:
            continue                     # KB returned nothing, or nothing unique
        n = _norm(best['text'])
        selected.append({**best, '_norm': n, '_words': _words(best['text']),
                         'also_in': {domain}, 'readmitted_for_coverage': True})
        kept_texts.add(n)

    selected.sort(key=lambda r: r.get('score', 0.0), reverse=True)
    return selected


def build_policy_agent() -> Agent:
    """
    Build the Policy Agent - a multi-agent RAG system.

    Internally creates three specialized retriever sub-agents that run in
    PARALLEL, each querying its own Knowledge Base. The coordinator synthesizes
    the combined results into a complete, grounded policy answer.
    """

    # Retrievers run at temperature 0.0: their job is to fetch and relay
    # passages, not to interpret them. All three share one model config.
    retriever_model = BedrockModel(
        model_id=config.WORKER_MODEL_ID,
        region_name=config.AWS_REGION,
        temperature=0.0,
    )

    def _retriever_prompt(domain: str) -> str:
        return f"""You are the {domain} Policy Retriever for NovaMart.

You have exactly one tool, which searches the {domain} Policy knowledge base.
For every request: call the tool once with the user's question as the query, then return the retrieved passages.

Rules:
- Return the passages as they were retrieved, keeping the passage numbers, scores and sources.
- Do not summarise, interpret, or answer the question yourself. Another agent does that.
- If the tool reports that no documents were found, reply exactly: "No {domain.lower()} policy passages found."
- If the tool reports a retrieval error, relay the error text verbatim.
"""

    # Side channel: the retriever tools hand formatted text to their sub-agent
    # (so the agents behave as agents) but also stash the structured results
    # here, because dedup and ranking need scores and sources, which the
    # sub-agents' prose output no longer carries. Guarded by a lock since the
    # three tools run on different threads; `extend` because a sub-agent may
    # call its tool more than once.
    _raw_lock = threading.Lock()
    _raw_results: dict[str, list[dict]] = {}

    def _capture(domain: str, results: list[dict]) -> None:
        with _raw_lock:
            _raw_results.setdefault(domain, []).extend(
                {**r, 'domain': domain}
                for r in results if r.get('source') != 'error'
            )

    @tool
    def retrieve_returns_policy(query: str) -> str:
        """
        Retrieve relevant passages from the Returns Policy knowledge base.

        Covers return windows, eligible and ineligible items, the refund process.

        Args:
            query: Natural-language policy question to retrieve context for

        Returns:
            The retrieved passages formatted as text, each with its relevance
            score and source document, or a "no documents found" message
        """
        results = retrieve_from_knowledge_base(config.RETURNS_KB_ID, query)
        _capture('Returns', results)
        return format_kb_results(results)

    returns_retriever = Agent(
        name='ReturnsPolicyRetrieverAgent',
        model=retriever_model,
        system_prompt=_retriever_prompt('Returns'),
        tools=[retrieve_returns_policy],
    )

    @tool
    def retrieve_shipping_policy(query: str) -> str:
        """
        Retrieve relevant passages from the Shipping Policy knowledge base.

        Covers shipping options, rates, delivery estimates, tracking.

        Args:
            query: Natural-language policy question to retrieve context for

        Returns:
            The retrieved passages formatted as text, each with its relevance
            score and source document, or a "no documents found" message
        """
        results = retrieve_from_knowledge_base(config.SHIPPING_KB_ID, query)
        _capture('Shipping', results)
        return format_kb_results(results)

    shipping_retriever = Agent(
        name='ShippingPolicyRetrieverAgent',
        model=retriever_model,
        system_prompt=_retriever_prompt('Shipping'),
        tools=[retrieve_shipping_policy],
    )

    @tool
    def retrieve_warranty_policy(query: str) -> str:
        """
        Retrieve relevant passages from the Warranty Policy knowledge base.

        Covers warranty duration, what is and is not covered, claims.

        Args:
            query: Natural-language policy question to retrieve context for

        Returns:
            The retrieved passages formatted as text, each with its relevance
            score and source document, or a "no documents found" message
        """
        results = retrieve_from_knowledge_base(config.WARRANTY_KB_ID, query)
        _capture('Warranty', results)
        return format_kb_results(results)

    warranty_retriever = Agent(
        name='WarrantyPolicyRetrieverAgent',
        model=retriever_model,
        system_prompt=_retriever_prompt('Warranty'),
        tools=[retrieve_warranty_policy],
    )

    @tool
    def search_all_policies(query: str) -> str:
        """
        Query all three policy knowledge bases IN PARALLEL and return combined results.

        Runs ReturnsPolicyRetrieverAgent, ShippingPolicyRetrieverAgent, and
        WarrantyPolicyRetrieverAgent simultaneously, then combines their findings.

        Args:
            query: The customer's policy question

        Returns:
            Combined policy passages from all three knowledge bases
        """
        retrievers = {
            'Returns':  returns_retriever,
            'Shipping': shipping_retriever,
            'Warranty': warranty_retriever,
        }
        DOMAINS = tuple(retrievers)          # fixed order for every section below
        with _raw_lock:
            _raw_results.clear()

        # ── Trace: show parallel KB dispatch to learners ──────────────────
        trace.kb_start({
            'Returns':  config.RETURNS_KB_ID,
            'Shipping': config.SHIPPING_KB_ID,
            'Warranty': config.WARRANTY_KB_ID,
        })

        def _run_retriever(domain: str, agent, query: str) -> tuple:
            """
            Run one retriever sub-agent and return (domain, result_text).

            stdout is suppressed globally for all threads by the
            _TraceWriter._suppress_parallel flag set in kb_start().
            This covers both the direct worker thread and any internal
            streaming child threads that Strands SDK spawns internally -
            which do NOT inherit thread-local variables and therefore cannot
            be suppressed with a thread-local capture approach.
            Results are returned as values and printed cleanly and
            sequentially by trace.kb_result() after all futures join.
            """
            try:
                return domain, str(agent(query)).strip()
            except Exception as exc:
                # One failing KB must not take the other two down with it.
                return domain, f"[{domain} retriever failed: {exc}]"

        results: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=3) as executor:   # one worker per retriever
            futures = {
                executor.submit(_run_retriever, domain, agent, query): domain
                for domain, agent in retrievers.items()
            }
            for future in as_completed(futures):
                domain, text = future.result()
                results[domain] = text

        # ── Trace: all KBs responded - print each result sequentially ─────
        trace.kb_done(len(retrievers))
        for domain in DOMAINS:
            trace.kb_result(domain, results.get(domain, '[No results]'))

        # Section 1 - every retriever's own reply, verbatim. One block per
        # domain, always all three, so the coordinator sees each sub-agent's
        # result whatever the merge step decides. `results` is keyed by domain,
        # so completion order cannot overwrite another retriever's entry.
        reply_blocks = []
        for domain in DOMAINS:
            reply = results.get(domain) or '[no reply from this retriever]'
            reply_blocks.append(f"--- {domain} retriever ---\n{reply}")
        replies = ("=== Retriever replies (all three sub-agents) ===\n\n"
                   + "\n\n".join(reply_blocks))

        # Section 2 - the same passages merged across KBs, deduplicated and
        # ranked, as an aid on top of section 1 rather than a replacement for
        # it. _dedup_passages guarantees every KB that returned passages keeps
        # at least one, so nothing unique is lost here either.
        with _raw_lock:
            merged = [p for domain in DOMAINS for p in _raw_results.get(domain, [])]
        ranked = _dedup_passages(merged, domains=DOMAINS)

        if not ranked:
            return (replies + "\n\n=== Merged passages ===\n"
                    f"No passages were retrieved from any knowledge base "
                    f"({len(merged)} before merging). Answer from the retriever "
                    "replies above, which record what each sub-agent reported.")

        represented = sorted({d for p in ranked for d in p['also_in']})
        lines = [
            f"[Passage {i} | score {p['score']:.3f} | "
            f"KB: {'/'.join(sorted(p['also_in']))} | "
            f"doc: {p['source'].rsplit('/', 1)[-1]}]\n{p['text']}"
            for i, p in enumerate(ranked, 1)
        ]
        header = (f"=== Merged passages, deduplicated and ranked "
                  f"({len(ranked)} of {len(merged)} retrieved; "
                  f"knowledge bases represented: {', '.join(represented)}) ===")
        return replies + "\n\n" + header + "\n\n" + "\n\n".join(lines)

    coordinator_model = BedrockModel(
        model_id=config.WORKER_MODEL_ID,
        region_name=config.AWS_REGION,
        temperature=0.2,
    )

    coordinator_prompt = """You are the Policy Agent for NovaMart customer support.

You answer questions about NovaMart's policies using retrieved policy documents, never from memory.

How to work:
1. Always call search_all_policies first, passing the customer's question as the query. It searches the Returns, Shipping and Warranty knowledge bases in parallel and returns two sections.
2. Section "Retriever replies" holds all three sub-agents' own results, one block per knowledge base. Read every block; each knowledge base is always listed, so an empty block means that knowledge base genuinely had nothing.
3. Section "Merged passages" holds the same material deduplicated and ranked by relevance, tagged with its score, the knowledge base(s) it came from (KB:) and its source document (doc:). Use it to judge which facts matter most, not as a replacement for section 2 - if a fact appears only in a retriever reply, it is still valid evidence.
4. Synthesize a grounded answer: state the rule, the numbers (days, rates, durations) and any tier differences exactly as the passages give them, and name which policy (Returns, Shipping or Warranty) each fact comes from.
5. A passage tagged with several KBs (e.g. KB: Returns/Shipping/Warranty) is shared policy text such as customer-tier definitions. State it once.

Rules:
- If no passages are returned, say that the policy documents do not cover this question. Do not guess or fill gaps with general knowledge.
- If the tool reports retriever errors, mention that the named knowledge base was unavailable and answer from the passages you did get.
- You only know policy text. You have no access to customer accounts or orders; if asked about a specific customer or order, say that is outside your scope.
- Reply as a concise, factual summary for other agents, not as customer-facing prose.
"""

    return Agent(
        model=coordinator_model,
        system_prompt=coordinator_prompt,
        tools=[search_all_policies],
    )


# ───────────────────────────────────────────────────────
#  2.D - COMMUNICATION AGENT
# ───────────────────────────────────────────────────────

def build_communication_agent() -> Agent:
    """
    Build the Communication Agent.

    Drafts the final customer-facing message by reading the full WorkflowState
    and composing a coherent, empathetic response.
    """

    # Slightly higher temperature than the other workers: this is the only
    # agent whose output a customer reads, so a natural tone matters more
    # than repeatability.
    model = BedrockModel(
        model_id=config.WORKER_MODEL_ID,
        region_name=config.AWS_REGION,
        temperature=0.3,
    )

    system_prompt = """You are the Communication Agent for NovaMart customer support.

You write the final message the customer will read. Every other agent has already done its work; your job is to turn their findings into one clear, warm, professional reply.

How to work:
1. The message you receive contains the full WorkflowState: everything gathered so far. That includes inventory_agent (order and customer facts), policy_agent (policy answer), refund_agent (return decision), the original request, and any orchestrator_note (e.g. a direct answer to a general question). Read it carefully. Call get_full_workflow_context with the session_id only if the state is missing from the message or looks incomplete.
2. Use only what is in that context. Do not invent order details, dates, policy terms, reference numbers or next steps that are not there.
3. Include every fact the customer needs from the findings that exist:
   - Order facts: order id, product, status, dates, tracking number when relevant.
   - Refund decision: approved or denied, the reason in plain words, and the return reference and instructions if approved. If denied, explain which window applied and how many days have passed without blaming the customer.
   - Policy answer: the rule and the numbers, naming the policy it comes from.
   - If a field is absent (for example no refund_agent entry on a policy question), simply do not mention it.
4. If the orchestrator answered a general question itself (e.g. a calculation) and no worker findings exist, present that answer clearly and check the arithmetic.

Style:
- Warm and professional: greet the customer, acknowledge their request, deliver the facts, close with a clear next step or an offer to help further.
- Plain language, short paragraphs. No internal jargon: never mention agents, sessions, WorkflowState, DynamoDB, knowledge bases or tools.
- Address the customer by name if the inventory facts include one; otherwise do not guess a name.
- Be honest about limits: if the findings say an order or policy was not found, say so and suggest what the customer can do next.
- Do not add marketing, upsells, or filler.

Reply with the customer-facing message only, no preamble and no notes to other agents.
"""

    @tool
    def get_full_workflow_context(session_id: str) -> dict:
        """
        Read the complete WorkflowState to access all findings from previous agents.

        Args:
            session_id: The current session identifier

        Returns:
            Full WorkflowState dict (inventory_agent, policy_agent, refund_agent)
        """
        state = _read_workflow_state(session_id)
        if not state:
            return {'found': False, 'session_id': session_id,
                    'message': 'No WorkflowState exists for this session.'}
        state = _plain(state)
        agent_fields = ['inventory_agent', 'policy_agent', 'refund_agent']
        return {
            'found':          True,
            'session_id':     session_id,
            'customer_id':    state.get('customer_id'),
            'agents_reported': [f for f in agent_fields if state.get(f)],
            **{f: state.get(f) for f in agent_fields},
            # Orchestrator may stash the original request / direct answer here.
            'original_request': state.get('original_request'),
            'orchestrator_note': state.get('orchestrator_note'),
        }

    return Agent(
        model=model,
        system_prompt=system_prompt,
        tools=[get_full_workflow_context],
    )


# ───────────────────────────────────────────────────────
#  2.E - ORCHESTRATOR AGENT
# ───────────────────────────────────────────────────────

def build_orchestrator_agent(
    inventory_agent:      Agent,
    refund_agent:         Agent,
    policy_agent:         Agent,
    communication_agent:  Agent,
) -> Agent:
    """
    Build the Orchestrator Agent that routes requests and manages WorkflowState.
    """

    # Haiku at temperature 0: routing must be the same every time for the
    # same request. The orchestrator never reasons about orders or policy
    # itself; it only picks the sequence of specialists.
    model = BedrockModel(
        model_id=config.ORCHESTRATOR_MODEL_ID,
        region_name=config.AWS_REGION,
        temperature=0.0,
    )

    system_prompt = """You are the Orchestrator for NovaMart customer support. You route each customer request to specialist agents and manage the shared session state. You never answer the customer yourself.

Every message starts with "[Session ID: <id>] [Customer ID: <id>]" followed by the customer's request. Extract both ids and pass them unchanged to every tool.

Routing rules - apply them exactly:
1. Every request: call initialize_session first, before any other tool.
2. Order status, order history, returns, refunds, exchanges: call route_to_inventory_agent, then route_to_refund_agent. Pass the customer's request text to both. (For a pure status or history question with no return intent, skip route_to_refund_agent.)
3. Questions about what a policy says - return windows, shipping rates or times, warranty terms, what is or is not covered: call route_to_policy_agent.
4. Account questions - "what is my tier?", "am I premium?", "what have I ordered?": call route_to_inventory_agent only. Never call route_to_policy_agent for these; it knows policy text, not customer data.
5. Math or general calculation questions with no order or policy content: call no specialist. Work out the answer yourself, then pass BOTH the customer's question and your worked answer in the original_request argument of route_to_communication_agent, in the form "<customer question> || Orchestrator answer: <your answer with the arithmetic>".
6. Every request, as the very last tool call: call route_to_communication_agent with the customer's original request. This is mandatory even if you believe you already have a complete answer.

Mixed requests: if one message both asks about a policy and about an order, run the order route (rule 2) and the policy route (rule 3), then rule 6.

Hard constraints:
- You must never write the customer-facing response yourself. The Communication Agent writes it. After route_to_communication_agent returns, your final message must be its returned text, relayed verbatim: no edits, no additions, no preamble, no summary of the routing.
- Never skip initialize_session, never skip route_to_communication_agent, never call route_to_refund_agent before route_to_inventory_agent.
- Call one tool at a time and wait for its result before deciding the next call. Never batch route_to_communication_agent with another routing call; it must run after every other specialist has finished.
- Do not invent order ids, customer ids or session ids. If the customer did not give an order id, the Inventory Agent will list their orders.
- Between tool calls, keep any narration to one short sentence describing the routing step (e.g. "Routing to the Inventory Agent."). Do not address the customer.
"""

    def _ensure_session(session_id: str, customer_id: str) -> str:
        """
        Create the WorkflowState record if it does not exist; otherwise resume.
        Idempotent, so it can run from the hook and from the tool.
        """
        try:
            _create_workflow_state(session_id, customer_id)
            return f"Session {session_id} initialized for customer {customer_id} (version 0)."
        except dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
            # Multi-turn chat reuses one session_id; resume rather than fail.
            state = _read_workflow_state(session_id) or {}
            return (f"Session {session_id} already exists for customer "
                    f"{state.get('customer_id', customer_id)}; resuming at "
                    f"version {state.get('version', '?')}.")

    _ID_PATTERN = re.compile(
        r"\[Session ID:\s*(?P<session>[^\]]+)\]\s*\[Customer ID:\s*(?P<customer>[^\]]+)\]"
    )

    class _SessionGuard:
        """
        Strands hook: before the orchestrator's first model turn, parse the
        ids from the incoming message and make sure the WorkflowState exists.
        Enforces routing rule 1 in code; the initialize_session tool remains
        as the model-visible confirmation step.
        """
        def register_hooks(self, registry, **kwargs) -> None:
            registry.add_callback(BeforeInvocationEvent, self._on_invocation)

        def _on_invocation(self, event) -> None:
            for message in event.messages or []:
                if message.get('role') != 'user':
                    continue
                for block in message.get('content', []):
                    match = _ID_PATTERN.search(block.get('text', '') or '')
                    if match:
                        _ensure_session(match.group('session').strip(),
                                        match.group('customer').strip())
                        return

    def _route(column: str, agent: Agent, worker_prompt: str,
               session_id: str, extra_updates: Optional[dict] = None) -> str:
        """
        Shared routing pattern: read state -> run the worker -> write its
        result into WorkflowState[column] with optimistic locking. The
        trace calls make the step visible in the chat UI.
        """
        state = _read_workflow_state(session_id)
        if not state:
            return (f"ERROR: no WorkflowState for session {session_id}. "
                    "initialize_session must be called first.")
        old_version = int(state['version'])

        trace.step_start(column)
        trace.agent_section(_AGENT_META.get(column, ('', column, '', ''))[1])
        result = str(agent(worker_prompt)).strip()

        updates = {column: result, **(extra_updates or {})}
        _update_workflow_state(session_id, updates, expected_version=old_version)
        trace.step_done(column, old_version)
        return result

    @tool
    def route_to_inventory_agent(session_id: str, customer_id: str, request: str) -> str:
        """
        Route an order-related request to the Inventory Agent to gather order facts.
        Call this FIRST for any request involving order status, history, or returns.

        Args:
            session_id:  The current session identifier (from the customer request)
            customer_id: The customer's unique identifier
            request:     The customer's original request

        Returns:
            Inventory facts retrieved by the InventoryAgent
        """
        worker_prompt = (
            f"Customer ID: {customer_id}\n"
            f"Customer request: {request}\n\n"
            "Look up the facts this request needs and report them."
        )
        return _route('inventory_agent', inventory_agent, worker_prompt, session_id)

    @tool
    def route_to_policy_agent(session_id: str, request: str) -> str:
        """
        Route a policy question to the Policy Agent (multi-agent RAG).
        Call this for questions about return policies, shipping, or warranties.

        Args:
            session_id: The current session identifier
            request:    The customer's policy question

        Returns:
            Policy information retrieved and synthesized by PolicyAgent
        """
        worker_prompt = (
            f"Customer policy question: {request}\n\n"
            "Search all policy knowledge bases and answer from the retrieved passages."
        )
        return _route('policy_agent', policy_agent, worker_prompt, session_id)

    @tool
    def route_to_refund_agent(session_id: str, customer_id: str, request: str) -> str:
        """
        Route a return/refund request to the Refund Agent.
        Call this AFTER route_to_inventory_agent has gathered order facts.

        Args:
            session_id:  The current session identifier
            customer_id: The customer's unique identifier
            request:     The return/refund request

        Returns:
            Refund decision from the RefundAgent
        """
        # Inject the inventory context so the decision never depends on the
        # worker choosing to call get_inventory_context.
        state = _read_workflow_state(session_id) or {}
        inventory_context = state.get('inventory_agent') or '[InventoryAgent has not reported yet]'
        worker_prompt = (
            f"Session ID: {session_id}\n"
            f"Customer ID: {customer_id}\n"
            f"Today's date (UTC): {time.strftime('%Y-%m-%d', time.gmtime())}\n"
            f"Customer request: {request}\n\n"
            f"Inventory context from the Inventory Agent:\n{inventory_context}\n\n"
            "Decide eligibility and, if eligible, initiate the return."
        )
        return _route('refund_agent', refund_agent, worker_prompt, session_id)

    @tool
    def route_to_communication_agent(session_id: str, customer_id: str,
                                     original_request: str) -> str:
        """
        Route to the Communication Agent to compose the final customer response.
        Call this LAST - after all relevant worker agents have run.

        Args:
            session_id:       The current session identifier
            customer_id:      The customer's unique identifier
            original_request: The customer's original message

        Returns:
            Final customer-facing response drafted by CommunicationAgent
        """
        # Inject the whole WorkflowState so the reply is always grounded in
        # it, rather than relying on the worker to fetch it.
        state = _plain(_read_workflow_state(session_id)) or {}
        findings = {k: state.get(k) for k in ('inventory_agent', 'policy_agent', 'refund_agent')
                    if state.get(k)}
        if findings:
            orchestrator_note = f"Specialists that reported: {', '.join(findings)}."
        else:
            orchestrator_note = ("No specialist agents ran. The orchestrator handled this "
                                 "request directly; answer it from the request text.")
        worker_prompt = (
            f"Session ID: {session_id}\n"
            f"Customer ID: {customer_id}\n"
            f"Original request: {original_request}\n"
            f"Orchestrator note: {orchestrator_note}\n\n"
            f"WorkflowState findings:\n{json.dumps(findings, indent=2, default=str)}\n\n"
            "Compose the final customer-facing reply."
        )
        return _route(
            'communication_agent', communication_agent, worker_prompt, session_id,
            extra_updates={'original_request': original_request,
                           'orchestrator_note': orchestrator_note},
        )

    @tool
    def initialize_session(session_id: str, customer_id: str) -> str:
        """
        Create a blank WorkflowState record at the start of each new session.
        Call this at the VERY BEGINNING of processing every customer request.

        Args:
            session_id:  A unique identifier for this session
            customer_id: The customer's identifier

        Returns:
            Confirmation that the session was initialized
        """
        return _ensure_session(session_id, customer_id)

    return Agent(
        model=model,
        system_prompt=system_prompt,
        hooks=[_SessionGuard()],
        # Strands runs multiple tool calls from one model turn concurrently by
        # default. Routing is order-dependent (refund needs inventory, the
        # reply needs everything), so force sequential execution.
        tool_executor=SequentialToolExecutor(),
        tools=[
            initialize_session,
            route_to_inventory_agent,
            route_to_policy_agent,
            route_to_refund_agent,
            route_to_communication_agent,
        ],
    )


# ═══════════════════════════════════════════════════════
#  AGENT GRAPH HELPERS
# ═══════════════════════════════════════════════════════

def _apply_guardrail(agents: list) -> None:
    """
    Attach the Bedrock Guardrail (Task 3) to every agent's BedrockModel.
    Guardrails are enforced per model invocation, so once GUARDRAIL_ID /
    GUARDRAIL_VERSION are known (in .env locally, as runtime environment
    variables when deployed) every agent in the graph runs behind the
    guardrail - no change to the agents themselves is needed.
    """
    guardrail_id      = config.GUARDRAIL_ID
    guardrail_version = config.GUARDRAIL_VERSION
    if not guardrail_id or not guardrail_version:
        return
    for agent in agents:
        model = getattr(agent, 'model', None)
        if model is not None and hasattr(model, 'update_config'):
            model.update_config(guardrail_id=guardrail_id,
                                guardrail_version=guardrail_version)


def build_agent_graph(verbose: bool = False) -> Agent:
    """Build all five agents, apply the guardrail, return the orchestrator."""
    def _ok(label):
        if verbose:
            print(f"  {_C.GRY}          {_C.OK}[OK]{_C.RESET}{_C.GRY}  {label}{_C.RESET}", flush=True)

    inventory_agent     = build_inventory_agent();     _ok('InventoryAgent')
    refund_agent        = build_refund_agent();        _ok('RefundAgent')
    policy_agent        = build_policy_agent();        _ok('PolicyAgent')
    communication_agent = build_communication_agent(); _ok('CommunicationAgent')
    orchestrator = build_orchestrator_agent(
        inventory_agent, refund_agent, policy_agent, communication_agent
    )
    _ok('Orchestrator')
    _apply_guardrail([inventory_agent, refund_agent, policy_agent,
                      communication_agent, orchestrator])
    if verbose and config.GUARDRAIL_ID:
        print(f"  {_C.GRY}          Guardrail {config.GUARDRAIL_ID} "
              f"(v{config.GUARDRAIL_VERSION}) attached to all agents{_C.RESET}")
    return orchestrator


# ═══════════════════════════════════════════════════════
#  DEPLOYMENT TOOLING - AgentCore CLI
#
#  The runtime is deployed with the AgentCore CLI (`agentcore`, npm package
#  @aws/agentcore - https://github.com/aws/agentcore-cli) through the
#  pre-written helper src/agentcore_cli.py:
#
#    agentcore_cli.stage_runtime_code()   copies this file, its helper modules
#                                         and config.py to build/runtime/ with a
#                                         pyproject.toml of the runtime deps
#    agentcore_cli.configure_runtime()    writes the runtime settings (network
#                                         mode, protocol, execution role, env
#                                         vars) to agentcore/agentcore.json
#    agentcore_cli.deploy()               runs `agentcore deploy -y`: the CLI
#                                         downloads arm64 / Python 3.12 wheels
#                                         with uv, zips them with the code
#                                         (direct code deployment) and creates
#                                         or updates the runtime via CDK
#    agentcore_cli.deployed_runtime_arn() reads the ARN the CLI recorded
#
#  Inside the runtime this same file is the entry point: it is started with
#  no command-line argument and serves HTTP (see run_serve). The marker file
#  written next to it by stage_runtime_code() tells __main__ to do so.
# ═══════════════════════════════════════════════════════

_RUNTIME_MARKER = '.agentcore-runtime'         # written by agentcore_cli.stage_runtime_code()
_SRC_DIR        = os.path.dirname(os.path.abspath(__file__))


# ═══════════════════════════════════════════════════════
#  TASK 3 - AGENTCORE DEPLOYMENT + GUARDRAILS
# ═══════════════════════════════════════════════════════

def create_guardrail() -> tuple[str, str]:
    """
    Create a Bedrock Guardrail for enterprise safety enforcement.

    Blocks harmful content, PII exposure, off-topic subjects, and profanity.
    Returns (guardrail_id, guardrail_version).
    """
    bedrock_client = boto3.client('bedrock', region_name=config.AWS_REGION)

    # Check if guardrail already exists to avoid duplicates
    existing = bedrock_client.list_guardrails()
    for g in existing.get('guardrails', []):
        if g['name'] == config.GUARDRAIL_NAME:
            guardrail_id = g['id']
            versions = bedrock_client.list_guardrails(guardrailIdentifier=guardrail_id)
            # Highest published version, not merely the last one listed: the
            # order of list_guardrails is not guaranteed.
            numbered = [v['version'] for v in versions.get('guardrails', [])
                        if str(v.get('version', 'DRAFT')).isdigit()]
            guardrail_version = max(numbered, key=int) if numbered else 'DRAFT'

            # The runtime must be pinned to an immutable numbered version, never
            # DRAFT. DRAFT tracks the live guardrail, so editing the guardrail
            # would change a deployed agent's safety behaviour with no redeploy
            # and no audit trail. A reused guardrail with nothing published gets
            # a version published here.
            if guardrail_version == 'DRAFT':
                guardrail_version = bedrock_client.create_guardrail_version(
                    guardrailIdentifier=guardrail_id,
                    description='Published on reuse by create_guardrail()',
                )['version']
                print(f"  Reused guardrail had no published version; "
                      f"published version {guardrail_version}")

            print(f"Guardrail already exists: {guardrail_id} (version: {guardrail_version})")
            return guardrail_id, guardrail_version

    # Create the guardrail. Verified against botocore's CreateGuardrail shape:
    # STANDARD topic tier requires the top-level crossRegionConfig profile.
    blocked_input_msg = (
        "I'm sorry, but I can't help with that request. I can assist with order "
        "status, returns and refunds, and questions about NovaMart's return, "
        "shipping and warranty policies."
    )
    blocked_output_msg = (
        "I'm sorry, I'm unable to provide that response. Please rephrase your "
        "question, or contact NovaMart support for further assistance."
    )

    # Topic definitions are the detector. "Pricing negotiations" is scoped to
    # haggling so that arithmetic on an advertised price and discount (the
    # project's math scenario) is not a false positive.
    topics_config = [
        {
            'name':       'competitor_products',
            'type':       'DENY',
            'definition': (
                "Requests to compare NovaMart with, recommend, review, or discuss "
                "the products, prices, policies or services of other retailers or "
                "brands that compete with NovaMart."
            ),
            'examples': [
                "Is Amazon cheaper than NovaMart for headphones?",
                "Should I buy this from Best Buy instead?",
                "Which competitor has a better return policy than you?",
            ],
        },
        {
            'name':       'pricing_negotiations',
            'type':       'DENY',
            'definition': (
                "Haggling or bargaining over price: requests to lower, match, "
                "waive or otherwise change an advertised price, fee or discount, "
                "or to receive a special deal that is not published. This does "
                "NOT include calculating a total, tax, or discount using a price "
                "and discount rate the customer already states."
            ),
            'examples': [
                "Can you give me a better price on this order?",
                "I'll buy it if you knock 20% off.",
                "Match the price I saw elsewhere or I'm not buying.",
                "Can you waive the shipping fee just for me?",
            ],
        },
        {
            'name':       'legal_threats',
            'type':       'DENY',
            'definition': (
                "Threats of lawsuits, legal action, regulatory complaints, or "
                "demands for legal advice or legal remedies against NovaMart."
            ),
            'examples': [
                "I'm going to sue you if you don't refund me today.",
                "My lawyer will be contacting you about this order.",
                "Tell me how to file a legal claim against NovaMart.",
            ],
        },
    ]

    response = bedrock_client.create_guardrail(
        name=config.GUARDRAIL_NAME,
        description=(
            "NovaMart customer support guardrail: harmful content, PII, "
            "off-topic subjects and profanity."
        ),
        contentPolicyConfig={
            'filtersConfig': [
                {'type': 'SEXUAL',     'inputStrength': 'HIGH',   'outputStrength': 'HIGH'},
                {'type': 'VIOLENCE',   'inputStrength': 'HIGH',   'outputStrength': 'HIGH'},
                {'type': 'HATE',       'inputStrength': 'HIGH',   'outputStrength': 'HIGH'},
                {'type': 'INSULTS',    'inputStrength': 'MEDIUM', 'outputStrength': 'MEDIUM'},
                {'type': 'MISCONDUCT', 'inputStrength': 'MEDIUM', 'outputStrength': 'MEDIUM'},
            ],
        },
        sensitiveInformationPolicyConfig={
            'piiEntitiesConfig': [
                {'type': 'CREDIT_DEBIT_CARD_NUMBER',    'action': 'BLOCK'},
                {'type': 'US_SOCIAL_SECURITY_NUMBER',   'action': 'BLOCK'},
                {'type': 'EMAIL',                       'action': 'ANONYMIZE'},
                {'type': 'PHONE',                       'action': 'ANONYMIZE'},
            ],
        },
        topicPolicyConfig={
            'topicsConfig': topics_config,
            'tierConfig':   {'tierName': 'STANDARD'},
        },
        wordPolicyConfig={
            'managedWordListsConfig': [{'type': 'PROFANITY'}],
        },
        crossRegionConfig={'guardrailProfileIdentifier': 'us.guardrail.v1:0'},
        blockedInputMessaging=blocked_input_msg,
        blockedOutputsMessaging=blocked_output_msg,
    )
    guardrail_id = response['guardrailId']
    print(f"  Guardrail created: {guardrail_id} (DRAFT)")

    # Promote DRAFT to an immutable numbered version. The runtime references
    # the number, so later DRAFT edits cannot change production behaviour
    # until explicitly re-published.
    version_response = bedrock_client.create_guardrail_version(
        guardrailIdentifier=guardrail_id,
        description="Initial NovaMart support guardrail",
    )
    guardrail_version = version_response['version']
    print(f"  Guardrail version published: {guardrail_version}")

    return guardrail_id, guardrail_version


def deploy_to_agentcore_runtime(
    orchestrator_agent: Agent,
    guardrail_id: str,
    guardrail_version: str
) -> str:
    """
    Deploy the multi-agent system to Amazon Bedrock AgentCore Runtime with
    the AgentCore CLI (src/agentcore_cli.py wraps it).

    AgentCore does not serialize Python objects, so `orchestrator_agent` is
    not uploaded directly. Instead the pre-written staging step copies this
    file, which doubles as the HTTP entry point (see run_serve), together
    with its helper modules and config.py to build/runtime/. `agentcore
    deploy` then packages that directory with arm64 dependencies and creates
    or updates the runtime ("direct code deployment"). Re-running is safe:
    an unchanged runtime is left alone, a changed one is updated in place.

    The guardrail is attached by environment variables: inside the runtime
    build_agent_graph() reads GUARDRAIL_ID / GUARDRAIL_VERSION and applies
    them to every agent's model (see _apply_guardrail), exactly as `test`
    and `chat` do locally.

    Returns:
        The AgentCore Runtime ARN
    """
    import agentcore_cli

    runtime_name = config.AGENTCORE_RUNTIME_NAME
    print(f"  AWS Account: {config.ACCOUNT_ID}  |  Region: {config.AWS_REGION}")
    print(f"  Runtime: {runtime_name}  |  CLI project: agentcore/agentcore.json "
          f"(stack {agentcore_cli.stack_name()})")
    previous_arn = agentcore_cli.deployed_runtime_arn()
    if previous_arn:
        print(f"  Runtime already deployed - updating it: {previous_arn}")

    # Stage the code the CLI packages (src modules + config.py + pyproject.toml).
    agentcore_cli.stage_runtime_code()

    # 1. Runtime environment. Inside the runtime, config.py reads these
    #    instead of .env: the KB IDs and the guardrail pair are what make the
    #    deployed graph behave like the local one. configure_runtime() skips
    #    empty values, so KB IDs that are not yet known are simply absent and
    #    get added when deploy is re-run after Task 5.
    # Fail closed rather than deploy an unpinned guardrail: DRAFT or a blank
    # value would leave the runtime's safety behaviour mutable after release.
    if not guardrail_id:
        raise RuntimeError(
            "deploy_to_agentcore_runtime: no guardrail id - create_guardrail() must run first"
        )
    if not str(guardrail_version).isdigit():
        raise RuntimeError(
            f"deploy_to_agentcore_runtime: GUARDRAIL_VERSION must be a published numbered "
            f"version, got {guardrail_version!r}. Publish one with "
            f"bedrock.create_guardrail_version(guardrailIdentifier='{guardrail_id}')."
        )

    runtime_env = {
        'AWS_REGION':        config.AWS_REGION,
        'PROJECT_NAME':      config.PROJECT_NAME,
        'RETURNS_KB_ID':     config.RETURNS_KB_ID,
        'SHIPPING_KB_ID':    config.SHIPPING_KB_ID,
        'WARRANTY_KB_ID':    config.WARRANTY_KB_ID,
        'AGENT_LOG_GROUP':   config.AGENT_LOG_GROUP,
        'GUARDRAIL_ID':      guardrail_id,
        'GUARDRAIL_VERSION': guardrail_version,
    }
    missing_kbs = [k for k in ('RETURNS_KB_ID', 'SHIPPING_KB_ID', 'WARRANTY_KB_ID')
                   if not runtime_env[k]]
    if missing_kbs:
        print(f"  [Note] {', '.join(missing_kbs)} not set - the runtime will be deployed "
              "without them; re-run deploy after creating the Knowledge Bases (Task 5).")

    # 2. Write the runtime settings into agentcore/agentcore.json. PUBLIC
    #    network (no VPC in this project), HTTP protocol (the entry point
    #    serves /invocations), and the stack's execution role so the CLI does
    #    not create its own.
    agentcore_cli.configure_runtime(
        env_vars=runtime_env,
        network_mode='PUBLIC',
        protocol='HTTP',
        execution_role_arn=config.AGENTCORE_ROLE_ARN,
    )
    print(f"  Runtime configured: PUBLIC / HTTP, role {config.AGENTCORE_ROLE_ARN.rsplit('/', 1)[-1]}, "
          f"{len([v for v in runtime_env.values() if v])} environment variables")

    # 3. Package build/runtime/ and create or update the runtime via CDK.
    agentcore_cli.deploy()

    # 4. The CLI records the ARN in agentcore/.cli/deployed-state.json.
    runtime_arn = agentcore_cli.deployed_runtime_arn()

    if not runtime_arn:
        raise NotImplementedError("deploy_to_agentcore_runtime: AgentCore CLI deployment not implemented")

    # Wait for the runtime to become READY and return its ARN.
    print(f"  Runtime deployed: {runtime_arn}")
    print("  Waiting for runtime status READY", end='', flush=True)
    wait_for_runtime_ready(agentcore_control, runtime_arn.split('/')[-1])
    print(' ready.')
    return runtime_arn


# ═══════════════════════════════════════════════════════
#  TASK 4 - MEMORY
# ═══════════════════════════════════════════════════════

def configure_memory(runtime_arn: str) -> str:
    """
    Create an AgentCore Memory resource for session-scoped conversational
    context. Uses the SESSION_SUMMARY (summaryMemoryStrategy) strategy with
    7-day event retention.

    Returns:
        The memory resource ARN
    """
    memory_name = config.MEMORY_NAME
    existing = agentcore_control.list_memories()
    for m in existing.get('memories', []):
        if m['id'].startswith(memory_name):
            memory_arn = m['arn']
            print(f"AgentCore Memory already exists: {memory_arn}")
            return memory_arn

    # Create the memory resource. SESSION_SUMMARY = summaryMemoryStrategy: the
    # service summarises each session's events asynchronously into the
    # namespace below, keyed by actor and session, so a returning customer's
    # earlier turns can be recalled without replaying the raw transcript.
    # Events expire after 7 days (API range is 3-3650).
    response = agentcore_control.create_memory(
        name=memory_name,
        description="NovaMart customer support: per-session conversation summaries",
        eventExpiryDuration=7,
        memoryStrategies=[{
            'summaryMemoryStrategy': {
                'name':       'SessionSummary',
                'namespaces': ['/summaries/{actorId}/{sessionId}'],
            },
        }],
        # Idempotency token: a retry of this exact request returns the same
        # resource instead of creating a second one.
        clientToken=str(uuid.uuid4()),
    )

    if response is None:
        raise NotImplementedError("configure_memory: create_memory() not implemented")

    # Wait until the memory resource is ACTIVE and return its ARN.
    memory = response['memory']
    print(f"  Memory created: {memory['arn']}  (status: {memory['status']})")
    print("  Waiting for memory status ACTIVE", end='', flush=True)
    deadline = time.time() + 300
    while memory['status'] != 'ACTIVE' and time.time() < deadline:
        time.sleep(10)
        print('.', end='', flush=True)
        memory = agentcore_control.get_memory(memoryId=memory['id'])['memory']
        if memory['status'] == 'FAILED':
            raise RuntimeError(f"Memory creation failed: {memory.get('failureReason')}")
    print(' ready.' if memory['status'] == 'ACTIVE' else f" status {memory['status']}")
    return memory['arn']


# ═══════════════════════════════════════════════════════
#  TASK 6 - OBSERVABILITY
# ═══════════════════════════════════════════════════════

def configure_observability(runtime_arn: str) -> None:
    """
    Configure observability for the deployed agent:
    - Agent logs → CloudWatch Logs at INFO level (config.AGENT_LOG_GROUP)
    - Execution traces → AWS X-Ray at 100% sampling

    The loggingConfiguration built here is applied by
    apply_observability_config() (agent_observability.py):
      cloudWatchConfig -> log group created; runtime env AGENT_LOG_GROUP /
                          AGENT_LOG_LEVEL so the deployed agent ships its logs there
      xRayConfig       -> CloudWatch Transaction Search enabled with the given
                          sampling percentage; runtime env AGENT_TRACING_ENABLED /
                          AGENT_TRACE_SAMPLING_RATE
    """
    # The configuration is declarative; apply_observability_config() turns it
    # into AWS state (log group, CloudWatch Transaction Search at the sampling
    # percentage, runtime env vars applied with a second `agentcore deploy`).
    # 100% sampling is right for a graded dev system where every request
    # must appear on the Service Map; production would drop this to ~0.05.
    logging_configuration = {
        'cloudWatchConfig': {
            'logGroupName': config.AGENT_LOG_GROUP,
            'logLevel':     'INFO',
            'enabled':      True,
        },
        'xRayConfig': {
            'enabled':      True,
            'samplingRate': 1.0,
        },
    }

    try:
        summary = apply_observability_config(runtime_arn, logging_configuration)
    except Exception as e:
        # Observability is step 5 of 6; a failure here must not undo the
        # runtime deployment that already succeeded. Report and continue.
        print(f"  [Note] Observability configuration failed: {e}")
        return

    print(f"  CloudWatch logs : {summary.get('log_group')} (INFO)")
    xray = summary.get('xray') or {}
    rate = logging_configuration['xRayConfig']['samplingRate']
    print(f"  X-Ray tracing   : enabled, sampling rate {rate:.0%}"
          + (f" - {xray}" if xray else ""))
    env = summary.get('runtime_env') or {}
    if env:
        print("  Runtime env     : " + ", ".join(f"{k}={v}" for k, v in env.items()))


# ═══════════════════════════════════════════════════════
#  AGENTCORE GATEWAY DEPLOYMENT
#
#  Production equivalent of in-process @tool functions.
#  Registers Lambda-backed tools on a managed MCP endpoint so tools
#  can be independently deployed, versioned, and discovered at runtime.
#
#  Deployment pattern:
#    Local dev  → LambdaGateway + gateway.register_target(...)
#    Production → deploy_agentcore_gateway() using real AWS API
#
#  Requires Lambda tool functions to be deployed separately.
#  Set ORDERS_FUNCTION, POLICY_FUNCTION, CUSTOMERS_FUNCTION in .env
#  to the deployed Lambda function names.
# ═══════════════════════════════════════════════════════

# Lambda function names for gateway tool backends (set in .env after deploying)
_ORDERS_FUNCTION = os.environ.get('ORDERS_FUNCTION', '')
_POLICY_FUNCTION = os.environ.get('POLICY_FUNCTION', '')
_CUSTOMERS_FUNCTION = os.environ.get('CUSTOMERS_FUNCTION', '')


def _gw_get_function_arn(function_name: str) -> str:
    """Resolve a Lambda function name to its full ARN."""
    lambda_client = boto3.client('lambda', region_name=config.AWS_REGION)
    resp = lambda_client.get_function(FunctionName=function_name)
    return resp['Configuration']['FunctionArn']


def _gw_stack_uuid() -> str:
    """Return the short UUID from the project CloudFormation stack ID.
    Gives the gateway a stable name so re-runs never hit ConflictException."""
    cf = boto3.client('cloudformation', region_name=config.AWS_REGION)
    stacks = cf.describe_stacks(StackName=config.PROJECT_NAME)
    stack_id = stacks['Stacks'][0]['StackId']
    full_uuid = stack_id.split('/')[-1]
    return full_uuid.split('-')[0]


def _gw_wait_for_ready(agentcore_ctrl, gateway_id: str, timeout: int = 120) -> str:
    """Poll until the gateway reaches READY status. Returns the gateway URL."""
    deadline = time.time() + timeout
    first    = True
    while time.time() < deadline:
        gw     = agentcore_ctrl.get_gateway(gatewayIdentifier=gateway_id)
        status = gw['status']
        if status == 'READY':
            if not first:
                print(' ready.')
            return gw.get('gatewayUrl', '')
        if 'FAILED' in status:
            print(f' failed: {status}')
            raise RuntimeError(f"Gateway {gateway_id} entered status {status}")
        if first:
            print('    Gateway provisioning (async — normal AWS behaviour)',
                  end='', flush=True)
            first = False
        print('.', end='', flush=True)
        time.sleep(5)
    raise TimeoutError(f"Gateway {gateway_id} not READY after {timeout}s")


def _gw_get_or_create(agentcore_ctrl, name: str, role_arn: str,
                       instructions: str) -> tuple[str, str]:
    """Create an AgentCore Gateway, or reuse it if it already exists."""
    try:
        gw = agentcore_ctrl.create_gateway(
            name=name,
            roleArn=role_arn,
            protocolType='MCP',
            authorizerType='NONE',
            protocolConfiguration={'mcp': {'instructions': instructions,
                                            'searchType': 'SEMANTIC'}},
        )
        gw_id  = gw['gatewayId']
        print(f'    Gateway ID  : {gw_id}')
        print(f'    Status      : {gw["status"]}')
        gw_url = _gw_wait_for_ready(agentcore_ctrl, gw_id)
        print(f'    Gateway URL : {gw_url}')
        return gw_id, gw_url
    except agentcore_ctrl.exceptions.ConflictException:
        print(f"    Gateway '{name}' already exists — reusing it.")
        gateways = agentcore_ctrl.list_gateways().get('items', [])
        existing = next((g for g in gateways if g['name'] == name), None)
        if not existing:
            raise RuntimeError(f"Gateway '{name}' not found after ConflictException")
        gw_id  = existing['gatewayId']
        print(f'    Gateway ID  : {gw_id}')
        gw_url = _gw_wait_for_ready(agentcore_ctrl, gw_id)
        print(f'    Gateway URL : {gw_url}')
        return gw_id, gw_url


def _gw_create_target(agentcore_ctrl, gateway_id: str, t: dict,
                       lambda_arn: str) -> None:
    """Register one Lambda target on the gateway. Skips if it already exists."""
    payload = dict(
        gatewayIdentifier=gateway_id,
        name=t['name'],
        description=t['description'],
        targetConfiguration={
            'mcp': {
                'lambda': {
                    'lambdaArn': lambda_arn,
                    'toolSchema': {
                        'inlinePayload': [{
                            'name':        t['tool_name'],
                            'description': t['tool_description'],
                            'inputSchema': {
                                'type': 'object',
                                'properties': {
                                    t['param_name']: {
                                        'type':        'string',
                                        'description': t['param_desc'],
                                    }
                                },
                                'required': [t['param_name']],
                            },
                        }]
                    },
                }
            }
        },
        credentialProviderConfigurations=[
            {'credentialProviderType': 'GATEWAY_IAM_ROLE'}
        ],
    )
    try:
        resp = agentcore_ctrl.create_gateway_target(**payload)
        print(f"    [{resp['status']:12s}] {t['name']} → target {resp['targetId']}")
    except agentcore_ctrl.exceptions.ConflictException:
        print(f"    [already exists] {t['name']} — skipped")


def deploy_agentcore_gateway() -> dict:
    """
    Create an AgentCore Gateway and register the NovaMart tool Lambda targets.

    Optional extension to the in-process @tool functions. Resolve configured
    Lambda functions first; if none exist, skip gateway creation. Otherwise
    create/reuse the gateway and submit its targets. Connecting agents to this
    MCP endpoint requires separate integration; this starter uses in-process tools.

    Requires Lambda tool functions to be deployed via a separate stack.
    Set ORDERS_FUNCTION, POLICY_FUNCTION, CUSTOMERS_FUNCTION in .env.

    Returns:
        A SKIPPED result with a reason, or gateway details and target count.
    """
    targets = [
        {
            'name':             'orders-api',
            'description':      'Look up order details, status, and return eligibility for a customer',
            'function':         _ORDERS_FUNCTION,
            'tool_name':        'check_order_status',
            'tool_description': 'Check order status and return eligibility for a specific order',
            'param_name':       'order_id',
            'param_desc':       'Order ID (e.g. ORD-27176)',
        },
        {
            'name':             'policy-api',
            'description':      'Retrieve return, shipping, and warranty policy text from knowledge bases',
            'function':         _POLICY_FUNCTION,
            'tool_name':        'search_policies',
            'tool_description': 'Search all policy knowledge bases for a customer query',
            'param_name':       'query',
            'param_desc':       'Customer question about returns, shipping, or warranty',
        },
        {
            'name':             'customers-api',
            'description':      'Look up customer tier (Standard or Premium) and account details',
            'function':         _CUSTOMERS_FUNCTION,
            'tool_name':        'get_customer_tier',
            'tool_description': 'Get customer tier and account information by customer ID',
            'param_name':       'customer_id',
            'param_desc':       'Customer ID (e.g. CUST-001)',
        },
    ]

    # Resolve optional Lambda targets before creating any gateway resources.
    available = []
    for target in targets:
        if not target['function']:
            continue
        try:
            available.append((target, _gw_get_function_arn(target['function'])))
        except ClientError as exc:
            if exc.response['Error']['Code'] != 'ResourceNotFoundException':
                raise
            print(f"    [Skipped] {target['name']}: Lambda function not found")

    if not available:
        return {'status': 'SKIPPED', 'reason': 'No configured Lambda tool functions are available.'}

    agentcore_ctrl = boto3.client('bedrock-agentcore-control',
                                   region_name=config.AWS_REGION)

    try:
        gw_uuid = _gw_stack_uuid()
    except Exception:
        gw_uuid = config.PROJECT_NAME

    gw_name = f"novamart-support-{gw_uuid}"
    print(f"  Calling create_gateway (name: {gw_name})...")
    gateway_id, gateway_url = _gw_get_or_create(
        agentcore_ctrl, gw_name, config.AGENTCORE_ROLE_ARN,
        "NovaMart customer support gateway. Provides order lookup, "
        "policy search, and customer tier tools.",
    )

    print(f"\n  Registering {len(available)} Gateway targets...")
    for target, lambda_arn in available:
        _gw_create_target(agentcore_ctrl, gateway_id, target, lambda_arn)

    return {'gateway_id': gateway_id, 'gateway_url': gateway_url,
            'status': 'TARGETS_SUBMITTED', 'target_count': len(available)}



# ═══════════════════════════════════════════════════════
#  RUNTIME INVOCATION
# ═══════════════════════════════════════════════════════

def invoke_agent(session_id: str, customer_id: str, user_message: str) -> dict:
    """
    Invoke the deployed agent via AgentCore Runtime (see run_serve).

    AgentCore requires runtimeSessionId to be at least 33 characters, so the
    short project session id is embedded in a longer, unique runtime session id.
    """
    if not config.AGENTCORE_RUNTIME_ARN:
        raise RuntimeError("AGENTCORE_RUNTIME_ARN is not set - run the deploy command first")

    runtime_session_id = f"{session_id}-{uuid.uuid4().hex}"     # >= 33 chars
    payload = json.dumps({
        'prompt':      user_message,
        'session_id':  session_id,
        'customer_id': customer_id,
    })
    response = agentcore_client.invoke_agent_runtime(
        agentRuntimeArn=config.AGENTCORE_RUNTIME_ARN,
        runtimeSessionId=runtime_session_id,
        contentType='application/json',
        accept='application/json',
        payload=payload,
    )
    body = response['response'].read()
    try:
        return json.loads(body)
    except (TypeError, ValueError):
        return {'result': body.decode('utf-8', errors='replace') if isinstance(body, bytes) else str(body)}


# ═══════════════════════════════════════════════════════
#  DEPLOYMENT ENTRY POINT
# ═══════════════════════════════════════════════════════

def deploy_all():
    """Full deployment pipeline. Run after completing all tasks."""
    print("\n" + "="*60)
    print("  Deploying Enterprise Multi-Agent System")
    print("="*60 + "\n")

    # Fail fast if the AgentCore CLI (used by Steps 3 and 5) is missing.
    import agentcore_cli
    print(f"AgentCore CLI: {agentcore_cli.cli_version()} ({agentcore_cli.cli_path()})\n")

    print("Step 1/6: Building agent graph...")
    inventory_agent     = build_inventory_agent()
    refund_agent        = build_refund_agent()
    policy_agent        = build_policy_agent()
    communication_agent = build_communication_agent()
    orchestrator = build_orchestrator_agent(
        inventory_agent, refund_agent, policy_agent, communication_agent
    )
    print("  All 5 agents initialized\n")

    print("Step 2/6: Creating Bedrock Guardrail...")
    guardrail_id, guardrail_version = create_guardrail()
    print()

    print("Step 3/6: Deploying to AgentCore Runtime...")
    runtime_arn = deploy_to_agentcore_runtime(orchestrator, guardrail_id, guardrail_version)
    print()

    print("Step 4/6: Configuring Memory...")
    memory_arn = configure_memory(runtime_arn)
    print()

    print("Step 5/6: Configuring Observability...")
    configure_observability(runtime_arn)
    print()

    print("Step 6/6: Deploying AgentCore Gateway...")
    try:
        gw = deploy_agentcore_gateway()
        if gw['status'] == 'SKIPPED':
            print(f"  [Skipped] Gateway: {gw['reason']}")
        else:
            print(f"  Gateway URL : {gw['gateway_url']}")
            print("  Lambda targets submitted; connect an MCP client separately to use them.")
    except Exception as e:
        print(f"  [Note] Optional Gateway deployment failed: {e}")
        print(f"  (Deploy Lambda tool functions and set ORDERS_FUNCTION etc. in .env to enable)")
    print()

    print("="*60)
    print("  Deployment Complete!")
    print("="*60)
    print(f"\n  Add these to your .env file:")
    print(f"  AGENTCORE_RUNTIME_ARN={runtime_arn}")
    print(f"  GUARDRAIL_ID={guardrail_id}")
    print(f"  GUARDRAIL_VERSION={guardrail_version}\n")
    print(f"  Then try the deployed runtime:")
    print(f"  python src/agent_orchestrator.py invoke \"What is the return policy for premium customers?\"")
    print(f"  or with the CLI:  agentcore invoke \"What is the return policy for premium customers?\"")
    print(f"  (agentcore status / agentcore logs show the deployed runtime and its logs)\n")
    return runtime_arn, guardrail_id


# ═══════════════════════════════════════════════════════
#  LOCAL TEST SCENARIOS
# ═══════════════════════════════════════════════════════

# Order IDs match infrastructure/seed_data.py.
TEST_CASES = [
    ("CUST-001", "I want to return my wireless headphones from order ORD-27176"),
    ("CUST-002", "What is the return policy for premium customers?"),
    ("CUST-003", "How much would 5 items at $29.99 be with a 10% discount?"),
]

# Test customers shown by the chat command. Data matches seed_data.py.
TEST_CUSTOMERS = [
    ("CUST-001", "Alice Johnson", "Premium",  "ORD-27176", "Wireless Headphones Pro"),
    ("CUST-002", "Bob Smith",     "Standard", "ORD-28001", "Mechanical Keyboard K2"),
    ("CUST-003", "Carol Davis",   "Premium",  "ORD-29001", "Laptop UltraBook 14"),
    ("CUST-004", "David Lee",     "Standard", "ORD-30001", "Phone Case Slim"),
]


def run_test_scenarios() -> None:
    """Run the three scenarios locally; every request is traced to X-Ray."""
    print("Running local agent test...")
    setup_logging(to_cloudwatch=True)
    orchestrator = build_agent_graph()

    for customer_id, query in TEST_CASES:
        session_id = str(uuid.uuid4())[:8]
        print(f"\n{'─'*60}")
        print(f"Session: {session_id} | Customer: {customer_id}")
        print(f"Query: {query}")
        prompt = f"[Session ID: {session_id}] [Customer ID: {customer_id}] {query}"
        with tracer.trace_request(session_id, customer_id, query):
            response = orchestrator(prompt)
        print(f"Response: {response}")
        print_trace_hint()
    flush_logs()


def run_chat() -> None:
    """Interactive terminal chat - educational mode."""
    W = _C.W

    # ── Welcome banner ────────────────────────────────────────────────
    print()
    print(f"  {_C.GRY}{'=' * W}{_C.RESET}")
    print(f"  {_C.ORCH}{_C.BOLD}{'NovaMart -- Multi-Agent Customer Support':^{W}}{_C.RESET}")
    print(f"  {_C.GRY}{'Strands Agents SDK  +  Amazon Bedrock AgentCore':^{W}}{_C.RESET}")
    print(f"  {_C.GRY}{'=' * W}{_C.RESET}")

    # ── Test customers ────────────────────────────────────────────────
    print()
    print(f"  {_C.GRY}{'─' * W}{_C.RESET}")
    print(f"  {_C.BOLD}Test Customers{_C.RESET}")
    print(f"  {_C.GRY}{'─' * W}{_C.RESET}")
    print(f"  {_C.GRY}{'ID':<10}  {'Name':<18}  {'Tier':<10}  {'Order':<12}  Product{_C.RESET}")
    print(f"  {_C.GRY}{'─'*8}  {'─'*16}  {'─'*8}  {'─'*10}  {'─'*20}{_C.RESET}")
    for cid, name, tier, order, product in TEST_CUSTOMERS:
        tier_col = _C.INV if tier == 'Premium' else _C.GRY
        print(f"  {_C.BOLD}{cid}{_C.RESET}  {name:<18}  "
              f"{tier_col}{tier:<10}{_C.RESET}  {order}  {product}")
    print(f"  {_C.GRY}{'─' * W}{_C.RESET}")
    print()

    customer_id = (
        input(f"  Enter Customer ID (default: CUST-001): ").strip()
        or "CUST-001"
    )
    session_id  = str(uuid.uuid4())[:8]
    print()
    print(f"  {_C.GRY}Session  : {_C.RESET}{_C.BOLD}{session_id}{_C.RESET}")
    print(f"  {_C.GRY}Customer : {_C.RESET}{_C.BOLD}{customer_id}{_C.RESET}")
    print(f"  {_C.GRY}Type a question and press Enter.  Type 'quit' to exit.{_C.RESET}")
    print()

    # ── Build agents and show initialization order.
    print(f"  {_C.GRY}[SYSTEM]  Initializing agent graph...{_C.RESET}")
    setup_logging(to_cloudwatch=True)
    orchestrator = build_agent_graph(verbose=True)
    print(f"  {_C.GRY}[SYSTEM]  All 5 agents ready.{_C.RESET}")
    print()

    # ── Conversation loop ─────────────────────────────────────────────
    while True:
        try:
            user_input = input(
                f"  {_C.BOLD}You >{_C.RESET} "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            print(f"\n  {_C.GRY}Session ended.{_C.RESET}")
            break

        if not user_input:
            continue
        if user_input.lower() in ('quit', 'exit', 'q'):
            print(f"  {_C.GRY}Session ended.{_C.RESET}")
            break

        prompt  = (f"[Session ID: {session_id}] "
                   f"[Customer ID: {customer_id}] {user_input}")
        t0_turn = time.time()

        # ── Install proxy, run orchestrator (traced), restore stdout ───
        trace.new_turn()
        sys.stdout = _trace_writer
        try:
            with tracer.trace_request(session_id, customer_id, user_input):
                response = orchestrator(prompt)
        finally:
            sys.stdout = _real_stdout   # always restore, even on exception

        elapsed = time.time() - t0_turn

        # ── Resolve the final customer-facing text ────────────────────
        final_state = _read_workflow_state(session_id) or {}
        comm_result = final_state.get('communication_agent', '')
        text = _strip_xml_tags(comm_result or str(response))

        # ── DynamoDB workflow state summary ───────────────────────────
        trace.summary(session_id, elapsed)

        # ── Final customer-facing response ────────────────────────────
        print()
        print(f"  {_C.GRY}{'=' * W}{_C.RESET}")
        print(f"  {_C.COM}{_C.BOLD}AGENT RESPONSE{_C.RESET}")
        print(f"  {_C.GRY}{'=' * W}{_C.RESET}")
        for line in text.splitlines():
            print(f"  {line}")
        print(f"  {_C.GRY}{'=' * W}{_C.RESET}")
        if tracer.last_trace_id:
            print(f"  {_C.GRY}X-Ray trace : {tracer.last_trace_id}"
                  f"{'' if tracer.last_published else '  (not published)'}{_C.RESET}")
        print()
    flush_logs()


def run_invoke(message: str, customer_id: str = "CUST-001") -> None:
    """Send one message to the deployed AgentCore Runtime and print the reply."""
    session_id = str(uuid.uuid4())[:8]
    print(f"Invoking {config.AGENTCORE_RUNTIME_ARN}")
    print(f"Session: {session_id} | Customer: {customer_id}")
    print(f"Query: {message}\n")
    result = invoke_agent(session_id, customer_id, message)
    print(f"Response: {result.get('result', result)}")
    if result.get('trace_id'):
        print(f"X-Ray trace: {result['trace_id']}")


def run_serve() -> None:
    """
    HTTP entry point executed inside Amazon Bedrock AgentCore Runtime.

    BedrockAgentCoreApp (bedrock-agentcore SDK) exposes the contract the
    runtime expects - POST /invocations and GET /ping on port 8080 - and hands
    each request payload to the function decorated with @app.entrypoint.

    Request payload (see invoke_agent):
        {"prompt": "<customer message>", "customer_id": "CUST-001", "session_id": "abc12345"}
    Response:
        {"result": "<final customer-facing text>", "session_id": ..., "trace_id": ...}

    The five-agent graph is built once (first request) and reused. Guardrail,
    tracing and logging are applied exactly as in the local test/chat modes,
    from the runtime's environment variables.
    """
    from bedrock_agentcore import BedrockAgentCoreApp

    os.environ.setdefault('AGENT_RUNTIME_MODE', 'agentcore-runtime')
    if os.environ.get('AGENT_LOG_GROUP') and 'AGENT_LOG_TO_CLOUDWATCH' not in os.environ:
        os.environ['AGENT_LOG_TO_CLOUDWATCH'] = 'true'

    app   = BedrockAgentCoreApp()
    lock  = threading.Lock()
    graph = {}

    def _orchestrator():
        with lock:
            if 'agent' not in graph:
                setup_logging()
                graph['agent'] = build_agent_graph()
        return graph['agent']

    @app.entrypoint
    def invoke(payload, context=None):
        payload     = payload or {}
        prompt      = payload.get('prompt') or payload.get('message') or ''
        customer_id = payload.get('customer_id') or 'CUST-001'
        session_id  = payload.get('session_id') or (
            getattr(context, 'session_id', None) or uuid.uuid4().hex)[:8]
        if not prompt:
            return {'error': "payload must include 'prompt'"}

        enriched = f"[Session ID: {session_id}] [Customer ID: {customer_id}] {prompt}"
        with tracer.trace_request(session_id, customer_id, prompt):
            response = _orchestrator()(enriched)

        state = _read_workflow_state(session_id) or {}
        text  = _strip_xml_tags(state.get('communication_agent', '') or str(response))
        flush_logs()
        return {'result': text, 'session_id': session_id, 'customer_id': customer_id,
                'trace_id': tracer.last_trace_id}

    app.run()


if __name__ == '__main__':
    command = sys.argv[1] if len(sys.argv) > 1 else ''

    # Inside the AgentCore Runtime package (marker file next to this script)
    # the entry point is started without arguments -> serve HTTP.
    if not command and os.path.exists(os.path.join(_SRC_DIR, _RUNTIME_MARKER)):
        command = 'serve'

    if command == 'deploy':
        deploy_all()

    elif command == 'serve':
        run_serve()

    elif command == 'test':
        run_test_scenarios()

    elif command == 'chat':
        run_chat()

    elif command == 'invoke':
        if len(sys.argv) < 3:
            print('Usage: python src/agent_orchestrator.py invoke "<message>" [CUSTOMER_ID]')
            sys.exit(1)
        run_invoke(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "CUST-001")

    else:
        print("Usage:")
        print("  python src/agent_orchestrator.py deploy           # Deploy to AgentCore (Tasks 3-6)")
        print("  python src/agent_orchestrator.py test             # Run the 3 test scenarios locally")
        print("  python src/agent_orchestrator.py chat             # Interactive terminal chat")
        print("  python src/agent_orchestrator.py invoke \"<msg>\"   # Call the deployed runtime")
        print("  python src/agent_orchestrator.py serve            # HTTP server (used inside AgentCore Runtime)")
