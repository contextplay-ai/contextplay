//! Explicit operation permissions and signed cross-language platform receipts.
use super::*;
use std::collections::BTreeSet;

pub(super) fn impact_component(post: bool, path: &str) -> Option<&str> {
    if post {
        return None;
    }
    path.strip_prefix("platform/components/")?
        .strip_suffix("/impact")
        .filter(|id| !id.is_empty() && !id.contains('/'))
}

pub(super) fn component_revision(post: bool, path: &str) -> Option<&str> {
    if !post {
        return None;
    }
    path.strip_prefix("platform/workflows/")?
        .strip_suffix("/component-revisions")
        .filter(|workflow| !workflow.is_empty() && !workflow.contains('/'))
}

fn subject_dispatch_route(post: bool, route: &str) -> Option<String> {
    let mut parts = route.split('/');
    match (post, parts.next(), parts.next(), parts.next(), parts.next()) {
        (true, Some("workflows"), Some(workflow), Some("subject-erasure-plan"), None)
            if !matches!(workflow, "" | "." | "..") =>
        {
            Some(format!("workflows/{workflow}/erasure-plan"))
        }
        (true, Some("workflows"), Some(workflow), Some("subject-erase"), None)
            if !matches!(workflow, "" | "." | "..") =>
        {
            Some(format!("workflows/{workflow}/erase"))
        }
        _ => None,
    }
}

pub(super) fn allowed(access: &Access, post: bool, path: &str) -> bool {
    let parts: Vec<_> = path.split('/').collect();
    if parts.iter().any(|s| matches!(*s, "" | "." | "..")) {
        return false;
    }
    let payload = access.can("payload");
    match (post, parts.as_slice()) {
        (false, ["platform", "components", _, "impact"])
        | (false, ["platform", "workflows", _, "component-states", _])
        | (false, ["platform", "workflows", _, "component-sources", _, _]) => {
            access.can("viewer") && payload
        }
        (false, ["platform", "workflows"]) => access.can("viewer"),
        (false, ["platform", "workflows", _]) => access.can("viewer") && payload,
        (false, ["platform", "workflows", _, "tombstone"]) => {
            access.can("eraser") || access.can("viewer")
        }
        (false, ["platform", "workflows", _, resource, ..]) => {
            access.can("viewer")
                && (payload
                    || matches!(
                        *resource,
                        "audit"
                            | "environments"
                            | "branches"
                            | "graphs"
                            | "observations"
                            | "traces"
                            | "fragments"
                    ))
        }
        (true, ["platform", "workflows"]) => access.can("editor") && payload,
        (true, ["platform", "workflows", _, operation]) => match *operation {
            "resolve" => access.can("runtime") || (access.can("viewer") && payload),
            "diff" => access.can("viewer") && payload,
            "events:batch" => access.can("collector"),
            "observations" => access.can("collector") || access.can("editor"),
            "versions" | "branches" | "merge" | "component-revisions" => {
                access.can("editor") && payload
            }
            "datasets" => access.can("labeler") && payload,
            "plans" | "runs" | "experiments" | "optimize" | "jobs" => {
                access.can("replay") && payload
            }
            "binding-renames" | "binding-archives" => access.can("editor") && payload,
            "revision-scan" | "revision-collect" => access.can("eraser") && payload,
            "binding-decisions" => {
                (access.can("binding_owner") || access.can("reviewer")) && payload
            }
            "reviews" | "followups" => access.can("reviewer") && payload,
            "exceptions" => access.can("replay") && payload,
            "exception-decisions" => access.can("security_reviewer") && payload,
            "signoffs" => {
                payload
                    && [
                        "binding_owner",
                        "data_owner",
                        "security_reviewer",
                        "service_owner",
                    ]
                    .iter()
                    .any(|role| access.can(role))
            }
            "transitions" | "revoke" => access.can("publisher"),
            "erasure-plan" | "erase" | "subject-erasure-plan" | "subject-erase" => {
                access.can("eraser")
            }
            "telemetry" => access.can("runtime"),
            _ => false,
        },
        _ => false,
    }
}

/// Preserve the public platform refusal while keeping storage failures private.
pub(super) fn failure(error: contextplay::Error) -> Reply {
    let mut body = json!({"code":error.code,"message":error.message,"trace_id":Uuid::new_v4()});
    let status = error.into_response().status();
    if status.is_server_error() {
        body["message"] = json!("The platform operation could not complete");
    }
    (status, body)
}

