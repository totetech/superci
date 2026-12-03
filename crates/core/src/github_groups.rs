//! Repository-bound organization runner groups. Additional labels become active
//! only when their complete, validated server-side registration rule is present.
use serde::Deserialize;
use crate::io::Result;

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Rule {
    pub repository: String,
    pub repository_id: u64,
    pub label: String,
    pub group_id: u64,
    #[serde(default)]
    pub require_pinned_image: bool,
}

pub type Rules = Result<Vec<Rule>>;

pub fn parse(raw: &str) -> Rules {
    let mut rules: Vec<Rule> = serde_json::from_str(raw).map_err(|_| "invalid GITHUB_RUNNER_GROUPS JSON".to_string())?;
    if rules.is_empty() || rules.len() > 64 { return Err("GITHUB_RUNNER_GROUPS needs one to 64 explicit rules".into()) }
    for rule in &mut rules {
        rule.repository.make_ascii_lowercase();
        rule.label.make_ascii_lowercase();
        let parts: Vec<_> = rule.repository.split('/').collect();
        if parts.len() != 2 || parts.iter().any(|p| p.is_empty() || p.len() > 100 || !p.bytes().all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b)))
            || rule.repository_id == 0 || rule.group_id == 0 || rule.group_id > i64::MAX as u64
            || crate::spec::valid_label(&rule.label).is_err() {
            return Err("invalid repository, identity, label or runner group".into())
        }
    }
    for (index, rule) in rules.iter().enumerate() {
        if rules[..index].iter().any(|r| r.label == rule.label || r.repository == rule.repository || r.repository_id == rule.repository_id) {
            return Err("duplicate repository or label in GITHUB_RUNNER_GROUPS".into())
        }
    }
    Ok(rules)
}

pub fn labels(setting: &Option<Rules>) -> impl Iterator<Item = &str> {
    setting.as_ref().and_then(|r| r.as_ref().ok()).into_iter().flatten().map(|r| r.label.as_str())
}

/// Legacy labels keep their old group when no rule applies. A configured label
/// can never be used by another repository, nor fall back after an identity error.
pub fn select(setting: &Option<Rules>, repository: &str, repository_id: Option<u64>, label: &str, legacy: &[String]) -> Result<u64> {
    let base = label.split('/').next().unwrap_or_default().to_ascii_lowercase();
    if let Some(rule) = setting.as_ref().and_then(|s| s.as_ref().ok()).and_then(|r| r.iter().find(|r| r.label == base)) {
        if !rule.repository.eq_ignore_ascii_case(repository) || repository_id != Some(rule.repository_id) {
            return Err("runner-group label does not authorize this repository identity".into())
        }
        return Ok(rule.group_id)
    }
    if legacy.iter().any(|l| l == &base) { return Ok(1) }
    Err("no validated repository runner-group rule for this label".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    const GOOD: &str = r#"[{"repository":"acme/pos","repository_id":77,"label":"supercipos","group_id":8}]"#;
    fn rules() -> Option<Rules> { Some(parse(GOOD)) }
    #[test] fn exact_identity_and_new_label_are_required() {
        let old = ["superci".into()];
        assert_eq!(select(&rules(), "acme/pos", Some(77), "supercipos/cpu=4", &old).unwrap(), 8);
        for (repo, id) in [("acme/backend",Some(77)),("acme/pos",Some(78)),("acme/pos",None)] {
            assert!(select(&rules(),repo,id,"supercipos/cpu=4",&old).is_err());
        }
        assert_eq!(select(&rules(),"acme/backend",Some(99),"superci/cpu=4",&old).unwrap(),1);
    }
    #[test] fn absent_or_invalid_rule_never_activates_the_new_label() {
        for setting in [None,Some(parse("broken")),Some(parse("[]"))] {
            assert!(labels(&setting).next().is_none());
            assert!(select(&setting,"acme/pos",Some(77),"supercipos/cpu=4",&["superci".into()]).is_err());
            assert_eq!(select(&setting,"acme/backend",Some(99),"superci/cpu=4",&["superci".into()]).unwrap(),1);
        }
    }
    #[test] fn malformed_and_ambiguous_rules_are_refused() {
        for raw in [GOOD.replace(":77",":0"),GOOD.replace(":8",":0"),GOOD.replace("supercipos","supercipos/cpu=4"),
            GOOD.replace("acme/pos","acme/pos/extra"),format!("[{},{}]",&GOOD[1..GOOD.len()-1],&GOOD[1..GOOD.len()-1])] {
            assert!(parse(&raw).is_err(),"{raw}");
        }
    }
}
