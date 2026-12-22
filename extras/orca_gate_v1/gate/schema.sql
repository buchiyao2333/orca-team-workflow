CREATE TABLE meta (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  db_id TEXT NOT NULL UNIQUE,
  ddl_sha TEXT NOT NULL
) STRICT;
CREATE TABLE project (
  project_id TEXT PRIMARY KEY NOT NULL,
  registry_sha TEXT NOT NULL
) STRICT;
CREATE TABLE fingerprints (
  sha TEXT PRIMARY KEY NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('env','content','suite','scope','handoff','policy','price','artifact','context')),
  manifest_json TEXT NOT NULL CHECK(json_valid(manifest_json))
) STRICT;
CREATE TABLE scope (
  scope_id TEXT PRIMARY KEY NOT NULL,
  project_id TEXT NOT NULL REFERENCES project,
  kind TEXT NOT NULL CHECK(kind IN ('delivery','release')),
  baseline_sha TEXT NOT NULL REFERENCES fingerprints,
  head_sha TEXT NOT NULL REFERENCES fingerprints,
  target_ref TEXT NOT NULL,
  epoch INTEGER NOT NULL CHECK(epoch>=0),
  revision INTEGER NOT NULL CHECK(revision>=0),
  sealed INTEGER NOT NULL CHECK(sealed IN (0,1)),
  snapshot_sha TEXT NOT NULL REFERENCES fingerprints,
  UNIQUE(project_id,scope_id)
) STRICT;
CREATE TABLE release_registry (
  repo_id TEXT NOT NULL, target_id TEXT NOT NULL,
  scope_id TEXT NOT NULL UNIQUE REFERENCES scope,
  PRIMARY KEY(repo_id,target_id)
) STRICT;
CREATE TABLE work (
  k TEXT PRIMARY KEY NOT NULL,
  project_id TEXT NOT NULL REFERENCES project,
  item_id TEXT NOT NULL, root_id TEXT NOT NULL,
  work_id TEXT NOT NULL, subwork_id TEXT NOT NULL,
  stage TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('architect','developer','tester','reviewer','pm')),
  delivery_id TEXT NOT NULL,
  scope_hash TEXT NOT NULL REFERENCES fingerprints,
  policy_hash TEXT NOT NULL REFERENCES fingerprints,
  head TEXT NOT NULL REFERENCES fingerprints,
  repairs INTEGER NOT NULL DEFAULT 0 CHECK(repairs>=0),
  failures INTEGER NOT NULL DEFAULT 0 CHECK(failures>=0),
  rev INTEGER NOT NULL DEFAULT 0 CHECK(rev>=0),
  held INTEGER NOT NULL DEFAULT 0 CHECK(held IN (0,1)),
  obligations_json TEXT NOT NULL CHECK(json_valid(obligations_json)),
  UNIQUE(project_id,root_id,work_id,subwork_id,stage,role,scope_hash,policy_hash),
  FOREIGN KEY(project_id,delivery_id) REFERENCES scope(project_id,scope_id)
) STRICT;
CREATE TABLE version_edge (
  k TEXT NOT NULL REFERENCES work,
  child TEXT NOT NULL REFERENCES fingerprints,
  parent TEXT NOT NULL REFERENCES fingerprints CHECK(child<>parent),
  PRIMARY KEY(k,child)
) STRICT;
CREATE TABLE defect (
  project_id TEXT NOT NULL REFERENCES project,
  root_id TEXT NOT NULL,
  defect_id TEXT NOT NULL,
  repairs INTEGER NOT NULL CHECK(repairs>=0),
  failures INTEGER NOT NULL CHECK(failures>=0),
  PRIMARY KEY(project_id,root_id,defect_id)
) STRICT;
CREATE TABLE binding (
  sid TEXT PRIMARY KEY NOT NULL,
  k TEXT NOT NULL REFERENCES work,
  state TEXT NOT NULL CHECK(state IN ('busy','idle','sealed')),
  receipt TEXT NOT NULL UNIQUE,
  UNIQUE(sid,k)
) STRICT;
CREATE UNIQUE INDEX one_open ON binding(k) WHERE state<>'sealed';
CREATE TABLE approvals (
  approval_id TEXT PRIMARY KEY NOT NULL,
  issuer TEXT NOT NULL, principal TEXT NOT NULL, audience TEXT NOT NULL,
  project_id TEXT NOT NULL REFERENCES project,
  scope_sha TEXT NOT NULL REFERENCES fingerprints,
  policy_sha TEXT NOT NULL REFERENCES fingerprints,
  request_sha TEXT NOT NULL,
  expires_ms INTEGER NOT NULL,
  source_ref TEXT NOT NULL UNIQUE
) STRICT;
CREATE TABLE revocation (
  approval_id TEXT PRIMARY KEY NOT NULL REFERENCES approvals,
  source_ref TEXT NOT NULL UNIQUE
) STRICT;
CREATE TABLE action (
  action_id TEXT PRIMARY KEY NOT NULL,
  k TEXT NOT NULL REFERENCES work,
  kind TEXT NOT NULL CHECK(kind IN ('launch','execute','protected_write','compensate')),
  logical_slot TEXT NOT NULL,
  claim_key TEXT NOT NULL UNIQUE,
  request_sha TEXT NOT NULL,
  intent_json TEXT NOT NULL CHECK(json_valid(intent_json)),
  approval_id TEXT NOT NULL REFERENCES approvals,
  expected_version TEXT NOT NULL,
  scope_sha TEXT NOT NULL REFERENCES fingerprints,
  state TEXT NOT NULL CHECK(state IN ('PREPARED','IN_FLIGHT','UNKNOWN','CONFIRMED','REJECTED_NO_EFFECT')),
  rev INTEGER NOT NULL DEFAULT 0 CHECK(rev>=0),
  terminal_ref TEXT,
  CHECK((state IN ('CONFIRMED','REJECTED_NO_EFFECT'))=(terminal_ref IS NOT NULL)),
  UNIQUE(k,kind,logical_slot)
) STRICT;
CREATE UNIQUE INDEX one_launch_pending ON action(k)
  WHERE kind='launch' AND state IN ('PREPARED','IN_FLIGHT','UNKNOWN');
