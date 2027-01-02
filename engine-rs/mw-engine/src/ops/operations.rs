//! `engine/operations.py`: operation descriptions and owning modules, as data. Also the
//! controller's `help` response (`controller.py`), which lists them without opening the store.
//!
//! The tables mirror the Python ones name for name; `**TABLE` spreads are expanded in place, in
//! order. `help` is answered by the controller before any Context exists, so the owner below only
//! reproduces what `Context.call("help")` does in Python: no handler, `unknown_operation`.

use super::Owner;
use mw_store::{Error, Store};
use serde_json::{Map, Value, json};
use std::path::Path;

pub const OWNER: Owner = Owner {
    module: "operations",
    ops: &["help"],
    calls: &[],
    handle,
};

/// `Context.call("help", ...)`: not in the catalog.
pub fn handle(_c: &mut Store, _op: &str, _a: &Value) -> Result<Value, Error> {
    Err(Error::new("unknown_operation", "Try millwright --help"))
}

/// `DELIVERY_ENVIRONMENT` in operations.py, spreads expanded in place.
pub const DELIVERY_ENVIRONMENT: &[(&str, &str)] = &[
    (
        "operation.plan",
        "ticket,operation • inspect environment/check/test/verification/reproduction/delivery",
    ),
    (
        "environment.plan",
        "project or candidate[,requires,baseline] • preview fixture capabilities and readiness without launching",
    ),
    (
        "environment.prepare",
        "candidate[,requires,baseline] • start an independently checked disposable runtime",
    ),
    (
        "environment.reset",
        "environment,generation[,requires,baseline] • replace isolated runtime",
    ),
    (
        "environment.attest",
        "environment,generation • recheck source, isolation and data independently",
    ),
    (
        "environment.native",
        "environment,generation,argv • run a native command in an experimental sandbox",
    ),
    (
        "environment.stop",
        "environment • destroy disposable runtime",
    ),
];

/// `ECONOMY_REPLAY` in operations.py, spreads expanded in place.
pub const ECONOMY_REPLAY: &[(&str, &str)] = &[
    (
        "diagnostic.export",
        "Write private comparison {bundle,output} and return a detached SHA-256",
    ),
    (
        "diagnostic.replay",
        "Re-evaluate {file,sha256} on an isolated installation without importing authority",
    ),
    (
        "diagnostic.followup",
        "Read post-release outcomes for {bundle}",
    ),
    (
        "diagnostic.capture",
        "ticket,release,revision,count,queries,size — minimized stock diagnostic",
    ),
    (
        "reproduce",
        "diagnostic,base,candidate,[repo,sizes,latencies,runs,seed] or bundle — independent paired checkout replay",
    ),
];

/// `ECONOMY_EXCHANGE` in operations.py, spreads expanded in place.
pub const ECONOMY_EXCHANGE: &[(&str, &str)] = &[
    (
        "learning.publisher",
        "Get dedicated public key for route endorsements",
    ),
    (
        "learning.pin",
        "public,enabled,expected — grant or withdraw subscriber trust",
    ),
    (
        "learning.approve",
        "proposal,evaluation,expected — approve independently evaluated generic improvement",
    ),
    (
        "learning.export",
        "proposal,expected — sign a minimal route recommendation",
    ),
    (
        "learning.qualify",
        "envelope,ticket,baseline,candidate,cases, optional retry_suite for an interrupted trial — validate and run new local trials",
    ),
];

/// `ECONOMY_LEARN` in operations.py, spreads expanded in place.
pub const ECONOMY_LEARN: &[(&str, &str)] = &[
    (
        "learning.publisher",
        "Get dedicated public key for route endorsements",
    ),
    (
        "learning.pin",
        "public,enabled,expected — grant or withdraw subscriber trust",
    ),
    (
        "learning.approve",
        "proposal,evaluation,expected — approve independently evaluated generic improvement",
    ),
    (
        "learning.export",
        "proposal,expected — sign a minimal route recommendation",
    ),
    (
        "learning.qualify",
        "envelope,ticket,baseline,candidate,cases, optional retry_suite for an interrupted trial — validate and run new local trials",
    ),
    (
        "learning.register",
        "id,kind,baseline,candidate,metric,cases,until — authorize protected executable holdouts",
    ),
    (
        "learning.run",
        "id — execute both arms of an approved local evaluation suite",
    ),
    (
        "objective.set",
        "id,project,baseline,metric,cohort,denominator,source,window,min_sample,guardrails,privacy,stop,[grant,standing,target]",
    ),
    (
        "objective.record",
        "id,revision,events,[observation] — idempotent minimized backend observations, and how reading the source went",
    ),
    (
        "objective.result",
        "id,[revision,history] — current evidence, optional cumulative comparison",
    ),
    (
        "experiment.start",
        "id (objective),parameter,value,revision — authorized scoped intervention",
    ),
    (
        "experiment.evaluate",
        "id (experiment),pairs — controlled paired trial with independent evidence",
    ),
    (
        "experiment.expose",
        "id,expected,cohort,percent — record authorized decision and delivery ticket",
    ),
    ("experiment.reverse", "id,reason — withdraw decision"),
    (
        "learning.scan",
        "Reconcile local history, review triggers and delegated objectives",
    ),
    (
        "learning.add",
        "id,ticket,case,profile,due and either instruction or shared — optional guidance",
    ),
    (
        "learning.compare",
        "ticket,pairs,kind (route or guidance),candidate,[lesson] — assess blinded comparisons",
    ),
    (
        "learning.drift",
        "ticket,profile,pairs,tool — qualify against incumbent",
    ),
    (
        "learning.report",
        "project,surface,theme,expected,[first,current,intent] — investigate previous design outcome",
    ),
    (
        "learning.status",
        "project — outcome and telemetry coverage",
    ),
    (
        "learning.sharing",
        "enabled,expected — allow synthetic vocabulary only",
    ),
    ("learning.identity", "Return public verification key"),
    ("learning.propose", "topic — sign a generic synthetic case"),
    (
        "learning.trust",
        "public — trust a proposal verification key",
    ),
    (
        "learning.receive",
        "project,proposal — independently verify and deduplicate generic proposal",
    ),
];

/// `PUBLICATION` in operations.py, spreads expanded in place.
pub const PUBLICATION: &[(&str, &str)] = &[
    (
        "git.connect",
        "Register private Git boundary {id,project,repo,url,credential?,actions,expected?,zero_charge}",
    ),
    (
        "git.fetch",
        "Observe remote branch {id,expected}, advance private mirror only by fast-forward",
    ),
    (
        "git.publish",
        "Publish verified branch, preview review-only work {id,candidate,expected,previous?,route?,approve?}",
    ),
];

