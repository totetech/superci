//! Optional regional preference for an exact repository and runner label.
//! Unlike a region restriction, this preserves every enabled fallback region.
use serde::{Deserialize, Serialize};
use crate::plane::Job;

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Rule {
    pub repo: String,
    pub repo_id: u64,
    pub label: String,
    pub preferred_region: String,
}

pub type Rules = Result<Vec<Rule>, String>;

pub fn parse(value: &str) -> Rules {
    let rules: Vec<Rule> = serde_json::from_str(value).map_err(|_| "invalid AWS_LABEL_REGION_PREFERENCES JSON".to_string())?;
    if !(1..=16).contains(&rules.len()) { return Err("AWS_LABEL_REGION_PREFERENCES needs one to sixteen explicit rules".into()) }
    for (i, r) in rules.iter().enumerate() {
        let repo: Vec<&str> = r.repo.split('/').collect();
        let valid_label = r.label.is_ascii() && r.label.len() <= 255 && r.label.contains('/')
            && !r.label.chars().any(|c| c.is_whitespace() || c.is_control())
            && crate::spec::valid_label(&r.label.split('/').next().unwrap_or_default().to_ascii_lowercase()).is_ok()
            && crate::spec::Spec::parse(&r.label, r.label.split('/').next().unwrap_or_default()).is_some_and(|s| s.is_ok());
        if repo.len() != 2 || repo.iter().any(|s| s.is_empty() || !s.bytes().all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b)))
            || r.repo_id == 0 || !valid_label || !crate::page::REGIONS.contains(&r.preferred_region.as_str())
            || rules[..i].iter().any(|other| other.repo.eq_ignore_ascii_case(&r.repo)
                && other.repo_id == r.repo_id && other.label.eq_ignore_ascii_case(&r.label)) {
            return Err("invalid or overlapping AWS_LABEL_REGION_PREFERENCES scope".into())
        }
    }
    Ok(rules)
}

/// The preferred region and all original fallbacks, or None for an unmatched job.
/// Caller applies this after hard pool/job restrictions, so a preference can never
/// re-enable a region excluded by another policy. Only native GitHub jobs match.
pub fn ordered(setting: &Option<Rules>, job: &Job, allowed: &[String]) -> Result<Option<Vec<String>>, String> {
    let Some(rules) = setting else { return Ok(None) };
    let rules = rules.as_ref().map_err(Clone::clone)?;
    if !job.provider.is_empty() { return Ok(None) }
    let Some(rule) = rules.iter().find(|r| r.repo.eq_ignore_ascii_case(&job.repo)
        && job.repo_id == Some(r.repo_id) && r.label.eq_ignore_ascii_case(&job.label)) else { return Ok(None) };
    if !allowed.contains(&rule.preferred_region) {
        return Err("preferred label region is outside this job's enabled/restricted AWS pool".into())
    }
    let mut ordered = vec![rule.preferred_region.clone()];
    ordered.extend(allowed.iter().filter(|r| **r != rule.preferred_region).cloned());
    Ok(Some(ordered))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn value() -> serde_json::Value { serde_json::json!([{"repo":"acme/app","repo_id":77,
        "label":"superci/cpu=8/ram=32/image=ubuntu24/family=m8a/spot=true","preferred_region":"us-west-2"}]) }
    fn job() -> Job { Job { repo:"acme/app".into(), repo_id:Some(77),
        label:value()[0]["label"].as_str().unwrap().into(), ..Default::default() } }
    fn all() -> Vec<String> { ["us-east-2","us-east-1","us-west-2","eu-central-1"].map(String::from).to_vec() }

    #[test]
    fn preference_preserves_every_fallback_and_does_not_change_other_jobs() {
        let setting=Some(parse(&value().to_string()));
        assert_eq!(ordered(&setting,&job(),&all()).unwrap().unwrap(), ["us-west-2","us-east-2","us-east-1","eu-central-1"]);
        for candidate in [Job {repo:"other/app".into(),..job()}, Job {repo_id:Some(88),..job()},
            Job {repo_id:None,..job()}, Job {label:"superci/cpu=16".into(),..job()},
            Job {provider:"gitlab".into(),..job()}, Job {provider:"local".into(),..job()}] {
            assert!(ordered(&setting,&candidate,&all()).unwrap().is_none());
        }
        assert!(ordered(&None,&job(),&all()).unwrap().is_none());
    }

    #[test]
    fn main_and_pr_jobs_keep_the_same_exact_label_scope() {
        let setting=Some(parse(&value().to_string()));
        for branch in ["main","refs/pull/123/head"] {
            let j=Job {branch:Some(branch.into()),default_branch:Some("main".into()),..job()};
            assert_eq!(ordered(&setting,&j,&all()).unwrap().unwrap()[0],"us-west-2");
        }
        assert_eq!(job().label,value()[0]["label"].as_str().unwrap());
    }

    #[test]
    fn preferences_cannot_broaden_hard_restrictions() {
        let setting=Some(parse(&value().to_string()));
        assert!(ordered(&setting,&job(),&["us-east-2".into()]).is_err());
        assert!(ordered(&setting,&job(),&[]).is_err());
        assert_eq!(ordered(&setting,&job(),&["us-west-2".into()]).unwrap().unwrap(),["us-west-2"]);
    }

    #[test]
    fn malformed_unbounded_or_overlapping_rules_fail_closed() {
        for raw in ["bad","null","{}","[]"] { assert!(parse(raw).is_err()); }
        for (key,bad) in [("repo",serde_json::json!("/app")),("repo_id",serde_json::json!(0)),
            ("label",serde_json::json!("superci")),("label",serde_json::json!("superci/cpu=bogus")),
            ("label",serde_json::json!("superci/cpu=8\n")),("preferred_region",serde_json::json!("unknown"))] {
            let mut v=value();v[0][key]=bad;assert!(parse(&v.to_string()).is_err());
        }
        let mut v=value();v[0]["unexpected"]=true.into();assert!(parse(&v.to_string()).is_err());
        assert!(parse(&serde_json::json!([value()[0],value()[0]]).to_string()).is_err());
        assert!(parse(&serde_json::json!(vec![value()[0].clone();17]).to_string()).is_err());
        assert!(ordered(&Some(parse("bad")),&job(),&all()).is_err());
    }
}
