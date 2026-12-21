//! Pilot launch pacing shared by separate controller invocations through atomic store comparisons.
use async_trait::async_trait;
use crate::io::{Clock, Result, Store};

pub const DEFERRED: &str = "PilotLaunchDeferred";

/// One controller invocation may start a logical job at a time. The lease outlives the pilot Lambda's 60s timeout.
pub struct JobLease { key: String, value: String }

pub async fn claim_job(store: &dyn Store, clock: &dyn Clock, job: &str) -> Result<Option<JobLease>> {
    let key = format!("launch-lease:{job}");
    let was = store.get(&key).await?;
    if let Some(value) = &was {
        let prior: serde_json::Value = serde_json::from_str(value).map_err(|_| "damaged pilot job launch lease".to_string())?;
        if prior["until_ms"].as_u64().ok_or("damaged pilot job launch lease")? > clock.now_ms() { return Ok(None) }
    }
    let now = clock.now_ms();
    let value = serde_json::json!({ "until_ms": now + 120_000, "owner": crate::crypto::random_token(16) }).to_string();
    if !store.swap_until(&key, was.as_deref(), value.clone(), Some(now + 180_000)).await? { return Ok(None) }
    Ok(Some(JobLease { key, value }))
}

pub async fn release_job(store: &dyn Store, clock: &dyn Clock, lease: JobLease) -> Result<()> {
    // An expired holder may not clear a newer invocation's lease. Keep a short-lived released marker, not a delete.
    store.swap_until(&lease.key, Some(&lease.value), "{\"until_ms\":0}".into(), Some(clock.now_ms() + 60_000)).await.map(|_| ())
}

#[async_trait(?Send)]
pub trait Admission {
    /// A permit for this actual API request, including a retry. No permit means defer, not a cloud refusal.
    async fn claim(&self, region: &str, api: &str) -> Result<bool>;
    /// Only genuine responses from AWS are passed here. Local admission is never recorded as an AWS error.
    async fn refused(&self, _region: &str, _api: &str, _error: &str) -> Result<()> { Ok(()) }
    /// Optional physical-CPU hold, made atomically before a machine API is called.
    async fn reserve(&self, _region: &str, _api: &str, _params: &serde_json::Value, _tags: &[(String, String)]) -> Result<Option<crate::capacity::Ticket>> { Ok(None) }
    async fn unsent(&self, _ticket: &crate::capacity::Ticket) -> Result<()> { Ok(()) }
    async fn finished(&self, _ticket: &crate::capacity::Ticket, _api: &str, _result: &Result<String>) -> Result<()> { Ok(()) }
}

pub struct Shared<'a> {
    pub store: &'a dyn Store,
    pub clock: &'a dyn Clock,
    pub account: &'a str,
    pub interval_ms: u64,
}

