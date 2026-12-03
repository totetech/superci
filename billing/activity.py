"""Verified GitHub activity and developer elapsed time; no network or credentials."""
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
import math

from configuration import activity_repos
from github_metadata import family, reporting_event
from ledger import epoch, money, text


def percentile(values, q):
    values=sorted(values)
    return round(values[max(0,math.ceil(len(values)*q)-1)],3) if values else None


def terminal_end(run, cached):
    """Job completion includes post-actions/cache uploads. updated_at is not a clock."""
    if not cached or not cached.get('complete') or not cached.get('jobs'):return None
    jobs=cached['jobs']
    if max(int(j.get('run_attempt') or 1) for j in jobs)!=run['run_attempt']:return None
    latest=[j for j in jobs if int(j.get('run_attempt') or 1)==run['run_attempt']]
    if not latest or any(j.get('status')!='completed' and not(j.get('completed_at') and j.get('conclusion')) for j in latest):return None
    ends=[epoch(j.get('completed_at')) for j in latest if j.get('conclusion')!='skipped' and j.get('completed_at')]
    return max(ends) if ends else None


def build_activity(index, jobs, snapshot, start, end):
    # A new workflow triggered after this reporting period must not reopen a
    # completed historical PR cycle. Completion and retries of in-window runs
    # can cross midnight; missing required companions remain incomplete.
    selected={k:r for k,r in index.get('runs',{}).items() if r['repo'] in activity_repos() and family(r['repo'],r) is not None and r['created_at'][:10]<end}
    bills={(d['date'],r['repo']):(d,r) for d in snapshot['days'] for r in d.get('repositories',[])}
    ledger={(r['repo'],r['run_id']):r for r in snapshot['runs']}
    groups=defaultdict(list);run_groups={};daily={};period_prs=defaultdict(set)
    def cell(repo,day):
        return daily.setdefault((repo,day),{'repo':repo,'date':day,'prs':set(),'active_cycles':set(),'new_cycles':set(),
            'workflows':0,'attempts':0,'retries':0,'unresolved_pr_workflows':0,'success':0,'failed':0,'cancelled':0,
            'waits':[],'dispatch_waits':[],'dispatches':0,'cycle_starts':0,'ready_cycles':0})
    for key,run in selected.items():
        prs=run.get('pr_numbers',[]);event=reporting_event(run);repo=run['repo']
        if event=='pull_request' and len(prs)==1:
            group=(repo,'pr',str(prs[0]),run['head_sha'])
        elif event=='push':group=(repo,'push',run.get('head_branch') or '',run['head_sha'])
        else:group=(repo,'dispatch' if event=='workflow_dispatch' else 'unresolved',str(run['id']),run['head_sha'])
        groups[group].append((key,run));run_groups[key]=group
        day=run['created_at'][:10];c=cell(repo,day);c['workflows']+=1;c['attempts']+=1
        if event=='pull_request':
            if len(prs)==1:
                c['prs'].add(prs[0]);c['active_cycles'].add(group)
                if start<=day<end:period_prs[repo].add(prs[0])
            else:c['unresolved_pr_workflows']+=1
        conclusion=run.get('conclusion')
        if conclusion in ('success','skipped','neutral'):c['success']+=1
        elif conclusion=='cancelled':c['cancelled']+=1
        elif conclusion:c['failed']+=1
        for n in range(2,run['run_attempt']+1):
            attempt=index.get('attempts',{}).get(key+':'+str(n))
            if not attempt or not attempt.get('run_started_at'):continue
            a=cell(repo,attempt['run_started_at'][:10]);a['attempts']+=1;a['retries']+=1
            if event=='pull_request' and len(prs)==1:
                a['prs'].add(prs[0]);a['active_cycles'].add(group)
                if start<=attempt['run_started_at'][:10]<end:period_prs[repo].add(prs[0])
    cycles=[]
    for group,records in groups.items():
        repo,kind,identity,sha=group;first=min(r['created_at'] for _,r in records);latest={}
        for key,r in records:
            f=family(repo,r)
            if f not in latest or (r['created_at'],r['id'])>(latest[f][1]['created_at'],latest[f][1]['id']):latest[f]=(key,r)
        if kind=='pr' or (kind=='push' and identity=='main'):
            required={'ci','e2e','plugins','plugins_extended','codeql','quality'} if repo.endswith('/backend') else {'app','sdk','codeql'}
            if kind=='pr' and repo.endswith('/backend'):required.add('migration')
        else:required=set(latest)  # One dispatch, not an inferred whole Backstage request.
        missing=sorted(required-set(latest));ends=[];bad=[];timing_missing=[]
        for f,(key,r) in latest.items():
            if r.get('conclusion') not in ('success','skipped','neutral'):bad.append(f)
            finish=terminal_end(r,jobs.get(key))
            if finish is None:timing_missing.append(f)
            else:ends.append(finish)
        ready=kind!='unresolved' and not missing and not bad and not timing_missing and bool(ends)
        wait=round(max(ends)-epoch(first),3) if ready else None
        if wait is not None and wait<0:wait=None;ready=False
        known=Decimal(0);estimated=Decimal(0);reference=Decimal(0);reference_complete=True;billed=0;complete=True
        ids=[]
        for key,r in records:
            ids.append(r['id']);bill=ledger.get((repo,r['id']))
            if bill:
                billed+=1;complete &= bool(bill.get('coverage_complete'))
                known+=money(bill.get('aws_posted_known_total_usd') or 0)
                if bill.get('github_equivalent_migrated_usd') is None:reference_complete=False
                else:reference+=money(bill['github_equivalent_migrated_usd'])
                if bill.get('estimated_worker_usd') is not None:estimated+=money(bill['estimated_worker_usd'])
            # Hosted-only runs have no AWS charge. A missing ledger row for an
            # observed SuperCI runner is unresolved, rather than an invented 0.
            elif any(str(j.get('runner_name') or '').startswith('superci-') for j in jobs.get(key,{}).get('jobs',[])):complete=False
        day=first[:10];c=cell(repo,day)
        suite=kind=='pr' or (kind=='push' and identity=='main')
        if suite:c['cycle_starts']+=1
        if kind=='dispatch':
            c['dispatches']+=1
            if ready:c['dispatch_waits'].append(wait)
        if kind=='pr':c['new_cycles'].add(group)
        if ready and suite:c['ready_cycles']+=1;c['waits'].append(wait)
        if start<=day<end:
            cycles.append({'repo':repo,'kind':kind,'pr_number':int(identity) if kind=='pr' else None,'head_sha':sha,
                'branch':records[0][1].get('head_branch'),'created_at':first,'workflow_runs':len(records),
                'attempts':sum(r['run_attempt'] for _,r in records),'retries':sum(r['run_attempt']-1 for _,r in records),
                'run_ids':sorted(ids),'ready':ready,'developer_wait_seconds':wait,'missing_workflow_families':missing,
                'unsuccessful_workflow_families':sorted(bad),'missing_timing_families':sorted(timing_missing),
                'scope':'monitored_ci_suite' if suite else 'single_dispatch_or_unresolved_run',
                'aws_posted_known_total_usd':text(known) if billed else None,'aws_allocation_complete':complete and billed>0,
                'aws_linked_workflows':billed,'estimated_worker_usd':text(estimated) if billed else None})
            cycles[-1]['github_equivalent_migrated_usd']=text(reference) if billed and reference_complete else None
    rows=[];day=datetime.fromisoformat(start)
    while day.date().isoformat()<end:
        ds=day.date().isoformat()
        for repo in activity_repos():
            c=cell(repo,ds);bill=bills.get((ds,repo));census=index.get('days',{}).get(repo+':'+ds,{})
            b,r=bill if bill else ({},{})
            for k in ('prs','active_cycles','new_cycles'):c[k+'_count']=len(c[k]);del c[k]
            waits=c.pop('waits')
            dispatch_waits=c.pop('dispatch_waits')
            c.update(developer_wait_p50_seconds=percentile(waits,.50),developer_wait_p95_seconds=percentile(waits,.95),
                dispatch_wait_p50_seconds=percentile(dispatch_waits,.5),dispatch_wait_samples=len(dispatch_waits),
                wait_samples=len(waits),census_complete=bool(census.get('complete')),all_workflow_census=census.get('count'),
                aws_posted_known_total_usd=r.get('aws_posted_known_total_usd'),allocated_shared_known_usd=r.get('allocated_shared_known_usd'),
                aws_estimated=b.get('aws_estimated'),aws_allocation_complete=r.get('shared_allocation_complete',False),
                github_equivalent_migrated_usd=r.get('github_equivalent_migrated_usd'))
            if c['aws_allocation_complete'] and c['aws_posted_known_total_usd'] is not None and c['github_equivalent_migrated_usd'] is not None:
                c['modeled_cost_saving_usd']=text(money(c['github_equivalent_migrated_usd'])-money(c['aws_posted_known_total_usd']))
            else:c['modeled_cost_saving_usd']=None
            rows.append(c)
        day+=timedelta(days=1)
    coverage={'selected_workflow_runs':sum(c['workflows'] for c in rows),'inventory_workflow_runs_including_boundary_days':len(selected),
              'unresolved_pr_workflows':sum(c['unresolved_pr_workflows'] for c in rows),
              'missing_retry_attempt_records':sum(1 for k,r in selected.items() for n in range(2,r['run_attempt']+1) if k+':'+str(n) not in index.get('attempts',{})),
              'ready_cycles':sum(c['ready'] and c['scope']=='monitored_ci_suite' for c in cycles),'cycles':len(cycles)}
    return {'schema_version':1,'start_date':start,'end_date_exclusive':end,'timezone':'UTC',
        'definitions':{'pr_count':'Distinct verified PRs with monitored CI activity on that day, including retries.',
          'commit_cycle':'One verified PR + immutable Actions head_sha; parallel workflows share a cycle. First observed in retained history, not first-ever PR commit.',
          'retry':'Additional Actions run attempt; date is the attempt run_started_at. Unknown timestamps remain a coverage gap.',
          'developer_wait':'Earliest workflow creation to latest job completion of the latest run in each monitored family, including post-actions and cache upload. Newly triggered workflows after the reporting end are excluded; completion/retries of in-window runs can cross the boundary. Missing families, failed checks or job evidence produce no ready-time sample.',
          'scope':'Backend: CI, E2E, Plugins, Plugins Extended, CodeQL, Code Quality and PR Migration safety. RN: App, SDK, CodeQL plus other observed selected build/check workflows. Includes Windows job time on GitHub. AI reviews, manifests and external deployment/catalog delays excluded.',
          'costs':'Daily AWS costs are by AWS charge date, across all migrated repository workloads. Activity is by GitHub trigger/attempt date. GitHub reference uses the same observed duration and equivalent CPU/requested RAM at list price; it is not the actual GitHub invoice or proof of developer time saved.',
          'dispatch':'Each manual dispatch is a separate observed cycle. No portal correlation ID is available to prove an entire multi-dispatch portal journey.'},
        'coverage':coverage,'period_unique_prs':{repo:len(period_prs[repo]) for repo in activity_repos()},
        'unassigned_daily_costs':[{'date':d['date'],'unmatched_direct_usd':d['unmatched_direct_usd'],
                                  'unallocated_shared_usd':d['unallocated_shared_usd']} for d in snapshot['days'] if start<=d['date']<end],
        'days':rows,'cycles':sorted(cycles,key=lambda c:(c['created_at'],c['repo']),reverse=True)}
