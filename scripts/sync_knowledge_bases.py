"""
sync_knowledge_bases.py
=======================
Post-deploy step for infrastructure/knowledge_bases_stack.yaml.

CloudFormation can create a Knowledge Base and its S3 data source, but it has
no resource that starts an ingestion job ("Sync" in the console). This script
starts one job per data source and polls until every job reaches COMPLETE,
which is what tests/test_agent.py task5 checks for.

Usage (from the repo root, with AWS credentials for the project account):

    .venv/bin/python scripts/sync_knowledge_bases.py            # sync all three
    .venv/bin/python scripts/sync_knowledge_bases.py --status   # just report

Idempotent: re-running starts a new incremental job; Bedrock skips unchanged
documents.
"""
import argparse
import os
import sys
import time

import boto3

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402  (reads the KB IDs from the stack exports)

KBS = [
    ('Returns',  config.RETURNS_KB_ID),
    ('Shipping', config.SHIPPING_KB_ID),
    ('Warranty', config.WARRANTY_KB_ID),
]
TERMINAL = {'COMPLETE', 'FAILED', 'STOPPED'}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--status', action='store_true', help='report the latest job per data source, start nothing')
    parser.add_argument('--timeout', type=int, default=600, help='seconds to wait for COMPLETE (default 600)')
    args = parser.parse_args()

    agent = boto3.client('bedrock-agent', region_name=config.AWS_REGION)

    missing = [label for label, kb_id in KBS if not kb_id]
    if missing:
        print(f"ERROR: no Knowledge Base ID for {', '.join(missing)}. "
              "Deploy infrastructure/knowledge_bases_stack.yaml first (config.py reads the exports).")
        return 1

    jobs = []   # (label, kb_id, ds_id, job_id)
    for label, kb_id in KBS:
        kb = agent.get_knowledge_base(knowledgeBaseId=kb_id)['knowledgeBase']
        sources = agent.list_data_sources(knowledgeBaseId=kb_id)['dataSourceSummaries']
        print(f"{label:9s} KB {kb_id}  status={kb['status']}  data sources={len(sources)}")
        for ds in sources:
            ds_id = ds['dataSourceId']
            if args.status:
                summaries = agent.list_ingestion_jobs(knowledgeBaseId=kb_id, dataSourceId=ds_id,
                                                      sortBy={'attribute': 'STARTED_AT', 'order': 'DESCENDING'},
                                                      maxResults=1)['ingestionJobSummaries']
                last = summaries[0] if summaries else None
                print(f"          data source {ds['name']} ({ds_id}): "
                      + (f"last job {last['status']} at {last['startedAt']:%Y-%m-%d %H:%M:%S}" if last else "no jobs yet"))
                continue
            job = agent.start_ingestion_job(
                knowledgeBaseId=kb_id, dataSourceId=ds_id,
                description='sync_knowledge_bases.py',
            )['ingestionJob']
            print(f"          started job {job['ingestionJobId']} on data source {ds['name']}")
            jobs.append((label, kb_id, ds_id, job['ingestionJobId']))

    if args.status or not jobs:
        return 0

    print("\nWaiting for ingestion jobs", end='', flush=True)
    deadline = time.time() + args.timeout
    pending = dict(((kb_id, ds_id), (label, job_id)) for label, kb_id, ds_id, job_id in jobs)
    results = {}
    while pending and time.time() < deadline:
        time.sleep(10)
        print('.', end='', flush=True)
        for (kb_id, ds_id), (label, job_id) in list(pending.items()):
            job = agent.get_ingestion_job(knowledgeBaseId=kb_id, dataSourceId=ds_id,
                                          ingestionJobId=job_id)['ingestionJob']
            if job['status'] in TERMINAL:
                results[label] = job
                del pending[(kb_id, ds_id)]
    print()

    failed = False
    for label, kb_id, ds_id, job_id in jobs:
        job = results.get(label)
        if job is None:
            print(f"{label:9s} TIMED OUT waiting for job {job_id}")
            failed = True
            continue
        stats = job.get('statistics', {})
        line = (f"{label:9s} {job['status']:9s} scanned={stats.get('numberOfDocumentsScanned', 0)} "
                f"indexed={stats.get('numberOfNewDocumentsIndexed', 0)} "
                f"modified={stats.get('numberOfModifiedDocumentsIndexed', 0)} "
                f"failed={stats.get('numberOfDocumentsFailed', 0)}")
        if job['status'] != 'COMPLETE' or stats.get('numberOfDocumentsFailed'):
            failed = True
            line += f"  reasons={job.get('failureReasons', [])}"
        print(line)

    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