CREATE INDEX action_recovery ON action(state,k);
CREATE TABLE attempt (
  dispatch TEXT PRIMARY KEY NOT NULL,
  native_task TEXT NOT NULL,
  sid TEXT NOT NULL,
  k TEXT NOT NULL,
  action_id TEXT NOT NULL UNIQUE REFERENCES action,
  input_v TEXT NOT NULL REFERENCES fingerprints,
  handoff_sha TEXT NOT NULL REFERENCES fingerprints,
  rev INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('initial','quickfix','new')),
  UNIQUE(k,rev),
  FOREIGN KEY(sid,k) REFERENCES binding(sid,k)
) STRICT;
CREATE TABLE consumed_nonce (
  issuer TEXT NOT NULL, nonce TEXT NOT NULL,
  action_id TEXT NOT NULL UNIQUE REFERENCES action,
  PRIMARY KEY(issuer,nonce)
) STRICT;
CREATE TABLE budget (
  budget_id TEXT PRIMARY KEY NOT NULL,
  dimension TEXT NOT NULL,
  period TEXT NOT NULL,
  cap INTEGER NOT NULL CHECK(cap BETWEEN 0 AND 1000000000000000),
  spent INTEGER NOT NULL CHECK(spent BETWEEN 0 AND cap),
  reserved INTEGER NOT NULL CHECK(reserved BETWEEN 0 AND cap-spent)
) STRICT;
CREATE TABLE reservations (
  action_id TEXT NOT NULL REFERENCES action,
  budget_id TEXT NOT NULL REFERENCES budget,
  cap INTEGER NOT NULL CHECK(cap BETWEEN 0 AND 1000000000000000),
  actual INTEGER CHECK(actual BETWEEN 0 AND cap),
  bill_ref TEXT,
  CHECK((actual IS NULL)=(bill_ref IS NULL)),
  PRIMARY KEY(action_id,budget_id)
) STRICT;
CREATE INDEX reservations_open ON reservations(budget_id) WHERE actual IS NULL;
CREATE TABLE slot (
  resource_id TEXT NOT NULL, slot_no INTEGER NOT NULL CHECK(slot_no>=0),
  action_id TEXT NOT NULL REFERENCES action,
  PRIMARY KEY(resource_id,slot_no)
) STRICT;
CREATE TABLE requests (
  request_id TEXT PRIMARY KEY NOT NULL,
  request_sha TEXT NOT NULL,
  result_json TEXT NOT NULL CHECK(json_valid(result_json))
) STRICT;
CREATE TABLE ledger_events (
  seq INTEGER PRIMARY KEY,
  event_id TEXT NOT NULL UNIQUE,
  project_id TEXT NOT NULL REFERENCES project,
  action_id TEXT REFERENCES action,
  request_id TEXT REFERENCES requests DEFERRABLE INITIALLY DEFERRED,
  event_type TEXT NOT NULL,
  created_ms INTEGER NOT NULL,
  payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
  prev_sha TEXT NOT NULL, sha TEXT NOT NULL UNIQUE
) STRICT;
CREATE INDEX ledger_by_action ON ledger_events(action_id,seq);
CREATE TABLE cumulative_changes (
  scope_id TEXT NOT NULL REFERENCES scope,
  event_id TEXT NOT NULL, event_sha TEXT NOT NULL,
  repo_id TEXT NOT NULL, source_ref TEXT NOT NULL,
  a_path TEXT, b_path TEXT,
  a_key TEXT, b_key TEXT,
  adds INTEGER CHECK(adds>=0), deletes INTEGER CHECK(deletes>=0),
  flags_json TEXT NOT NULL CHECK(json_valid(flags_json)),
  CHECK(a_path IS NOT NULL OR b_path IS NOT NULL),
  CHECK((a_path IS NULL)=(a_key IS NULL)),
  CHECK((b_path IS NULL)=(b_key IS NULL)),
  PRIMARY KEY(scope_id,event_id)
) STRICT;
CREATE INDEX changes_by_repo ON cumulative_changes(repo_id,scope_id);
CREATE TABLE scope_member (
  scope_id TEXT NOT NULL REFERENCES scope,
  member_kind TEXT NOT NULL,
  member_id TEXT NOT NULL,
  PRIMARY KEY(scope_id,member_kind,member_id)
) STRICT;
CREATE TABLE evidence (
  evidence_id TEXT PRIMARY KEY NOT NULL,
  dispatch TEXT NOT NULL REFERENCES attempt,
  content_sha TEXT NOT NULL REFERENCES fingerprints,
  env_sha TEXT NOT NULL REFERENCES fingerprints,
  suite_sha TEXT NOT NULL REFERENCES fingerprints,
  scope_sha TEXT NOT NULL REFERENCES fingerprints,
  policy_sha TEXT NOT NULL REFERENCES fingerprints,
  verdict TEXT NOT NULL CHECK(verdict IN ('PASS','FAIL','HOLD','NA')),
  blind INTEGER NOT NULL CHECK(blind IN (0,1)),
  raw_exit INTEGER,
  artifact_sha TEXT NOT NULL REFERENCES fingerprints,
  finish_ms INTEGER NOT NULL
) STRICT;
CREATE INDEX evidence_version ON evidence(content_sha,scope_sha,policy_sha,env_sha,suite_sha);
CREATE TABLE close_record (
  close_id TEXT PRIMARY KEY NOT NULL,
  scope_id TEXT NOT NULL REFERENCES scope,
  revision INTEGER NOT NULL,
  content_sha TEXT NOT NULL REFERENCES fingerprints,
  evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json)),
  UNIQUE(scope_id,revision,content_sha)
) STRICT;
CREATE TABLE shadow_advice (
  project_id TEXT NOT NULL REFERENCES project,
  root_id TEXT NOT NULL, policy_pair TEXT NOT NULL, cohort TEXT NOT NULL,
  module INTEGER NOT NULL CHECK(module BETWEEN 1 AND 6),
  phase TEXT NOT NULL CHECK(phase IN ('SHADOW','RANDOMIZED')),
  seq INTEGER NOT NULL CHECK(seq>0),
  advice_sha TEXT NOT NULL,
  advice_json TEXT NOT NULL CHECK(json_valid(advice_json)),
  PRIMARY KEY(project_id,root_id,policy_pair,cohort,module,phase),
  UNIQUE(project_id,policy_pair,cohort,module,phase,seq)
) STRICT;
CREATE TABLE observations (
  stream_id TEXT NOT NULL, observation_id TEXT NOT NULL, seq INTEGER NOT NULL CHECK(seq>0),
  event_sha TEXT NOT NULL, payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
  PRIMARY KEY(stream_id,observation_id), UNIQUE(stream_id,seq)
) STRICT;
CREATE TABLE stream_state (
  stream_id TEXT PRIMARY KEY NOT NULL,
  spec_sha TEXT NOT NULL REFERENCES fingerprints,
  last_seq INTEGER NOT NULL CHECK(last_seq>=0),
  state_json TEXT NOT NULL CHECK(json_valid(state_json))
) STRICT;
CREATE TABLE deterministic_cache (
  cache_key TEXT PRIMARY KEY NOT NULL,
  artifact_sha TEXT NOT NULL REFERENCES fingerprints,
  created_ms INTEGER NOT NULL,
  expires_ms INTEGER NOT NULL CHECK(expires_ms>created_ms)
) STRICT;
CREATE TABLE provider_state (
  provider_key TEXT PRIMARY KEY NOT NULL,
  revision INTEGER NOT NULL CHECK(revision>=0),
  state_json TEXT NOT NULL CHECK(json_valid(state_json))
) STRICT;

