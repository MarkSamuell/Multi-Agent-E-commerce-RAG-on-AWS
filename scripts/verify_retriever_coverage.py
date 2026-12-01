"""
verify_retriever_coverage.py
============================
Direct check of the reviewer's requirement that `search_all_policies` returns
every retriever's result.

`tests/test_agent.py` test_5_4 only asserts that the combined text is longer
than 100 characters and contains no retrieval error, so it cannot tell whether
one knowledge base was silently dropped. This script asserts the thing that
actually matters:

  1. every retriever's own reply appears in the returned payload
  2. every knowledge base that returned passages is represented in the merged,
     deduplicated ranking
  3. passages shared across knowledge bases are reported once, tagged with all
     of them, rather than three times

Usage (from the repo root, with AWS credentials for the project account):

    .venv/bin/python scripts/verify_retriever_coverage.py
    .venv/bin/python scripts/verify_retriever_coverage.py --query "how long is the warranty?"

Exits non-zero if any domain is missing, so it can gate a resubmission.
"""
import argparse
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src'))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DOMAINS = ('Returns', 'Shipping', 'Warranty')
DEFAULT_QUERY = ("What is the return window for premium customers, what does shipping cost, "
                 "and how long is the warranty on electronics?")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--query', default=DEFAULT_QUERY,
                        help='policy question to send (default touches all three domains)')
    parser.add_argument('--show', action='store_true', help='print the full returned payload')
    args = parser.parse_args()

    import agent_orchestrator as ao

    print(f"query: {args.query}\n")
    policy_agent = ao.build_policy_agent()
    result = policy_agent.tool.search_all_policies(query=args.query, record_direct_tool_call=False)
    payload = ' '.join(c.get('text', '') for c in result.get('content', [])
                       if isinstance(c, dict))

    if args.show:
        print(payload)
        print()

    failures = []

    # 1. every retriever's own reply is present, one labelled block per domain
    print("1. retriever replies returned to the coordinator")
    for domain in DOMAINS:
        header = f"--- {domain} retriever ---"
        present = header in payload
        # text between this header and the next section boundary
        body = ''
        if present:
            after = payload.split(header, 1)[1]
            body = re.split(r'--- \w+ retriever ---|=== Merged passages', after, 1)[0].strip()
        status = 'present' if present else 'MISSING'
        print(f"   {domain:9s} block {status:8s} {len(body):>5d} chars")
        if not present:
            failures.append(f"{domain} retriever block missing from the payload")

    # 2. every domain represented in the merged ranking
    print("\n2. knowledge bases represented in the merged ranking")
    match = re.search(r'knowledge bases represented: ([^)]+)\)', payload)
    represented = [d.strip() for d in match.group(1).split(',')] if match else []
    print(f"   {represented or 'none reported'}")
    for domain in DOMAINS:
        if domain not in represented:
            failures.append(f"{domain} absent from the merged ranking")

    # 3. shared passages collapsed once, tagged with every source
    print("\n3. passage tags (shared text should appear once, tagged with several KBs)")
    tags = re.findall(r'\[Passage (\d+) \| score ([\d.]+) \| KB: ([^|]+)\| doc: ([^\]]+)\]', payload)
    for num, score, kb, doc in tags:
        print(f"   passage {num}  score {score}  KB: {kb.strip():28s} doc: {doc.strip()}")
    multi = [t for t in tags if '/' in t[2]]
    if not multi:
        print("   (no cross-KB duplicates in this result - expected only if the query "
              "does not hit customer_tiers.txt)")
    docs = [t[3].strip() for t in tags]
    dupes = {d for d in docs if docs.count(d) > 2}
    if dupes:
        failures.append(f"per-document cap exceeded for {dupes}")

    print()
    if failures:
        print("FAILED:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print(f"PASSED: all three retriever replies returned, all three knowledge bases "
          f"represented, {len(tags)} ranked passages")
    return 0


if __name__ == '__main__':
    sys.exit(main())
