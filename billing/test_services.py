from datetime import datetime, timezone
from unittest import mock
import json
import os
import unittest

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
import jwt

import collector
import deploy
import github_issuer
import sync_dashboard
from configuration import runner_cpu_evidence


def job_page(*jobs, capacity=0, cursor=None):
    page = {"Items": [{"v": {"S": json.dumps(job)}} for job in jobs],
            "ConsumedCapacity": {"CapacityUnits": capacity}}
    if cursor:
        page["LastEvaluatedKey"] = cursor
    return page


def legacy_table(*jobs):
    return lambda **args: job_page(*jobs) if args["ExpressionAttributeValues"][":p"]["S"] == "job" else job_page()


class ServicesTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {
            "ALLOWED_REPOS": "example/backend,example/infra",
            "GITHUB_ACTIVITY_REPOS": "example/backend",
        })
        env.start()
        self.addCleanup(env.stop)

    def policies(self):
        return deploy.policies(
            account="000000000000", region="us-east-1", bucket="test-bucket",
            table="test-table", collector="collector", issuer="issuer", parameter="/test/GITHUB_APP",
        )

    def test_billing_refresh_replaces_old_day_and_paginates(self):
        c=collector.Collector.__new__(collector.Collector)
        c.plane='p';c.account='123';c.start='2026-11-01';c.end='2026-11-14';c.now=datetime(2026,11,13,tzinfo=timezone.utc)
        old={'2026-11-12':{'owners':{'1':'999'},'shared':'999','estimated':True}}
        c.get=mock.Mock(return_value=old);c.put=mock.Mock()
        c.ce=mock.Mock()
        def page(owner,value,next_token=None):
            d={'ResultsByTime':[{'TimePeriod':{'Start':'2026-11-12'},'Estimated':True,'Groups':[{'Keys':['superci-job$'+owner],'Metrics':{'UnblendedCost':{'Amount':value}}}]}]}
            if next_token:d['NextPageToken']=next_token
            return d
        c.ce.get_cost_and_usage.side_effect=[page('1','.1','more'),page('','.2')]
        result,pages=c.billing()
        self.assertEqual(result['2026-11-12']['owners'],{'1':'0.1'})
        self.assertEqual(result['2026-11-12']['shared'],'0.2')
        self.assertEqual(pages,2)
        self.assertEqual(c.ce.get_cost_and_usage.call_args.kwargs['NextPageToken'],'more')

    def test_metadata_errors_cannot_bypass_request_budget(self):
        c=collector.Collector.__new__(collector.Collector)
        c.now=datetime(2026,11,13,tzinfo=timezone.utc);c.get=mock.Mock(return_value={});c.put=mock.Mock()
        c.github=mock.Mock(side_effect=RuntimeError('GitHub metadata HTTP 404'))
        owners={i:{'job_id':i,'repo':'example/backend','run_id':i,'at_ms':100,'state':'done','attempt':1} for i in range(1,10)}
        jobs,pending,changed,errors=c.metadata(owners,budget=2)
        self.assertEqual(c.github.call_count,2)
        self.assertEqual(pending,9)
        self.assertEqual(changed,0)

    def test_metadata_identity_mismatch_stays_pending(self):
        c=collector.Collector.__new__(collector.Collector)
        c.now=datetime(2026,11,13,tzinfo=timezone.utc);c.get=mock.Mock(return_value={});c.put=mock.Mock()
        c.github=mock.Mock(return_value={'jobs':[{'run_id':999}]})
        jobs,pending,changed,errors=c.metadata({1:{'job_id':1,'repo':'example/backend','run_id':10,'at_ms':100,'state':'done','attempt':1}},budget=2)
        self.assertEqual(pending,1);self.assertEqual(jobs,[])

    def test_native_metadata_does_not_persist_bootstrap_credentials(self):
        c=collector.Collector.__new__(collector.Collector)
        c.table='t';c.start='2026-11-01';c.now=datetime(2026,11,13,tzinfo=timezone.utc)
        c.allowed={'example/backend'};c.put=mock.Mock();c.get=mock.Mock(return_value={});c.ddb=mock.Mock()
        value={'job_id':1,'run_id':10,'repo':'example/backend','cloud':'aws','at_ms':1794000000000,
               'cost_usd':.1,'hello':'private-url','local':'private-token','jit':'private-key'}
        c.ddb.query.side_effect=legacy_table(value)
        c.native_owners();saved=json.dumps(c.put.call_args.args)
        self.assertNotIn('private-',saved)
        queries = [call.kwargs for call in c.ddb.query.call_args_list]
        self.assertEqual([q["ExpressionAttributeValues"][":p"]["S"] for q in queries],
                         ["job"] + [f"job.{i}" for i in range(16)])
        for query in queries:
            self.assertEqual(query['Limit'],250)
            self.assertEqual(query['ReturnConsumedCapacity'],'TOTAL')
            self.assertEqual(query['ProjectionExpression'], '#v')

    def test_migration_uses_current_shard_and_paginates_each_partition(self):
        c = collector.Collector.__new__(collector.Collector)
        c.table = "t"
        c.start = "2026-11-01"
        c.allowed = {"example/backend"}
        c.get, c.put, c.ddb = mock.Mock(return_value={}), mock.Mock(), mock.Mock()
        old = dict(job_id=1, run_id=10, repo="example/backend", state="launching",
                   cloud="aws", cpu=4, at_ms=1794000000000)
        moved = old | dict(state="done", cpu=8, ran=9, hello="discard", runner_suffix="-r1")
        def cursor(part):
            return {"p": {"S": part}, "k": {"S": "job:1"}}
        def query(**args):
            part = args["ExpressionAttributeValues"][":p"]["S"]
            if part == "job":
                if "ExclusiveStartKey" not in args:
                    return job_page(old, old | {"job_id": 2}, cursor=cursor(part))
                self.assertEqual(args["ExclusiveStartKey"], cursor(part))
                return job_page(old | {"job_id": 3})
            if part == "job.0":
                if "ExclusiveStartKey" not in args:
                    return job_page(cursor=cursor(part))
                self.assertEqual(args["ExclusiveStartKey"], cursor(part))
                return job_page(moved, old | {"job_id": 2, "cloud": "gcp"})
            self.assertNotIn("ExclusiveStartKey", args)
            if part == "job.15":
                return job_page(old | {"job_id": 4}, old | {"job_id": 3, "provider": "gitlab"})
            return job_page()
        c.ddb.query.side_effect = query
        owners = c.native_owners()
        self.assertEqual(set(owners), {1, 3, 4})
        self.assertEqual((owners[1]["state"], owners[1]["cpu"]), ("done", 8))
        self.assertNotIn("discard", json.dumps(c.put.call_args.args))
        self.assertEqual(c.job_partition_counts["job"], 3)
        self.assertEqual(c.job_partition_counts["job.0"], 2)
        self.assertEqual(c.ddb.query.call_count, 19)
        c.put.assert_called_once_with("state/worker-metadata.json", {str(k): v for k, v in owners.items()})

    def test_missing_shard_access_does_not_publish_partial_worker_cache(self):
        c = collector.Collector.__new__(collector.Collector)
        c.table = "t"
        c.start = "2026-11-01"
        c.allowed = {"example/backend"}
        c.get, c.put, c.ddb = mock.Mock(return_value={}), mock.Mock(), mock.Mock()
        c.ddb.query.side_effect = [job_page(), PermissionError("missing shard access")]
        with self.assertRaises(PermissionError):
            c.native_owners()
        c.put.assert_not_called()

    def test_background_reads_are_paced_by_consumed_capacity(self):
        c=collector.Collector.__new__(collector.Collector)
        c.table='t';c.start='2026-11-01';c.now=datetime(2026,11,13,tzinfo=timezone.utc)
        c.allowed=set();c.put=mock.Mock();c.get=mock.Mock(return_value={});c.ddb=mock.Mock()
        c.ddb.query.side_effect = [job_page(capacity=25), job_page(capacity=15)] + [job_page(capacity=.5)] * 15
        with mock.patch.object(collector.time,'monotonic',side_effect=[1,1.05]*17),mock.patch.object(collector.time,'sleep') as sleep:
            c.native_owners()
            self.assertEqual(sleep.call_count, 2)
            self.assertAlmostEqual(sleep.call_args_list[0].args[0], .2)
            self.assertAlmostEqual(sleep.call_args_list[1].args[0], .1)
        self.assertEqual(c.ddb_read_units,47.5)

    def test_verified_failure_runner_cpu_recovery_is_narrow(self):
        c=collector.Collector.__new__(collector.Collector)
        c.table='t';c.start='2026-12-01';c.now=datetime(2026,12,3,tzinfo=timezone.utc)
        c.allowed={'example/backend'};c.put=mock.Mock();c.get=mock.Mock(return_value={});c.ddb=mock.Mock()
        base={'repo':'example/backend','cloud':'aws','at_ms':1796246699310,'cpu':None,'state':'failed'}
        with mock.patch.dict(os.environ, {"VERIFIED_RUNNER_CPUS": '[{"repo":"example/backend","job_id":100,"run_id":10,"vcpu":2}]'}):
            c.cpu_evidence = runner_cpu_evidence()
        values=[base|{'job_id':100,'run_id':10},
                base|{'job_id':101,'run_id':10}]
        c.ddb.query.side_effect=legacy_table(*values)
        rows=c.native_owners()
        self.assertEqual(rows[100]['cpu'],2)
        self.assertIn('CloudTrail',rows[100]['cpu_source'])
        self.assertIsNone(rows[101]['cpu'])

    def test_cancelled_owner_needs_posted_aws_tag_to_recover_cleared_cloud(self):
        value={'job_id':1,'run_id':10,'repo':'example/backend','state':'cancelled','cloud':'',
               'cpu':8,'at_ms':1794000000000,'launched_ms':1794000001000,'ended_ms':1794000010000,
               'cost_usd':None,'private_bootstrap':'must-not-persist'}
        for billed,cloud,expected in [(set(),'',False),({1},'',True),({1},'gcp',False)]:
            c=collector.Collector.__new__(collector.Collector)
            c.table='t';c.start='2026-11-01';c.now=datetime(2026,11,13,tzinfo=timezone.utc)
            c.allowed={'example/backend'};c.put=mock.Mock();c.get=mock.Mock(return_value={});c.ddb=mock.Mock()
            c.ddb.query.side_effect=legacy_table(value|{'cloud':cloud})
            rows=c.native_owners(billed)
            self.assertEqual(1 in rows,expected)
            if expected:
                self.assertEqual(rows[1]['cpu'],8)
                self.assertEqual(rows[1]['aws_identity_source'],'aws_posted_job_allocation_tag')
            self.assertNotIn('must-not-persist',json.dumps(c.put.call_args.args))

    def test_terminal_unassigned_job_needs_zero_runner_and_zero_steps_evidence(self):
        base={'id':1,'run_id':10,'status':'completed','conclusion':'cancelled','runner_name':'',
              'runner_id':0,'steps':[],'labels':['superci'],
              'started_at':'2026-11-12T00:00:00Z','completed_at':'2026-11-12T00:00:02Z'}
        for patch,expected in [({},0),({'runner_id':None},1),({'steps':None},1),({'steps':[{'name':'a step'}]},1),({'status':'in_progress','conclusion':None,'completed_at':None},1)]:
            c=collector.Collector.__new__(collector.Collector)
            c.plane='test-plane';c.now=datetime(2026,11,13,tzinfo=timezone.utc)
            c.get=mock.Mock(return_value={});c.put=mock.Mock()
            c.github=mock.Mock(return_value={'total_count':1,'jobs':[base|patch]})
            native={1:{'job_id':1,'repo':'example/backend','run_id':10,'at_ms':1794441600000,
                       'started_ms':1794441605000,'ended_ms':1794441610000,'state':'done','attempt':1}}
            _,pending,_,_=c.metadata(native,budget=2)
            self.assertEqual(pending,expected,patch)

    def test_recovered_native_fingerprint_reuses_only_complete_matching_jobs_and_attempts(self):
        job={'id':1,'run_id':10,'run_attempt':1,'status':'completed','conclusion':'success',
             'runner_name':'superci-test-plane-1','started_at':'2026-11-12T00:00:00Z','completed_at':'2026-11-12T00:01:00Z'}
        for extra,expected_pending in [({},0),({'job_id':2},1),({'attempt':2},1)]:
            c=collector.Collector.__new__(collector.Collector);c.plane='test-plane'
            c.now=datetime(2026,11,13,tzinfo=timezone.utc);c.put=mock.Mock();c.github=mock.Mock()
            previous={'example/backend:10':{'fingerprint':'before-recovery','complete':True,'checked_epoch':c.now.timestamp(),'jobs':[job]}}
            c.get=mock.Mock(return_value=previous)
            row={'job_id':1,'run_id':10,'repo':'example/backend','attempt':1,'state':'cancelled','at_ms':1794441600000}|extra
            _,pending,_,_=c.metadata({row['job_id']:row},budget=0)
            self.assertEqual(pending,expected_pending,extra)
            c.github.assert_not_called()

    def test_incomplete_pagination_is_left_pending(self):
        c=collector.Collector.__new__(collector.Collector)
        c.now=datetime(2026,11,13,tzinfo=timezone.utc);c.get=mock.Mock(return_value={});c.put=mock.Mock()
        c.github=mock.Mock(return_value={'total_count':2,'jobs':[{'id':1,'run_id':10,'status':'completed'}]})
        _,pending,changed,_=c.metadata({1:{'job_id':1,'repo':'example/backend','run_id':10,'at_ms':100,'state':'done','attempt':1}},budget=2)
        self.assertEqual((pending,changed),(1,0))

    def test_running_metadata_blocks_shared_allocation(self):
        c=collector.Collector.__new__(collector.Collector)
        c.plane='test-plane';c.now=datetime(2026,11,13,tzinfo=timezone.utc);c.get=mock.Mock(return_value={});c.put=mock.Mock()
        c.github=mock.Mock(return_value={'total_count':1,'jobs':[{'id':1,'run_id':10,'status':'in_progress'}]})
        _,pending,changed,_=c.metadata({1:{'job_id':1,'repo':'example/backend','run_id':10,'at_ms':100,'state':'running','attempt':1}},budget=2)
        self.assertEqual((pending,changed),(1,1))

    def test_hosted_job_does_not_block_past_aws_allocation(self):
        c=collector.Collector.__new__(collector.Collector)
        c.plane='test-plane';c.now=datetime(2026,11,13,tzinfo=timezone.utc);c.get=mock.Mock(return_value={});c.put=mock.Mock()
        c.github=mock.Mock(return_value={'total_count':2,'jobs':[
            {'id':1,'run_id':10,'status':'completed','conclusion':'success','runner_name':'superci-test-plane-1','started_at':'2026-11-12T00:00:00Z','completed_at':'2026-11-12T00:01:00Z'},
            {'id':2,'run_id':10,'status':'in_progress','runner_name':'GitHub Actions 1','labels':['ubuntu-latest'],'started_at':'2026-11-12T00:01:00Z'}]})
        _,pending,_,_=c.metadata({1:{'job_id':1,'repo':'example/backend','run_id':10,'at_ms':1794441600000,'state':'done','attempt':1}},budget=2)
        self.assertEqual(pending,0);self.assertEqual(dict(c.metadata_pending_by_day),{})
        c.get.return_value=c.put.call_args.args[1]
        _,pending,_,_=c.metadata({1:{'job_id':1,'repo':'example/backend','run_id':10,'at_ms':1794441600000,'state':'done','attempt':1}},budget=0)
        self.assertEqual(pending,0);self.assertEqual(dict(c.metadata_pending_by_day),{})

    def test_completion_evidence_handles_status_lag(self):
        c=collector.Collector.__new__(collector.Collector)
        c.plane='test-plane';c.now=datetime(2026,11,13,tzinfo=timezone.utc);c.get=mock.Mock(return_value={});c.put=mock.Mock()
        c.github=mock.Mock(return_value={'total_count':1,'jobs':[{'id':1,'run_id':10,'status':'in_progress','conclusion':'success','runner_name':'superci-test-plane-1','started_at':'2026-11-12T00:00:00Z','completed_at':'2026-11-12T00:01:00Z'}]})
        _,pending,_,_=c.metadata({1:{'job_id':1,'repo':'example/backend','run_id':10,'at_ms':1794441600000,'state':'done','attempt':1}},budget=2)
        self.assertEqual(pending,0)
        self.assertTrue(c.put.call_args.args[1]['example/backend:10']['complete'])

    def test_old_queued_job_has_no_unknown_past_execution(self):
        c=collector.Collector.__new__(collector.Collector)
        c.plane='test-plane';c.now=datetime(2026,11,13,tzinfo=timezone.utc);c.get=mock.Mock(return_value={});c.put=mock.Mock()
        c.github=mock.Mock(return_value={'total_count':1,'jobs':[{'id':1,'run_id':10,'status':'queued','runner_name':None,'labels':['superci'],'started_at':'2026-11-02T00:00:00Z'}]})
        c.metadata({1:{'job_id':1,'repo':'example/backend','run_id':10,'at_ms':1793577600000,'state':'queued','attempt':1}},budget=2)
        self.assertEqual(dict(c.metadata_pending_by_day),{'2026-11-13':1})

    def test_compressed_state_round_trip(self):
        c=collector.Collector.__new__(collector.Collector);c.bucket='bucket';c.s3=mock.Mock()
        c.put('state/test.json',{'cost':'0.123456789012'})
        call=c.s3.put_object.call_args.kwargs
        from io import BytesIO
        c.s3.get_object.return_value={'Body':BytesIO(call['Body']),'ContentEncoding':call['ContentEncoding']}
        self.assertEqual(c.get('state/test.json'),{'cost':'0.123456789012'})

    def test_failed_mirror_keeps_last_good_snapshot(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as root:
            target=Path(root)/'billing.json';target.write_text('last-good')
            with mock.patch.dict(os.environ, {"BILLING_DASHBOARD_SNAPSHOT": str(target), "BILLING_BUCKET": "test-bucket", "PLANE_ID": "test-plane", "ACCOUNT_ID": "000000000000"}),mock.patch.object(sync_dashboard.subprocess,'run',return_value=mock.Mock(returncode=1)):
                with self.assertRaises(RuntimeError):sync_dashboard.once()
            self.assertEqual(target.read_text(),'last-good')
            self.assertEqual(list(Path(root).iterdir()),[target])

    def test_wrong_plane_mirror_cannot_replace_last_good(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as root:
            target=Path(root)/'billing.json';target.write_text('last-good')
            def download(args,**kwargs):
                Path(args[-1]).write_text(json.dumps({'schema_version':1,'plane_id':'different-plane'}))
                return mock.Mock(returncode=0)
            with mock.patch.dict(os.environ, {"BILLING_DASHBOARD_SNAPSHOT": str(target), "BILLING_BUCKET": "test-bucket", "PLANE_ID": "test-plane", "ACCOUNT_ID": "000000000000"}),mock.patch.object(sync_dashboard.subprocess,'run',side_effect=download):
                with self.assertRaises(ValueError):sync_dashboard.once()
            self.assertEqual(target.read_text(),'last-good')

    def test_collector_role_has_no_app_key_or_ci_mutation(self):
        policies=self.policies()
        c=policies['collector']['Statement']
        actions={a for s in c for a in s['Action']}
        self.assertNotIn('ssm:GetParameter',actions)
        self.assertFalse(any(a.startswith(('ec2:','iam:','events:')) for a in actions))
        self.assertEqual({a for a in actions if a.startswith('dynamodb:')},{'dynamodb:Query'})
        row=next(s for s in c if 'dynamodb:Query' in s['Action'])
        self.assertEqual(row['Condition']['ForAllValues:StringEquals']['dynamodb:LeadingKeys'],
                         ["job"] + [f"job.{i}" for i in range(16)])

    def test_worker_metadata_survives_controller_record_expiry(self):
        c=collector.Collector.__new__(collector.Collector)
        c.table='t';c.start='2026-11-01';c.now=datetime(2026,11,13,tzinfo=timezone.utc)
        c.allowed={'example/backend'};c.put=mock.Mock();c.ddb=mock.Mock();c.ddb.query.return_value=job_page()
        retained={'job_id':1,'run_id':10,'repo':'example/backend','at_ms':1794000000000,'cost_usd':.1}
        c.get=mock.Mock(return_value={'1':retained})
        self.assertEqual(c.native_owners(),{1:retained})

    def test_issuer_role_reads_only_the_one_app_parameter(self):
        statements=self.policies()['issuer']['Statement']
        row=next(s for s in statements if 'ssm:GetParameter' in s['Action'])
        self.assertTrue(row['Resource'].endswith('/GITHUB_APP'))
        self.assertNotIn('*',row['Resource'])
        self.assertFalse(any(a.startswith(('dynamodb:','ec2:','s3:')) for s in statements for a in s['Action']))

    def test_issuer_rejects_scope_injection_before_reading_secret(self):
        with mock.patch.dict(os.environ,{'ALLOWED_REPOS':'example/backend'}),mock.patch.object(github_issuer.boto3,'client') as client:
            for event in [{'repo':'outside/backend'},{'repo':'example/backend','permissions':{'actions':'write'}}]:
                with self.assertRaises(ValueError):github_issuer.handler(event,None)
            client.assert_not_called()

    def test_issuer_signs_short_jwt_and_issues_only_read_token(self):
        private=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        pem=private.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()).decode()
        ssm=mock.Mock();ssm.get_parameter.return_value={'Parameter':{'Value':json.dumps({'id':123,'pem':pem})}}
        with mock.patch.dict(os.environ,{'ALLOWED_REPOS':'example/backend','APP_PARAMETER':'/app'}),mock.patch.object(github_issuer.boto3,'client',return_value=ssm),mock.patch.object(github_issuer,'api') as api:
            api.side_effect=[{'id':456},{'token':'test-only-token','expires_at':'later','permissions':{'actions':'read','metadata':'read'}}]
            output=github_issuer.handler({'repo':'example/backend'},None)
            claims=jwt.decode(api.call_args_list[0].args[1],private.public_key(),algorithms=['RS256'])
            self.assertLessEqual(claims['exp']-claims['iat'],330)
            body=api.call_args_list[1].args[2]
            self.assertEqual(body,{'repositories':['backend'],'permissions':{'actions':'read','metadata':'read'}})
            self.assertEqual(output['permissions'],{'actions':'read','metadata':'read'})
            self.assertNotIn('pem',output)

    def test_optional_pr_profile_still_has_no_write_permissions(self):
        ssm=mock.Mock();ssm.get_parameter.return_value={'Parameter':{'Value':json.dumps({'id':123,'pem':'test-key'})}}
        permissions={'actions':'read','metadata':'read','pull_requests':'read'}
        with mock.patch.dict(os.environ,{'ALLOWED_REPOS':'example/backend','APP_PARAMETER':'/app','GITHUB_PR_READ':'true'}),mock.patch.object(github_issuer.boto3,'client',return_value=ssm),mock.patch.object(github_issuer.jwt,'encode',return_value='test-only-signed-jwt'),mock.patch.object(github_issuer,'api') as api:
            api.side_effect=[{'id':456},{'token':'test-only-token','expires_at':'later','permissions':permissions}]
            output=github_issuer.handler({'repo':'example/backend'},None)
            self.assertEqual(api.call_args_list[1].args[2],{'repositories':['backend'],'permissions':permissions})
            self.assertEqual(output['permissions'],permissions);self.assertNotIn('pem',output)

    def test_optional_pr_read_is_not_requested_for_other_repositories(self):
        ssm=mock.Mock();ssm.get_parameter.return_value={'Parameter':{'Value':json.dumps({'id':123,'pem':'test-key'})}}
        permissions={'actions':'read','metadata':'read'}
        with mock.patch.dict(os.environ,{'ALLOWED_REPOS':'example/infra','GITHUB_ACTIVITY_REPOS':'','APP_PARAMETER':'/app','GITHUB_PR_READ':'true'}),mock.patch.object(github_issuer.boto3,'client',return_value=ssm),mock.patch.object(github_issuer.jwt,'encode',return_value='test-only-signed-jwt'),mock.patch.object(github_issuer,'api') as api:
            api.side_effect=[{'id':456},{'token':'test-only-token','expires_at':'later','permissions':permissions}]
            output=github_issuer.handler({'repo':'example/infra'},None)
            self.assertEqual(api.call_args_list[1].args[2],{'repositories':['infra'],'permissions':permissions})
            self.assertEqual(output['permissions'],permissions)


if __name__=='__main__':unittest.main()
