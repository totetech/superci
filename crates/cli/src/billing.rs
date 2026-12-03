//! Read a private local mirror of the independent cloud billing ledger.
use serde_json::Value;

fn esc(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#39;")
}
fn amount(v: &Value) -> String {
    v.as_str()
        .and_then(|s| s.parse::<f64>().ok())
        .filter(|v| v.is_finite() && *v >= 0.0)
        .map(|v| {
            if v > 0.0 && v < 0.01 {
                format!("${v:.6}")
            } else {
                format!("${v:.2}")
            }
        })
        .unwrap_or_else(|| "Pending".into())
}
fn read(plane: &str) -> Result<Value, &'static str> {
    let path = std::env::var("SUPERCI_BILLING_SNAPSHOT")
        .map_err(|_| "Billing synchronization is not configured on this computer")?;
    let m =
        std::fs::metadata(&path).map_err(|_| "The first billing snapshot has not arrived yet")?;
    if m.len() > 40_000_000 {
        return Err("The billing snapshot exceeds its size limit");
    }
    let bytes = std::fs::read(&path).map_err(|_| "The last billing snapshot could not be read")?;
    let mut v: Value = serde_json::from_slice(&bytes)
        .map_err(|_| "Invalid billing snapshot; no costs are guessed")?;
    if v["schema_version"] != 1 || v["plane_id"].as_str() != Some(plane) {
        return Err("No matching billing snapshot for this control plane");
    }
    // An explicitly generated local historical backfill can supply activity
    // while AWS sign-in is unavailable. Never replace any financial fields or
    // override the authoritative activity in a newer cloud snapshot.
    if !v["activity"].is_object() {
        let overlay = std::path::Path::new(&path).with_file_name("billing-activity.json");
        if std::fs::metadata(&overlay).is_ok_and(|m| m.len() <= 10_000_000) {
            if let Ok(raw) = std::fs::read(overlay) {
                if let Ok(a) = serde_json::from_slice::<Value>(&raw) {
                    if a["schema_version"] == 1
                        && a["plane_id"].as_str() == Some(plane)
                        && a["activity"].is_object()
                    {
                        v["activity"] = a["activity"].clone();
                        if let Some(runs) = v["runs"].as_array_mut() {
                            for row in runs {
                                let key = format!(
                                    "{}:{}",
                                    row["repo"].as_str().unwrap_or(""),
                                    row["run_id"].as_u64().unwrap_or(0)
                                );
                                if a["run_metadata"][&key].is_object() {
                                    row["github"] = a["run_metadata"][&key].clone();
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    Ok(v)
}
fn freshness(d: &Value, now: u64) -> String {
    let stale = d["generated_at_epoch_ms"]
        .as_u64()
        .is_none_or(|at| now.saturating_sub(at) > 12 * 3_600_000);
    format!(
        r#"<p class="note{}">Cloud reconciliation: {}. {} Cloud refresh every six hours; local sync every ten minutes.</p>"#,
        if stale { " bad-text" } else { "" },
        esc(d["generated_at_utc"].as_str().unwrap_or("Unknown")),
        if stale {
            "Snapshot is stale; the last valid costs are retained."
        } else {
            ""
        }
    )
}
fn explanation() -> &'static str {
    r#"<p class="note" style="margin:12px 0">AWS-posted is resource Usage before credits, refunds and tax. Provisional charges can change. Shared costs are allocated by daily executed vCPU time. A worker used by multiple runs is split by execution time. These allocations are not AWS measurements per run. Missing charges remain Pending. GitHub-hosted costs are separate list-price estimates.</p>"#
}
fn status(r: &Value) -> &'static str {
    match r["aws_posted_status"].as_str() {
        Some("posted_final") => "AWS posted",
        Some("posted_provisional") => "AWS posted · provisional",
        Some("partial") => "Partial · billing or mapping pending",
        _ => "Pending AWS billing",
    }
}
fn duration(v: &Value) -> String {
    v.as_f64()
        .filter(|s| s.is_finite() && *s >= 0.0)
        .map(|s| format!("{}m {:02}s", s as u64 / 60, s as u64 % 60))
        .unwrap_or_else(|| "—".into())
}
fn signed_amount(v: &Value) -> String {
    v.as_str()
        .and_then(|s| s.parse::<f64>().ok())
        .filter(|x| x.is_finite())
        .map(|x| format!("${x:.2}"))
        .unwrap_or_else(|| "Pending".into())
}
fn identity(r: &Value) -> String {
    let g = &r["github"];
    if !g.is_object() {
        return String::new();
    }
    let prs = g["pr_numbers"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|x| x.as_u64())
        .map(|n| format!("PR #{n}"))
        .collect::<Vec<_>>()
        .join(", ");
    format!(
        r#"<p class="note">{} · {} · commit <code>{}</code> · GitHub trigger {} · latest attempt {}</p>"#,
        esc(g["event"].as_str().unwrap_or("Unknown event")),
        if prs.is_empty() {
            "PR association unavailable".into()
        } else {
            prs
        },
        esc(g["head_sha"].as_str().unwrap_or("Unknown")),
        esc(g["created_at"].as_str().unwrap_or("Unknown")),
        g["run_attempt"].as_u64().unwrap_or(1)
    )
}
fn activity(d: &Value) -> String {
    let a = &d["activity"];
    if !a.is_object() {
        return r#"<section class="card"><div class="card-head"><h2>Daily PR and commit activity</h2></div><p class="note">Verified GitHub metadata has not arrived yet. Workflow runs are not used as a substitute for PR counts.</p></section>"#.into();
    }
    let mut days = a["days"].as_array().cloned().unwrap_or_default();
    days.sort_by(|a, b| {
        b["date"]
            .as_str()
            .cmp(&a["date"].as_str())
            .then_with(|| a["repo"].as_str().cmp(&b["repo"].as_str()))
    });
    let rows=days.iter().map(|r|format!(r#"<tr><td>{}<br><small>{}{}</small></td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{} / {}</td><td>{} / {} / {}</td><td>{} / {}</td><td>{}</td><td>{}</td></tr>"#,
        esc(r["date"].as_str().unwrap_or("")),esc(r["repo"].as_str().unwrap_or("")),if r["census_complete"]!=true{" · partial census"}else if r["unresolved_pr_workflows"].as_u64().unwrap_or(0)>0{" · PR counts are a verified minimum"}else{""},
        r["prs_count"].as_u64().unwrap_or(0),r["new_cycles_count"].as_u64().unwrap_or(0),r["active_cycles_count"].as_u64().unwrap_or(0),r["workflows"].as_u64().unwrap_or(0),
        r["attempts"].as_u64().unwrap_or(0),r["retries"].as_u64().unwrap_or(0),r["success"].as_u64().unwrap_or(0),r["failed"].as_u64().unwrap_or(0),r["cancelled"].as_u64().unwrap_or(0),
        r["ready_cycles"].as_u64().unwrap_or(0),r["cycle_starts"].as_u64().unwrap_or(0),duration(&r["developer_wait_p50_seconds"]),duration(&r["developer_wait_p95_seconds"]))).collect::<String>();
    let costs=days.iter().map(|r|format!(r#"<tr><td>{}<br><small>{}</small></td><td>{}<br><small>{}</small></td><td>{}</td><td>{}</td><td>{}</td></tr>"#,
        esc(r["date"].as_str().unwrap_or("")),esc(r["repo"].as_str().unwrap_or("")),amount(&r["aws_posted_known_total_usd"]),
        if r["aws_allocation_complete"]!=true{"Partial allocation"}else if r["aws_estimated"]==true{"AWS posted · provisional"}else{"AWS posted"},
        amount(&r["allocated_shared_known_usd"]),amount(&r["github_equivalent_migrated_usd"]),signed_amount(&r["modeled_cost_saving_usd"]))).collect::<String>();
    let cycles=a["cycles"].as_array().into_iter().flatten().take(500).map(|c|{
        let repo=c["repo"].as_str().unwrap_or("");let pr=c["pr_number"].as_u64();let sha=c["head_sha"].as_str().unwrap_or("");
        let label=pr.map(|n|format!(r#"<a href="https://github.com/{}/pull/{n}">PR #{n}</a>"#,esc(repo))).unwrap_or_else(||esc(c["kind"].as_str().unwrap_or("Unresolved")));
        let missing=["missing_workflow_families","unsuccessful_workflow_families","missing_timing_families"].iter().flat_map(|k|c[*k].as_array().into_iter().flatten().filter_map(|v|v.as_str())).collect::<Vec<_>>().join(", ");
        format!(r#"<tr data-cycle-row><td>{label} · <code>{}</code><br><small>{} · {}</small></td><td>{}</td><td>{} / {}</td><td>{}<br><small>{}</small></td><td>{}<br><small>{}</small></td></tr>"#,
            esc(&sha.chars().take(10).collect::<String>()),esc(repo),esc(c["created_at"].as_str().unwrap_or("")),c["workflow_runs"].as_u64().unwrap_or(0),c["attempts"].as_u64().unwrap_or(0),c["retries"].as_u64().unwrap_or(0),
            duration(&c["developer_wait_seconds"]),if c["ready"]==true{if c["scope"]=="monitored_ci_suite"{"Ready · complete monitored suite".into()}else{"Single dispatch complete · portal journey unverified".into()}}else{format!("Unverified: {}",if missing.is_empty(){"PR association or timing unavailable".into()}else{esc(&missing)})},
            amount(&c["aws_posted_known_total_usd"]),if c["aws_allocation_complete"]==true{"All linked AWS runs allocated"}else{"Partial / pending AWS evidence"})
    }).collect::<String>();
    let residuals = a["unassigned_daily_costs"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|r| {
            format!(
                "<tr><td>{}</td><td>{}</td><td>{}</td></tr>",
                esc(r["date"].as_str().unwrap_or("")),
                amount(&r["unmatched_direct_usd"]),
                amount(&r["unallocated_shared_usd"])
            )
        })
        .collect::<String>();
    let dispatches = days
        .iter()
        .filter(|r| r["dispatches"].as_u64().unwrap_or(0) > 0)
        .map(|r| {
            format!(
                "<tr><td>{}<br><small>{}</small></td><td>{}</td><td>{}</td><td>{}</td></tr>",
                esc(r["date"].as_str().unwrap_or("")),
                esc(r["repo"].as_str().unwrap_or("")),
                r["dispatches"].as_u64().unwrap_or(0),
                r["dispatch_wait_samples"].as_u64().unwrap_or(0),
                duration(&r["dispatch_wait_p50_seconds"])
            )
        })
        .collect::<String>();
    let source_note = if a["source"] == "local_historical_backfill" {
        format!(
            "<p class=\"note bad-text\">GitHub historical backfill: {}. Automatic cloud metadata publishing and daily repository cost reconciliation are awaiting AWS sign-in. Existing AWS ledger amounts are retained.</p>",
            esc(a["generated_at_utc"].as_str().unwrap_or("Unknown"))
        )
    } else {
        String::new()
    };
    let defs = a["definitions"]
        .as_object()
        .map(|m| {
            m.iter()
                .map(|(k, v)| {
                    format!(
                        "<p><strong>{}</strong>: {}</p>",
                        esc(k),
                        esc(v.as_str().unwrap_or(""))
                    )
                })
                .collect::<String>()
        })
        .unwrap_or_default();
    format!(
        r#"<section class="card"><div class="card-head"><h2>Daily PRs, commit cycles and developer wait</h2><span class="card-sub">{} to {} · UTC · end exclusive</span></div>{source_note}<p class="note">Distinct PRs with activity; new commit cycles first observed that day. Attempts include initial runs plus retries. Results are workflow outcomes; Ready is completed cycle evidence. Missing timings are not zero. {} unresolved PR workflows; {} missing retry records.</p><div style="overflow:auto"><table class="billing-table"><thead><tr><th>Day / repository</th><th>PRs</th><th>New PR commits</th><th>Active PR commits</th><th>Workflows</th><th>Attempts / retries</th><th>Pass / fail / cancel</th><th>Ready / cycles</th><th>Wait p50</th><th>Wait p95</th></tr></thead><tbody>{rows}</tbody></table></div><details class="note"><summary>Counting rules and timing scope</summary>{defs}</details></section><section class="card"><div class="card-head"><h2>Daily AWS costs and GitHub comparison</h2><span class="card-sub">AWS charge date · migrated work only</span></div><p class="note">Shared AWS costs are included in the AWS total, not added twice. GitHub is a same-duration, equivalent-size list-price estimate. Unchanged Windows/GitHub jobs are outside both sides of this cost comparison. Billing dates differ from CI trigger dates. Cost savings are modeled; a paired baseline is required to claim developer time saved.</p><div style="overflow:auto"><table class="billing-table"><thead><tr><th>Day / repository</th><th>AWS + shared</th><th>Of which shared</th><th>Estimated GitHub equivalent</th><th>Modeled cost saving</th></tr></thead><tbody>{costs}</tbody></table></div></section><section class="card"><div class="card-head"><h2>Costs awaiting attribution</h2><span class="card-sub">All repositories · counted once</span></div><p class="note">These costs are included in the AWS ledger but cannot safely be assigned to a repository. They are outside the repository savings above.</p><div style="overflow:auto"><table class="billing-table"><thead><tr><th>UTC charge date</th><th>Unmatched workers</th><th>Unallocated shared</th></tr></thead><tbody>{residuals}</tbody></table></div></section><section class="card"><div class="card-head"><h2>Manual dispatch timing</h2><span class="card-sub">Individual workflow · includes publishing and post-actions</span></div><p class="note">Reported separately from full PR/main suites. Multiple Backstage dispatches cannot be joined without a portal correlation ID.</p><div style="overflow:auto"><table class="billing-table"><thead><tr><th>Day / repository</th><th>Dispatches</th><th>Verified samples</th><th>Wait p50</th></tr></thead><tbody>{dispatches}</tbody></table></div></section><section class="card"><div class="card-head"><h2>PR commit and dispatch cycles</h2><span class="card-sub">Latest 500 · all attempts included</span></div><input type="search" class="log-search" placeholder="Filter PR, commit or repository" aria-label="Filter CI cycles" oninput="const q=this.value.toLowerCase();document.querySelectorAll('[data-cycle-row]').forEach(r=>r.hidden=!r.textContent.toLowerCase().includes(q))"><div style="overflow:auto"><table class="billing-table"><thead><tr><th>Cycle</th><th>Workflows</th><th>Attempts / retries</th><th>Developer wait</th><th>AWS + shared, all attempts</th></tr></thead><tbody>{cycles}</tbody></table></div></section>"#,
        esc(a["start_date"].as_str().unwrap_or("")),
        esc(a["end_date_exclusive"].as_str().unwrap_or("")),
        a["coverage"]["unresolved_pr_workflows"]
            .as_u64()
            .unwrap_or(0),
        a["coverage"]["missing_retry_attempt_records"]
            .as_u64()
            .unwrap_or(0)
    )
}
fn detail(r: &Value) -> String {
    let fields = [
        ("Estimated workers", "estimated_worker_usd"),
        ("AWS-posted workers", "aws_posted_direct_usd"),
        ("Allocated shared AWS costs", "allocated_shared_usd"),
        (
            "AWS-posted + allocated shared",
            "aws_posted_plus_allocated_usd",
        ),
        (
            "GitHub-hosted list estimate (separate)",
            "github_hosted_list_estimate_usd",
        ),
    ];
    let values=fields.iter().map(|(label,key)|format!(r#"<div class="limit"><span class="limit-text"><strong>{label}</strong></span><span class="limit-do">{}</span></div>"#,amount(&r[*key]))).collect::<String>();
    format!(
        r#"<section class="card"><div class="card-head"><h2>Run billing</h2><span class="card-sub">{}</span></div><div class="limits">{values}</div><p class="note">{}/{} worker owners have AWS-posted rows. Estimates and posted charges are alternatives, not amounts to add together.</p>{}</section>"#,
        status(r),
        r["owners_with_posted_rows"].as_u64().unwrap_or(0),
        r["owners_expected"].as_u64().unwrap_or(0),
        format!("{}{}", identity(r), explanation())
    )
}
pub fn run_card(plane: &str, repo: &str, id: u64, attempt: u64, now: u64) -> String {
    let d=match read(plane){Ok(d)=>d,Err(_)=>return r#"<section class="card"><div class="card-head"><h2>Run billing</h2></div><p class="note">AWS-posted billing is not available yet. Worker estimates are not the complete AWS bill. <a href="/?p=billing">Billing status ›</a></p></section>"#.into()};
    let rows: Vec<&Value> = d["runs"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|r| {
            r["repo"].as_str() == Some(repo)
                && r["run_id"].as_u64() == Some(id)
                && (attempt == 0
                    || r["attempt"].as_u64() == Some(0)
                    || r["attempt"].as_u64() == Some(attempt))
        })
        .collect();
    if rows.is_empty() {
        return r#"<section class="card"><div class="card-head"><h2>Run billing</h2></div><p class="note">This run is awaiting metadata or is outside the ledger window. Missing cost is not zero. <a href="/?p=billing">Billing ›</a></p></section>"#.into();
    }
    format!(
        "{}{}",
        freshness(&d, now),
        rows.iter()
            .map(|r| format!(
                r#"<p class="note">All attempts for this CI run</p>{}"#,
                detail(r)
            ))
            .collect::<String>()
    )
}
pub fn page(plane: &str, now: u64) -> String {
    match read(plane) {
        Ok(d) => render(&d, now),
        Err(e) => format!(
            r#"<div class="bar"><h1 class="page-title">Billing</h1></div><div class="cards"><section class="card"><div class="card-head"><h2>Waiting for billing data</h2></div><p class="note">{}</p><p class="note">CI execution continues independently. A missing snapshot does not mean zero cost.</p></section></div>"#,
            esc(e)
        ),
    }
}
fn render(d: &Value, now: u64) -> String {
    let summary=[("AWS-posted resource usage","aws_posted_usage_usd"),("Matched worker charges","posted_direct_worker_usd"),
        ("Allocated shared charges","allocated_shared_usd"),("Shared charges not yet allocated","unallocated_shared_usd"),
        ("Worker charges awaiting a run match","unmatched_direct_usd")].iter().map(|(label,key)|
        format!(r#"<div class="limit"><span class="limit-text"><strong>{label}</strong></span><span class="limit-do">{}</span></div>"#,amount(&d["totals"][*key]))).collect::<String>();
    let mut runs = d["runs"].as_array().cloned().unwrap_or_default();
    runs.sort_by(|a, b| {
        b["created_at"]
            .as_str()
            .cmp(&a["created_at"].as_str())
            .then_with(|| b["run_id"].as_u64().cmp(&a["run_id"].as_u64()))
    });
    let count = runs.len();
    let rows=runs.iter().take(500).map(|r|{
        let repo=r["repo"].as_str().unwrap_or("");let encoded=url::form_urlencoded::byte_serialize(repo.as_bytes()).collect::<String>();
        let id=r["run_id"].as_u64().unwrap_or(0);let attempt=r["attempt"].as_u64().unwrap_or(0);
        format!(r#"<tr data-bill-row><td><a href="/?p=run&amp;repo={encoded}&amp;id={id}&amp;attempt={attempt}">{} · {id}</a><br><small>{} · all attempts</small></td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>"#,
            esc(repo),esc(r["workflow"].as_str().unwrap_or("Workflow")),amount(&r["estimated_worker_usd"]),amount(&r["aws_posted_direct_usd"]),amount(&r["allocated_shared_usd"]),amount(&r["aws_posted_plus_allocated_usd"]),status(r))
    }).collect::<String>();
    let pending = d["coverage"]["metadata_pending_runs"].as_u64().unwrap_or(0);
    format!(
        r#"<style>.billing-table th,.billing-table td{{padding:12px;text-align:right;border-bottom:1px solid rgba(128,128,128,.2)}}.billing-table th:first-child,.billing-table td:first-child,.billing-table td:last-child{{text-align:left}}.billing-table{{width:100%;min-width:900px;border-collapse:collapse}}</style><div data-refresh="60"></div><div class="bar"><h1 class="page-title">Billing</h1><a class="chip" href="/?p=runs">Runs ›</a></div>{}<p class="note">{} through {} (end exclusive), UTC. {count} runs across all attempts; {pending} awaiting metadata.</p><div class="cards">{}<section class="card"><div class="card-head"><h2>AWS-posted ledger</h2></div><div class="limits">{summary}</div>{}</section><section class="card"><div class="card-head"><h2>Cost per CI run</h2><span class="card-sub">Latest 500 runs</span></div><input type="search" class="log-search" placeholder="Filter repository, workflow or run" aria-label="Filter billing runs" oninput="const q=this.value.toLowerCase();document.querySelectorAll('[data-bill-row]').forEach(r=>r.hidden=!r.textContent.toLowerCase().includes(q))"><div style="overflow:auto"><table class="billing-table"><thead><tr><th>Run</th><th>Estimated workers</th><th>AWS-posted workers</th><th>Allocated shared</th><th>AWS + shared</th><th>Status</th></tr></thead><tbody>{rows}</tbody></table></div></section></div>"#,
        freshness(d, now),
        esc(d["start_date"].as_str().unwrap_or("")),
        esc(d["end_date_exclusive"].as_str().unwrap_or("")),
        activity(d),
        explanation()
    )
}
#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn pending_is_not_zero() {
        assert_eq!(amount(&Value::Null), "Pending");
        assert_eq!(amount(&json!("0")), "$0.00")
    }
    #[test]
    fn invalid_amount_is_not_a_bill() {
        for v in [json!("NaN"), json!("inf"), json!("-1"), json!("bad")] {
            assert_eq!(amount(&v), "Pending")
        }
    }
    #[test]
    fn hostile_labels_are_escaped() {
        let html = render(
            &json!({"runs":[{"repo":"<script>","run_id":1,"attempt":1,"workflow":"\" onclick='bad'"}],"generated_at_epoch_ms":100}),
            100,
        );
        assert!(!html.contains("<script>"));
        assert!(html.contains("&lt;script&gt;"));
        assert!(html.contains("&#39;bad&#39;"))
    }
    #[test]
    fn stale_and_provisional_are_explicit() {
        assert!(freshness(&json!({"generated_at_epoch_ms":1}), 50_000_000).contains("stale"));
        assert_eq!(
            status(&json!({"aws_posted_status":"posted_provisional"})),
            "AWS posted · provisional"
        )
    }
    #[test]
    fn estimates_are_not_added_to_posted() {
        let s = detail(
            &json!({"estimated_worker_usd":".5","aws_posted_direct_usd":".1","allocated_shared_usd":".2"}),
        );
        for x in [
            "Estimated workers",
            "AWS-posted workers",
            "Allocated shared AWS costs",
            "not amounts to add together",
        ] {
            assert!(s.contains(x))
        }
    }
}
