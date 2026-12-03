//! Explicit, repository-scoped Ubuntu 22 or Windows 2025 x64 images. Invalid pins
//! refuse allocation instead of reverting to a mutable public image search.
use std::collections::BTreeMap;
use serde::Deserialize;

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Pins {
    pub repository: String,
    #[serde(default = "linux")]
    pub os: String,
    pub regions: BTreeMap<String, Image>,
}

fn linux() -> String { "linux".into() }

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Image { pub id: String, pub disk_gb: u32 }

pub fn parse(raw: &str) -> Result<Pins, String> {
    let pins: Pins = serde_json::from_str(raw).map_err(|_| "invalid AWS_IMAGE_PINS JSON")?;
    let parts: Vec<_> = pins.repository.split('/').collect();
    if parts.len() != 2 || parts.iter().any(|p| p.is_empty() || !p.bytes().all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))) || pins.regions.is_empty() || !["linux", "windows"].contains(&pins.os.as_str()) {
        return Err("invalid image pin repository or empty regions".into());
    }
    for (region, image) in &pins.regions {
        let suffix = image.id.strip_prefix("ami-").unwrap_or("");
        if region.is_empty() || !region.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
            || ![8, 17].contains(&suffix.len()) || !suffix.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
            || !(8..=16384).contains(&image.disk_gb) {
            return Err("invalid pinned region, image ID or root volume size".into());
        }
    }
    Ok(pins)
}

impl Pins {
    pub fn select(&self, repository: &str, region: &str, os: &str, arch: &str, ubuntu: &str) -> Result<Option<(String, u32)>, String> {
        if repository != self.repository || os != self.os || arch != "x64" || (os == "linux" && ubuntu != "ubuntu22") { return Ok(None); }
        self.regions.get(region).map(|i| Some((i.id.clone(), i.disk_gb)))
            .ok_or_else(|| format!("no pinned {} x64 image for {region}", if os == "windows" { "Windows 2025" } else { "Ubuntu 22" }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const GOOD: &str = r#"{"repository":"acme/backend","regions":{"us-east-2":{"id":"ami-00000000000000001","disk_gb":30}}}"#;
    #[test] fn exact_pin_and_scope() {
        let p = parse(GOOD).unwrap();
        assert_eq!(p.select("acme/backend", "us-east-2", "linux", "x64", "ubuntu22").unwrap(), Some(("ami-00000000000000001".into(),30)));
        for (repo, os, arch, ubuntu) in [("other/repo","linux","x64","ubuntu22"),("acme/backend","windows","x64","ubuntu22"),("acme/backend","linux","arm64","ubuntu22"),("acme/backend","linux","x64","ubuntu24")] {
            assert_eq!(p.select(repo,"us-east-2",os,arch,ubuntu).unwrap(),None);
        }
        assert!(p.select("acme/backend","us-west-2","linux","x64","ubuntu22").is_err());
    }
    #[test] fn invalid_settings_never_become_empty_public_fallback() {
        for raw in ["{", "{}", &GOOD.replace("00000000000000001","not-an-id"), &GOOD.replace("30","0"), &GOOD.replace("acme/backend","backend"), &GOOD.replace("\"disk_gb\":30","\"disk_gb\":30,\"extra\":true")] { assert!(parse(raw).is_err(),"{raw}"); }
    }
    #[test] fn windows_is_explicit_and_cannot_match_linux_or_another_repository() {
        let raw=GOOD.replace("\"regions\"", "\"os\":\"windows\",\"regions\"");
        let p=parse(&raw).unwrap();
        assert_eq!(p.select("acme/backend","us-east-2","windows","x64","ubuntu24").unwrap(),Some(("ami-00000000000000001".into(),30)));
        for (repo,os,arch) in [("acme/backend","linux","x64"),("other/repo","windows","x64"),("acme/backend","windows","arm64")] {
            assert_eq!(p.select(repo,"us-east-2",os,arch,"ubuntu22").unwrap(),None);
        }
        assert!(p.select("acme/backend","us-west-2","windows","x64","ubuntu22").is_err());
        for os in ["Windows","macos",""] { assert!(parse(&raw.replace("windows",os)).is_err()); }
    }
}