/// `GITHUB_APP` in operations.py, spreads expanded in place.
pub const GITHUB_APP: &[(&str, &str)] = &[
    (
        "github.inventory",
        "Read local App binding health, actions and permission limits {project}",
    ),
    (
        "github.setup",
        "Plan or authorize an enrolled repository {id,project,repo,app_id,installation_id,gateway,operation,actions,issue_ownership?,label?,hosted?,required_success?,required_steps?,approve?}",
    ),
    (
        "github.status",
        "Request a fresh GitHub App repository identity check {id}",
    ),
    (
        "github.disable",
        "Plan or disable one binding and its routes {id,approve?}",
    ),
];

/// `GITHUB_ACTIONS` in operations.py, spreads expanded in place.
pub const GITHUB_ACTIONS: &[(&str, &str)] = &[
    (
        "github.attempt",
        "Observe a completed push at a reviewed workflow revision {id,workflow,run,attempt,head,path,caller_sha256,groups}",
    ),
    (
        "github.reports",
        "Read pending incident reports and the confirmed count {id}",
    ),
    (
        "github.report",
        "Preview or report one incident on the matching issue {id,key,title,body,labels?,observed_attempt?,approve?}",
    ),
    (
        "github.comment",
        "Preview or append an issue comment {id,number,key,body,approve?}",
    ),
    (
        "github.issue",
        "Preview or apply an issue edit {id,number,changes:{title?,body?,state?},approve?}",
    ),
    (
        "github.checks",
        "Inspect GitHub checks, statuses, reviews and base protection {id,number}",
    ),
    (
        "github.observe",
        "Read PR timing metadata and optionally record local metrics {id,number,record?}",
    ),
    (
        "github.delivery",
        "Complete merged work with production evidence {id,number,merge,service,proof}",
    ),
    (
        "github.merge",
        "Preview or merge a verified factory branch {id,number,method?,baseline?,approve?}",
    ),
];

/// `ACCESS` in operations.py, spreads expanded in place.
pub const ACCESS: &[(&str, &str)] = &[
    (
        "access.grant",
        "Write private credential for {actor,ticket,attempt,actions,output,expires,environment?}",
    ),
    ("access.revoke", "Disable diagnostic access {id,expected}"),
];

/// `OUTSIDE` in operations.py.
pub const OUTSIDE: &[(&str, &str)] = &[
    (
        "outside.allow",
        "Preview or give a place outside its own key {id,projects,may?,source?,output?,expires?,expected?,approve?}. may is read or tickets. source true adds text from documents and code",
    ),
    (
        "outside.list",
        "List the places with a key, what each may do and when it was last used",
    ),
    (
        "outside.revoke",
        "Take away the key of one place {id,expected}",
    ),
    (
        "outside.projects",
        "With such a key: which projects it covers",
    ),
    (
        "outside.ask",
        "With such a key: ask what is known about a project {project?,query,limit?}",
    ),
    (
        "outside.tickets",
        "With such a key: list tickets of a project {project?,state?,offset?}. state is open or all",
    ),
    (
        "outside.open",
        "With such a key: open a ticket {project?,title,text,link?}",
    ),
];

/// `WORK` in operations.py, spreads expanded in place.
pub const WORK: &[(&str, &str)] = &[
    (
        "ticket.submit",
        "Capture {project,title,scope?,acceptance?,verification?,authorized?,edits?,rules?,dependencies?,risk?,budget?,execution?}",
    ),
    (
        "ticket.refine",
        "Inspect local investigation, implementation readiness and proof gaps without writing {ticket,project?,changes?,baseline?}",
    ),
    (
        "ticket.revise",
        "Refine {ticket,expected,changes,prd_revision?}",
    ),
    ("ticket.hold", "Set persistent {ticket,expected,hold}"),
    (
        "ticket.reject",
        "Decline a proposal {ticket,expected,reason}",
    ),
    (
        "ticket.timeline",
        "Inspect changes and evidence {ticket,after?,limit?}",
    ),
    ("ticket.cancel", "Cancel {ticket,expected,reason}"),
    ("status", "Read queue or {ticket}"),
    ("explain", "Eligibility snapshot {ticket}"),
    (
        "history",
        "Events {ticket?,after?,limit?} or the newest {tail}",
    ),
    (
        "pause",
        "Pause admissions {reason?:maintenance|emergency|review|storage|unknown}",
    ),
    ("resume", "Resume admissions"),
    (
        "configure",
        "Set {expected,autonomous?,slots?,local_slots?,incident_reserve?,routing?}",
    ),
    ("claim", "Reserve {ticket,expected?,worker?}"),
    ("run", "Run next eligible or {ticket,expected?,until?}"),
    (
        "suspend",
        "Save portable draft {attempt,fence,wait:{project,repo,commit,run,check,number}}",
    ),
    (
        "callback",
        "Record authoritative {project,repo,run,check,number,commit,result}",
    ),
    ("recover", "Reconcile expired leases and waits"),
    ("tick", "Reconcile and dispatch when enabled"),
    (
        "dispatch",
        "Work on the next ticket. The service calls this when tick answers start",
    ),
    (
        "foreman",
        "Inspect {ticket?}, consult {consult,project,tickets,profile} or delegate {assign,expected,advice?}",
    ),
    ("doctor", "Local health, qualification and audit"),
    ("commission", "Run qualification {worker?}"),
    ("export", "Export versioned redacted journal"),
];

/// `FRICTION` in operations.py, spreads expanded in place.
pub const FRICTION: &[(&str, &str)] = &[(
    "friction.review",
    "Classify one observed queue block {project,id,episode,expected,classification,evidence}",
)];

/// `METRICS` in operations.py, spreads expanded in place.
pub const METRICS: &[(&str, &str)] = &[
    (
        "metrics.catalog",
        "Available observations and units {project?}",
    ),
    (
        "metrics.status",
        "Inspect projection and optional peer coverage {project?}",
    ),
    (
        "metrics.scan",
        "Advance one bounded page of local observation history",
    ),
    (
        "metrics.otlp",
        "Render an OTLP JSON gauge snapshot {project?,metric,since?,until?}",
    ),
    (
        "metrics.query",
        "Read {project?,metric,since?,until?,filters?,group_by?,limit?,scope?,samples?}",
    ),
    (
        "metrics.compare",
        "Compare matching windows {project,metric,since,split,until,filters?,group_by?}",
    ),
    (
        "metrics.explain",
        "Local evidence for one observation {project,ref}",
    ),
    (
        "metrics.record",
        "Append scoped operator observations {project,source,events,complete?,feed?}",
    ),
    (
        "metrics.identity",
        "Get the controller public observation signing identity",
    ),
    (
        "metrics.share",
        "Grant export to a client controller {project,recipient,metrics,expected,enabled?}",
    ),
    (
        "metrics.export",
        "Sign the next observation page {project,recipient,ack?}",
    ),
    (
        "metrics.trust",
        "Enroll a scoped producer {project,source,producer,public,expected,...}",
    ),
    (
        "metrics.import",
        "Validate and record a signed observation page {project,envelope}",
    ),
];

