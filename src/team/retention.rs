//! Authenticate team-only retention lineage under the locked project transaction.
use super::*;

#[derive(Clone, Copy)]
pub(super) struct Operation<'a> {
    pub workflow: &'a str,
    pub collect: bool,
}

pub(super) fn operation(post: bool, path: &str) -> Option<Operation<'_>> {
    match (post, path.split('/').collect::<Vec<_>>().as_slice()) {
        (
            true,
            [
                "platform",
                "workflows",
                workflow,
                "revision-scan" | "revision-collect",
            ],
        ) => Some(Operation {
            workflow,
            collect: path.ends_with("/revision-collect"),
        }),
        _ => None,
    }
}

pub(super) fn version(input: &Value) -> Option<&str> {
    digest_field(input, "version")
}

fn digest_field<'a>(document: &'a Value, field: &str) -> Option<&'a str> {
    document[field].as_str().filter(|id| {
        id.len() == 64
            && id
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

fn in_use() -> Reply {
    (
        StatusCode::CONFLICT,
        json!({"code":"REVISION_IN_USE","message":"Team job or receipt lineage prevents collection"}),
    )
}

fn budget() -> Reply {
    (
        StatusCode::UNPROCESSABLE_ENTITY,
        json!({"code":"BUDGET_EXCEEDED","message":"Team lineage exceeds the revision retention scan budget"}),
    )
}

struct Receipt {
    actor: String,
    key: String,
    fingerprint: Vec<u8>,
    original: Vec<u8>,
    marker: String,
}

pub(super) struct Inventory {
    receipts: Vec<Receipt>,
    bytes: usize,
}

fn purpose(actor: &str, key: &str) -> String {
    json!(["receipt", actor, key]).to_string()
}

fn marker(actor: &str, key: &str, response: &Value) -> Result<String> {
    let internal_key = format!("{:x}", Sha256::digest(purpose(actor, key)));
    let canonical = serde_json_canonicalizer::to_vec(&json!([actor, internal_key, response]))?;
    Ok(format!("{:x}", Sha256::digest(canonical)))
}

impl Inventory {
    pub(super) fn envelope(&self, policy: &str) -> Value {
        let mut receipts: Vec<_> = self
            .receipts
            .iter()
            .map(|receipt| &receipt.marker)
            .collect();
        receipts.sort_unstable();
        json!({"policy":policy,"bytes":self.bytes,"receipts":receipts})
    }

    /// Replace only the authenticated receipt bodies that the inner collector retired.
    pub(super) async fn retire(
        &self,
        tx: &Transaction<'_>,
        access: &Access,
        workflow: &str,
        result: &Value,
    ) -> Result<bool> {
        if result["retired_receipts"].as_u64() != Some(self.receipts.len() as u64) {
            return Ok(false);
        }
        let retired = serde_json::to_vec(&(
            410_u16,
            json!({
                "code":"RECEIPT_RETIRED","message":"The detached revision for this receipt was collected"
            }),
        ))?;
        for receipt in &self.receipts {
            let sealed = access.seal(&purpose(&receipt.actor, &receipt.key), &retired)?;
            let matched = tx
                .execute(
                    "UPDATE cp_requests SET response=$1 WHERE scope=$2 AND platform_workflow=$3
                 AND actor=$4 AND request_key=$5 AND digest=$6 AND response=$7",
                    &[
                        &sealed,
                        &access.scope,
                        &workflow,
                        &receipt.actor,
                        &receipt.key,
                        &receipt.fingerprint,
                        &receipt.original,
                    ],
                )
                .await?;
            if matched != 1 {
                return Ok(false);
            }
        }
        Ok(true)
    }
}

fn references(value: &Value, version: &str) -> bool {
    match value {
        Value::String(text) => text == version,
        Value::Array(items) => items.iter().any(|item| references(item, version)),
        Value::Object(fields) => fields
            .iter()
            .any(|(key, item)| key == version || references(item, version)),
        _ => false,
    }
}

#[derive(Debug, PartialEq, Eq)]
enum ReceiptUse {
    Other,
    Detached,
    Blocking,
}

fn control_receipt(body: &Value) -> bool {
    if body.as_object().is_none_or(|object| object.len() != 5)
        || digest_field(body, "id").is_none()
        || version(body).is_none()
    {
        return false;
    }
    match body["format"].as_str() {
        Some("contextplay-revision-scan-v1") => {
            digest_field(body, "fingerprint").is_some() && body["eligible_at"].is_u64()
        }
        Some("contextplay-revision-collect-v1") => {
            body["id"] == body["version"]
                && body["retired_receipts"].is_u64()
                && body["collected_at"].is_u64()
        }
        _ => false,
    }
}

fn classify_receipt(status: u16, body: &Value, version: &str) -> ReceiptUse {
    if status == 200 && control_receipt(body) {
        return ReceiptUse::Other;
    }
    if status == 200
        && body["id"] == version
        && body.get("context").is_some()
        && body.get("effective_context").is_some()
    {
        return ReceiptUse::Detached;
    }
    if references(body, version) {
        ReceiptUse::Blocking
    } else {
        ReceiptUse::Other
    }
}

fn decode_artifact<T: serde::de::DeserializeOwned>(
    a: &Access,
    purpose: &str,
    data: &[u8],
) -> Result<T> {
    let plaintext = a.open(purpose, data)?;
    Ok(serde_json::from_slice(&plaintext)?)
}

fn job_is_clear(
    a: &Access,
    id: &str,
    workflow: &str,
    version: &str,
    request: &[u8],
    result: Option<&[u8]>,
) -> Result<bool> {
    let request: Value = decode_artifact(a, &format!("job:{id}"), request)?;
    if !matches!(request["path"].as_str().map(|path| path.split('/').collect::<Vec<_>>()).as_deref(),
        Some(["platform","workflows",name,"runs"|"experiments"|"optimize"]) if *name == workflow)
        || references(&request, version)
    {
        return Ok(false);
    }
    if let Some(result) = result {
        let result: Value = decode_artifact(a, &format!("result:{id}"), result)?;
        return Ok(!references(&result, version));
    }
    Ok(true)
}

/// Lock and check the scoped job inventory before materializing ciphertext.
/// The caller holds the project lock, which also fences receipt changes.
pub(super) async fn inspect(
    tx: &Transaction<'_>,
    a: &Access,
    workflow: &str,
    version: &str,
    max_bytes: usize,
) -> Result<Result<Inventory, Reply>> {
    let unknown: bool = tx
        .query_one(
            "SELECT EXISTS(SELECT 1 FROM cp_jobs WHERE scope=$1 AND platform_workflow IS NULL)
           OR EXISTS(SELECT 1 FROM cp_requests WHERE scope=$1 AND platform_workflow IS NULL)",
            &[&a.scope],
        )
        .await?
        .get(0);
    if unknown {
        return Ok(Err(in_use()));
    }
    // A fixed metadata charge also bounds the number of result slots returned.
    let limit = i64::try_from(max_bytes / 128)?.saturating_add(1);
    let jobs = tx
        .query(
            "SELECT j.id,j.state,j.result IS NOT NULL,
          128+octet_length(j.id)::bigint+octet_length(j.request)+coalesce(octet_length(j.result),0),
          j.study_head IS NOT NULL OR j.study_checkpoint_bytes<>0 OR EXISTS(
              SELECT 1 FROM cp_study_pages p WHERE p.scope=j.scope AND p.job_id=j.id)
         FROM cp_jobs j WHERE j.scope=$1 AND j.platform_workflow=$2
         ORDER BY j.id LIMIT $3 FOR UPDATE OF j",
            &[&a.scope, &workflow, &limit],
        )
        .await?;
    let mut bytes = 0_usize;
    for row in &jobs {
        let state: &str = row.get(1);
        let has_result: bool = row.get(2);
        if !matches!(state, "complete" | "failed" | "cancelled")
            || (state == "complete" && !has_result)
            || row.get::<_, bool>(4)
        {
            return Ok(Err(in_use()));
        }
        bytes = bytes.saturating_add(usize::try_from(row.get::<_, i64>(3))?);
        if bytes > max_bytes {
            return Ok(Err(budget()));
        }
    }
    let receipt_bytes: i64 = tx
        .query_one(
            "SELECT COALESCE(sum(128+octet_length(actor)::bigint+octet_length(request_key)
                             +octet_length(digest)+octet_length(response)),0)::bigint
         FROM cp_requests WHERE scope=$1 AND platform_workflow=$2",
            &[&a.scope, &workflow],
        )
        .await?
        .get(0);
    bytes = bytes.saturating_add(usize::try_from(receipt_bytes)?);
    if bytes > max_bytes {
        return Ok(Err(budget()));
    }
    let jobs = tx
        .query(
            "SELECT id,request,result FROM cp_jobs WHERE scope=$1 AND platform_workflow=$2",
            &[&a.scope, &workflow],
        )
        .await?;
    for row in &jobs {
        let result: Option<&[u8]> = row.get(2);
        if !job_is_clear(a, row.get(0), workflow, version, row.get(1), result).unwrap_or(false) {
            return Ok(Err(in_use()));
        }
    }
    drop(jobs);
    let mut receipts = Vec::new();
    for row in tx
        .query(
            "SELECT actor,request_key,digest,response FROM cp_requests
         WHERE scope=$1 AND platform_workflow=$2",
            &[&a.scope, &workflow],
        )
        .await?
    {
        let actor: String = row.get(0);
        let key: String = row.get(1);
        let fingerprint: Vec<u8> = row.get(2);
        let original: Vec<u8> = row.get(3);
        let response: Result<(u16, Value)> = decode_artifact(a, &purpose(&actor, &key), &original);
        let Ok((status, body)) = response else {
            return Ok(Err(in_use()));
        };
        if fingerprint.len() != 32 || StatusCode::from_u16(status).is_err() {
            return Ok(Err(in_use()));
        }
        match classify_receipt(status, &body, version) {
            ReceiptUse::Other => {}
            ReceiptUse::Blocking => return Ok(Err(in_use())),
            ReceiptUse::Detached => receipts.push(Receipt {
                marker: marker(&actor, &key, &body)?,
                actor,
                key,
                fingerprint,
                original,
            }),
        }
    }
    Ok(Ok(Inventory { receipts, bytes }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use aes_gcm::KeyInit;

    fn access(scope: &str) -> Access {
        Access {
            scope: scope.to_owned(),
            tenant: "fixture".into(),
            actor: "operator".into(),
            roles: vec![],
            owns_bindings: vec![],
            token: None,
            identity: None,
            session: None,
            cipher: Aes256Gcm::new_from_slice(&[7; 32]).unwrap(),
        }
    }

    #[test]
    fn authenticated_job_checks_scope_path_result_and_ciphertext() {
        let a = access(r#"["one","studio"]"#);
        let b = access(r#"["two","studio"]"#);
        let target = "a".repeat(64);
        let request =
            json!({"path":"platform/workflows/research/runs","input":{"plan":"old-plan"}});
        let sealed = a
            .seal("job:job-1", &serde_json::to_vec(&request).unwrap())
            .unwrap();
        assert!(job_is_clear(&a, "job-1", "research", &target, &sealed, None).unwrap());
        assert!(!job_is_clear(&a, "job-1", "other", &target, &sealed, None).unwrap());
        assert!(job_is_clear(&b, "job-1", "research", &target, &sealed, None).is_err());
        let result = a
            .seal(
                "result:job-1",
                &serde_json::to_vec(&json!({"candidate":{"version":target}})).unwrap(),
            )
            .unwrap();
        assert!(!job_is_clear(&a, "job-1", "research", &target, &sealed, Some(&result)).unwrap());
        let mut tampered = sealed;
        tampered[28] ^= 1;
        assert!(job_is_clear(&a, "job-1", "research", &target, &tampered, None).is_err());
    }

    #[test]
    fn receipt_markers_pair_body_and_authenticated_owner_with_the_internal_key() {
        let a = access(r#"["one","studio"]"#);
        let b = access(r#"["two","studio"]"#);
        let candidate = "a".repeat(64);
        let body = json!({"id":candidate,"context":{},"effective_context":{}});
        assert_eq!(
            classify_receipt(200, &body, &candidate),
            ReceiptUse::Detached
        );
        assert_eq!(
            classify_receipt(410, &body, &candidate),
            ReceiptUse::Blocking
        );
        let reply = a
            .seal(
                &purpose("old-actor", "old-key"),
                &serde_json::to_vec(&(200, &body)).unwrap(),
            )
            .unwrap();
        let (status, decoded): (u16, Value) =
            decode_artifact(&a, &purpose("old-actor", "old-key"), &reply).unwrap();
        assert_eq!(status, 200);
        assert!(
            decode_artifact::<(u16, Value)>(&b, &purpose("old-actor", "old-key"), &reply).is_err()
        );
        assert!(
            decode_artifact::<(u16, Value)>(&a, &purpose("new-actor", "old-key"), &reply).is_err()
        );
        let internal_key = format!(
            "{:x}",
            Sha256::digest(br#"["receipt","old-actor","old-key"]"#)
        );
        let canonical = format!(
            r#"["old-actor","{internal_key}",{{"context":{{}},"effective_context":{{}},"id":"{candidate}"}}]"#
        );
        assert_eq!(
            marker("old-actor", "old-key", &decoded).unwrap(),
            format!("{:x}", Sha256::digest(canonical))
        );
        assert_ne!(
            marker("old-actor", "new-key", &decoded).unwrap(),
            marker("old-actor", "old-key", &decoded).unwrap()
        );
        assert_eq!(
            classify_receipt(
                200,
                &json!({"format":"contextplay-revision-scan-v1","version":candidate,"id":"b".repeat(64),
                    "fingerprint":"c".repeat(64),"eligible_at":300}),
                &candidate
            ),
            ReceiptUse::Other
        );
        assert_eq!(
            classify_receipt(200, &json!({"references":[{"id":candidate}]}), &candidate),
            ReceiptUse::Blocking
        );
    }
}
