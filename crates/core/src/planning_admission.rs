//! Bound expensive AWS placement reads before they reach the shared live-job partitions.
use crate::io::{Clock, Result, Store};

const KEY: &str = "aws:planning-next-ms";

/// A controller-wide planning permit. This never replaces per-job leases,
/// regional/API pacing or the durable physical-CPU reservation before launch.
pub async fn claim(store: &dyn Store, clock: &dyn Clock, interval_ms: u64) -> Result<bool> {
    if !(200..=5000).contains(&interval_ms) { return Err("invalid pilot planning interval".into()) }
    let was = store.get(KEY).await?;
    let now = clock.now_ms();
    if let Some(value) = &was {
        let next = value.parse::<u64>().map_err(|_| "damaged pilot planning admission record")?;
        if next > now { return Ok(false) }
    }
    let next = now.checked_add(interval_ms).ok_or("pilot planning timestamp overflow")?;
    let made = store.swap_until(KEY, was.as_deref(), next.to_string(), Some(now.saturating_add(60_000))).await?;
    Ok(made && clock.now_ms() < next)
}

/// Explicit store throttles are temporary. A queued job must not become a
/// permanent failure merely because a read exhausted the store's local retries.
pub fn transient_state_error(error: &str) -> bool {
    ["ThrottlingException:", "ProvisionedThroughputExceededException:", "RequestLimitExceeded:"]
        .iter().any(|kind| error.starts_with(kind))
}

#[cfg(test)]
mod tests {
    use super::*;
    use async_trait::async_trait;
    use futures::executor::block_on;
    use std::{collections::HashMap, sync::{Arc, Barrier, Mutex, atomic::{AtomicU64, Ordering}}};

    #[derive(Default)]
    struct Memory(Mutex<HashMap<String, String>>);
    #[async_trait(?Send)]
    impl Store for Memory {
        async fn get(&self, k: &str) -> Result<Option<String>> { Ok(self.0.lock().unwrap().get(k).cloned()) }
        async fn put(&self, k: &str, v: String) -> Result<()> { self.0.lock().unwrap().insert(k.into(), v); Ok(()) }
        async fn put_if_absent(&self, k: &str, v: String) -> Result<bool> { self.swap(k, None, v).await }
        async fn swap(&self, k: &str, was: Option<&str>, v: String) -> Result<bool> {
            let mut data = self.0.lock().unwrap();
            if data.get(k).map(String::as_str) != was { return Ok(false) }
            data.insert(k.into(), v); Ok(true)
        }
        async fn delete(&self, k: &str) -> Result<()> { self.0.lock().unwrap().remove(k); Ok(()) }
        async fn list(&self, _: &str) -> Result<Vec<(String, String)>> { unreachable!() }
    }
    struct Time(AtomicU64);
    impl Clock for Time { fn now_ms(&self) -> u64 { self.0.load(Ordering::SeqCst) } }

    #[test]
    fn concurrent_plans_share_one_slot_before_expensive_reads() {
        let store = Arc::new(Memory::default());
        let clock = Arc::new(Time(AtomicU64::new(10_000)));
        for tick in 0..5 {
            clock.0.store(10_000 + tick * 200, Ordering::SeqCst);
            let barrier = Arc::new(Barrier::new(20));
            let allowed = std::thread::scope(|scope| {
                let handles: Vec<_> = (0..20).map(|_| {
                    let (s, c, b) = (store.clone(), clock.clone(), barrier.clone());
                    scope.spawn(move || { b.wait(); block_on(claim(&*s, &*c, 200)).unwrap() })
                }).collect();
                handles.into_iter().map(|h| h.join().unwrap()).filter(|allowed| *allowed).count()
            });
            assert_eq!(allowed, 1);
        }
    }

    #[test]
    fn invalid_and_damaged_planning_state_fails_closed() {
        let store = Memory::default(); let clock = Time(AtomicU64::new(10_000));
        for invalid in [0, 199, 5001] { assert!(block_on(claim(&store, &clock, invalid)).is_err()) }
        block_on(store.put(KEY, "broken".into())).unwrap();
        assert!(block_on(claim(&store, &clock, 200)).is_err());
        assert_eq!(block_on(store.get(KEY)).unwrap().as_deref(), Some("broken"));
    }

    #[test]
    fn only_explicit_transient_state_errors_are_retried() {
        for kind in ["ThrottlingException", "ProvisionedThroughputExceededException", "RequestLimitExceeded"] {
            assert!(transient_state_error(&format!("{kind}: service temporarily busy")));
        }
        for other in ["AccessDeniedException: no", "InternalServerError: uncertain", "damaged ledger", "ThrottlingExceptional: other"] {
            assert!(!transient_state_error(other));
        }
    }
}