/// `METRIC_OUTCOMES` in operations.py, spreads expanded in place.
pub const METRIC_OUTCOMES: &[(&str, &str)] = &[
    (
        "metrics.stops",
        "Installation pauses and declared emergencies per hundred starts {since?,until?}",
    ),
    (
        "metrics.timeline",
        "Observe one CI run {project,repository,run_id,attempt,offset?,limit?}",
    ),
    (
        "metrics.score",
        "Verified work per slot-hour {project,window,since?,until?,risk?,role?,basis?,scope?}",
    ),
    (
        "metrics.allocate",
        "Divide a documented fixed bill across occupied and idle slot time",
    ),
    (
        "metrics.reconcile",
        "Resolve provider totals {project,provider,period}",
    ),
    (
        "metrics.deployment",
        "Record an evidenced production rollout and incident clocks",
    ),
    (
        "metrics.intervals",
        "Union wait and observed worker intervals for a ticket {project,ticket,slot,id,wait,idle,reused}",
    ),
    (
        "metrics.history",
        "Read compact local totals for expired detail {project,metric}",
    ),
];

/// `IMPROVEMENT` in operations.py, spreads expanded in place.
pub const IMPROVEMENT: &[(&str, &str)] = &[
    (
        "improvement.next",
        "Inspect outcomes, costs, uncertainty and resumable trials {project,since?}",
    ),
    (
        "improvement.plan",
        "Preview or bind protected route comparison {project,ticket,metric,ref,hypothesis,baseline,candidate,score,cases,grant,repeats?,minimum?,approve?}",
    ),
    (
        "improvement.run",
        "Evaluate the next held-out case {id,expected}",
    ),
    (
        "improvement.withdraw",
        "Cancel outstanding work or remove this trial's route preference {id,expected}",
    ),
];

/// `FEEDBACK` in operations.py, spreads expanded in place.
pub const FEEDBACK: &[(&str, &str)] = &[
    (
        "feedback.usage",
        "Append disjoint external counters {ticket,stage,stream,model,start,end}",
    ),
    (
        "feedback.plan",
        "Predict first-pass success before claim {ticket,revision,profile,probability,tokens,expected?,endpoint?}",
    ),
    (
        "feedback.report",
        "Measure observed calibration, repair and coverage gaps {project,ticket?}",
    ),
    (
        "handoff.note",
        "Append a safe decision or observation {ticket,revision,kind,summary,evidence,session,share?}",
    ),
    (
        "handoff.packet",
        "Reconstruct a ticket snapshot for a fresh session {ticket}",
    ),
];

/// `PROSPECTIVE` in operations.py, spreads expanded in place.
pub const PROSPECTIVE: &[(&str, &str)] = &[
    (
        "effort.start",
        "Freeze a prediction on an unused ticket {ticket,revision,group,mark,tokens,probability}",
    ),
    (
        "effort.advance",
        "Checkpoint, pause or seal one measured interval {ticket,expected,action,mark,tree?,build?}",
    ),
    (
        "effort.resume",
        "Review the paused packet before continuing {ticket,expected,packet,mark,probability,note}",
    ),
    (
        "effort.abandon",
        "Close an incomplete measurement without erasing receipts {ticket,expected}",
    ),
    (
        "effort.report",
        "Recheck delivery, forecast error and continuation evidence {project,ticket?}",
    ),
];

/// `ROUTE_STUDY` in operations.py, spreads expanded in place.
pub const ROUTE_STUDY: &[(&str, &str)] = &[
    (
        "routing.fit",
        "Freeze paired model choices before revealing outcomes {project,id,baseline,unit,train,holdout}",
    ),
    (
        "routing.study",
        "Read back the frozen choices and any scored comparison {project,id}",
    ),
    (
        "routing.score",
        "Score the entire frozen cohort once {project,id,plan,results}",
    ),
];

/// `READINESS` in operations.py, spreads expanded in place.
pub const READINESS: &[(&str, &str)] = &[
    (
        "product.discover",
        "Inventory observed signals, outcomes and attribution gaps {project}",
    ),
    (
        "mission.set",
        "Declare {project,id,title,needs,expected?}. Use expected to replace a revision",
    ),
    (
        "mission.retire",
        "Stop monitoring {project,id,expected} without deleting evidence",
    ),
    (
        "mission.status",
        "Read current evidence and next actions {project,id?,guardrails?:bool}",
    ),
    (
        "mission.portfolio",
        "Read outstanding human and agent actions across local projects",
    ),
    (
        "mission.scan",
        "Reconcile private, unapproved repair proposals {project}",
    ),
];

/// `CAPABILITIES` in operations.py, spreads expanded in place.
pub const CAPABILITIES: &[(&str, &str)] = &[
    (
        "capability.inventory",
        "Review operation coverage and possible sources {project}",
    ),
    (
        "capability.bind",
        "Choose evidence {project,id,environment,source,expected?}. Use kind none to disconnect",
    ),
    (
        "capability.observe",
        "Verify an external gateway's signed operation receipt {data,signature}",
    ),
];