CREATE TRIGGER immutable_binding BEFORE UPDATE ON binding
WHEN NEW.sid<>OLD.sid OR NEW.k<>OLD.k OR NEW.receipt<>OLD.receipt
  OR OLD.state='sealed' OR NEW.state=OLD.state
BEGIN SELECT RAISE(ABORT,'binding frozen'); END;
CREATE TRIGGER keep_binding BEFORE DELETE ON binding
BEGIN SELECT RAISE(ABORT,'session reuse forbidden'); END;
CREATE TRIGGER attempt_bound BEFORE INSERT ON attempt
WHEN NOT EXISTS (
  SELECT 1 FROM binding b JOIN work w ON b.k=w.k
    JOIN action a ON a.action_id=NEW.action_id AND a.k=w.k
  WHERE b.sid=NEW.sid AND w.k=NEW.k AND b.state='busy'
    AND w.head=NEW.input_v AND w.rev=NEW.rev AND w.held=0
    AND w.failures<3 AND a.state='CONFIRMED' AND a.kind='launch'
)
BEGIN SELECT RAISE(ABORT,'invalid native binding'); END;
CREATE TRIGGER action_initial BEFORE INSERT ON action
WHEN NEW.state<>'PREPARED' OR NEW.rev<>0
BEGIN SELECT RAISE(ABORT,'invalid initial state'); END;
CREATE TRIGGER action_edges BEFORE UPDATE ON action
WHEN NEW.action_id<>OLD.action_id OR NEW.k<>OLD.k OR NEW.kind<>OLD.kind
  OR NEW.logical_slot<>OLD.logical_slot OR NEW.claim_key<>OLD.claim_key
  OR NEW.request_sha<>OLD.request_sha OR NEW.intent_json<>OLD.intent_json
  OR NEW.approval_id<>OLD.approval_id OR NEW.expected_version<>OLD.expected_version
  OR NEW.scope_sha<>OLD.scope_sha OR NEW.rev<>OLD.rev+1 OR NOT (
    (OLD.state='PREPARED' AND NEW.state IN ('IN_FLIGHT','REJECTED_NO_EFFECT'))
    OR (OLD.state='IN_FLIGHT' AND NEW.state IN ('UNKNOWN','CONFIRMED','REJECTED_NO_EFFECT'))
    OR (OLD.state='UNKNOWN' AND NEW.state IN ('CONFIRMED','REJECTED_NO_EFFECT'))
  )
