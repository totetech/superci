//! Pilot-wide CPU accounting. Reservations have no TTL: age never proves a VM has stopped.
use std::collections::{BTreeMap, BTreeSet};
use async_trait::async_trait;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use crate::{aws, io::{Http, Result, Store}, launch_admission::{Admission, Shared}};

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Entry { region: String, job: String, cpu: u32, instance: Option<String>, created_ms: u64 }

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Ledger { version: u32, entries: BTreeMap<String, Entry> }
impl Default for Ledger { fn default() -> Self { Self { version: 1, entries: BTreeMap::new() } } }

pub struct Ticket { pub token: String, entry: Entry }

fn key(account: &str) -> String { format!("capacity:{account}") }
fn decode(value: Option<&str>) -> Result<Ledger> {
    let ledger: Ledger = match value { Some(v) => serde_json::from_str(v).map_err(|_| "damaged pilot CPU ledger")?, None => Ledger::default() };
    if ledger.version != 1 || ledger.entries.len() > 1024 || ledger.entries.iter().any(|(token, e)|
        token.is_empty() || token.len() > 64 || e.job.is_empty() || e.job.len() > 64 || e.region.is_empty()
        || e.region.len() > 32 || e.cpu == 0 || e.cpu > 2048) { return Err("invalid pilot CPU ledger".into()) }
    Ok(ledger)
}

/// Known standard EC2 size bounds. Small T-family machines have TWO vCPUs, not one.
/// Unknown/metal shapes are refused rather than charged as zero. CPU options can reduce this bound.
fn cpu_bound(kind: &str) -> Option<u32> {
    match kind.rsplit('.').next()? {
        "nano" | "micro" | "small" | "medium" | "large" => Some(2),
        "xlarge" => Some(4),
        size => size.strip_suffix("xlarge")?.parse::<u32>().ok()?.checked_mul(4).filter(|n| *n > 0 && *n <= 2048),
    }
}

fn weight(action: &str, params: &Value) -> Result<u32> {
    let kinds: Vec<&str> = if action == "RunInstances" {
        if params["MinCount"] != 1 || params["MaxCount"] != 1 { return Err("CPU guard requires exactly one instance".into()) }
        vec![params["InstanceType"].as_str().ok_or("missing instance type")?]
    } else {
        if params["Type"] != "instant" || params["TargetCapacitySpecification"]["TotalTargetCapacity"] != 1 {
            return Err("CPU guard requires an instant one-instance fleet".into())
        }
        params["LaunchTemplateConfigs"].as_array().into_iter().flatten()
            .flat_map(|c| c["Overrides"].as_array().into_iter().flatten())
            .map(|o| {
                if o.get("WeightedCapacity").is_some() { return Err("weighted fleet capacity is not supported by the CPU guard") }
                o["InstanceType"].as_str().ok_or("missing fleet instance type")
            }).collect::<std::result::Result<_, _>>()?
    };
    kinds.into_iter().map(|kind| cpu_bound(kind).ok_or_else(|| format!("unknown physical CPU size: {kind}")))
        .collect::<Result<Vec<_>>>()?.into_iter().max().ok_or_else(|| "empty CPU candidate set".into())
}

pub struct Weighted<'a> {
    pub pacing: Shared<'a>, pub http: &'a dyn Http, pub creds: &'a aws::Credentials,
    pub plane: &'a str, pub limit: u32,
}