/// `KNOWLEDGE` in operations.py, spreads expanded in place.
pub const KNOWLEDGE: &[(&str, &str)] = &[
    (
        "project.create",
        "Seed private main from shipped example {id,policy?,missions?,issue_ownership?}",
    ),
    (
        "project.adopt",
        "Inventory local Git {id,repos:{name:path},branch?,policy?,missions?,issue_ownership?,preserved_assets?}",
    ),
    (
        "project.refresh",
        "Fetch explicitly authorized source advances {project,expected,branch_rules?}",
    ),
    ("discover", "List local repository metadata {paths:[]}"),
    (
        "ontology.impact",
        "Traverse scoped linked terms, consumers, work and evidence {project,id}",
    ),
    (
        "project.policy",
        "Replace owner-controlled policy {project,expected,policy}",
    ),
    (
        "ontology.rebuild",
        "Restore missing curated pages from verified history and regenerate the source index {project}",
    ),
    (
        "project.inventory",
        "Committed manifest locations {project,repo,kind,offset?}",
    ),
    ("ontology.index", "Rebuild revision index {project}"),
    (
        "ontology.search",
        "Retrieve source and facts {project,query,scope?,limit?}",
    ),
    (
        "ontology.ask",
        "Ask what is known, without internal details, for an agent anywhere {project,query,limit?}",
    ),
    (
        "ontology.put",
        "Define {project,id,scope,aliases,meaning,links?,source,expected?}",
    ),
    (
        "ontology.validate",
        "Check references and competing claims {project}",
    ),
    (
        "intent.inspect",
        "Read scoped evidence, decisions and unresolved questions {project,rule}",
    ),
    (
        "intent.reconcile",
        "Refresh a configured decision request {project,rule}",
    ),
    (
        "claim.record",
        "Evidence {project,rule,scope,value,source,confidence,kind}",
    ),
    (
        "decision.ask",
        "Persist scoped {project,rule,scope,tickets,audience,question,fields,options,recommendation,evidence}",
    ),
    (
        "decision.answer",
        "Bind {question,expected,answer:{...},rationale?,respondent_kind?:human|agent|unknown}",
    ),
    (
        "decision.revise",
        "Supersede {rule,expected,answer,rationale,withdraw?}",
    ),
    (
        "prd.put",
        "Version {id,project,problem,success,requirements,exclusions,scope,acceptance,recovery,expected?}",
    ),
    ("prd.coverage", "List uncovered claims and exclusions {id}"),
    ("context", "Build current assignment context {ticket,role?}"),
];

/// `AGENTS` in operations.py, spreads expanded in place.
pub const AGENTS: &[(&str, &str)] = &[
    (
        "profile.probe",
        "Check native login status in authorized Docker account {id}",
    ),
    (
        "profile.inspect",
        "Discover installed clients {provider:codex|claude|offline|external}",
    ),
    (
        "profile.put",
        "Enroll approved profile {id,provider,image,argv?,model?,expires,authorized,network?,volume?,response_edits?}",
    ),
    (
        "workspace.storage",
        "Verify compact or expanded settled checkout {attempt,mode,reserve?,approve?}",
    ),
    (
        "workspace.recover",
        "Preview or rebuild missing settled checkouts {attempt,checkpoint?,approve?}",
    ),
    ("workspace.list", "Inspect attempt locations {ticket?}"),
    ("logs", "Read scoped journal {attempt}"),
    ("shell.clone", "Copy a diagnostic tree {attempt}"),
    (
        "preview",
        "Temporary private preview of {environment,generation,ttl?}",
    ),
];

/// `WORKER_CAPACITY` in operations.py, spreads expanded in place.
pub const WORKER_CAPACITY: &[(&str, &str)] = &[(
    "worker.capacity",
    "Preview one spare for waiting work {ticket,expected,primary,spare,mib,prior?,study?}",
)];

/// `WORKER_TRANSFER` in operations.py, spreads expanded in place.
pub const WORKER_TRANSFER: &[(&str, &str)] = &[
    ("worker.pull", "Lease authorized remote work"),
    (
        "worker.checkout",
        "Lease opted-in bounded source transfer {ticket,expected,mib}",
    ),
    (
        "worker.chunk",
        "Read a current checkout by {attempt,fence,manifest,index}",
    ),
    (
        "worker.return",
        "Submit fenced remote patch and optional shadow prediction",
    ),
    ("worker.heartbeat", "Inspect generation and lease"),
];

/// `SIGNALS` in operations.py, spreads expanded in place.
pub const SIGNALS: &[(&str, &str)] = &[
    (
        "integrations.plan",
        "Resolve route ownership {id,project,provider,origin?,actions,credential?,target?,hosted?,repo?,issue_ownership?,label?}",
    ),
    (
        "integrations.configure",
        "Apply route with consent, expected revision and project allowlist",
    ),
    (
        "integrations.status",
        "Inspect connectors and their last sync",
    ),
    (
        "integrations.discover",
        "List configured routes, trusted issue lists and observed source files {project}",
    ),
    ("integrations.remove", "Disable owned route {id,expected}"),
    (
        "integrations.sync",
        "Poll all pages {id,open_only?} and reconcile previously imported issues",
    ),
    (
        "integrations.handoff",
        "Move a GitHub intake route to a verified replacement {from_route,id,approve?}",
    ),
    (
        "integrations.test",
        "Check connection and authentication {id}",
    ),
    (
        "integrations.send",
        "Request scoped outbound effect {route,key,action,body}",
    ),
    (
        "effects.reconcile",
        "Read back uncertain delivery {effect,kind?:effect|git_effect|github_effect,body?,changes?,method?}",
    ),
    (
        "signals.accept",
        "Verify relay signature {route,envelope,signature}",
    ),
    ("signals.local", "Ingest private event {project,id,payload}"),
    (
        "signals.batch",
        "Ingest local events {project,events:[{id,payload}]}",
    ),
    (
        "chat.receive",
        "Authenticate relay command {route,envelope,signature}",
    ),
    (
        "chat.notify",
        "Notify bound audience {route,question,thread?}",
    ),
];

