//! Versioned search summaries keep membership stable while corrections arrive.
//! Visibility is [id, superseded_at), measured in committed workflow offsets.
use super::*;

pub(super) const FILTERS: [&str; 5] = ["since", "until", "binding", "outcome", "workflow_version"];
const INDEX: &str = "trace_index";
const STATE: &str = "trace_watermark";

#[derive(Serialize, Deserialize)]
struct Watermark {
    id: String,
    offset: u64,
    key: [u8; 32],
}

fn position(offset: u64) -> String {
    format!("{offset:020}")
}

pub(super) fn index(store: &Store, head: &mut Head, view: &Value, at: u64) -> Result<()> {
    let mut state = match store.optional(STATE, "history")? {
        None => Watermark {
            id: "history".to_string(),
            offset: 0,
            key: cursor::key()?,
        },
        Some(raw) => decode::<Watermark>(&raw.to_string())?,
    };
    state.offset += 1;
    if state.offset == 1 {
        store.put(STATE, &json!(state))?;
    } else {
        store.replace(STATE, &json!(state))?;
    }
    if head.index_offset > 0 {
        let mut prior = store.get(INDEX, &position(head.index_offset))?;
        prior["superseded_at"] = json!(state.offset);
        store.replace(INDEX, &prior)?;
    }
    head.index_offset = state.offset;
    store.put(
        INDEX,
        &json!({"id":position(state.offset),"run":head.id,"revision":head.revision,
        "accepted_at":at,"workflow_version":view["workflow_version"],"outcome":view["outcome"],
        "event_count":head.count,"superseded_at":null}),
    )
}

pub(super) fn search(
    db: &Connection,
    project: &str,
    workflow: &str,
    query: &Value,
) -> Result<Value> {
    get(db, project, "", "workflows", workflow)?;
    let limit = query["limit"].as_u64().unwrap_or(25);
    let since = query["since"].as_u64().unwrap_or_default();
    let until = query["until"].as_u64().unwrap_or(253_402_300_800);
    let binding = query["binding"].as_str();
    let outcome = query["outcome"].as_str();
    let version = query["workflow_version"].as_str();
    if !(1..=100).contains(&limit)
        || !query["revision"].is_null()
        || since >= until
        || until > 253_402_300_800
        || binding.is_some_and(|b| !valid_label(b))
        || version.is_some_and(|v| identifier(v).is_err())
        || outcome.is_some_and(|s| !matches!(s, "complete" | "failed" | "cancelled" | "incomplete"))
    {
        return Err(invalid("Invalid trace history filter or page size"));
    }
    let token = query["cursor"].as_str();
    let Some(raw) = get_optional(db, project, workflow, STATE, "history")? else {
        if token.is_some() {
            return Err(invalid("Unknown trace cursor"));
        }
        return Ok(json!({"items":[],"next_cursor":null,"high_water":0}));
    };
    let state: Watermark = decode(&raw.to_string())?;
    let aad = digest(&json!([
        project, workflow, since, until, binding, outcome, version
    ]));
    let (water, upper) = match token {
        Some(text) => cursor::open(&state.key, text, aad.as_bytes())?,
        None => (state.offset, state.offset + 1),
    };
    if water > state.offset {
        return Err(invalid("Trace cursor is ahead of storage"));
    }
    let mut stmt=db.prepare(
        "SELECT s.value FROM platform_objects s WHERE s.project=?1 AND s.workflow=?2
        AND s.resource='trace_index' AND s.id<?3 AND coalesce(json_extract(s.value,'$.superseded_at'),?4+1)>?4
        AND json_extract(s.value,'$.accepted_at')>=?5 AND json_extract(s.value,'$.accepted_at')<?6
        AND (?7 IS NULL OR json_extract(s.value,'$.outcome')=?7)
        AND (?8 IS NULL OR json_extract(s.value,'$.workflow_version')=?8)
        AND (?9 IS NULL OR EXISTS(SELECT 1 FROM platform_objects f WHERE f.project=?1 AND f.workflow=?2
          AND f.resource='trace_events' AND json_extract(f.value,'$.binding')=?9
          AND json_extract(f.value,'$.event.run')=json_extract(s.value,'$.run')
          AND json_extract(f.value,'$.revision')<=json_extract(s.value,'$.revision')))
        ORDER BY s.id DESC LIMIT ?10")?;
    let mut items = stmt
        .query_map(
            params![
                project,
                workflow,
                position(upper),
                water as i64,
                since as i64,
                until as i64,
                outcome,
                version,
                binding,
                (limit + 1) as i64
            ],
            |row| row.get::<_, String>(0),
        )?
        .map(|raw| decode::<Value>(&raw?))
        .collect::<Result<Vec<_>>>()?;
    let next = if items.len() > limit as usize {
        items.pop();
        let last = required_str(items.last().expect("positive page"), "id")?
            .parse()
            .map_err(|_| Error::new("STORAGE_ERROR", "Invalid trace index"))?;
        Some(cursor::seal(&state.key, water, last, aad.as_bytes())?)
    } else {
        None
    };
    for item in &mut items {
        if let Some(row) = item.as_object_mut() {
            row.remove("id");
            row.remove("superseded_at");
        }
    }
    Ok(json!({"items":items,"next_cursor":next,"high_water":water}))
}
