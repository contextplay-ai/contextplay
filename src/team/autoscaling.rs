//! Bounded local worker slots above the existing PostgreSQL scheduler.
use super::*;
use tokio::{
    sync::{OwnedSemaphorePermit, Semaphore, watch},
    task::{JoinError, JoinHandle, JoinSet},
    time::{Duration, Instant},
};

const MAX_SLOTS: usize = 64;
const DEFAULT_SLOTS: usize = 8;
const SNAPSHOT_SWEEP: Duration = Duration::from_secs(60);
const FIRST_RETRY: Duration = Duration::from_millis(250);
const MAX_RETRY: Duration = Duration::from_secs(5);

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Policy {
    pub(super) enabled: bool,
    max_slots: Option<usize>,
    scale_up_step: usize,
    idle_ms: u64,
}

impl Default for Policy {
    fn default() -> Self {
        Self {
            enabled: false,
            max_slots: None,
            scale_up_step: 2,
            idle_ms: 5000,
        }
    }
}

impl Policy {
    pub(super) fn validate(&self, queue_running: i64) -> Result<()> {
        let ceiling = usize::try_from(queue_running).context("Invalid scheduler capacity")?;
        ensure!(
            ceiling > 0
                && self
                    .max_slots
                    .is_none_or(|slots| (1..=ceiling.min(MAX_SLOTS)).contains(&slots))
                && (1..=MAX_SLOTS).contains(&self.scale_up_step)
                && (1..=300_000).contains(&self.idle_ms),
            "Invalid autoscaling slot limits or idle delay"
        );
        Ok(())
    }

    fn limit(&self, queue_running: i64) -> usize {
        self.max_slots
            .unwrap_or(DEFAULT_SLOTS.min(queue_running as usize))
    }

    pub(super) fn public(&self, queue_running: i64) -> Value {
        json!({"enabled":self.enabled,"max_slots":self.limit(queue_running),
            "scale_up_step":self.scale_up_step,"idle_ms":self.idle_ms})
    }
}

// The token is owned by the idle pool, the claim attempt, or exactly one
// admitted job. Reserving it before querying PostgreSQL bounds local claims.
struct Slot {
    idle_since: Instant,
    _permit: OwnedSemaphorePermit,
}

impl Slot {
    fn acquire(permits: &Arc<Semaphore>, now: Instant) -> Option<Self> {
        Some(Self {
            idle_since: now,
            _permit: Arc::clone(permits).try_acquire_owned().ok()?,
        })
    }
}

struct LocalReservation {
    slot: Slot,
    extra_slots: Vec<Slot>,
    new_capacity: bool,
}

type JobResult = (Slot, Result<()>);

struct Pool {
    idle: Vec<Slot>,
    busy: JoinSet<JobResult>,
    permits: Arc<Semaphore>,
    limit: usize,
    step: usize,
    idle_delay: Duration,
    growth_at: Option<Instant>,
}

impl Pool {
    fn new(limit: usize, step: usize, idle_delay: Duration, now: Instant) -> Self {
        let permits = Arc::new(Semaphore::new(limit));
        let warm = Slot::acquire(&permits, now).expect("positive worker slot limit");
        Self {
            idle: vec![warm],
            busy: JoinSet::new(),
            permits,
            limit,
            step,
            idle_delay,
            growth_at: None,
        }
    }

    fn slots(&self) -> usize {
        self.idle.len() + self.busy.len()
    }

    fn emit(&self, state: &'static str) {
        eprintln!(
            "{}",
            json!({"event":"worker_pool","state":state,"slots":self.slots(),
                "busy":self.busy.len(),"max_slots":self.limit})
        );
    }

    fn reserve(&mut self, now: Instant) -> Option<LocalReservation> {
        if let Some(slot) = self.idle.pop() {
            return Some(LocalReservation {
                slot,
                extra_slots: Vec::new(),
                new_capacity: false,
            });
        }
        if self.growth_at.is_some_and(|when| now < when) {
            return None;
        }
        let slot = Slot::acquire(&self.permits, now)?;
        let extra_slots = (1..self.step)
            .map_while(|_| Slot::acquire(&self.permits, now))
            .collect();
        Some(LocalReservation {
            slot,
            extra_slots,
            new_capacity: true,
        })
    }

    fn give_back(&mut self, reserved: LocalReservation) {
        if !reserved.new_capacity {
            self.idle.push(reserved.slot);
        }
    }

    fn spawn(
        &mut self,
        team: Arc<Team>,
        admission: LocalReservation,
        reservation: queue::Reservation,
        poll: Duration,
    ) {
        let LocalReservation {
            mut slot,
            extra_slots,
            new_capacity,
        } = admission;
        self.busy.spawn(async move {
            let result = team.run_claim(reservation).await;
            slot.idle_since = Instant::now();
            (slot, result)
        });
        if new_capacity {
            let now = Instant::now();
            self.idle.extend(extra_slots);
            self.growth_at = Some(now + poll);
            self.emit("scaled");
        }
    }