/// `DELIVERY` in operations.py, spreads expanded in place.
pub const DELIVERY: &[(&str, &str)] = &[
    ("git.prepare", "ticket,attempt • create anchored worktrees"),
    (
        "git.commit",
        "ticket,attempt • scope check and commit a candidate",
    ),
    (
        "git.land",
        "candidate[,defer_release|exception=waiver.run] • advance each trunk with compare-and-swap",
    ),
    ("git.pr", "candidate • inspect review package"),
    ("git.prune", "attempt • remove clean, merged worktrees only"),
    (
        "check.baseline",
        "project • run registered local checks on current heads without a ticket or release",
    ),
    ("check.plan", "ticket • resolve executor plan and controls"),
    (
        "check.edit",
        "attempt[,stage=edit|staged|push] • fast feedback without remote execution",
    ),
    (
        "check.run",
        "candidate[,fresh] • independently package and verify",
    ),
    (
        "check.exception",
        "candidate,reason,expires • record an exception without granting promotion",
    ),
    (
        "check.show",
        "candidate • protected report and check history",
    ),
    (
        "release.history",
        "project,baseline[,accept=paths] • inspect the measured upstream range for a local source archive, and name what in it is broken on purpose",
    ),
    (
        "release.request",
        "project,expected,pins,authorized,[history] • queue a release of the exact current heads without edits",
    ),
    ("release.run", "candidate • promote verified artifact"),
    (
        "check.post_deploy",
        "release • verify one outstanding canary check against its signed deployment",
    ),
    (
        "release.observe",
        "release,event,samples,errors,p95,duplicates,healthy • canary verdict",
    ),
    (
        "release.rollback",
        "release • explicit application recovery",
    ),
    (
        "release.cancel_unsent",
        "release,expected • cancel an unstarted remote canary reservation without a target write",
    ),
    (
        "release.list",
        "project • inspect manifests, receipts and exposure",
    ),
    (
        "release.readback",
        "release • verify signature and actual target",
    ),
    (
        "release.reconcile",
        "release • confirm previously staged delivery after a lost acknowledgement",
    ),
    ("release.preview", "release,path • isolated local HTTP GET"),
    (
        "release.gateway",
        "project,subject,output[,ttl,synthetic_booking] • issue private local gateway",
    ),
    ("release.revoke", "gateway • revoke a local serving session"),
    (
        "release.entitle",
        "release,subject,audience,expected • revise a serving audience without rebuilding",
    ),
    ("release.stop", "project • stop local product containers"),
    (
        "release.correct",
        "release,note,expected[,change,audience] • append a verified editorial correction",
    ),
    (
        "notes.feed",
        "project[,release,audience] • current and past customer notes",
    ),
    (
        "notes.publish",
        "project,destination,draft,format,audience • explicit opt-in distribution",
    ),
    (
        "notes.compensate",
        "release,receipt • separately authorized withdrawal notice",
    ),
    (
        "notes.draft",
        "project[,audience,format] • prepare unsent copy",
    ),
    (
        "operation.plan",
        "ticket,operation • inspect environment/check/test/verification/reproduction/delivery",
    ),
    (
        "environment.plan",
        "project or candidate[,requires,baseline] • preview fixture capabilities and readiness without launching",
    ),
    (
        "environment.prepare",
        "candidate[,requires,baseline] • start an independently checked disposable runtime",
    ),
    (
        "environment.reset",
        "environment,generation[,requires,baseline] • replace isolated runtime",
    ),
    (
        "environment.attest",
        "environment,generation • recheck source, isolation and data independently",
    ),
    (
        "environment.native",
        "environment,generation,argv • run a native command in an experimental sandbox",
    ),
    (
        "environment.stop",
        "environment • destroy disposable runtime",
    ),
    (
        "schema.evolve",
        "project,table,key,old,new,action • expand/backfill/switch/retire",
    ),
];

/// `GUARDRAILS` in operations.py.
pub const GUARDRAILS: &[(&str, &str)] = &[
    (
        "quality.guardrails",
        "Read which needs a project has covered, how that is known and what to do next {project}",
    ),
    (
        "guardrail.look",
        "Write a folder an agent can examine the project from: questions, what is known and the source \
         {project,output,all?}",
    ),
    (
        "guardrail.record",
        "Record that agent's report. Keeps each answer that holds up {project,report}",
    ),
    (
        "guardrail.history",
        "Read how the project's own checks really ran, with the access its GitHub App has, or record \
         what millwright ci history found {project,repositories?}",
    ),
    (
        "guardrail.watch",
        "Let an approved agent examine the project by itself, within limits \
         {project,profile,revision,until,limit,seconds,expected?} or {project,stop:true}",
    ),
    (
        "guardrail.assess",
        "Record an answer with evidence {project,question,state,why,evidence?,importance?,options?,\
         objectives?,ask_client?,ask?,replaces?,respondent_kind?,expected?}",
    ),
    (
        "guardrail.correct",
        "Record what a person said about an answer. A later look cannot replace it \
         {project,question,state,said,look_for?:[name],shared?,until?,expected?}",
    ),
    (
        "guardrail.choose",
        "Record the client's pick or none. A measure with a baseline becomes an objective. Anything else \
         opens unapproved work only. A pick that lets a pipeline check wait needs a chosen level that \
         allows it {project,question,option,expected,why?,respondent_kind?}",
    ),
];

/// `INTAKE` in operations.py.
pub const INTAKE: &[(&str, &str)] = &[
    (
        "intake.status",
        "Read whether a newcomer could run this project, what is missing and what to do next {project}",
    ),
    (
        "intake.past",
        "List where the project's tickets and pull requests are, and the finished changes that name one {project}",
    ),
    (
        "intake.tasks",
        "Choose finished work for new sessions to try {project,session,tasks:[{id,repo,done,ask} or {id,repo,at,did,ask}],drop?:[id],expected?}",
    ),
    (
        "intake.begin",
        "Give a session new to this project its next task in a folder {project,session,output}",
    ),
    (
        "intake.attempt",
        "Record an attempt before anyone shows the session more {round,expected,report} or {round,expected,task,summary,guesses:[text],patch?}",
    ),
    (
        "intake.compare",
        "Write a folder for a grader: the attempts beside the finished work {round,output}",
    ),
    (
        "intake.grade",
        "Record how another session judged them {round,expected,session,report} or {...,results:[{task,result:done|failed|blocked,wrong:[{guess,truth}],note?}]}",
    ),
    (
        "intake.repair",
        "Write a folder for the session that tried: its grade, the pages and the answers {round,output}",
    ),
    (
        "intake.finish",
        "Record drafts and questions {round,expected,report} or {round,expected,ready,files?:[{repo,path,text|null,why,sources}],questions?:[{id,ask,matters,importance,kind?:fact|access|tool,guess?,looked?,reopen?} or {id,withdraw,sources?}],read?:[text],not_read?:[{place,why}]}. Close a lost round with {round,expected,abandoned}",
    ),
    (
        "intake.sheet",
        "Write open questions as a spreadsheet {project,output?}",
    ),
    (
        "intake.answer",
        "Record what people said {project,file} or {project,answers:[{id,version,by,answer?,importance?,replace?}]}",
    ),
    (
        "intake.propose",
        "Write drafts for an ordinary reviewed change {project,output}. Edits no repository",
    ),
    (
        "intake.settle",
        "Say the repository's version of a page is right and drop the draft {project,files:[repo/path],why,checked?}",
    ),
    (
        "intake.note",
        "Say whether finished work changed what is written {project,ticket,result:nothing|updated,why}",
    ),
];