impl Weighted<'_> {
    async fn reserve_once(&self, ticket: &Ticket) -> Result<bool> {
        if self.limit == 0 { return Err("pilot global CPU limit is invalid or zero".into()) }
        if ticket.entry.job.is_empty() || ticket.entry.job.len() > 64 || ticket.entry.region.is_empty()
            || ticket.entry.region.len() > 32 || ticket.entry.cpu == 0 || ticket.entry.cpu > 2048 {
            return Err("invalid CPU reservation owner or size".into())
        }
        for _ in 0..8 {
            let key = key(self.pacing.account);
            let was = self.pacing.store.get(&key).await?;
            let mut ledger = decode(was.as_deref())?;
            let used: u64 = ledger.entries.values().map(|e| u64::from(e.cpu)).sum();
            if ledger.entries.values().any(|e| e.job == ticket.entry.job)
                || used + u64::from(ticket.entry.cpu) > u64::from(self.limit) || ledger.entries.len() >= 1024 { return Ok(false) }
            ledger.entries.insert(ticket.token.clone(), ticket.entry.clone());
            match self.pacing.store.swap(&key, was.as_deref(), serde_json::to_string(&ledger).map_err(|e| e.to_string())?).await {
                Ok(true) => return Ok(true),
                Ok(false) => {},
                Err(error) => {
                    // A committed conditional write can lose its response. Only our exact durable token proves ownership.
                    let read = self.pacing.store.get(&key).await?;
                    if decode(read.as_deref())?.entries.get(&ticket.token) == Some(&ticket.entry) { return Ok(true) }
                    return Err(error)
                }
            }
        }
        Err("pilot CPU ledger is busy".into())
    }

    async fn change(&self, token: &str, expected: &Entry, instance: Option<&str>) -> Result<()> {
        for _ in 0..8 {
            let key = key(self.pacing.account);
            let was = self.pacing.store.get(&key).await?;
            let mut ledger = decode(was.as_deref())?;
            if ledger.entries.get(token) != Some(expected) { return Ok(()) }
            match instance {
                Some(id) => { ledger.entries.get_mut(token).unwrap().instance = Some(id.into()); }
                None => { ledger.entries.remove(token); }
            }
            if self.pacing.store.swap(&key, was.as_deref(), serde_json::to_string(&ledger).map_err(|e| e.to_string())?).await? { return Ok(()) }
        }
        Err("pilot CPU release changed concurrently".into())
    }

    /// Batch reads by region. Missing, inaccessible, pending, running, stopped and shutting-down VMs stay charged.
    /// Unbound ambiguous requests are found by their unique EC2 client token; absence does not release a hold.
    pub async fn reconcile(&self) -> Result<()> {
        let was = self.pacing.store.get(&key(self.pacing.account)).await?;
        let ledger = decode(was.as_deref())?;
        let regions: BTreeSet<_> = ledger.entries.values().map(|e| e.region.clone()).collect();
        let mut errors = Vec::new();
        for region in regions {
            if let Err(error) = self.reconcile_region(&region, &ledger).await { errors.push(format!("{region}: {error}")); }
        }
        if errors.is_empty() { Ok(()) } else { Err(errors.join("; ")) }
    }

    async fn reconcile_region(&self, region: &str, ledger: &Ledger) -> Result<()> {
            for bound in [true, false] {
                let selected: Vec<_> = ledger.entries.iter().filter(|(_, e)| e.region == region && e.instance.is_some() == bound).collect();
                for chunk in selected.chunks(100) {
                    let mut params = json!({ "Filter": [{"Name":"tag:superci-plane", "Value":[self.plane]}] });
                    if bound { params["InstanceId"] = json!(chunk.iter().map(|(_, e)| e.instance.as_deref().unwrap()).collect::<Vec<_>>()); }
                    else { params["Filter"].as_array_mut().unwrap().push(json!({"Name":"client-token", "Value":chunk.iter().map(|(t, _)| t.as_str()).collect::<Vec<_>>()})); }
                    let xml = aws::ec2(self.http, &region, self.creds, "DescribeInstances", params, self.pacing.clock.now_ms()).await?;
                    let machines = described(&xml);
                    for (token, entry) in chunk {
                        let found: Vec<_> = machines.iter().filter(|m| m.plane == self.plane && m.job == entry.job
                            && match entry.instance.as_ref() { Some(id) => *id == m.id, None => m.token == **token }).collect();
                        if found.len() != 1 { continue }
                        let m = found[0];
                        if m.state == "terminated" { self.change(token, entry, None).await?; }
                        else if entry.instance.is_none() { self.change(token, entry, Some(&m.id)).await?; }
                    }
                }
            }
        Ok(())
    }
}

fn definite_refusal(error: &str) -> bool {
    matches!(error.split(':').next().unwrap_or_default(), "RequestLimitExceeded" | "InsufficientInstanceCapacity"
        | "Unsupported" | "UnsupportedOperation" | "SpotMaxPriceTooLow" | "InvalidParameterValue"
        | "InvalidParameterCombination" | "InvalidAMIID.NotFound" | "InvalidSubnetID.NotFound" | "InvalidGroup.NotFound"
        | "UnauthorizedOperation" | "AuthFailure" | "AccessDenied" | "InvalidClientTokenId" | "ExpiredToken"
        | "SignatureDoesNotMatch" | "MaxSpotInstanceCountExceeded" | "VcpuLimitExceeded" | "UnfulfillableCapacity")
}

