import copy
from decimal import Decimal as D
import unittest

from ledger import allocate, owner_of, portions, reconcile, hosted_price, equivalent_price

PLANE = "test-plane"


def owner(i, run=10, cpu=4):
    return {"job_id":i,"run_id":run,"repo":"example/backend","cpu":cpu,"cost_usd":0.05}


def execution(i, machine_owner, run=10, attempt=1, begin="2026-11-12T00:00:00Z", end="2026-11-12T00:01:00Z"):
    return {"id":i,"repo":"example/backend","run_id":run,"run_attempt":attempt,
            "workflow":"CI","runner_name":f"superci-{PLANE}-{machine_owner}","labels":["superci/cpu=4"],
            "started_at":begin,"completed_at":end,"status":"completed","conclusion":"success"}


def check(owners=None, jobs=None, bills=None, pending=0):
    return reconcile(owners or {1:owner(1)}, jobs or [execution(1,1)],
                     bills if bills is not None else {"2026-11-12":{"owners":{"1":"0.01"},"shared":"0.03","estimated":True}},
                     plane=PLANE,start="2026-11-08",end="2026-11-14",generated_at="2026-11-13T12:00:00Z",metadata_pending=pending)


class LedgerTests(unittest.TestCase):
    def test_daily_repository_and_run_breakdowns_conserve_posted_cost(self):
        result=check()
        day=result['days'][0];repo=day['repositories'][0];row=result['runs'][0]
        self.assertEqual(D(repo['aws_posted_known_total_usd']),D(day['matched_direct_usd'])+D(day['allocated_shared_usd']))
        self.assertEqual(sum(D(d['aws_posted_known_total_usd']) for d in row['cost_days']),D(row['aws_posted_known_total_usd']))
        self.assertEqual(D(repo['github_equivalent_migrated_usd']),D('.012'))

    def test_equivalent_reference_respects_ram_and_unknown_gpu(self):
        self.assertEqual(equivalent_price({'labels':['superci/cpu=8/ram=64']},8),D('.042'))
        self.assertEqual(equivalent_price({'labels':['superci/arch=arm64/cpu=8']},8),D('.014'))
        self.assertIsNone(equivalent_price({'labels':['superci/gpu=any']},8))

    def test_queued_runner_replacements_and_mixed_case_labels(self):
        for suffix in ("", "-r123", "-b456", "-x"):
            job = execution(9, 1)
            job["runner_name"] += suffix
            job["labels"] = ["SuperCI/queue=release/CPU=4/RAM=64", "self-hosted"]
            result = check(jobs=[job])
            self.assertEqual(result["runs"][0]["owners_mapped"], 1)
            self.assertEqual(D(result["runs"][0]["github_equivalent_migrated_usd"]), D(".042"))
        self.assertIsNone(owner_of(f"superci-{PLANE}-gl1", PLANE))
        self.assertIsNone(equivalent_price({"labels": ["superci/queue=build/os=macos"]}, 4))
        self.assertIsNone(equivalent_price({"labels": ["superci/queue=build/OS=Windows"]}, 4))

    def test_duplicate_retry_does_not_duplicate_github_reference(self):
        result=check(jobs=[execution(1,1,attempt=1),execution(2,1,attempt=2)])
        self.assertEqual(D(result['runs'][0]['github_equivalent_migrated_usd']),D('.012'))

    def test_direct_posted_and_shared_are_distinct_from_estimate(self):
        row=check()["runs"][0]
        self.assertEqual(D(row["estimated_worker_usd"]),D("0.05"))
        self.assertEqual(D(row["aws_posted_direct_usd"]),D("0.01"))
        self.assertEqual(D(row["allocated_shared_usd"]),D("0.03"))
        self.assertEqual(D(row["aws_posted_plus_allocated_usd"]),D("0.04"))
        self.assertEqual(row["aws_posted_status"],"posted_provisional")

    def test_actual_runner_owner_wins_over_requested_job_and_run(self):
        owners={1:owner(1,run=10),2:owner(2,run=20)}
        jobs=[execution(2,1,run=20),execution(1,2,run=10)]
        bills={"2026-11-12":{"owners":{"1":"0.01","2":"0.09"},"shared":"0"}}
        result=check(owners,jobs,bills)
        byrun={r["run_id"]:D(r["aws_posted_direct_usd"]) for r in result["runs"]}
        self.assertEqual(byrun,{10:D("0.09"),20:D("0.01")})

    def test_missing_aws_rows_are_pending_not_zero(self):
        row=check(bills={})["runs"][0]
        self.assertIsNone(row["aws_posted_direct_usd"])
        self.assertIsNone(row["aws_posted_plus_allocated_usd"])
        self.assertEqual(row["aws_posted_status"],"pending")

    def test_real_zero_posted_row_remains_distinct_from_missing(self):
        row=check(bills={"2026-11-12":{"owners":{"1":"0"},"shared":"0","estimated":False}})["runs"][0]
        self.assertEqual(D(row["aws_posted_direct_usd"]),D(0))
        self.assertEqual(row["aws_posted_status"],"posted_final")

    def test_partial_worker_coverage_is_not_claimed_complete(self):
        result=check({1:owner(1),2:owner(2)},[execution(1,1),execution(2,2)])
        self.assertEqual(result["runs"][0]["owners_with_posted_rows"],1)
        self.assertEqual(result["runs"][0]["aws_posted_status"],"partial")

    def test_shared_cost_uses_actual_vcpu_execution_time(self):
        result=check({1:owner(1,cpu=4),2:owner(2,run=20,cpu=12)},
                     [execution(1,1),execution(2,2,run=20)],
                     {"2026-11-12":{"owners":{"1":".1","2":".2"},"shared":"1"}})
        shares={r["run_id"]:D(r["allocated_shared_usd"]) for r in result["runs"]}
        self.assertEqual(shares,{10:D(".25"),20:D(".75")})

    def test_rounding_preserves_every_fraction(self):
        result,left=allocate("0.00000000000001",{("a",):1,("b",):2,("c",):3})
        self.assertEqual(sum(result.values()),D("0.00000000000001"))
        self.assertEqual(left,0)

    def test_idle_day_shared_cost_is_visible_unallocated(self):
        result=check(bills={"2026-11-11":{"owners":{},"shared":"1"}})
        self.assertEqual(D(result["totals"]["unallocated_shared_usd"]),1)

    def test_unmapped_billed_owner_is_separate_and_conserved(self):
        result=check(bills={"2026-11-12":{"owners":{"1":".1","999":".2"},"shared":".3"}})
        total=result["totals"]
        self.assertEqual(D(total["unmatched_direct_usd"]),D(".2"))
        self.assertEqual(D(total["aws_posted_usage_usd"]),sum(D(total[k]) for k in ["posted_direct_worker_usd","unmatched_direct_usd","allocated_shared_usd","unallocated_shared_usd"]))

    def test_incomplete_metadata_does_not_overallocate_to_visible_runs(self):
        result=check(pending=1)
        self.assertEqual(D(result["totals"]["unallocated_shared_usd"]),D(".03"))
        self.assertIsNone(result["runs"][0]["allocated_shared_usd"])
        self.assertEqual(result["runs"][0]["aws_posted_status"],"partial")

    def test_retry_metadata_charges_a_worker_only_once(self):
        result=check(jobs=[execution(1,1,attempt=1),execution(2,1,attempt=2)])
        self.assertEqual(result["coverage"]["ambiguous_worker_owners"],0)
        self.assertEqual(len(result['runs']),1)
        self.assertEqual(result['runs'][0]['attempts'],[1,2])
        self.assertEqual(D(result['runs'][0]['aws_posted_direct_usd']),D('.01'))
        self.assertEqual(D(result["totals"]["unmatched_direct_usd"]),0)

    def test_reused_worker_splits_charge_by_execution_time(self):
        jobs=[execution(1,1),execution(2,1,run=20,begin='2026-11-12T00:01:00Z',end='2026-11-12T00:03:00Z')]
        result=check(jobs=jobs)
        self.assertEqual(result['coverage']['reused_worker_owners'],1)
        costs={r['run_id']:D(r['aws_posted_direct_usd']) for r in result['runs']}
        self.assertEqual(sum(costs.values()),D('.01'))
        self.assertAlmostEqual(float(costs[20]/costs[10]),2)

    def test_conflicting_run_identity_remains_unmatched(self):
        result=check(jobs=[execution(1,1),execution(2,1,run=20)])
        self.assertEqual(result['coverage']['ambiguous_worker_owners'],1)
        self.assertEqual(D(result['totals']['unmatched_direct_usd']),D('.01'))

    def test_midnight_is_split_without_double_counting(self):
        from ledger import epoch
        weights=portions(epoch("2026-11-11T23:59:30Z"),epoch("2026-11-12T00:00:30Z"),4)
        self.assertEqual(weights,{"2026-11-11":120000,"2026-11-12":120000})

    def test_duplicate_metadata_does_not_duplicate_weights_or_cost(self):
        first=execution(1,1)
        self.assertEqual(check(jobs=[first,copy.deepcopy(first)]),check(jobs=[first]))

    def test_invalid_or_negative_financial_inputs_fail(self):
        for value in ["NaN","Infinity","-.01"]:
            with self.assertRaises(ValueError):
                check(bills={"2026-11-12":{"owners":{"1":value},"shared":"0"}})

    def test_synthetic_check_id_does_not_duplicate_execution_weight(self):
        first=execution(1,1)
        duplicate=copy.deepcopy(first);duplicate['id']=9000
        jobs=[first,execution(2,2,run=20)]
        owners={1:owner(1),2:owner(2,run=20)}
        self.assertEqual(check(owners,jobs),check(owners,jobs+[duplicate]))

    def test_old_ambiguity_does_not_block_unaffected_day(self):
        jobs=[execution(1,1),execution(2,2,run=20,begin='2026-11-11T00:00:00Z',end='2026-11-11T00:01:00Z'),
              execution(3,2,run=30,begin='2026-11-11T00:00:00Z',end='2026-11-11T00:01:00Z')]
        result=check({1:owner(1),2:owner(2)},jobs)
        row=next(r for r in result['runs'] if r['run_id']==10)
        self.assertEqual(row['allocated_shared_usd'],'0.03')
        self.assertTrue(row['coverage_complete'])

    def test_incomplete_shared_is_not_presented_as_a_full_total(self):
        self.assertIsNone(check(pending=1)['runs'][0]['aws_posted_plus_allocated_usd'])

    def test_unknown_or_other_plane_names_cannot_claim_worker(self):
        self.assertIsNone(owner_of("superci-other-1",PLANE))
        self.assertIsNone(owner_of("untrusted-superci-"+PLANE+"-1",PLANE))
        self.assertEqual(owner_of("superci-"+PLANE+"-123-r2",PLANE),123)

    def test_hosted_price_is_an_explicit_list_estimate(self):
        self.assertEqual(hosted_price({"labels":["Linux64Large8core"]}),D(".022"))
        self.assertEqual(hosted_price({"labels":["windows-latest"]}),D(".010"))
        self.assertIsNone(hosted_price({"labels":["self-hosted","linux"]}))
        self.assertIsNone(hosted_price({"labels":["macos-latest"]}))
        self.assertIsNone(hosted_price({"labels":["ubuntu-24.04-arm"]}))
        self.assertIsNone(hosted_price({"labels":["ubuntu-custom-8core"]}))

    def test_hosted_retry_metadata_does_not_double_list_estimate(self):
        hosted=execution(2,1);hosted.update({'name':'Lint','runner_name':'GitHub Actions 1','labels':['ubuntu-latest']})
        repeated=copy.deepcopy(hosted);repeated['id']=3;repeated['run_attempt']=2
        result=check(jobs=[execution(1,1),hosted,repeated])
        self.assertEqual(result['runs'][0]['github_hosted_list_estimate_usd'],'0.006')


if __name__ == "__main__":
    unittest.main()