#[async_trait(?Send)]
impl Admission for Shared<'_> {
    async fn claim(&self, region: &str, api: &str) -> Result<bool> {
        let key = format!("launch-admission:{}:{region}:{api}", self.account);
        for action in ["quota", api] {
            let cooldown = format!("launch-cooldown:{}:{region}:{action}", self.account);
            if let Some(value) = self.store.get(&cooldown).await? {
                let until = value.parse::<u64>().map_err(|_| "damaged pilot launch cooldown record".to_string())?;
                if until > self.clock.now_ms() { return Ok(false) }
            }
        }
        let was = self.store.get(&key).await?;
        let now = self.clock.now_ms();
        if let Some(value) = &was {
            let next = value.parse::<u64>().map_err(|_| "damaged pilot launch admission record".to_string())?;
            if next > now { return Ok(false) }
        }
        // The CAS is atomic in DynamoDB. TTL only tidies the record; its timestamp decides admission.
        let next = now.saturating_add(self.interval_ms);
        let claimed = self.store.swap_until(&key, was.as_deref(), next.to_string(),
                              Some(now.saturating_add(60_000))).await?;
        Ok(claimed && self.clock.now_ms() < next)
    }

    async fn refused(&self, region: &str, api: &str, error: &str) -> Result<()> {
        let (action, wait_ms) = if error.starts_with("RequestLimitExceeded") { (api, 2_000) }
            else if error.starts_with("MaxSpotInstanceCountExceeded") || error.starts_with("VcpuLimitExceeded") { ("quota", 10_000) }
            else { return Ok(()) };
        let key = format!("launch-cooldown:{}:{region}:{action}", self.account);
        let until = self.clock.now_ms().saturating_add(wait_ms);
        for _ in 0..3 {
            let was = self.store.get(&key).await?;
            if was.as_ref().is_some_and(|s| s.parse::<u64>().is_ok_and(|old| old >= until)) { return Ok(()) }
            if self.store.swap_until(&key, was.as_deref(), until.to_string(), Some(until.saturating_add(60_000))).await? { return Ok(()) }
        }
        Err("pilot launch cooldown changed concurrently".into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::sync::{Arc, Barrier, Mutex, atomic::{AtomicU64, Ordering}};
    use futures::executor::block_on;

    #[derive(Default)]
    struct Memory(Mutex<HashMap<String, String>>, Option<Arc<Time>>, u64);
    #[async_trait(?Send)]
    impl Store for Memory {
        async fn get(&self, key: &str) -> Result<Option<String>> { Ok(self.0.lock().unwrap().get(key).cloned()) }
        async fn put(&self, key: &str, value: String) -> Result<()> { self.0.lock().unwrap().insert(key.into(), value); Ok(()) }
        async fn put_if_absent(&self, key: &str, value: String) -> Result<bool> { self.swap(key, None, value).await }
        async fn swap(&self, key: &str, was: Option<&str>, value: String) -> Result<bool> {
            if let Some(clock) = &self.1 { clock.0.fetch_add(self.2, Ordering::SeqCst); }
            let mut all = self.0.lock().unwrap();
            if all.get(key).map(String::as_str) != was { return Ok(false) }
            all.insert(key.into(), value); Ok(true)
        }
        async fn delete(&self, key: &str) -> Result<()> { self.0.lock().unwrap().remove(key); Ok(()) }
        async fn list(&self, prefix: &str) -> Result<Vec<(String, String)>> {
            Ok(self.0.lock().unwrap().iter().filter(|(key, _)| key.starts_with(prefix)).map(|(k, v)| (k.clone(), v.clone())).collect())
        }
    }
    struct Time(AtomicU64);
    impl Clock for Time { fn now_ms(&self) -> u64 { self.0.load(Ordering::SeqCst) } }

    #[test]
    fn five_simultaneous_queues_share_one_atomic_request_per_interval_and_all_progress() {
        let store = Arc::new(Memory::default());
        let clock = Arc::new(Time(AtomicU64::new(10_000)));
        let mut waiting: Vec<usize> = (0..40).collect(); // Five PRs, eight queued jobs each.
        let mut served = [0usize; 5];
        for _ in 0..40 {
            let start = Arc::new(Barrier::new(waiting.len()));
            let allowed: Vec<usize> = std::thread::scope(|scope| {
                let handles: Vec<_> = waiting.iter().map(|&job| {
                    let (store, clock, start) = (store.clone(), clock.clone(), start.clone());
                    scope.spawn(move || {
                        let controller = Shared { store: &*store, clock: &*clock, account: "pilot", interval_ms: 1000 };
                        start.wait();
                        block_on(controller.claim("us-east-2", "RunInstances")).unwrap().then_some(job)
                    })
                }).collect();
                handles.into_iter().filter_map(|h| h.join().unwrap()).collect()
            });
            assert_eq!(allowed.len(), 1, "separate invocations may not exceed the shared permit");
            served[allowed[0] / 8] += 1;
            waiting.retain(|j| *j != allowed[0]);
            clock.0.fetch_add(1000, Ordering::SeqCst);
        }
        assert!(waiting.is_empty());
        assert_eq!(served, [8; 5]);
    }

    #[test]
    fn account_region_and_api_buckets_are_independent() {
        let (store, clock) = (Memory::default(), Time(AtomicU64::new(10_000)));
        let a = Shared { store: &store, clock: &clock, account: "a", interval_ms: 1000 };
        let b = Shared { store: &store, clock: &clock, account: "b", interval_ms: 1000 };
        for gate in [&a, &b] {
            for region in ["us-east-2", "us-west-2"] {
                for api in ["RunInstances", "CreateLaunchTemplate", "CreateFleet"] {
                    assert!(block_on(gate.claim(region, api)).unwrap());
                    assert!(!block_on(gate.claim(region, api)).unwrap());
                }
            }
        }
    }

    #[test]
    fn real_throttle_and_quota_cooldowns_do_not_block_a_healthy_region() {
        let (store, clock) = (Memory::default(), Time(AtomicU64::new(10_000)));
        let gate = Shared { store: &store, clock: &clock, account: "a", interval_ms: 1000 };
        block_on(gate.refused("us-east-2", "RunInstances", "RequestLimitExceeded: real AWS response")).unwrap();
        assert!(!block_on(gate.claim("us-east-2", "RunInstances")).unwrap());
        assert!(block_on(gate.claim("us-east-2", "CreateFleet")).unwrap());
        assert!(block_on(gate.claim("us-west-2", "RunInstances")).unwrap());
        block_on(gate.refused("us-east-2", "RunInstances", "MaxSpotInstanceCountExceeded: real AWS response")).unwrap();
        assert!(!block_on(gate.claim("us-east-2", "CreateLaunchTemplate")).unwrap());
        clock.0.store(20_000, Ordering::SeqCst);
        assert!(block_on(gate.claim("us-east-2", "RunInstances")).unwrap());
    }

    #[test]
    fn damaged_admission_state_fails_closed() {
        let (store, clock) = (Memory::default(), Time(AtomicU64::new(10_000)));
        block_on(store.put("launch-admission:a:us-east-2:RunInstances", "damaged".into())).unwrap();
        let gate = Shared { store: &store, clock: &clock, account: "a", interval_ms: 1000 };
        assert!(block_on(gate.claim("us-east-2", "RunInstances")).is_err());
    }

    #[test]
    fn a_permit_that_expires_during_cas_is_not_used() {
        let clock = Arc::new(Time(AtomicU64::new(10_000)));
        let store = Memory(Mutex::new(HashMap::new()), Some(clock.clone()), 2000);
        let gate = Shared { store: &store, clock: &*clock, account: "a", interval_ms: 1000 };
        assert!(!block_on(gate.claim("us-east-2", "RunInstances")).unwrap());
    }

    #[test]
    fn concurrent_job_start_leases_are_exclusive_and_an_expired_holder_cannot_release_a_new_one() {
        let store = Arc::new(Memory::default());
        let clock = Arc::new(Time(AtomicU64::new(10_000)));
        let start = Arc::new(Barrier::new(5));
        let mut held: Vec<JobLease> = std::thread::scope(|scope| {
            let handles: Vec<_> = (0..5).map(|_| {
                let (store, clock, start) = (store.clone(), clock.clone(), start.clone());
                scope.spawn(move || { start.wait(); block_on(claim_job(&*store, &*clock, "job:71")).unwrap() })
            }).collect();
            handles.into_iter().filter_map(|h| h.join().unwrap()).collect()
        });
        assert_eq!(held.len(), 1);
        let old = held.pop().unwrap();
        clock.0.fetch_add(120_000, Ordering::SeqCst);
        let newer = block_on(claim_job(&*store, &*clock, "job:71")).unwrap().unwrap();
        block_on(release_job(&*store, &*clock, old)).unwrap();
        assert!(block_on(claim_job(&*store, &*clock, "job:71")).unwrap().is_none());
        block_on(release_job(&*store, &*clock, newer)).unwrap();
        assert!(block_on(claim_job(&*store, &*clock, "job:71")).unwrap().is_some());
    }

}