/// `QUALITY` in operations.py, spreads expanded in place.
pub const QUALITY: &[(&str, &str)] = &[
    (
        "guidance.selection",
        "Inspect optional lesson selection {project,attempt,offset?}",
    ),
    (
        "guidance.audit",
        "Review project instructions, harness patterns and observed usage {project}",
    ),
    (
        "quality.inventory",
        "Read committed Git controls without execution {path,ref?} or {project}",
    ),
    ("quality.packs", "List opt-in static checks"),
    ("quality.prove", "Run paired controls {pack}"),
    (
        "quality.scan",
        "Measure project sources {project,phase?,pins?}",
    ),
    (
        "quality.review",
        "Label a scan {project,scan,rule,defects,covered?,review_seconds?,reference,expected}",
    ),
    (
        "quality.evaluate",
        "Compare one rule against history and held-out cases {project,rule}",
    ),
    (
        "quality.retire",
        "Move a proven rule to shadow {project,rule,proof,expected}",
    ),
    (
        "quality.restore",
        "Restore enforcement {project,rule,expected}",
    ),
];

/// `ECONOMY` in operations.py, spreads expanded in place.
pub const ECONOMY: &[(&str, &str)] = &[
    (
        "quote",
        "project,title,[scope,profile] — forecast without implementation",
    ),
    (
        "cost.policy",
        "id (factory/project),[mode,limits,prices,estimator,expected]",
    ),
    (
        "cost.list",
        "[ticket] — attempts with quotas, route and settlement",
    ),
    (
        "cost.usage",
        "attempt,source,usage — append unique measured receipt or correction",
    ),
    (
        "cost.routes",
        "project,baseline,candidate,[ticket] — matched first-route sequences through acceptance",
    ),
    (
        "cost.results",
        "ticket,[family] — actual coverage, forecast and variance",
    ),
    (
        "capacity.measure",
        "id,rows,demand,expected — measure floor, throughput and startup on local inventory jobs",
    ),
    (
        "capacity.import",
        "id,job,rows — run local bounded deduplicating product import",
    ),
    (
        "capacity.set",
        "id,project,floor,max,rate,startup,cooldown,[splittable,freshness] — local import controller",
    ),
    (
        "capacity.sample",
        "id,[arrival,remaining,deadline,saturation,healthy,at] — adjust capacity with an optional observation time",
    ),
    (
        "diagnostic.export",
        "Write private comparison {bundle,output} and return a detached SHA-256",
    ),
    (
        "diagnostic.replay",
        "Re-evaluate {file,sha256} on an isolated installation without importing authority",
    ),
    (
        "diagnostic.followup",
        "Read post-release outcomes for {bundle}",
    ),
    (
        "diagnostic.capture",
        "ticket,release,revision,count,queries,size — minimized stock diagnostic",
    ),
    (
        "reproduce",
        "diagnostic,base,candidate,[repo,sizes,latencies,runs,seed] or bundle — independent paired checkout replay",
    ),
    (
        "learning.publisher",
        "Get dedicated public key for route endorsements",
    ),
    (
        "learning.pin",
        "public,enabled,expected — grant or withdraw subscriber trust",
    ),
    (
        "learning.approve",
        "proposal,evaluation,expected — approve independently evaluated generic improvement",
    ),
    (
        "learning.export",
        "proposal,expected — sign a minimal route recommendation",
    ),
    (
        "learning.qualify",
        "envelope,ticket,baseline,candidate,cases, optional retry_suite for an interrupted trial — validate and run new local trials",
    ),
    (
        "learning.register",
        "id,kind,baseline,candidate,metric,cases,until — authorize protected executable holdouts",
    ),
    (
        "learning.run",
        "id — execute both arms of an approved local evaluation suite",
    ),
    (
        "objective.set",
        "id,project,baseline,metric,cohort,denominator,source,window,min_sample,guardrails,privacy,stop,[grant,standing,target]",
    ),
    (
        "objective.record",
        "id,revision,events,[observation] — idempotent minimized backend observations, and how reading the source went",
    ),
    (
        "objective.result",
        "id,[revision,history] — current evidence, optional cumulative comparison",
    ),
    (
        "experiment.start",
        "id (objective),parameter,value,revision — authorized scoped intervention",
    ),
    (
        "experiment.evaluate",
        "id (experiment),pairs — controlled paired trial with independent evidence",
    ),
    (
        "experiment.expose",
        "id,expected,cohort,percent — record authorized decision and delivery ticket",
    ),
    ("experiment.reverse", "id,reason — withdraw decision"),
    (
        "learning.scan",
        "Reconcile local history, review triggers and delegated objectives",
    ),
    (
        "learning.add",
        "id,ticket,case,profile,due and either instruction or shared — optional guidance",
    ),
    (
        "learning.compare",
        "ticket,pairs,kind (route or guidance),candidate,[lesson] — assess blinded comparisons",
    ),
    (
        "learning.drift",
        "ticket,profile,pairs,tool — qualify against incumbent",
    ),
    (
        "learning.report",
        "project,surface,theme,expected,[first,current,intent] — investigate previous design outcome",
    ),
    (
        "learning.status",
        "project — outcome and telemetry coverage",
    ),
    (
        "learning.sharing",
        "enabled,expected — allow synthetic vocabulary only",
    ),
    ("learning.identity", "Return public verification key"),
    ("learning.propose", "topic — sign a generic synthetic case"),
    (
        "learning.trust",
        "public — trust a proposal verification key",
    ),
    (
        "learning.receive",
        "project,proposal — independently verify and deduplicate generic proposal",
    ),
];