#[async_trait(?Send)]
impl Admission for Weighted<'_> {
    async fn claim(&self, region: &str, api: &str) -> Result<bool> { self.pacing.claim(region, api).await }
    async fn refused(&self, region: &str, api: &str, error: &str) -> Result<()> { self.pacing.refused(region, api, error).await }
    async fn reserve(&self, region: &str, api: &str, params: &Value, tags: &[(String, String)]) -> Result<Option<Ticket>> {
        if !matches!(api, "RunInstances" | "CreateFleet") { return Ok(None) }
        let job = tags.iter().find(|(k, _)| k == "superci-job").map(|(_, v)| v.clone()).ok_or("CPU guard requires a job owner")?;
        let ticket = Ticket { token: crate::crypto::random_token(24), entry: Entry { region: region.into(), job,
            cpu: weight(api, params)?, instance: None, created_ms: self.pacing.clock.now_ms() } };
        if self.reserve_once(&ticket).await? { return Ok(Some(ticket)) }
        self.reconcile().await?;
        if self.reserve_once(&ticket).await? { return Ok(Some(ticket)) }
        Err(format!("pilot global CPU capacity is held (limit {})", self.limit))
    }
    async fn unsent(&self, ticket: &Ticket) -> Result<()> { self.change(&ticket.token, &ticket.entry, None).await }
    async fn finished(&self, ticket: &Ticket, api: &str, result: &Result<String>) -> Result<()> {
        match result {
            Err(e) if definite_refusal(e) => self.change(&ticket.token, &ticket.entry, None).await,
            Ok(xml) => {
                let id = if api == "RunInstances" { aws::xml_tag(xml, "instanceId") }
                    else { aws::xml_tag(xml, "fleetInstanceSet").and_then(|s| aws::xml_tag(s, "instanceIds")).and_then(|s| aws::xml_tag(s, "item")) };
                if let Some(id) = id.map(str::trim).filter(|id| aws::aws_id(id, "i-")) {
                    // The hold is already durable. A failed bind must not hide a successfully allocated VM from its job.
                    let _ = self.change(&ticket.token, &ticket.entry, Some(id)).await;
                    return Ok(())
                }
                let errors: Vec<_> = xml.split("<errorCode>").skip(1).map(|s| s.split('<').next().unwrap_or_default()).collect();
                let empty_fleet = aws::xml_tag(xml, "fleetInstanceSet").is_some_and(|s| s.trim().is_empty())
                    || xml.contains("<fleetInstanceSet/>") || xml.contains("<fleetInstanceSet />");
                if api == "CreateFleet" && xml.trim_end().ends_with("</CreateFleetResponse>") && empty_fleet
                    && aws::xml_tag(xml, "fleetId").is_some() && !errors.is_empty()
                    && errors.iter().all(|e| definite_refusal(e) || *e == "InvalidFleetConfiguration") {
                    return self.change(&ticket.token, &ticket.entry, None).await
                }
                Err("AWS launch outcome is ambiguous; CPU reservation retained".into())
            }
            Err(_) => Err("AWS launch outcome is ambiguous; CPU reservation retained".into()),
        }
    }
}