    fn joined(&mut self, result: std::result::Result<JobResult, JoinError>, draining: bool) {
        let (slot, failed) = match result {
            Ok((slot, result)) => (Some(slot), result.is_err()),
            Err(_) => (Slot::acquire(&self.permits, Instant::now()), true),
        };
        if !draining && let Some(slot) = slot {
            self.idle.push(slot);
        }
        if failed {
            self.emit("error");
        }
    }

    fn shrink(&mut self, now: Instant) {
        let before = self.idle.len();
        let mut removable = self.slots().saturating_sub(1);
        self.idle.retain(|slot| {
            if removable > 0 && now.duration_since(slot.idle_since) >= self.idle_delay {
                removable -= 1;
                false
            } else {
                true
            }
        });
        if self.idle.len() != before {
            self.emit("scaled");
        }
    }

    fn idle_deadline(&self) -> Option<Instant> {
        if self.slots() <= 1 {
            return None;
        }
        self.idle
            .iter()
            .map(|slot| slot.idle_since + self.idle_delay)
            .min()
    }
}

fn interrupt() -> Result<(watch::Receiver<bool>, JoinHandle<()>)> {
    let (send, receive) = watch::channel(false);
    #[cfg(unix)]
    let wait = {
        use tokio::signal::unix::{SignalKind, signal};
        let mut term = signal(SignalKind::terminate())?;
        let mut int = signal(SignalKind::interrupt())?;
        async move {
            tokio::select! {
                _ = term.recv() => {},
                _ = int.recv() => {},
            }
        }
    };
    #[cfg(not(unix))]
    let wait = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    let task = tokio::spawn(async move {
        wait.await;
        let _ = send.send(true);
    });
    Ok((receive, task))
}

async fn stopping(stop: &mut watch::Receiver<bool>) {
    let _ = stop.wait_for(|stopped| *stopped).await;
}