/// `OPS` in operations.py, spreads expanded in place.
pub const OPS: &[(&str, &str)] = &[
    (
        "provision",
        "Reconcile installation {config,host?} over pinned SSH or locally",
    ),
    (
        "preflight",
        "Report host compatibility, encryption, pressure and restart prerequisites",
    ),
    (
        "invite",
        "Create single-use invitation {id,output,ttl?,roles?,slots?}",
    ),
    (
        "join",
        "Redeem invitation via restricted SSH or locally {file,output}",
    ),
    ("worker.revoke", "Fence worker {id}"),
    (
        "worker.reach",
        "Let the factory run sessions on another machine {id,host,slots?,expected?} or stop that {id,enabled:false}",
    ),
    (
        "credential.grant",
        "Enroll local file or Bitwarden {ref,file,project,action,expires,actors,bitwarden?,url?,ticket?}",
    ),
    (
        "credential.revoke",
        "Invalidate grant and unlink credential {ref}",
    ),
    (
        "credential.use",
        "Broker scoped authenticated GET {ref,action,project,ticket?}",
    ),
    (
        "schedule.record",
        "Record {id,stage:expected|started|progress|success|empty|failed,due?,time?,blocked?}",
    ),
    (
        "health",
        "Reconcile monitors and jobs {heartbeat?,max_backup_age?,disk_floor?}",
    ),
    (
        "health.configure",
        "Set {expected,max_bytes?,disk_floor?,log_bytes?,controller?,max_idle?,max_cache_age?,max_backup_age?}",
    ),
    (
        "health.refresh",
        "Reconcile configured storage admission hold {deep?}",
    ),
    (
        "backup.receipt",
        "Look up an owner export without retry {op:backup|backup.staged,request,args}",
    ),
    (
        "backup.staged",
        "Encrypted backup on Linux {recipient,output,scratch:{directory,device,inode,limit,reserve},material?:{limit,reserve},rehearsal?,expansion?:{limit}}",
    ),
    (
        "backup",
        "Consistent encrypted snapshot {recipient,output,[rehearsal:{recipient,output}]}",
    ),
    (
        "archive",
        "Copy evidence or reclaim unreferenced bytes {hash,apply?,restore?}",
    ),
    ("restore", "Fresh host only {file,identity,sha256}"),
    (
        "restore.checked",
        "Require the frozen event history before writer transfer {file,identity,sha256,snapshot_audit:{count,head}}",
    ),
    (
        "offboard",
        "Revoke, export and retire writer {recipient,output,instance,retain_until?}",
    ),
    (
        "update",
        "Pull platform feed {prefix,feed,channel?,stage_only?}",
    ),
    (
        "platform.rollback",
        "Switch to previous healthy platform {prefix}",
    ),
    ("platform.status", "Read installed platform state {prefix}"),
    (
        "project.migrate",
        "Inspect Lisa roots {from:lisa,roots:[path],issue_ownership?,summary?} or {apply|resume|status|rollback:plan-id}",
    ),
    (
        "migration.callback",
        "Gate writer callback {id,generation,source,key}",
    ),
];

/// `EXECUTION` in operations.py, spreads expanded in place.
pub const EXECUTION: &[(&str, &str)] = &[
    (
        "execution.plan",
        "Preview local check providers and exclusions {project|ticket}",
    ),
    (
        "execution.configure",
        "Preview or qualify local providers {expected,settings,approve?}",
    ),
    (
        "execution.sandbox",
        "Preview or run a fresh offline command {candidate,argv,approve?}",
    ),
    (
        "execution.compare",
        "Preview or run a bounded offline comparison {verification,check,challenger,seconds,approve?}",
    ),
];

/// `ASSURANCE` in operations.py, spreads expanded in place.
pub const ASSURANCE: &[(&str, &str)] = &[
    (
        "check.predict",
        "Preview or seal a shadow forecast before verification {candidate,scope?,choices?}",
    ),
    (
        "check.calibration",
        "Compare forecasts to first-run results and confirmed escapes {project}",
    ),
    (
        "assurance.plan",
        "Read the client quality policy, placements, debt and ratchets {project|ticket}",
    ),
    (
        "assurance.configure",
        "Preview or approve the client quality policy {project,expected,settings,clear?,approve?}; expected is the assurance record revision",
    ),
    (
        "check.debt",
        "List deferred checks per deployed release {project}",
    ),
    (
        "check.periodic",
        "Run deferred checks on the active release and trace failures {project,check?}",
    ),
];

/// `CODE_REVIEW` in operations.py, spreads expanded in place.
pub const CODE_REVIEW: &[(&str, &str)] = &[
    (
        "review.request",
        "Prepare private pinned diffs and base rules for the selected reviewer {candidate}",
    ),
    (
        "review.status",
        "Inspect independent review coverage before integration {candidate}",
    ),
    (
        "review.record",
        "Verify and retain one signed review {candidate,data,signature}",
    ),
];

/// `PROJECT_EXTEND` in operations.py.
pub const PROJECT_EXTEND: &[(&str, &str)] = &[(
    "project.extend",
    "Add one repository to a project. Without approve it only shows what will happen \
     {project,expected,name,path?,source?,policy?,approve?}",
)];

/// `TICKET_START` in operations.py.
pub const TICKET_START: &[(&str, &str)] = &[
    (
        "start.show",
        "Read which tickets may start without their own approval, the limits, what the others wait for, how often people were needed, what another agent found in finished changes and which checks were made faster {project}",
    ),
    (
        "start.set",
        "Preview or approve one standing yes for a project's tickets {project,expected,tickets:everything|chosen|ask,limits?:{ticket_seconds,ticket_cash,day_tickets,day_seconds,day_cash,chain},ready?:[status or label],hold?:[status or label],authors?:[login],agent?:{profile,revision,until,seconds},look?:true|false,faster_checks?:true|false,tell?:{ask,open:true|{private_lists:[ID]},working,person,done},waiting?:leave|include,approve?}",
    ),
];

/// `LANES` in operations.py: delivery lanes (engine/lanes.py), served by Python.
pub const LANES: &[(&str, &str)] = &[
    (
        "lanes.adopt",
        "Preview or adopt with a branch assessment {project,expected:0,settings,rules?,approve?}",
    ),
    (
        "lanes.configure",
        "Preview or approve a delivery policy {project,expected,lanes,rules?,approve?}",
    ),
    (
        "lanes.submit",
        "Open an unapproved ticket on a chosen target {project,expected,lane,ticket}",
    ),
    (
        "lanes.grant",
        "Preview or authorize this exact ticket on its branch {project,lane,ticket,expected,production,approve?}",
    ),
    (
        "lanes.bind",
        "Preview or assign a port to a synced issue {project,ticket,expected,issue,issue_expected,approve?}",
    ),
    (
        "lanes.confirm",
        "Review a reopened source for pending ports {project,lane,ticket,expected,production,reason,approve?}",
    ),
    (
        "lanes.waive",
        "Preview or waive an unlanded obligation {project,ticket,expected,reason,approve?}",
    ),
    (
        "lanes.readiness",
        "Read one project’s policy drift and outstanding ports {project}",
    ),
    (
        "lanes.status",
        "Read delivery targets and unresolved ports {project,ticket?}",
    ),
    (
        "lanes.assess",
        "Inspect adoption evidence without choosing a target {project,rules?}",
    ),
];