struct Machine { id: String, token: String, state: String, plane: String, job: String }
/// Top-level XML item blocks, preserving nested tag/group item boundaries.
fn items(mut xml: &str) -> Vec<&str> {
    let mut out = Vec::new();
    while let Some((_, rest)) = xml.split_once("<item>") {
        let mut depth = 1; let mut cursor = 0;
        while depth > 0 {
            let open = rest[cursor..].find("<item>").map(|p| p + cursor);
            let Some(close) = rest[cursor..].find("</item>").map(|p| p + cursor) else { return out };
            if open.is_some_and(|p| p < close) { depth += 1; cursor = open.unwrap() + 6; }
            else { depth -= 1; if depth == 0 { out.push(&rest[..close]); xml = &rest[close + 7..]; } else { cursor = close + 7; } }
        }
    }
    out
}
fn described(xml: &str) -> Vec<Machine> {
    let mut out = Vec::new();
    for section in xml.split("<instancesSet>").skip(1).filter_map(|s| s.split_once("</instancesSet>").map(|(set, _)| set)) {
        for item in items(section) {
            let tag = |key: &str| aws::xml_tag(item, "tagSet").map(items).unwrap_or_default().into_iter()
                .find(|t| aws::xml_tag(t, "key") == Some(key)).and_then(|t| aws::xml_tag(t, "value")).unwrap_or_default().to_string();
            if let (Some(id), Some(state)) = (aws::xml_tag(item, "instanceId"), aws::xml_tag(item, "instanceState").and_then(|s| aws::xml_tag(s, "name"))) {
                if aws::aws_id(id, "i-") { out.push(Machine { id: id.into(), token: aws::xml_tag(item, "clientToken").unwrap_or_default().into(), state: state.into(), plane: tag("superci-plane"), job: tag("superci-job") }); }
            }
        }
    }
    out
}

