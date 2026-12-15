//! Exercise the trust boundary after decryption but before the project commits.
use contextplay::{Config, Error, Result, Service, StudyJournal, dispatch_platform};
use serde_json::{Value, json};
use std::{
    path::Path,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
};

#[derive(Default)]
struct Pending {
    pages: Mutex<Vec<(String, Value)>>,
    interrupted: AtomicBool,
}

impl StudyJournal for Pending {
    fn load(&self, page: usize, expected: &str) -> Result<Option<Value>> {
        let pages = self.pages.lock().unwrap();
        if let Some((identity, report)) = pages.get(page) {
            assert_eq!(identity, expected);
            Ok(Some(report.clone()))
        } else {
            assert_eq!(page, pages.len());
            Ok(None)
        }
    }

    fn save(&self, page: usize, identity: &str, report: &Value) -> Result<()> {
        let mut pages = self.pages.lock().unwrap();
        assert_eq!(pages.len(), page);
        assert!(!self.interrupted.load(Ordering::SeqCst));
        pages.push((identity.to_owned(), report.clone()));
        Ok(())
    }

    fn finish(&self, pages: usize) -> Result<()> {
        assert_eq!(pages, self.pages.lock().unwrap().len());
        if !self.interrupted.swap(true, Ordering::SeqCst) {
            return Err(Error {
                code: "LEASE_LOST",
                message: "Injected stop before project commit".into(),
            });
        }
        Ok(())
    }
}

#[tokio::test]
async fn verify_recovered_holdout_before_committing_one_use() {
    let dir = tempfile::tempdir().unwrap();
    let mut config = Config::load(Path::new("config.yaml")).unwrap();
    config.database = dir.path().join("study.sqlite3");
    config.platform.study_page_pairs = 1;
    config.platform.evaluation.max_holdout_uses_per_case = 1;
    let service = Service::open(config).unwrap();
    let base = dispatch_platform(
        service.clone(),
        "GET",
        "workflows/research",
        json!({}),
        "author",
        "",
        true,
    )
    .await
    .unwrap();
    let mut input = json!({"baseline":base["default_version"],"scope":"workflow",
        "dimensions":[{"path":"/analysis/analyze/system_prompt","values":["Report the facts."]}]});
    for (split, field) in [("development", "dataset"), ("holdout", "holdout")] {
        let dataset=dispatch_platform(service.clone(),"POST","workflows/research/datasets",json!({
            "name":split,"split":split,"cases":[{"id":split,"group":split,"input":{"query":split},
            "checks":[{"path":"/report","contains":split}]}]
        }),"author",split,true).await.unwrap();
        input[field] = dataset["id"].clone();
    }
    let journal = Arc::new(Pending::default());
    let retry = || {
        dispatch_platform(
            service.clone().with_study_journal(journal.clone()),
            "POST",
            "workflows/research/experiments",
            input.clone(),
            "author",
            "job-1",
            true,
        )
    };
    assert_eq!(retry().await.unwrap_err().code, "LEASE_LOST");
    let original = {
        let mut pages = journal.pages.lock().unwrap();
        assert_eq!(pages.len(), 2);
        pages[1].1[0]["result"]["preview"].take()
    };
    assert!(original.is_object());
    assert_eq!(retry().await.unwrap_err().code, "INVALID_STUDY_CHECKPOINT");
    journal.pages.lock().unwrap()[1].1[0]["result"]["preview"] = original;
    let recovered = retry().await.unwrap();
    assert_eq!(recovered["actual_calls"], 32);
    assert_eq!(recovered["holdout"]["trials"], json!([]));
    assert_eq!(recovered["release_decision"]["status"], "eligible");
    assert_eq!(retry().await.unwrap(), recovered);
    let next = dispatch_platform(
        service,
        "POST",
        "workflows/research/experiments",
        input,
        "author",
        "job-2",
        true,
    )
    .await
    .unwrap();
    assert_eq!(
        next["release_decision"]["reasons"],
        json!(["HOLDOUT_USAGE_LIMIT"])
    );
    assert!(next["holdout"].is_null());
}
