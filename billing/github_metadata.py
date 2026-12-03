"""Sanitized, read-only GitHub run census and verified commit/PR associations."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
import re
import time
from threading import Lock
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlencode

from configuration import activity_repos
FIELDS = ('id','name','path','event','head_sha','head_branch','run_attempt','created_at',
          'run_started_at','updated_at','status','conclusion','workflow_id')
JOB_FIELDS = ('id','run_id','run_attempt','name','runner_id','runner_name','labels','started_at','completed_at','status','conclusion')


def managed_pr(run):
    if run.get('event')!='dynamic' or not run.get('path','').startswith(('dynamic/github-code-scanning/','dynamic/github-code-quality/')):return None
    # GitHub's reserved pull-request ref is server-generated metadata, not a
    # PR number guessed from a developer branch name or a workflow title.
    ref=re.fullmatch(r'refs/pull/([1-9]\d*)/head',run.get('head_branch',''))
    return int(ref.group(1)) if ref else None


def reporting_event(run):
    if managed_pr(run):return 'pull_request'
    if run.get('event')=='dynamic' and run.get('path','').startswith(('dynamic/github-code-scanning/','dynamic/github-code-quality/')) and run.get('head_branch')=='main':return 'push'
    return run.get('event')


def family(repo, run):
    path=run.get('path','').split('@',1)[0].lower();name=run.get('name','').lower()
    if any(x in path+' '+name for x in ('claude','greptile','trex','coderabbit')):return None
    if 'code-quality' in path or 'code quality' in name:return 'quality'
    if 'codeql' in path+' '+name:return 'codeql'
    leaf=path.rsplit('/',1)[-1]
    if repo.endswith('/backend'):
        return {'ci.yml':'ci','pr-ci.yml':'ci','e2e-tests.yaml':'e2e','pr-e2e-tests.yaml':'e2e',
                'ci-plugins.yml':'plugins','ci-plugins-extended.yml':'plugins_extended','migration-safety.yml':'migration'}.get(leaf)
    return {'jest-workflow.yml':'app','jest-workflow-sdk.yml':'sdk','build.yml':'build',
            'ordering-core.yml':'ordering_core','ordering-core-mirror.yml':'ordering_core_mirror',
            'windows-build.yml':'windows_build','windows-e2e-tests.yml':'windows_e2e'}.get(leaf)


def sanitize_run(repo, raw):
    if raw.get('repository',{}).get('full_name',repo).lower()!=repo.lower():raise ValueError('Run repository mismatch')
    if not re.fullmatch(r'[0-9a-fA-F]{40,64}',raw.get('head_sha','')):raise ValueError('Invalid recorded commit identity')
    out={k:raw.get(k) for k in FIELDS};out.update(repo=repo,id=int(raw['id']),run_attempt=int(raw.get('run_attempt') or 1))
    for k in ('created_at','updated_at'):
        datetime.fromisoformat(out[k].replace('Z','+00:00'))
    # PR head.sha in an expanded response can be the PR's CURRENT head. The
    # immutable Actions run head_sha is the cycle identity, never that expansion.
    out['direct_pr_numbers']=sorted({int(p['number']) for p in raw.get('pull_requests',[]) if int(p['number'])>0})
    out['metadata_source']='github_actions_run';out['metadata_checked_at']=datetime.now(timezone.utc).isoformat()
    return out


def sanitize_jobs(repo,rid,raw):
    if any(int(j.get('run_id',0))!=rid for j in raw):raise ValueError('Job run identity mismatch')
    return [{k:j.get(k) for k in JOB_FIELDS}|{'repo':repo,'run_id':rid,
            'steps_count':len(j['steps']) if isinstance(j.get('steps'),list) else None} for j in raw]


def read_job_census(call,repo,rid,max_pages=20):
    """Complete read-only history, including a bounded per-attempt fallback.

    GitHub's combined history endpoint can return 502 for multi-attempt runs.
    Individual immutable attempt endpoints retain the original failed work.
    """
    base=f'repos/{repo}/actions/runs/{rid}'
    def pages(prefix):
        records=[]
        for page in range(1,max_pages+1):
            result=call(repo,prefix+f'per_page=100&page={page}')
            values=result.get('jobs',[]);records.extend(values)
            if len(values)<100:break
        else:raise ValueError('Oversized job census')
        if len(records)!=int(result.get('total_count',len(records))):raise ValueError('Incomplete job census')
        if any(int(j.get('run_id',0))!=rid for j in records):raise ValueError('Job run identity mismatch')
        return records
    try:return pages(base+'/jobs?filter=all&')
    except RuntimeError as error:
        if not re.search(r'HTTP (?:502|503|504)\b',str(error)):raise
    except ValueError as error:
        if 'Incomplete job census' not in str(error):raise
    run=call(repo,base)
    if run.get('id')!=rid or run.get('repository',{}).get('full_name',repo).lower()!=repo.lower():raise ValueError('Attempt census run identity mismatch')
    count=int(run.get('run_attempt') or 0)
    if not 1<=count<=20:raise ValueError('Attempt census exceeds bounded lookback')
    records={}
    for attempt in range(1,count+1):
        for job in pages(base+f'/attempts/{attempt}/jobs?'):
            if not 1<=int(job.get('run_attempt') or 0)<=attempt:raise ValueError('Attempt identity mismatch')
            key=(job['id'],job['run_attempt'])
            if key in records and records[key]!=job:raise ValueError('Conflicting attempt job evidence')
            records[key]=job
    return list(records.values())


class Metadata:
    def __init__(self, collector, budget=240):
        self.c=collector;self.left=budget;self.calls=0;self.errors=[];self.lock=Lock()
        self.state=collector.get('state/github-activity-index.json',{'schema_version':1,'runs':{},'days':{},'associations':{},'attempts':{}})
        self.extra_jobs=collector.get('state/activity-jobs.json',{})
        self.pr_history=collector.get('state/pr-history.json',{})
        cutoff=getattr(collector,'start',None)
        if isinstance(cutoff,str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}',cutoff):
            self.state['runs']={k:r for k,r in self.state['runs'].items() if r['created_at'][:10]>=cutoff}
            valid=set(self.state['runs'])
            self.state['attempts']={k:r for k,r in self.state['attempts'].items() if k.rsplit(':',1)[0] in valid}
            self.state['days']={k:v for k,v in self.state['days'].items() if k.rsplit(':',1)[-1]>=cutoff}
            shas={r['repo']+':'+r['head_sha'] for r in self.state['runs'].values()}
            self.state['associations']={k:v for k,v in self.state['associations'].items() if k in shas}
            self.extra_jobs={k:v for k,v in self.extra_jobs.items() if k in valid}
            self.pr_history={k:v for k,v in self.pr_history.items() if v.get('checked_epoch',0)>time.time()-35*86400}

    def call(self,repo,path,data=None):
        with self.lock:
            if self.left<=0:raise RuntimeError('Metadata request budget reached')
            self.left-=1;self.calls+=1
        return self.c.github(repo,path,data)

    def window(self,repo,begin,end,depth=0):
        def request(page):
            q=urlencode({'created':begin.strftime('%Y-%m-%dT%H:%M:%SZ')+'..'+(end-timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ'),'per_page':100,'page':page,'exclude_pull_requests':'false'})
            return self.call(repo,f'repos/{repo}/actions/runs?'+q)
        first=request(1);total=int(first['total_count'])
        if total>1000:
            if depth>12 or (end-begin).total_seconds()<2:raise ValueError('Unpageable Actions census')
            mid=begin+timedelta(seconds=int((end-begin).total_seconds()//2))
            return self.window(repo,begin,mid,depth+1)+self.window(repo,mid,end,depth+1)
        found={int(r['id']):r for r in first['workflow_runs']}
        for page in range(2,(total+99)//100+1):
            result=request(page)
            for row in result['workflow_runs']:found[int(row['id'])]=row
        if len(found)!=total:raise ValueError('Incomplete Actions census')
        return [sanitize_run(repo,r) for r in found.values()]

    def inventory(self,start,end):
        for repo in activity_repos():
            day=datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
            while day.date().isoformat()<end:
                key=repo+':'+day.date().isoformat();old=self.state['days'].get(key,{})
                age=time.time()-old.get('checked_epoch',0)
                # Closed, already verified days refresh weekly. Recent inventory
                # remains discoverable while jobs and retry attempts are changing.
                closed=day.date()<(self.c.now.date()-timedelta(days=7))
                if old.get('complete') and age< (7*86400 if closed else 21600):day+=timedelta(days=1);continue
                try:
                    rows=self.window(repo,day,day+timedelta(days=1))
                    for run in rows:self.state['runs'][repo+':'+str(run['id'])]=run
                    self.state['days'][key]={'complete':True,'count':len(rows),'checked_epoch':time.time()}
                except (RuntimeError,ValueError) as e:
                    self.errors.append({'repo':repo,'day':day.date().isoformat(),'kind':type(e).__name__})
                day+=timedelta(days=1)
        self.save()

    def associations(self):
        # Actions associations are verified evidence. Propagate only across the
        # SAME repository, recorded SHA, branch and PR event, never branch alone.
        evidence=defaultdict(set)
        managed_evidence=defaultdict(set)
        for run in self.state['runs'].values():
            if run['event']=='pull_request':evidence[(run['repo'],run['head_sha'],run['head_branch'])].update(run['direct_pr_numbers'])
            if managed_pr(run):managed_evidence[(run['repo'],run['head_sha'])].add(managed_pr(run))
        # Closed/unmerged PRs can be absent from commit-associatedPullRequests.
        # A branch narrows discovery only; exact recorded commit membership or
        # a GitHub force-push event must verify the association.
        missing_branches=defaultdict(set)
        for r in self.state['runs'].values():
            if r['event']=='pull_request' and family(r['repo'],r) and not evidence[(r['repo'],r['head_sha'],r['head_branch'])]:
                saved=self.state['associations'].get(r['repo']+':'+r['head_sha'],{})
                if not any(p['headRefName']==r['head_branch'] for p in saved.get('prs',[])):
                    missing_branches[(r['repo'],r['head_branch'])].add(r['head_sha'])
        for (repo,branch),shas in missing_branches.items():
            try:
                hkey=repo+':'+branch;history=self.pr_history.get(hkey,{})
                if time.time()-history.get('checked_epoch',0)>21600:
                    if not self.c.bootstrap and os.environ.get('GITHUB_PR_READ')!='true':
                        raise RuntimeError('PR read permission not enabled; association stays unresolved')
                    query=urlencode({'state':'all','head':repo.split('/')[0]+':'+branch,'per_page':100})
                    candidates=self.call(repo,f'repos/{repo}/pulls?'+query)
                    if len(candidates)>=100:raise ValueError('PR candidate pagination is incomplete')
                    verified=[]
                    for pr in candidates:
                        if pr.get('base',{}).get('repo',{}).get('full_name','').lower()!=repo.lower() or pr['head']['ref']!=branch:continue
                        number=int(pr['number']);commits=set();page=1
                        while True:
                            rows=self.call(repo,f'repos/{repo}/pulls/{number}/commits?per_page=100&page={page}')
                            commits.update(row['sha'] for row in rows)
                            if len(rows)<100:break
                            page+=1
                            if page>20:raise ValueError('PR commit pagination incomplete')
                        if shas-commits:
                            cursor=None
                            while True:
                                after=',after:'+json.dumps(cursor) if cursor else ''
                                q='query { repository(owner:'+json.dumps(repo.split('/')[0])+',name:'+json.dumps(repo.split('/')[1])+') { pullRequest(number:'+str(number)+') { timelineItems(first:100,itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT]'+after+') { pageInfo { hasNextPage endCursor } nodes { ... on HeadRefForcePushedEvent { beforeCommit { oid } afterCommit { oid } } } } } } }'
                                result=self.call(repo,'graphql',{'query':q})
                                if result.get('errors'):break  # Commit-list evidence is still valid.
                                timeline=result['data']['repository']['pullRequest']['timelineItems']
                                for node in timeline['nodes']:
                                    for k in ('beforeCommit','afterCommit'):
                                        if node.get(k):commits.add(node[k]['oid'])
                                if not timeline['pageInfo']['hasNextPage']:break
                                cursor=timeline['pageInfo']['endCursor']
                        verified.append({'number':number,'headRefName':branch,'shas':sorted(commits)})
                    history={'prs':verified,'checked_epoch':time.time()};self.pr_history[hkey]=history
                    self.c.put('state/pr-history.json',self.pr_history)
                for sha in shas:
                    prs=[{'number':p['number'],'headRefName':p['headRefName']} for p in history.get('prs',[]) if sha in p['shas']]
                    if prs:self.state['associations'][repo+':'+sha]={'source':'github_pr_commit_or_force_push_history','prs':prs,'checked_epoch':time.time()}
            except (RuntimeError,ValueError) as e:self.errors.append({'repo':repo,'stage':'historical_pr_association','kind':type(e).__name__})
        for run in self.state['runs'].values():
            if run['event']=='pull_request':evidence[(run['repo'],run['head_sha'],run['head_branch'])].update(run['direct_pr_numbers'])
        for repo in activity_repos():
            # The optional cloud token has PR read, not Contents read. It uses
            # exact REST PR commits/history above; local bootstrap may also use
            # the commit-object GraphQL association under existing gh access.
            if not self.c.bootstrap:continue
            missing=sorted({r['head_sha'] for r in self.state['runs'].values() if r['repo']==repo and r['event']=='pull_request'
                            and not evidence[(repo,r['head_sha'],r['head_branch'])]
                            and (repo+':'+r['head_sha'] not in self.state['associations'] or
                                 (not self.state['associations'][repo+':'+r['head_sha']].get('prs') and
                                  time.time()-self.state['associations'][repo+':'+r['head_sha']].get('checked_epoch',0)>21600))})
            for offset in range(0,len(missing),15):
                shas=missing[offset:offset+15]
                body=' '.join(f'c{i}: object(oid:{json.dumps(sha)}) {{ ... on Commit {{ oid associatedPullRequests(first:100) {{ totalCount nodes {{ number headRefName createdAt }} }} }} }}' for i,sha in enumerate(shas))
                query='query { repository(owner:"'+repo.split('/')[0]+'",name:"'+repo.split('/')[1]+'") { '+body+' } }'
                try:
                    result=self.call(repo,'graphql',{'query':query})
                    if result.get('errors'):raise RuntimeError('PR association read permission or metadata unavailable')
                    for i,sha in enumerate(shas):
                        commit=result['data']['repository'].get('c'+str(i))
                        if commit is None or commit.get('oid')!=sha:continue
                        prs=commit['associatedPullRequests']
                        if len(prs['nodes'])!=prs['totalCount']:continue
                        self.state['associations'][repo+':'+sha]={'source':'github_commit_associated_pull_requests','prs':prs['nodes'],'checked_epoch':time.time()}
                except (RuntimeError,ValueError) as e:
                    self.errors.append({'repo':repo,'stage':'commit_pr_association','kind':type(e).__name__});break
        for run in self.state['runs'].values():
            if managed_pr(run):
                run['pr_numbers']=[managed_pr(run)];run['pr_association_source']='github_managed_reserved_pr_ref';continue
            prs=set(run['direct_pr_numbers']);source='github_actions_run'
            if run['event']=='pull_request' and not prs:
                prs=evidence[(run['repo'],run['head_sha'],run['head_branch'])];source='same_commit_actions_association'
                if not prs:
                    saved=self.state['associations'].get(run['repo']+':'+run['head_sha'],{})
                    prs={int(p['number']) for p in saved.get('prs',[]) if p['headRefName']==run['head_branch']};source=saved.get('source','unresolved')
                if not prs:
                    # A managed check records the historical reserved PR/head
                    # ref even after force-pushing removes commit-list evidence.
                    # Require the exact repo/SHA/PR AND a separately verified PR
                    # head-ref identity. A branch name or shared SHA alone is
                    # never enough; multiple matching PRs remain ambiguous.
                    history=self.pr_history.get(run['repo']+':'+run['head_branch'],{})
                    prs={int(p['number']) for p in history.get('prs',[]) if p['headRefName']==run['head_branch']
                         and int(p['number']) in managed_evidence[(run['repo'],run['head_sha'])]}
                    source='github_managed_pr_ref_and_verified_pr_head_ref'
            run['pr_numbers']=sorted(prs) if run['event']=='pull_request' else []
            run['pr_association_source']=source if len(prs)==1 else 'ambiguous' if prs else 'unresolved'
        # List responses can omit rebased/stacked PR associations while the
        # immutable individual Actions run still explicitly names its PR.
        # One detail read per exact repo/SHA/branch group suffices. Expanded
        # PR head SHAs describe its current head, never the recorded run SHA.
        if self.c.bootstrap or os.environ.get('GITHUB_PR_READ')=='true':
            missing=defaultdict(list)
            for run in self.state['runs'].values():
                if run['event']=='pull_request' and family(run['repo'],run) and not run.get('pr_numbers'):
                    missing[(run['repo'],run['head_sha'],run['head_branch'])].append(run)
            for (repo,sha,branch),runs in missing.items():
                representative=min(runs,key=lambda r:r['id'])
                try:
                    raw=self.call(repo,f"repos/{repo}/actions/runs/{representative['id']}")
                    if raw.get('id')!=representative['id'] or raw.get('head_sha')!=sha or raw.get('head_branch')!=branch or raw.get('event')!='pull_request':
                        raise ValueError('Actions run detail identity mismatch')
                    fresh=sanitize_run(repo,raw);numbers=fresh['direct_pr_numbers']
                    if not numbers:continue
                    for run in runs:
                        run['pr_numbers']=numbers
                        run['pr_association_source']='github_actions_run_detail' if len(numbers)==1 else 'ambiguous'
                    if len(numbers)==1:
                        self.state['associations'][repo+':'+sha]={'source':'github_actions_run_detail',
                            'prs':[{'number':numbers[0],'headRefName':branch}],'checked_epoch':time.time()}
                except (RuntimeError,ValueError) as e:
                    self.errors.append({'repo':repo,'run_id':representative['id'],'stage':'run_detail_pr_association','kind':type(e).__name__})
        self.save()

    def attempts(self):
        for key,run in self.state['runs'].items():
            for n in range(2,run['run_attempt']+1):
                akey=key+':'+str(n)
                if akey in self.state['attempts'] and self.state['attempts'][akey].get('status')=='completed':continue
                try:
                    raw=self.call(run['repo'],f"repos/{run['repo']}/actions/runs/{run['id']}/attempts/{n}")
                    safe=sanitize_run(run['repo'],raw)
                    if safe['id']!=run['id'] or safe['head_sha']!=run['head_sha'] or safe['run_attempt']!=n:raise ValueError('Attempt identity mismatch')
                    self.state['attempts'][akey]=safe
                except (RuntimeError,ValueError) as e:self.errors.append({'run':key,'stage':'attempt','kind':type(e).__name__})
        self.save()

    def jobs(self,native):
        pending=[]
        for key,run in self.state['runs'].items():
            if family(run['repo'],run) is None:continue
            prior=max((v for v in (native.get(key),self.extra_jobs.get(key)) if v),key=lambda v:v.get('checked_epoch',0),default=None)
            seen=max((int(j.get('run_attempt') or 1) for j in prior.get('jobs',[])),default=0) if prior else 0
            if prior and prior.get('complete') and seen>=run['run_attempt']:continue
            pending.append((key,run))
        def fetch(pair):
            key,run=pair
            try:
                raw=read_job_census(self.call,run['repo'],run['id'])
                safe=sanitize_jobs(run['repo'],run['id'],raw)
                return key,{'jobs':safe,'complete':bool(safe) and all(j.get('status')=='completed' or (j.get('completed_at') and j.get('conclusion')) for j in safe),'checked_epoch':time.time()},None
            except (RuntimeError,ValueError) as e:return key,None,{'run':key,'stage':'jobs','kind':type(e).__name__}
        # Local authorized historical reads are independent. Scheduled reads
        # remain sequential and retain their strict cloud request reserve.
        with ThreadPoolExecutor(max_workers=6 if self.c.bootstrap else 1) as pool:
            futures=[pool.submit(fetch,pair) for pair in pending[:self.left]]
            for n,future in enumerate(as_completed(futures),1):
                key,value,error=future.result()
                if error:self.errors.append(error)
                else:self.extra_jobs[key]=value
                if n%25==0:self.c.put('state/activity-jobs.json',self.extra_jobs)
        if len(pending)>len(futures):self.errors.append({'stage':'jobs','kind':'RequestBudget','pending_runs':len(pending)-len(futures)})
        self.c.put('state/activity-jobs.json',self.extra_jobs)

    def save(self):
        self.c.put('state/github-activity-index.json',self.state)

    def collect(self,start,end,native):
        self.inventory(start,end);self.associations();self.attempts();self.jobs(native)
        combined=dict(native)
        for key,value in self.extra_jobs.items():
            if key not in combined or value.get('checked_epoch',0)>combined[key].get('checked_epoch',0):combined[key]=value
        return self.state,combined,{'requests':self.calls,'errors':self.errors[:50]}