pub async fn snapshot(store: &dyn Store, account: &str, limit: u32) -> Result<Value> {
    if limit == 0 { return Err("pilot global CPU limit is invalid or zero".into()) }
    let value = store.get(&key(account)).await?;
    let ledger = decode(value.as_deref())?;
    Ok(json!({ "limit_vcpus": limit, "reserved_vcpus": ledger.entries.values().map(|e| u64::from(e.cpu)).sum::<u64>(),
        "reservations": ledger.entries.len(), "unbound": ledger.entries.values().filter(|e| e.instance.is_none()).count() }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::io::{Clock, Request, Response};
    use std::sync::{Arc, Barrier, Mutex, atomic::{AtomicU64, AtomicBool, Ordering}};
    use futures::executor::block_on;

    #[derive(Default)]
    struct Memory { data: Mutex<BTreeMap<String, String>>, fail_write: AtomicBool, commit_lost: AtomicBool }
    #[async_trait(?Send)]
    impl Store for Memory {
        async fn get(&self, k: &str) -> Result<Option<String>> { Ok(self.data.lock().unwrap().get(k).cloned()) }
        async fn put(&self, k: &str, v: String) -> Result<()> { self.data.lock().unwrap().insert(k.into(), v); Ok(()) }
        async fn put_if_absent(&self, k: &str, v: String) -> Result<bool> { self.swap(k, None, v).await }
        async fn swap(&self, k: &str, was: Option<&str>, v: String) -> Result<bool> {
            if self.fail_write.swap(false, Ordering::SeqCst) { return Err("write response lost".into()) }
            let mut all = self.data.lock().unwrap();
            if all.get(k).map(String::as_str) != was { return Ok(false) }
            all.insert(k.into(), v);
            if k.starts_with("capacity:") && self.commit_lost.swap(false, Ordering::SeqCst) { return Err("committed write response lost".into()) }
            Ok(true)
        }
        async fn delete(&self, k: &str) -> Result<()> { self.data.lock().unwrap().remove(k); Ok(()) }
        async fn list(&self, prefix: &str) -> Result<Vec<(String, String)>> {
            Ok(self.data.lock().unwrap().iter().filter(|(k,_)| k.starts_with(prefix)).map(|(k,v)|(k.clone(),v.clone())).collect())
        }
    }
    struct Time(AtomicU64);
    impl Clock for Time { fn now_ms(&self) -> u64 { self.0.load(Ordering::SeqCst) } }
    #[derive(Default)]
    struct Cloud { reply: Mutex<String>, reads: AtomicU64 }
    #[async_trait(?Send)]
    impl Http for Cloud {
        async fn send(&self, r: Request) -> Result<Response> {
            assert!(String::from_utf8_lossy(&r.body).contains("Action=DescribeInstances"));
            self.reads.fetch_add(1, Ordering::SeqCst);
            Ok(Response::text(200, &self.reply.lock().unwrap()))
        }
    }
    fn credentials() -> aws::Credentials { aws::Credentials { access_key_id:"test".into(),secret_access_key:"test".into(),session_token:None,expires_at_ms:u64::MAX } }
    fn guard<'a>(s: &'a Memory, c: &'a Time, h: &'a Cloud, creds: &'a aws::Credentials, limit: u32) -> Weighted<'a> {
        Weighted { pacing: Shared {store:s,clock:c,account:"pilot",interval_ms:1000},http:h,creds,plane:"plane",limit }
    }
    fn request(cpu: u32) -> Value { json!({"MinCount":1,"MaxCount":1,"InstanceType":format!("m8a.{}xlarge",cpu/4)}) }
    fn tags(job: &str) -> Vec<(String,String)> { vec![("superci-job".into(),job.into())] }
    fn reserve(g: &Weighted<'_>, job: &str, cpu: u32) -> Ticket { block_on(g.reserve("us-east-2","RunInstances",&request(cpu),&tags(job))).unwrap().unwrap() }
    fn used(s: &Memory) -> u64 { block_on(snapshot(s,"pilot",2000)).unwrap()["reserved_vcpus"].as_u64().unwrap() }
    fn machine(ticket: &Ticket, state: &str, plane: &str) -> String {
        format!("<instancesSet><item><instanceId>i-00000000000000001</instanceId><clientToken>{}</clientToken><instanceState><name>{state}</name></instanceState><groupSet><item><groupId>sg-test</groupId></item></groupSet><tagSet><item><key>superci-plane</key><value>{plane}</value></item><item><key>superci-job</key><value>{}</value></item></tagSet></item></instancesSet>",ticket.token,ticket.entry.job)
    }

    #[test]
    fn simultaneous_regions_cannot_overbook_2000_physical_cpus() {
        let (s,c,h,creds)=(Arc::new(Memory::default()),Arc::new(Time(AtomicU64::new(1))),Arc::new(Cloud::default()),Arc::new(credentials()));
        let barrier=Arc::new(Barrier::new(20));
        let held: Vec<_>=std::thread::scope(|scope| {
            let handles: Vec<_>=(0..20).map(|i| {
                let (s,c,h,creds,b)=(s.clone(),c.clone(),h.clone(),creds.clone(),barrier.clone());
                scope.spawn(move || { let g=guard(&s,&c,&h,&creds,2000);b.wait();block_on(g.reserve(if i%2==0 {"us-east-2"} else {"eu-west-1"},"RunInstances",&request(128),&tags(&i.to_string()))).ok().flatten() })
            }).collect(); handles.into_iter().filter_map(|h|h.join().unwrap()).collect()
        });
        assert!(!held.is_empty()); assert!(used(&s)<=2000); assert_eq!(used(&s),held.len() as u64*128);
        let g=guard(&s,&c,&h,&creds,2000);
        let mut i=100;
        while used(&s)+128<=2000 { let _=reserve(&g,&i.to_string(),128);i+=1; }
        assert_eq!(used(&s),1920);
        let _=reserve(&g,"tail64",64);let _=reserve(&g,"tail16",16);assert_eq!(used(&s),2000);
        assert!(block_on(g.reserve("us-west-2","RunInstances",&request(4),&tags("over"))).is_err());
    }

    #[test]
    fn pending_and_ambiguous_requests_never_expire_or_allow_a_same_job_replacement() {
        let (s,c,h,creds)=(Memory::default(),Time(AtomicU64::new(1)),Cloud::default(),credentials());let g=guard(&s,&c,&h,&creds,8);
        let ticket=reserve(&g,"job",8);
        assert!(block_on(g.finished(&ticket,"RunInstances",&Err("connection dropped".into()))).is_err());
        c.0.store(30*86_400_000,Ordering::SeqCst);
        assert!(block_on(g.reserve("us-west-2","RunInstances",&request(8),&tags("job"))).is_err());
        assert_eq!(used(&s),8);assert!(h.reads.load(Ordering::SeqCst)>0);
    }

    #[test]
    fn termination_is_required_and_both_owner_tags_and_client_token_must_match() {
        let (s,c,h,creds)=(Memory::default(),Time(AtomicU64::new(1)),Cloud::default(),credentials());let g=guard(&s,&c,&h,&creds,8);
        let ticket=reserve(&g,"job",8);
        *h.reply.lock().unwrap()=machine(&ticket,"terminated","plane").replace(&ticket.token,"another-token");block_on(g.reconcile()).unwrap();assert_eq!(used(&s),8);
        for state in ["pending","running","stopping","stopped","shutting-down"] {
            *h.reply.lock().unwrap()=machine(&ticket,state,"plane");block_on(g.reconcile()).unwrap();assert_eq!(used(&s),8);
        }
        *h.reply.lock().unwrap()=machine(&ticket,"terminated","other-plane");block_on(g.reconcile()).unwrap();assert_eq!(used(&s),8);
        *h.reply.lock().unwrap()=machine(&ticket,"terminated","plane").replace("<value>job</value>","<value>other-job</value>");block_on(g.reconcile()).unwrap();assert_eq!(used(&s),8);
        *h.reply.lock().unwrap()=machine(&ticket,"terminated","plane");block_on(g.reconcile()).unwrap();assert_eq!(used(&s),0);
        let _=reserve(&g,"new-job",8);
    }

    #[test]
    fn positive_allocation_survives_a_failed_binding_write_and_is_recovered_by_token() {
        let (s,c,h,creds)=(Memory::default(),Time(AtomicU64::new(1)),Cloud::default(),credentials());let g=guard(&s,&c,&h,&creds,8);
        let ticket=reserve(&g,"job",8);s.fail_write.store(true,Ordering::SeqCst);
        block_on(g.finished(&ticket,"RunInstances",&Ok("<instanceId>i-00000000000000001</instanceId>".into()))).unwrap();
        assert_eq!(used(&s),8);
        *h.reply.lock().unwrap()=machine(&ticket,"running","plane");block_on(g.reconcile()).unwrap();
        assert_eq!(block_on(snapshot(&s,"pilot",8)).unwrap()["unbound"],0);
        *h.reply.lock().unwrap()=machine(&ticket,"terminated","plane");block_on(g.reconcile()).unwrap();assert_eq!(used(&s),0);
    }

    #[test]
    fn explicit_refusals_and_requests_proven_unsent_release_only_their_own_hold() {
        let (s,c,h,creds)=(Memory::default(),Time(AtomicU64::new(1)),Cloud::default(),credentials());let g=guard(&s,&c,&h,&creds,16);
        let a=reserve(&g,"a",8);let b=reserve(&g,"b",8);
        block_on(g.finished(&a,"RunInstances",&Err("InsufficientInstanceCapacity: no pool".into()))).unwrap();assert_eq!(used(&s),8);
        block_on(g.unsent(&b)).unwrap();assert_eq!(used(&s),0);
    }

    #[test]
    fn unknown_machine_sizes_corrupt_state_and_invalid_caps_fail_closed() {
        assert_eq!(cpu_bound("t3a.small"),Some(2));assert_eq!(cpu_bound("m8a.2xlarge"),Some(8));assert_eq!(cpu_bound("m8a.metal"),None);
        let (s,c,h,creds)=(Memory::default(),Time(AtomicU64::new(1)),Cloud::default(),credentials());
        let g=guard(&s,&c,&h,&creds,0);assert!(block_on(g.reserve("us-east-2","RunInstances",&request(8),&tags("a"))).is_err());
        block_on(s.put(&key("pilot"),"broken".into())).unwrap();
        let g=guard(&s,&c,&h,&creds,2000);assert!(block_on(g.reserve("us-east-2","RunInstances",&request(8),&tags("a"))).is_err());
        assert_eq!(h.reads.load(Ordering::SeqCst),0);
    }

    #[test]
    fn fleet_reserves_the_largest_physical_candidate_not_the_requested_job_size() {
        let (s,c,h,creds)=(Memory::default(),Time(AtomicU64::new(1)),Cloud::default(),credentials());let g=guard(&s,&c,&h,&creds,16);
        let fleet=json!({"Type":"instant","TargetCapacitySpecification":{"TotalTargetCapacity":1},"LaunchTemplateConfigs":[{"Overrides":[{"InstanceType":"m8a.2xlarge"},{"InstanceType":"c8a.4xlarge"}]}]});
        let t=block_on(g.reserve("us-east-2","CreateFleet",&fleet,&tags("a"))).unwrap().unwrap();assert_eq!(used(&s),16);
        let no="<CreateFleetResponse><fleetId>fleet-a</fleetId><fleetInstanceSet/><errorSet><item><errorCode>InsufficientInstanceCapacity</errorCode></item></errorSet></CreateFleetResponse>";
        block_on(g.finished(&t,"CreateFleet",&Ok(no.into()))).unwrap();assert_eq!(used(&s),0);
        let mut bad=fleet;bad["TargetCapacitySpecification"]["TotalTargetCapacity"]=2.into();
        assert!(block_on(g.reserve("us-east-2","CreateFleet",&bad,&tags("b"))).is_err());
    }

    struct Allocator { machine: Mutex<Option<(String,String,String,String)>>, calls: AtomicU64, lose_response: AtomicBool }
    #[async_trait(?Send)]
    impl Http for Allocator {
        async fn send(&self, r: Request) -> Result<Response> {
            let form: BTreeMap<String,String>=url::form_urlencoded::parse(&r.body).map(|(k,v)|(k.into_owned(),v.into_owned())).collect();
            match form.get("Action").map(String::as_str) {
                Some("RunInstances") => {
                    assert_eq!(form.get("MinCount").map(String::as_str),Some("1"));
                    assert_eq!(form.get("MaxCount").map(String::as_str),Some("1"));
                    let token=form.get("ClientToken").expect("CPU guard must supply a unique idempotency token").clone();
                    let job=form.get("TagSpecification.1.Tag.1.Value").unwrap().clone();
                    let n=self.calls.fetch_add(1,Ordering::SeqCst)+1;let id=format!("i-{n:017x}");
                    *self.machine.lock().unwrap()=Some((id.clone(),token,job,"running".into()));
                    if self.lose_response.swap(false,Ordering::SeqCst) { return Err("response dropped after AWS allocated".into()) }
                    Ok(Response::text(200,&format!("<instanceId>{id}</instanceId><availabilityZone>us-east-2a</availabilityZone>")))
                }
                Some("DescribeInstances") => {
                    let value=self.machine.lock().unwrap().clone();
                    let xml=if let Some((id,token,job,state))=value {
                        machine(&Ticket{token,entry:Entry{region:"us-east-2".into(),job,cpu:8,instance:None,created_ms:1}},&state,"plane").replace("i-00000000000000001",&id)
                    }else{String::new()};
                    Ok(Response::text(200,&xml))
                }
                _ => panic!("unexpected AWS call: {:?}",form.get("Action")),
            }
        }
    }
    fn launch(g: &Weighted<'_>, c: &Time, h: &dyn Http, creds: &aws::Credentials, job: &str, told: &mut aws::Told) -> Result<aws::Started> {
        let types=vec!["m8a.2xlarge".into()];let tags=tags(job);
        block_on(aws::run_instance(h,creds,&aws::Launch{region:"us-east-2",network:None,image:"ami-test",types:&types,
            user_data:"test",disk_gb:60,disk_mibs:125,disk_iops:3000,tags:&tags,spot:false,os:"linux",
            clock:Some(c),skip:&[],avoid:&[],timer:None,jitter_ms:0,fleet:false,admission:Some(g),deadline_ms:None,
            quoted_spot:None,store_disk:None},c.now_ms(),told))
    }

    #[test]
    fn actual_launch_api_is_not_called_when_cpu_is_held_and_ambiguous_replacements_wait_for_termination() {
        let (s,c,creds)=(Memory::default(),Time(AtomicU64::new(10_000)),credentials());
        let h=Allocator{machine:Mutex::new(None),calls:AtomicU64::new(0),lose_response:AtomicBool::new(true)};
        let g=Weighted{pacing:Shared{store:&s,clock:&c,account:"pilot",interval_ms:1000},http:&h,creds:&creds,plane:"plane",limit:8};
        let mut told=aws::Told::default();assert!(launch(&g,&c,&h,&creds,"job",&mut told).is_err());
        assert!(told.deferred);assert_eq!(told.requests,1);assert_eq!(used(&s),8);
        c.0.fetch_add(2000,Ordering::SeqCst);
        let mut next=aws::Told::default();assert!(launch(&g,&c,&h,&creds,"job",&mut next).is_err());
        assert!(next.deferred);assert_eq!(next.requests,0);assert_eq!(h.calls.load(Ordering::SeqCst),1);
        h.machine.lock().unwrap().as_mut().unwrap().3="terminated".into();
        c.0.fetch_add(2000,Ordering::SeqCst);
        let got=launch(&g,&c,&h,&creds,"job",&mut aws::Told::default()).unwrap();
        assert_eq!(got.id,"i-00000000000000002");assert_eq!(used(&s),8);assert_eq!(h.calls.load(Ordering::SeqCst),2);
    }

    #[test]
    fn global_cap_setting_is_independent_of_pacing_and_damaged_values_do_not_disable_it() {
        let mut config=crate::plane::Config::new("plane".into());
        config.read_settings(&[("AWS_GLOBAL_VCPU_LIMIT".into(),"2000".into())]);
        assert_eq!(config.aws_global_vcpu_limit,Some(2000));assert_eq!(config.aws_launch_interval_ms,None);
        config.read_settings(&[("AWS_GLOBAL_VCPU_LIMIT".into(),"oops".into())]);assert_eq!(config.aws_global_vcpu_limit,Some(0));
    }

    #[test]
    fn committed_reservation_with_a_lost_reply_is_read_back_before_any_launch() {
        let (s,c,h,creds)=(Memory::default(),Time(AtomicU64::new(1)),Cloud::default(),credentials());let g=guard(&s,&c,&h,&creds,8);
        s.commit_lost.store(true,Ordering::SeqCst);
        let t=reserve(&g,"job",8);assert_eq!(used(&s),8);
        assert_eq!(decode(block_on(s.get(&key("pilot"))).unwrap().as_deref()).unwrap().entries.get(&t.token),Some(&t.entry));
        assert_eq!(h.reads.load(Ordering::SeqCst),0);
    }

    #[test]
    fn partial_fleet_responses_never_release_an_uncertain_allocation() {
        let (s,c,h,creds)=(Memory::default(),Time(AtomicU64::new(1)),Cloud::default(),credentials());let g=guard(&s,&c,&h,&creds,8);
        let t=reserve(&g,"job",8);
        let partial="<fleetId>fleet-a</fleetId><errorSet><item><errorCode>InsufficientInstanceCapacity</errorCode></item></errorSet>";
        assert!(block_on(g.finished(&t,"CreateFleet",&Ok(partial.into()))).is_err());assert_eq!(used(&s),8);
    }

    #[test]
    fn an_unreachable_region_does_not_prevent_reconciliation_of_healthy_regions() {
        struct PartialCloud(String);
        #[async_trait(?Send)]
        impl Http for PartialCloud {
            async fn send(&self,r:Request)->Result<Response>{
                if r.url.contains("eu-west-1") {Err("regional API unavailable".into())} else {Ok(Response::text(200,&self.0))}
            }
        }
        let (s,c,h,creds)=(Memory::default(),Time(AtomicU64::new(1)),Cloud::default(),credentials());
        let initial=guard(&s,&c,&h,&creds,16);let a=reserve(&initial,"a",8);
        let _b=block_on(initial.reserve("eu-west-1","RunInstances",&request(8),&tags("b"))).unwrap().unwrap();
        let cloud=PartialCloud(machine(&a,"terminated","plane"));
        let g=Weighted{pacing:Shared{store:&s,clock:&c,account:"pilot",interval_ms:1000},http:&cloud,creds:&creds,plane:"plane",limit:16};
        assert!(block_on(g.reconcile()).is_err());assert_eq!(used(&s),8);
    }

    #[test]
    fn confirmed_fleet_machine_identity_does_not_require_the_instance_to_echo_the_fleet_request_token() {
        let (s,c,h,creds)=(Memory::default(),Time(AtomicU64::new(1)),Cloud::default(),credentials());let g=guard(&s,&c,&h,&creds,8);
        let t=reserve(&g,"job",8);
        let xml="<fleetInstanceSet><item><instanceIds><item>i-00000000000000001</item></instanceIds></item></fleetInstanceSet>";
        block_on(g.finished(&t,"CreateFleet",&Ok(xml.into()))).unwrap();assert_eq!(used(&s),8);
        *h.reply.lock().unwrap()=machine(&t,"terminated","plane").replace(&format!("<clientToken>{}</clientToken>",t.token),"<clientToken/>");
        block_on(g.reconcile()).unwrap();assert_eq!(used(&s),0);
    }
}