/// `HANDLERS`: owning module, then its operations and descriptions.
pub const HANDLERS: &[(&str, &[(&str, &str)])] = &[
    ("project_extend", PROJECT_EXTEND),
    ("ticket_start", TICKET_START),
    ("lanes", LANES),
    ("assurance", ASSURANCE),
    ("code_review", CODE_REVIEW),
    ("execution", EXECUTION),
    ("publication", PUBLICATION),
    ("github_app", GITHUB_APP),
    ("github_actions", GITHUB_ACTIONS),
    ("access", ACCESS),
    ("outside", OUTSIDE),
    ("work", WORK),
    ("friction", FRICTION),
    ("metrics", METRICS),
    ("metric_outcomes", METRIC_OUTCOMES),
    ("improvement", IMPROVEMENT),
    ("feedback", FEEDBACK),
    ("prospective", PROSPECTIVE),
    ("route_study", ROUTE_STUDY),
    ("readiness", READINESS),
    ("capabilities", CAPABILITIES),
    ("knowledge", KNOWLEDGE),
    ("agents", AGENTS),
    ("worker_transfer", WORKER_TRANSFER),
    ("worker_capacity", WORKER_CAPACITY),
    ("signals", SIGNALS),
    ("delivery", DELIVERY),
    ("quality", QUALITY),
    ("guardrails", GUARDRAILS),
    ("intake", INTAKE),
    ("economy", ECONOMY),
    ("ops", OPS),
];

/// `core.catalog()`: every operation of an installed owner (`engine/<module>.py` exists under
/// `root`), as `(op, module, description)` in table order; a later duplicate replaces an earlier one.
pub fn catalog(root: &Path) -> Vec<(&'static str, &'static str, &'static str)> {
    let mut out: Vec<(&str, &str, &str)> = Vec::new();
    for (module, commands) in HANDLERS {
        if !root.join("engine").join(format!("{module}.py")).is_file() {
            continue;
        }
        for (op, description) in *commands {
            match out.iter_mut().find(|(o, _, _)| o == op) {
                Some(entry) => *entry = (op, module, description),
                None => out.push((op, module, description)),
            }
        }
    }
    out
}

/// The controller's own entries in `help`, before the catalog.
const CONTROLLER: &[(&str, &str)] = &[
    (
        "setup",
        "Initialize private MW_HOME [--guided | --config FILE]",
    ),
    (
        "embed plan",
        "Preview native checkout guidance locally {root?,remove?}",
    ),
    (
        "embed apply",
        "Reconcile reviewed checkout changes locally {root?,expected,remove?}",
    ),
    (
        "embed status",
        "Inspect native checkout guidance locally {root?}",
    ),
    (
        "embed context",
        "Find committed project knowledge locally {root?,query}",
    ),
    ("platform.notes", "View installed release history"),
    (
        "project migrate --from lisa",
        "Plan a Lisa transfer for explicit root paths",
    ),
    (
        "gateway --help",
        "Separate credential gateway, local client and MCP tools",
    ),
    (
        "ci collect --help",
        "Collect scoped CI timing evidence without starting a workflow",
    ),
    (
        "ci history --help",
        "Summarize how a project's own checks really ran, for its readiness report",
    ),
    (
        "ci observe --help",
        "Inspect GitHub Actions timing or append a bounded observation",
    ),
    (
        "enroll --help",
        "Preview, enroll or verify a project from GitHub or local Git sources",
    ),
    (
        "login --help",
        "Sign in to OpenAI or Anthropic on a factory or check both logins",
    ),
    (
        "session --help",
        "Measure one selected local session on an existing ticket",
    ),
    (
        "door --help",
        "Let agents outside the factory ask and open tickets, each place with its own key",
    ),
    (
        "factory --help",
        "Local operator commands for AWS and SSH, agent skills and MCP",
    ),
    ("serve", "Run local controller until stopped"),
    ("rpc", "JSON request on stdin"),
    ("audit.verify", "Verify event chain"),
    ("record", "Read {kind,id}"),
    (
        "list",
        "List {kind,workloads?}. For projects, workloads=true excludes worker qualification runs",
    ),
    ("evidence", "Read verified text by hash"),
];

/// The `result` of `help`: usage, issue ownership and every operation with its description.
pub fn help(root: &Path) -> Value {
    let mut operations = Map::new();
    for (op, description) in CONTROLLER {
        operations.insert(op.to_string(), json!(description));
    }
    let mut ops = catalog(root);
    ops.sort_by(|a, b| a.0.cmp(b.0));
    for (op, _, description) in ops {
        operations.insert(op.to_string(), json!(description));
    }
    json!({
        "usage": "millwright [--host SSH_ALIAS] <operation> [JSON object or - for stdin] [--request ID] [--pretty]",
        "issue_ownership": {"default": "factory", "factory": "All GitHub issues", "shared": "Only labeled issues"},
        "operations": operations,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn owners_match_the_catalog() {
        // Every ported operation (outside the controller and core) belongs to its module's table,
        // or to the table of a handler module that passes it on unchanged (`delivery.handle` calls
        // `delivery_environment.handle(c, op, a)` for the operations it spreads in).
        let delegates = |handler: &str, module: &str| {
            std::fs::read_to_string(format!(
                "{}/../../engine/{handler}.py",
                env!("CARGO_MANIFEST_DIR")
            ))
            .is_ok_and(|s| s.contains(&format!("return {module}.handle(c, op, a)")))
        };
        for o in super::super::OWNERS
            .iter()
            .filter(|o| !matches!(o.module, "core" | "operations"))
        {
            let table = HANDLERS.iter().find(|(m, _)| *m == o.module).or_else(|| {
                HANDLERS.iter().find(|(m, commands)| {
                    o.ops.iter().all(|op| commands.iter().any(|(c, _)| c == op))
                        && delegates(m, o.module)
                })
            });
            let (_, commands) = table.unwrap_or_else(|| panic!("{} owns no table", o.module));
            for op in o.ops {
                assert!(
                    commands.iter().any(|(c, _)| c == op),
                    "{op} is not in {}",
                    o.module
                );
            }
        }
    }

    #[test]
    fn tables_match_operations_py() {
        // Both directions, in order: every module, operation and description of Python's HANDLERS,
        // and nothing more, so an added command or a changed help line fails until it is ported.
        let out = std::process::Command::new("python3")
            .args(["-I", "-B", "-c"])
            .arg(
                "import json, sys; sys.path.insert(0, sys.argv[1]); import operations; \
                 print(json.dumps([[m, list(t.items())] for m, t in operations.HANDLERS.items()]))",
            )
            .arg(concat!(env!("CARGO_MANIFEST_DIR"), "/../../engine"))
            .output()
            .expect("python3");
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        let python: serde_json::Value = serde_json::from_slice(&out.stdout).expect("json");
        let rust: serde_json::Value = HANDLERS
            .iter()
            .map(|(m, t)| serde_json::json!([m, t.iter().map(|(o, d)| [o, d]).collect::<Vec<_>>()]))
            .collect();
        assert_eq!(
            rust, python,
            "engine-rs operations.rs differs from engine/operations.py"
        );
    }
}