BEGIN SELECT RAISE(ABORT,'invalid action edge'); END;
CREATE TRIGGER reservations_once BEFORE UPDATE ON reservations
WHEN NEW.action_id<>OLD.action_id OR NEW.budget_id<>OLD.budget_id OR NEW.cap<>OLD.cap
  OR OLD.actual IS NOT NULL OR NEW.actual IS NULL OR NOT EXISTS (
    SELECT 1 FROM action a WHERE a.action_id=OLD.action_id
    AND a.state IN ('CONFIRMED','REJECTED_NO_EFFECT')
  )
BEGIN SELECT RAISE(ABORT,'invalid settlement'); END;
CREATE TRIGGER work_monotone BEFORE UPDATE ON work
WHEN NEW.k<>OLD.k OR NEW.project_id<>OLD.project_id OR NEW.item_id<>OLD.item_id
  OR NEW.root_id<>OLD.root_id OR NEW.work_id<>OLD.work_id OR NEW.subwork_id<>OLD.subwork_id
  OR NEW.stage<>OLD.stage OR NEW.role<>OLD.role OR NEW.delivery_id<>OLD.delivery_id
  OR NEW.scope_hash<>OLD.scope_hash OR NEW.policy_hash<>OLD.policy_hash
  OR NEW.repairs<OLD.repairs OR NEW.failures<OLD.failures OR NEW.rev<>OLD.rev+1