/// Run the opt-in local coordinator. Only returned durable claims become tasks.
pub(super) async fn run(team: Arc<Team>) -> Result<()> {
    let policy = &team.settings.autoscaling;
    let poll = Duration::from_millis(team.settings.poll_ms);
    let mut pool = Pool::new(
        policy.limit(team.settings.queue.running),
        policy.scale_up_step,
        Duration::from_millis(policy.idle_ms),
        Instant::now(),
    );
    let scopes: Vec<_> = team.placement_epochs.keys().cloned().collect();
    let (mut stop, interrupt_task) = interrupt()?;
    let initial = tokio::select! {
        biased;
        _ = stopping(&mut stop) => None,
        connected = team.worker_db() => Some(connected),
    };
    let mut db = match initial {
        Some(Ok(client)) => Some(client),
        Some(Err(error)) => {
            interrupt_task.abort();
            return Err(error);
        }
        None => {
            pool.idle.clear();
            pool.emit("stopped");
            interrupt_task.abort();
            return Ok(());
        }
    };
    let mut next_claim = Instant::now();
    let mut next_recovery = Instant::now();
    let mut retry = FIRST_RETRY;
    pool.emit("ready");

    let mut outcome = Ok(());
    while !*stop.borrow() {
        if let Err(error) = team.key_guard.ensure_live() {
            pool.emit("error");
            outcome = Err(error);
            break;
        }
        while let Some(done) = pool.busy.try_join_next() {
            pool.joined(done, false);
        }
        let now = Instant::now();
        pool.shrink(now);
        if now >= next_recovery
            && let Some(client) = db.as_mut()
        {
            next_recovery = now + SNAPSHOT_SWEEP;
            // Recovery only removes abandoned files under durable intents.
            // Dropping its pre-commit transaction on shutdown leaves that
            // intent available to a later sweep and never reserves a job.
            tokio::select! {
                biased;
                _ = stopping(&mut stop) => break,
                _ = team.recover_snapshots(client, &scopes) => {},
            }
        }
        if *stop.borrow() {
            break;
        }
        if Instant::now() >= next_claim
            && let Some(slot) = pool.reserve(Instant::now())
        {
            if db.as_ref().is_none_or(Client::is_closed) {
                let connected = tokio::select! {
                    biased;
                    _ = stopping(&mut stop) => break,
                    connected = team.worker_db() => connected,
                };
                match connected {
                    Ok(client) => db = Some(client),
                    Err(error) if error.is::<queue::PolicyConflict>() => {
                        pool.give_back(slot);
                        pool.emit("error");
                        outcome = Err(error);
                        break;
                    }
                    Err(_) => {
                        pool.give_back(slot);
                        pool.emit("error");
                        next_claim = Instant::now() + retry.max(poll);
                        retry = (retry * 2).min(MAX_RETRY);
                        continue;
                    }
                }
            }
            let client = db.as_mut().expect("control connection established");
            match team.claim_with_shutdown(client, &mut stop).await {
                Ok(Some(reservation)) => {
                    // A signal racing the commit still drains this admitted job.
                    pool.spawn(Arc::clone(&team), slot, reservation, poll);
                    retry = FIRST_RETRY;
                }
                Ok(None) => {
                    pool.give_back(slot);
                    next_claim = Instant::now() + poll;
                    retry = FIRST_RETRY;
                }
                Err(_) => {
                    pool.give_back(slot);
                    pool.emit("error");
                    next_claim = Instant::now() + retry.max(poll);
                    retry = (retry * 2).min(MAX_RETRY);
                }
            }
            continue;
        }
        let now = Instant::now();
        let mut wake = if next_claim > now {
            next_claim
        } else {
            now + poll
        };
        if let Some(deadline) = pool.idle_deadline() {
            wake = wake.min(deadline);
        }
        if db.is_some() {
            wake = wake.min(next_recovery);
        }
        tokio::select! {
            biased;
            _ = stopping(&mut stop) => break,
            Some(done) = pool.busy.join_next(), if !pool.busy.is_empty() => pool.joined(done, false),
            _ = tokio::time::sleep_until(wake) => {},
        }
    }

    pool.idle.clear();
    pool.emit("draining");
    while let Some(done) = pool.busy.join_next().await {
        pool.joined(done, true);
    }
    drop(db);
    pool.emit("stopped");
    interrupt_task.abort();
    outcome
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn autoscaling_respects_scheduler_capacity_and_defaults() {
        let default = Policy::default();
        assert!(!default.enabled);
        assert_eq!(default.limit(3), 3);
        assert_eq!(default.limit(16), 8);
        default.validate(1).unwrap();
        for slots in [0, 5, 65] {
            let explicit = Policy {
                max_slots: Some(slots),
                ..Policy::default()
            };
            assert!(explicit.validate(4).is_err());
        }
        assert!(serde_yaml::from_str::<Policy>("unexpected: 1").is_err());
        assert!(
            Policy {
                scale_up_step: 0,
                ..Policy::default()
            }
            .validate(4)
            .is_err()
        );
        assert!(
            Policy {
                idle_ms: 0,
                ..Policy::default()
            }
            .validate(4)
            .is_err()
        );
    }

    #[test]
    fn autoscaling_releases_aged_idle_tokens_and_rolls_back_provisional_growth() {
        let now = Instant::now();
        let mut pool = Pool::new(4, 2, Duration::from_secs(5), now);
        let warm = pool.reserve(now).unwrap();
        assert!(!warm.new_capacity);
        let growth = pool.reserve(now).unwrap();
        assert!(growth.new_capacity);
        assert_eq!(growth.extra_slots.len(), 1);
        assert_eq!(pool.permits.available_permits(), 1);
        pool.give_back(growth);
        assert_eq!(pool.permits.available_permits(), 3);
        pool.give_back(warm);
        assert_eq!(pool.slots(), 1);
        pool.idle.push(Slot::acquire(&pool.permits, now).unwrap());
        pool.idle
            .push(Slot::acquire(&pool.permits, now + Duration::from_secs(4)).unwrap());
        pool.shrink(now + Duration::from_secs(5));
        assert_eq!(pool.slots(), 1);
        assert_eq!(pool.permits.available_permits(), 3);
        pool.shrink(now + Duration::from_secs(10));
        assert_eq!(pool.slots(), 1);
    }

    #[test]
    fn autoscaling_growth_waits_for_the_next_poll_and_clamps_the_step() {
        let now = Instant::now();
        let poll = Duration::from_millis(200);
        let mut pool = Pool::new(2, 4, Duration::from_secs(5), now);
        let only = pool.reserve(now).unwrap();
        pool.growth_at = Some(now + poll);
        assert!(pool.reserve(now).is_none());
        assert_eq!(pool.reserve(now + poll).unwrap().extra_slots.len(), 0);
        pool.give_back(only);
        assert_eq!(pool.slots(), 1);
    }

    #[tokio::test]
    async fn autoscaling_reaps_a_panicked_task_without_cancelling_its_sibling() {
        let now = Instant::now();
        let mut pool = Pool::new(2, 2, Duration::from_secs(5), now);
        let first = pool.reserve(now).unwrap().slot;
        let second = pool.reserve(now).unwrap().slot;
        let (finish, wait) = tokio::sync::oneshot::channel();
        pool.busy.spawn(async move {
            let _slot = first;
            panic!("synthetic job panic");
        });
        pool.busy.spawn(async move {
            wait.await.unwrap();
            (second, Ok(()))
        });
        assert!(pool.reserve(now).is_none());
        let failed = pool.busy.join_next().await.unwrap();
        assert!(matches!(&failed, Err(error) if error.is_panic()));
        pool.joined(failed, false);
        assert_eq!(pool.busy.len(), 1);
        finish.send(()).unwrap();
        let completed = pool.busy.join_next().await.unwrap();
        assert!(completed.is_ok());
        pool.joined(completed, false);
        assert!(pool.busy.is_empty());
    }
}