impl Team {
    /// Execute against the caller's tenant snapshot under its project lock.
    #[allow(clippy::too_many_arguments)]
    pub(super) async fn platform_operation(
        &self,
        access: &Access,
        service: Service,
        post: bool,
        path: &str,
        key: &str,
        input: &Value,
        visible: Option<BTreeSet<String>>,
    ) -> Result<Reply> {
        if !allowed(access, post, path) {
            return Ok((
                StatusCode::FORBIDDEN,
                json!({"code":"FORBIDDEN","message":"No permission for this operation"}),
            ));
        }
        let route = path
            .strip_prefix("platform/")
            .context("Invalid platform resource")?;
        let subject_route = subject_dispatch_route(post, route);
        let result = if let Some(component) = impact_component(post, path) {
            service.dispatch_component_impact(component, visible).await
        } else if let Some(workflow) = component_revision(post, path) {
            service
                .dispatch_component_revision(
                    workflow,
                    input.clone(),
                    &access.actor,
                    key,
                    &access.tenant,
                )
                .await
        } else {
            contextplay::dispatch_platform(
                service,
                if post { "POST" } else { "GET" },
                subject_route.as_deref().unwrap_or(route),
                input.clone(),
                &access.actor,
                key,
                true,
            )
            .await
        };
        let mut value = match result {
            Ok(value) => value,
            Err(e) => return Ok(failure(e)),
        };
        if !post
            && self.governance_enabled()
            && let ["workflows", workflow, "decisions"] =
                route.split('/').collect::<Vec<_>>().as_slice()
            && input["limit"].is_null()
            && input["cursor"].is_null()
        {
            let entries = value["items"]
                .as_array()
                .context("Missing governance decisions")?;
            let payload = json!({"format":"contextplay-governance-checkpoint-v1",
                "tenant":access.tenant,"project":self.config.project,"workflow":workflow,
                "count":entries.len(),"head":entries.first().map(|e|&e["digest"]),
                "issued_at":SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs()});
            let mut bytes = b"ContextPlay\0governance\0v1\0".to_vec();
            bytes.extend(serde_json_canonicalizer::to_vec(&payload)?);
            value["checkpoint"] = json!({"payload":payload,"signature":STANDARD.encode(self.signer.sign(&bytes).to_bytes())});
        }
        if !post && !access.can("payload") && route.split('/').nth(2) == Some("graphs") {
            // Observations are metadata. Declared call contexts can include payloads.
            if let Some(items) = value.get_mut("items").and_then(Value::as_array_mut) {
                for item in items {
                    if let Some(obj) = item.as_object_mut() {
                        obj.remove("declared");
                    }
                }
            } else if let Some(obj) = value.as_object_mut() {
                obj.remove("declared");
            }
        }
        if route == "workflows"
            && !post
            && !access.can("payload")
            && let Some(items) = value["items"].as_array_mut()
        {
            for item in items {
                *item = json!({"id":item["id"],"name":item["name"],"format":item["format"],"created_at":item["created_at"]});
            }
        }
        if post
            && (route.ends_with("/resolve")
                || route.ends_with("/revoke")
                || route.ends_with("/reviews")
                || ((route.ends_with("/experiments") || route.ends_with("/optimize"))
                    && !value["evidence"].is_null()))
        {
            let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
            let kind = route.rsplit('/').next().context("Missing resource")?;
            let workflow = route.split('/').nth(1).context("Missing workflow")?;
            let (record, ttl) = match kind {
                "resolve" => (&value, u64::from(self.settings.manifest_seconds)),
                "reviews" | "revoke" => (&value, self.config.platform.review_seconds),
                _ => (&value["evidence"], self.config.platform.review_seconds),
            };
            // The signed study record is a digest plus a nested evidence claim.
            // SDKs reject an envelope that outlives the authorization it carries.
            let limit = if matches!(kind, "experiments" | "optimize") {
                record["claim"]["expires_at"]
                    .as_u64()
                    .context("Missing study expiry")?
            } else {
                record["expires_at"].as_u64().unwrap_or(u64::MAX)
            };
            let expires = limit.min(now.saturating_add(ttl));
            if expires <= now {
                return Ok(rejected(
                    "POLICY_DENIED",
                    "Authorization expired before signing",
                ));
            }
            let acknowledgement =
                if kind == "resolve" && access.can("runtime") && self.settings.objectives.enabled {
                    Some(distribution::issue(
                        self, access, workflow, record, now, expires,
                    )?)
                } else {
                    None
                };
            let payload = json!({"format":1,"tenant":access.tenant,"project":self.config.project,
                "workflow":workflow,"kind":kind,"actor":access.actor,"issued_at":now,
                "expires_at":expires,"record":record,"cohort_key":input["cohort_key"]});
            value["attestation"] = self.signed_claims(payload, None)?;
            if let Some(proof) = acknowledgement {
                value["acknowledgement"] = proof;
            }
        }
        Ok((StatusCode::OK, value))
    }
}

#[cfg(test)]
mod tests {
    use super::subject_dispatch_route;

    #[test]
    fn subject_aliases_only_dispatch_exact_post_operations() {
        for (alias, operation) in [
            ("subject-erase", "erase"),
            ("subject-erasure-plan", "erasure-plan"),
        ] {
            let route = format!("workflows/research/{alias}");
            assert_eq!(
                subject_dispatch_route(true, &route),
                Some(format!("workflows/research/{operation}"))
            );
            assert_eq!(subject_dispatch_route(false, &route), None);
            for route in [
                format!("workflows/{alias}"),
                format!("workflows/research/datasets/{alias}"),
                format!("components/{alias}"),
                format!("workflows//{alias}"),
            ] {
                assert_eq!(subject_dispatch_route(false, &route), None);
                assert_eq!(subject_dispatch_route(true, &route), None);
            }
        }
    }
}