BEGIN SELECT RAISE(ABORT,'invalid work revision'); END;
PRAGMA application_id=1330791233;
PRAGMA user_version=1;
CREATE TRIGGER keep_meta_update BEFORE UPDATE ON meta BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_meta_delete BEFORE DELETE ON meta BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_project_update BEFORE UPDATE ON project BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_project_delete BEFORE DELETE ON project BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_fingerprints_update BEFORE UPDATE ON fingerprints BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_fingerprints_delete BEFORE DELETE ON fingerprints BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_version_edge_update BEFORE UPDATE ON version_edge BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_version_edge_delete BEFORE DELETE ON version_edge BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_attempt_update BEFORE UPDATE ON attempt BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_attempt_delete BEFORE DELETE ON attempt BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_approvals_update BEFORE UPDATE ON approvals BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_approvals_delete BEFORE DELETE ON approvals BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_revocation_update BEFORE UPDATE ON revocation BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_revocation_delete BEFORE DELETE ON revocation BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_consumed_nonce_update BEFORE UPDATE ON consumed_nonce BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_consumed_nonce_delete BEFORE DELETE ON consumed_nonce BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_requests_update BEFORE UPDATE ON requests BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_requests_delete BEFORE DELETE ON requests BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_ledger_events_update BEFORE UPDATE ON ledger_events BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_ledger_events_delete BEFORE DELETE ON ledger_events BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_cumulative_changes_update BEFORE UPDATE ON cumulative_changes BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_cumulative_changes_delete BEFORE DELETE ON cumulative_changes BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_scope_member_update BEFORE UPDATE ON scope_member BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_scope_member_delete BEFORE DELETE ON scope_member BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_evidence_update BEFORE UPDATE ON evidence BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_evidence_delete BEFORE DELETE ON evidence BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_close_record_update BEFORE UPDATE ON close_record BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_close_record_delete BEFORE DELETE ON close_record BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_shadow_advice_update BEFORE UPDATE ON shadow_advice BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_shadow_advice_delete BEFORE DELETE ON shadow_advice BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_observations_update BEFORE UPDATE ON observations BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_observations_delete BEFORE DELETE ON observations BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_work_delete BEFORE DELETE ON work BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_defect_delete BEFORE DELETE ON defect BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_scope_delete BEFORE DELETE ON scope BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_release_registry_delete BEFORE DELETE ON release_registry BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_action_delete BEFORE DELETE ON action BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_budget_delete BEFORE DELETE ON budget BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_reservations_delete BEFORE DELETE ON reservations BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
CREATE TRIGGER keep_stream_state_delete BEFORE DELETE ON stream_state BEGIN SELECT RAISE(ABORT,'history is immutable'); END;
