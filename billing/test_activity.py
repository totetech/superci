import os
import unittest
from unittest.mock import Mock, patch
from datetime import datetime,timezone
from activity import build_activity, terminal_end
from github_metadata import family,sanitize_run,Metadata

REPO='example/rn-windows-pos'

def run(i,name='app',attempt=1,created='2026-11-12T12:00:00Z',prs=None):
    return {'repo':REPO,'id':i,'name':name,'path':'.github/workflows/'+{'app':'jest-workflow.yml','sdk':'jest-workflow-sdk.yml','codeql':'codeql.yml'}[name],
      'event':'pull_request','head_sha':'a'*40,'head_branch':'feature','run_attempt':attempt,'created_at':created,
      'run_started_at':created,'updated_at':'2026-11-12T12:10:00Z','status':'completed','conclusion':'success','pr_numbers':[12] if prs is None else prs}

def cache(attempt=1,finish='2026-11-12T12:05:00Z'):
    return {'complete':True,'jobs':[{'run_attempt':attempt,'status':'completed','conclusion':'success','started_at':'2026-11-12T12:01:00Z','completed_at':finish}]}

def report(runs,jobs=None,attempts=None):
    return build_activity({'runs':{REPO+':'+str(r['id']):r for r in runs},'attempts':attempts or {}},jobs or {},{'days':[],'runs':[]},'2026-11-08','2026-11-13')

class ActivityTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "ALLOWED_REPOS": "example/backend,example/rn-windows-pos",
            "GITHUB_ACTIVITY_REPOS": "example/backend,example/rn-windows-pos",
        })
        env.start()
        self.addCleanup(env.stop)

    def test_server_error_fallback_retains_every_attempt_and_bounds_requests(self):
        from github_metadata import read_job_census
        calls=[]
        def api(repo,path):
            calls.append(path)
            if '/jobs?filter=all' in path:raise RuntimeError('GitHub metadata HTTP 502')
            if path.endswith('/runs/1'):return {'id':1,'run_attempt':2}
            n=1 if '/attempts/1/' in path else 2
            return {'total_count':1,'jobs':[{'id':n,'run_id':1,'run_attempt':n}]}
        self.assertEqual([j['run_attempt'] for j in read_job_census(api,REPO,1)],[1,2])
        self.assertEqual(len(calls),4)
        api404=Mock(side_effect=RuntimeError('GitHub metadata HTTP 404'))
        with self.assertRaises(RuntimeError):read_job_census(api404,REPO,1)
        self.assertEqual(api404.call_count,1)

    def test_attempt_fallback_rejects_wrong_run_and_future_attempt(self):
        from github_metadata import read_job_census
        for wrong in ('run','attempt'):
            def api(repo,path):
                if '/jobs?filter=all' in path:raise RuntimeError('GitHub metadata HTTP 502')
                if path.endswith('/runs/1'):return {'id':99 if wrong=='run' else 1,'run_attempt':2}
                return {'total_count':1,'jobs':[{'id':1,'run_id':1,'run_attempt':3}]}
            with self.assertRaises(ValueError):read_job_census(api,REPO,1)

    def test_individual_run_pr_link_preserves_recorded_sha_and_joins_exact_siblings(self):
        from unittest.mock import patch
        from copy import deepcopy
        a=run(1);a['direct_pr_numbers']=[]
        b=run(2,'sdk');b['direct_pr_numbers']=[]
        other=run(3);other['head_branch']='other';other['direct_pr_numbers']=[]
        state={'runs':{REPO+':'+str(r['id']):r for r in [a,b,other]},'days':{},'attempts':{},'associations':{}}
        c=Mock();c.bootstrap=False;c.get.side_effect=lambda k,d:state if k=='state/github-activity-index.json' else d
        def api(repo,path,data=None):
            if path.endswith('/actions/runs/1'):
                return deepcopy(a)|{'repository':{'full_name':REPO},'pull_requests':[{'number':12,'head':{'sha':'b'*40}}]}
            if '/actions/runs/' in path:return deepcopy(other)|{'pull_requests':[]}
            return []
        c.github.side_effect=api
        with patch.dict('os.environ',{'GITHUB_PR_READ':'true'}):Metadata(c).associations()
        self.assertEqual(a['pr_numbers'],[12]);self.assertEqual(b['pr_numbers'],[12])
        self.assertEqual(a['head_sha'],'a'*40);self.assertEqual(other['pr_numbers'],[])
        self.assertEqual(a['pr_association_source'],'github_actions_run_detail')

    def test_individual_run_wrong_identity_never_creates_a_pr_link(self):
        from unittest.mock import patch
        for mismatch in [{'id':99},{'head_sha':'b'*40},{'head_branch':'other'},{'repository':{'full_name':'outside/repo'}},{'event':'workflow_dispatch'}]:
            a=run(1);a['direct_pr_numbers']=[]
            state={'runs':{REPO+':1':a},'days':{},'attempts':{},'associations':{}}
            c=Mock();c.bootstrap=False;c.get.side_effect=lambda k,d:state if k=='state/github-activity-index.json' else d
            c.github.side_effect=lambda repo,path,data=None:a|{'pull_requests':[{'number':12}]}|mismatch if '/actions/runs/' in path else []
            with patch.dict('os.environ',{'GITHUB_PR_READ':'true'}):m=Metadata(c);m.associations()
            self.assertEqual(a['pr_numbers'],[],mismatch)
            self.assertTrue(any(x['stage']=='run_detail_pr_association' for x in m.errors))

    def test_parallel_workflows_are_one_cycle_and_elapsed_not_sum(self):
        runs=[run(1),run(2,'sdk'),run(3,'codeql')]
        s=report(runs,{REPO+':'+str(r['id']):cache() for r in runs})
        self.assertEqual(len(s['cycles']),1);self.assertEqual(s['cycles'][0]['developer_wait_seconds'],300)
        d=next(d for d in s['days'] if d['repo']==REPO and d['date']=='2026-11-12')
        self.assertEqual((d['prs_count'],d['new_cycles_count'],d['workflows']),(1,1,3))

    def test_new_post_period_workflow_cannot_reopen_a_completed_historical_cycle(self):
        runs=[run(1),run(2,'sdk'),run(3,'codeql')]
        later=run(4,created='2026-11-13T12:00:00Z')
        later.update(name='ordering core mirror',path='.github/workflows/ordering-core-mirror.yml')
        jobs={REPO+':'+str(r['id']):cache() for r in runs}
        s=report(runs+[later],jobs)
        self.assertTrue(s['cycles'][0]['ready'])
        self.assertEqual(s['cycles'][0]['developer_wait_seconds'],300)
        self.assertNotIn(4,s['cycles'][0]['run_ids'])
        # A required companion missing at the cutoff never becomes a fake pass.
        missing=report(runs[:2]+[run(3,'codeql',created='2026-11-13T00:00:01Z')],jobs)
        self.assertFalse(missing['cycles'][0]['ready'])

    def test_later_day_retry_stays_in_original_commit_cycle(self):
        r=run(1,attempt=2,created='2026-11-11T23:59:00Z');a=run(1,attempt=2);a['run_started_at']='2026-11-12T12:00:00Z'
        s=report([r],attempts={REPO+':1:2':a})
        ds={d['date']:d for d in s['days'] if d['repo']==REPO}
        self.assertEqual((ds['2026-11-11']['retries'],ds['2026-11-12']['retries']),(0,1))
        self.assertEqual((ds['2026-11-12']['prs_count'],ds['2026-11-12']['new_cycles_count']),(1,0))
        self.assertEqual(len(s['cycles']),1)

    def test_missing_workflows_or_job_evidence_do_not_claim_ready(self):
        s=report([run(1)],{REPO+':1':cache()});self.assertIsNone(s['cycles'][0]['developer_wait_seconds'])
        self.assertEqual(s['cycles'][0]['missing_workflow_families'],['codeql','sdk'])
        self.assertIsNone(terminal_end(run(1),{'complete':False,'jobs':cache()['jobs']}))

    def test_mutable_pr_head_is_not_commit_identity(self):
        r=run(1);r['pull_requests']=[{'number':12,'head':{'sha':'b'*40}}]
        self.assertEqual(sanitize_run(REPO,r)['head_sha'],'a'*40)

    def test_unknown_pr_is_explicit_not_inferred_from_branch(self):
        s=report([run(1,prs=[])]);self.assertEqual(s['cycles'][0]['kind'],'unresolved')
        self.assertIsNone(s['cycles'][0]['pr_number']);self.assertEqual(s['coverage']['unresolved_pr_workflows'],1)
        self.assertFalse(s['cycles'][0]['ready'])

    def test_dispatch_time_does_not_pollute_whole_suite_percentiles(self):
        r=run(1);r['event']='workflow_dispatch'
        s=report([r],{REPO+':1':cache()})
        d=next(d for d in s['days'] if d['repo']==REPO and d['date']=='2026-11-12')
        self.assertIsNone(d['developer_wait_p50_seconds']);self.assertEqual(d['dispatch_wait_p50_seconds'],300)

    def test_quality_and_codeql_are_separate(self):
        self.assertEqual(family('example/backend',{'path':'dynamic/github-code-quality/codeql','name':'Code Quality'}),'quality')

    def test_managed_dynamic_checks_join_the_exact_pr_commit(self):
        from github_metadata import managed_pr,reporting_event
        r=run(3,'codeql');r.update(event='dynamic',path='dynamic/github-code-scanning/codeql',head_branch='refs/pull/12/head')
        self.assertEqual(managed_pr(r),12);self.assertEqual(reporting_event(r),'pull_request')
        runs=[run(1),run(2,'sdk'),r]
        s=report(runs,{REPO+':'+str(x['id']):cache() for x in runs})
        self.assertEqual(len(s['cycles']),1);self.assertTrue(s['cycles'][0]['ready'])

    def test_inventory_rejects_truncated_pagination(self):
        c=Mock();c.get.side_effect=lambda k,d:d;c.github.return_value={'total_count':2,'workflow_runs':[]}
        m=Metadata(c)
        with self.assertRaises(ValueError):m.window(REPO,datetime(2026,11,12,tzinfo=timezone.utc),datetime(2026,11,13,tzinfo=timezone.utc))

    def test_historical_association_requires_recorded_commit_membership(self):
        for same_commit in (False,True):
            r=run(1);r['direct_pr_numbers']=[];r.pop('pr_numbers')
            state={'runs':{REPO+':1':r},'days':{},'attempts':{},'associations':{REPO+':'+r['head_sha']:{'prs':[],'checked_epoch':10**12}}}
            c=Mock();c.bootstrap=True;c.get.side_effect=lambda k,d:state if k=='state/github-activity-index.json' else d
            def api(repo,path,data=None):
                if '/pulls?' in path:return [{'number':12,'base':{'repo':{'full_name':REPO}},'head':{'ref':'feature'}}]
                if '/commits?' in path:return [{'sha':'a'*40 if same_commit else 'b'*40}]
                return {'data':{'repository':{'pullRequest':{'timelineItems':{'nodes':[],'pageInfo':{'hasNextPage':False}}}}}}
            c.github.side_effect=api;m=Metadata(c);m.associations()
            self.assertEqual(r['pr_numbers'],[12] if same_commit else [])

    def test_dispatched_workflows_are_not_invented_portal_cycle(self):
        a,b=run(1),run(2);a['event']=b['event']='workflow_dispatch'
        s=report([a,b]);self.assertEqual(len(s['cycles']),2)

    def test_latest_run_supersedes_cancelled_run_for_readiness_but_not_cost(self):
        old=run(1);old['conclusion']='cancelled'
        new=run(4,created='2026-11-12T12:01:00Z')
        runs=[old,new,run(2,'sdk'),run(3,'codeql')]
        s=report(runs,{REPO+':'+str(r['id']):cache() for r in runs})
        self.assertTrue(s['cycles'][0]['ready']);self.assertEqual(s['cycles'][0]['workflow_runs'],4)

    def test_updated_at_is_not_used_as_exact_completion_clock(self):
        self.assertIsNone(terminal_end(run(1),{'complete':True,'jobs':[{'run_attempt':1,'status':'completed','conclusion':'skipped'}]}))

    def test_newer_job_attempt_cannot_claim_an_old_run_attempt_is_ready(self):
        self.assertIsNone(terminal_end(run(1),{'complete':True,'jobs':cache()['jobs']+cache(attempt=2)['jobs']}))

    def test_historical_managed_ref_needs_verified_pr_branch_and_exact_sha(self):
        for branch,sha,expected in [('feature','a'*40,[12]),('other','a'*40,[]),('feature','b'*40,[])]:
            ordinary=run(1);ordinary['direct_pr_numbers']=[]
            managed=run(2,'codeql');managed.update(event='dynamic',path='dynamic/github-code-scanning/codeql',head_branch='refs/pull/12/head',head_sha=sha,direct_pr_numbers=[])
            state={'runs':{REPO+':1':ordinary,REPO+':2':managed},'days':{},'attempts':{},'associations':{}}
            history={REPO+':feature':{'checked_epoch':10**12,'prs':[{'number':12,'headRefName':branch,'shas':[]}]}}
            c=Mock();c.bootstrap=False;c.get.side_effect=lambda k,d:state if k=='state/github-activity-index.json' else history if k=='state/pr-history.json' else d
            m=Metadata(c);m.associations();self.assertEqual(ordinary['pr_numbers'],expected)
            c.github.assert_not_called()

    def test_shared_commit_with_two_matching_prs_remains_ambiguous(self):
        ordinary=run(1);ordinary['direct_pr_numbers']=[]
        managed=[]
        for n in (12,13):
            r=run(n,'codeql');r.update(event='dynamic',path='dynamic/github-code-scanning/codeql',head_branch=f'refs/pull/{n}/head',direct_pr_numbers=[]);managed.append(r)
        state={'runs':{REPO+':'+str(r['id']):r for r in [ordinary]+managed},'days':{},'attempts':{},'associations':{}}
        history={REPO+':feature':{'checked_epoch':10**12,'prs':[{'number':n,'headRefName':'feature','shas':[]} for n in (12,13)]}}
        c=Mock();c.bootstrap=False;c.get.side_effect=lambda k,d:state if k=='state/github-activity-index.json' else history if k=='state/pr-history.json' else d
        Metadata(c).associations();self.assertEqual(ordinary['pr_association_source'],'ambiguous')
        s=report([ordinary]);self.assertEqual(s['cycles'][0]['kind'],'unresolved')

if __name__=='__main__':unittest.main()
