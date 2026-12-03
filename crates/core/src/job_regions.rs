//! Opt-in AWS placement for named jobs on an explicitly scoped pilot branch.
//! Rules only narrow existing regions; an invalid setting never broadens placement.
use serde::Deserialize;
use crate::plane::Job;

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Rule {
    pub repo: String,
    pub repo_id: u64,
    pub workflow: String,
    pub branch_prefix: String,
    pub jobs: Vec<String>,
    pub regions: Vec<String>,
}

pub type Rules = Result<Vec<Rule>, String>;

fn text(value: &str, max: usize) -> bool {
    !value.is_empty() && value.len() <= max && value.trim() == value && !value.chars().any(char::is_control)
}

pub fn parse(value: &str) -> Rules {
    let rules: Vec<Rule> = serde_json::from_str(value).map_err(|_| "invalid AWS_JOB_REGION_RULES JSON".to_string())?;
    if !(1..=16).contains(&rules.len()) { return Err("AWS_JOB_REGION_RULES needs one to sixteen explicit rules".into()) }
    for rule in &rules {
        let repo: Vec<&str> = rule.repo.split('/').collect();
        if repo.len() != 2 || repo.iter().any(|s| s.is_empty() || !s.bytes().all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b)))
            || rule.repo_id == 0 || !text(&rule.workflow, 256) || !text(&rule.branch_prefix, 128)
            || !(1..=16).contains(&rule.jobs.len()) || rule.jobs.iter().any(|s| !text(s, 256))
            || rule.jobs.iter().enumerate().any(|(i, s)| rule.jobs[..i].contains(s))
            || rule.regions.is_empty() || rule.regions.len() > crate::page::REGIONS.len()
            || rule.regions.iter().any(|r| !crate::page::REGIONS.contains(&r.as_str()))
            || rule.regions.iter().enumerate().any(|(i, r)| rule.regions[..i].contains(r)) {
            return Err("invalid AWS_JOB_REGION_RULES scope, job list or region list".into())
        }
    }
    Ok(rules)
}

impl Rule {
    fn matches(&self, job: &Job) -> bool {
        job.provider.is_empty() && job.repo == self.repo && job.repo_id == Some(self.repo_id)
            && job.workflow == self.workflow && self.jobs.contains(&job.name)
            && job.branch.as_deref().is_some_and(|b| b.starts_with(&self.branch_prefix)
                && job.default_branch.as_deref() != Some(b))
    }
}

pub fn apply(setting: &Option<Rules>, job: &Job, allowed: Vec<String>) -> Result<Vec<String>, String> {
    let Some(rules) = setting else { return Ok(allowed) };
    let rules = rules.as_ref().map_err(Clone::clone)?;
    let mut matching = rules.iter().filter(|r| r.matches(job));
    let Some(rule) = matching.next() else { return Ok(allowed) };
    if matching.next().is_some() { return Err("multiple AWS_JOB_REGION_RULES match this job".into()) }
    if rule.regions.iter().any(|r| !allowed.contains(r)) {
        return Err("AWS_JOB_REGION_RULES names a region outside this job's enabled AWS pool".into())
    }
    Ok(rule.regions.clone())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn value() -> serde_json::Value { serde_json::json!([{"repo":"acme/app", "repo_id":77,
        "workflow":"Run E2E Tests", "branch_prefix":"pilot/branch",
        "jobs":["build-backend", "build-dashboard"], "regions":["us-east-2", "us-east-1"]}]) }
    fn job() -> Job { Job { repo:"acme/app".into(), repo_id:Some(77), workflow:"Run E2E Tests".into(),
        name:"build-backend".into(), branch:Some("pilot/branch-107".into()),
        default_branch:Some("main".into()), ..Default::default() } }
    fn all() -> Vec<String> { ["us-east-2", "us-east-1", "us-west-2"].map(String::from).to_vec() }

    #[test]
    fn identity_fields_and_default_branch_are_all_required() {
        let setting = Some(parse(&value().to_string()));
        assert_eq!(apply(&setting, &job(), all()).unwrap(), ["us-east-2", "us-east-1"]);
        let base = job();
        for candidate in [Job {repo:"acme/other".into(), ..base.clone()}, Job {repo_id:Some(88), ..base.clone()},
            Job {repo_id:None, ..base.clone()}, Job {workflow:"CI".into(), ..base.clone()},
            Job {name:"e2e-tests (1, 16)".into(), ..base.clone()}, Job {branch:None, ..base.clone()},
            Job {branch:Some("feature".into()), ..base.clone()}, Job {default_branch:base.branch.clone(), ..base.clone()},
            Job {provider:"gitlab".into(), ..base.clone()}, Job {provider:"local".into(), ..base.clone()}] {
            assert_eq!(apply(&setting, &candidate, all()).unwrap(), all());
        }
        assert_eq!(apply(&None, &base, all()).unwrap(), all());
    }

    #[test]
    fn malformed_and_unbounded_rules_fail_closed() {
        for raw in ["broken", "null", "{}", "[]"] { assert!(parse(raw).is_err(), "{raw}"); }
        for (key, bad) in [("repo", serde_json::json!("acme/app/other")), ("repo", serde_json::json!("/app")),
            ("repo", serde_json::json!("acme/app?")), ("repo_id", serde_json::json!(0)),
            ("workflow", serde_json::json!("")), ("workflow", serde_json::json!("name\n")),
            ("branch_prefix", serde_json::json!("")), ("branch_prefix", serde_json::json!(" main")),
            ("jobs", serde_json::json!([])), ("jobs", serde_json::json!([""])),
            ("jobs", serde_json::json!(["build", "build"])), ("regions", serde_json::json!([])),
            ("regions", serde_json::json!(["unknown"])), ("regions", serde_json::json!(["us-east-1", "us-east-1"]))] {
            let mut v = value(); v[0][key] = bad; assert!(parse(&v.to_string()).is_err(), "{key}: {v}");
        }
        let mut v = value(); v[0]["unexpected"] = true.into(); assert!(parse(&v.to_string()).is_err());
        let mut v = value(); v[0]["workflow"] = "x".repeat(257).into(); assert!(parse(&v.to_string()).is_err());
        let mut v = value(); v[0]["branch_prefix"] = "x".repeat(129).into(); assert!(parse(&v.to_string()).is_err());
        let mut v = value(); v[0]["jobs"] = serde_json::json!((0..17).map(|i| format!("job{i}")).collect::<Vec<_>>()); assert!(parse(&v.to_string()).is_err());
        assert!(parse(&serde_json::json!(vec![value()[0].clone();17]).to_string()).is_err());
        assert!(apply(&Some(parse("broken")), &job(), all()).is_err());
    }

    #[test]
    fn disabled_regions_and_ambiguous_matches_never_broaden() {
        let setting = Some(parse(&value().to_string()));
        assert!(apply(&setting, &job(), vec!["us-east-2".into()]).is_err());
        assert!(apply(&setting, &job(), vec![]).is_err());
        let mut v = value(); v.as_array_mut().unwrap().push(value()[0].clone());
        assert!(apply(&Some(parse(&v.to_string())), &job(), all()).is_err());
        assert_eq!(apply(&setting, &Job {name:"other".into(), ..job()}, vec!["us-west-2".into()]).unwrap(), ["us-west-2"]);
    }
}
