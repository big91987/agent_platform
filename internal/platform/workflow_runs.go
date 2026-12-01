package platform

import (
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
)

type WorkflowStart struct {
	Parameters          map[string]string `json:"parameters,omitempty"`
	WorkflowID          string            `json:"workflow_id"`
	StartNode           string            `json:"start_node,omitempty"`
	Input               string            `json:"input"`
	WorkspacePath       string            `json:"workspace_path"`
	RequestID           string            `json:"request_id,omitempty"`
	ExpectedEnvironment string            `json:"expected_environment,omitempty"`
}

func matchesWorkflowEnvironment(w Workflow, expected string) bool {
	actual := w.Environment
	if actual == "" {
		actual = "local"
	}
	return expected == "" || actual == expected
}

type NodeResult struct {
	Params    map[string]any `json:"params,omitzero"`
	Inputs    map[string]any `json:"inputs,omitzero"`
	Route     string         `json:"route,omitempty"`
	Summary   string         `json:"summary"`
	Artifacts []string       `json:"artifacts,omitempty"`
}

// Check numbers before decoding into interface values; accepted values must
// survive the platform's JSON representation without silent rounding.
func (r *NodeResult) UnmarshalJSON(data []byte) error {
	if _, err := completionJSONValue(data); err != nil {
		return err
	}
	type plain NodeResult
	return json.Unmarshal(data, (*plain)(r))
}

type WorkflowStep struct {
	RetryAttempt        int               `json:"retry_attempt,omitempty"`
	RetryAt             string            `json:"retry_at,omitempty"`
	ExecutionReceipt    *ConnectorReceipt `json:"execution_receipt,omitempty"`
	ExecutionDispatched bool              `json:"execution_dispatched,omitempty"`
	WaitKind            string            `json:"wait_kind,omitempty"`
	WaitReason          string            `json:"wait_reason,omitempty"`
	Continuations       int               `json:"continuations,omitempty"`
	ConnectorDispatched bool              `json:"connector_dispatched,omitempty"`
	Receipt             *ConnectorReceipt `json:"connector_receipt,omitempty"`
	Seq                 int               `json:"seq"`
	NodeID              string            `json:"node_id"`
	Status              string            `json:"status"`
	ConversationID      string            `json:"conversation_id,omitempty"`
	Result              *NodeResult       `json:"result,omitempty"`
	Error               string            `json:"error,omitempty"`
	Created             string            `json:"created_at"`
	Updated             string            `json:"updated_at"`
}

// actionReceipt reads current execution receipts and preserved legacy wire fields.
func (s WorkflowStep) actionReceipt() *ConnectorReceipt {
	if s.ExecutionReceipt != nil {
		return s.ExecutionReceipt
	}
	return s.Receipt
}

type WorkflowRun struct {
	ArchiveArtifacts bool                            `json:"archive_artifacts,omitempty"`
	NativeProcesses  []SandboxNativeProcess          `json:"native_processes,omitempty"`
	Environment      *RunEnvironment                 `json:"environment,omitempty"`
	ExecutionTools   map[string]RegisteredToolServer `json:"-"`
	Parameters       map[string]string               `json:"parameters,omitempty"`
	Connectors       map[string]Connector            `json:"connectors,omitempty"`
	ID               string                          `json:"id"`
	WorkflowID       string                          `json:"workflow_id"`
	Owner            string                          `json:"owner"`
	Username         string                          `json:"-"`
	Definition       Workflow                        `json:"definition"`
	Input            string                          `json:"input"`
	WorkspacePath    string                          `json:"workspace_path"`
	Status           string                          `json:"status"`
	Seq              int                             `json:"seq"`
	MaxSteps         int                             `json:"max_steps"`
	Error            string                          `json:"error,omitempty"`
	Created          string                          `json:"created_at"`
	Updated          string                          `json:"updated_at"`
	Steps            []WorkflowStep                  `json:"steps"`
}

const workflowExecutionLimitError = "maximum node executions reached; inspect loop before starting another run"

func (r WorkflowRun) executionLimit() int {
	if r.MaxSteps > 0 {
		return r.MaxSteps
	}
	return r.Definition.MaxSteps
}

func (r WorkflowRun) atExecutionLimit() bool {
	return r.Seq >= r.executionLimit()
}

func (w Workflow) node(id string) WorkflowNode {
	for _, n := range w.Nodes {
		if n.ID == id {
			return n
		}
	}
	return WorkflowNode{}
}
func (w Workflow) target(id, route string) string {
	for _, e := range w.Edges {
		if e.Source == id && e.Route == route {
			return e.Target
		}
	}
	return ""
}
func (w Workflow) routes(id string) []string {
	out := []string{}
	for _, e := range w.Edges {
		if e.Source == id {
			out = append(out, e.Route)
		}
	}
	return out
}
func (s *Store) initWorkflowRuns() error {
	_, e := s.DB.Exec(`CREATE TABLE IF NOT EXISTS workflow_runs (
 id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, owner TEXT NOT NULL, username TEXT NOT NULL,
 definition TEXT NOT NULL,input TEXT NOT NULL,workspace TEXT NOT NULL,status TEXT NOT NULL,seq INTEGER NOT NULL,
 error TEXT NOT NULL DEFAULT '',created TEXT NOT NULL,updated TEXT NOT NULL,request_key TEXT,request_hash TEXT NOT NULL,
 UNIQUE(owner,request_key));
 CREATE TABLE IF NOT EXISTS workflow_steps (
 run_id TEXT NOT NULL REFERENCES workflow_runs(id),seq INTEGER NOT NULL,node_id TEXT NOT NULL,status TEXT NOT NULL,
 conversation_id TEXT NOT NULL DEFAULT '',token_hash TEXT NOT NULL DEFAULT '',result TEXT NOT NULL DEFAULT '',
 error TEXT NOT NULL DEFAULT '',created TEXT NOT NULL,updated TEXT NOT NULL,PRIMARY KEY(run_id,seq));
 CREATE TABLE IF NOT EXISTS workflow_run_execution_tools(run_id TEXT PRIMARY KEY REFERENCES workflow_runs(id),definition TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS workflow_run_parameters(run_id TEXT PRIMARY KEY REFERENCES workflow_runs(id),parameters TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS workflow_run_limits(run_id TEXT PRIMARY KEY REFERENCES workflow_runs(id),max_steps INTEGER NOT NULL CHECK(max_steps BETWEEN 1 AND 1000));
 CREATE TABLE IF NOT EXISTS workflow_node_controls(run_id TEXT NOT NULL,seq INTEGER NOT NULL,wait_kind TEXT NOT NULL DEFAULT '',wait_reason TEXT NOT NULL DEFAULT '',wait_message_id INTEGER NOT NULL DEFAULT 0,continuations INTEGER NOT NULL DEFAULT 0,last_message_id INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(run_id,seq),FOREIGN KEY(run_id,seq) REFERENCES workflow_steps(run_id,seq));
 CREATE UNIQUE INDEX IF NOT EXISTS workflow_conversation ON workflow_steps(conversation_id) WHERE conversation_id!='';`)
	if e != nil {
		return e
	}
	var n int
	if e = s.DB.QueryRow(`SELECT count(*) FROM pragma_table_info('workflow_runs') WHERE name='archive_artifacts'`).Scan(&n); e != nil {
		return e
	}
	if n == 0 {
		_, e = s.DB.Exec(`ALTER TABLE workflow_runs ADD COLUMN archive_artifacts INTEGER NOT NULL DEFAULT 0`)
	}
	if e != nil {
		return e
	}
	for _, col := range []struct{ name, def string }{{"retry_attempt", "INTEGER NOT NULL DEFAULT 0"}, {"retry_at", "TEXT NOT NULL DEFAULT ''"}} {
		if e = s.DB.QueryRow(`SELECT count(*) FROM pragma_table_info('workflow_steps') WHERE name=?`, col.name).Scan(&n); e != nil {
			return e
		}
		if n == 0 {
			if _, e = s.DB.Exec("ALTER TABLE workflow_steps ADD COLUMN " + col.name + " " + col.def); e != nil {
				return e
			}
		}
	}
	return nil
}
func loadWorkflowRun(tx *sql.Tx, id string) (WorkflowRun, error) {
	var r WorkflowRun
	var raw string
	e := tx.QueryRow(`SELECT id,workflow_id,owner,username,definition,input,workspace,status,seq,error,created,updated,archive_artifacts FROM workflow_runs WHERE id=?`, id).Scan(&r.ID, &r.WorkflowID, &r.Owner, &r.Username, &raw, &r.Input, &r.WorkspacePath, &r.Status, &r.Seq, &r.Error, &r.Created, &r.Updated, &r.ArchiveArtifacts)
	if errors.Is(e, sql.ErrNoRows) {
		return r, ErrNotFound
	}
	if e != nil {
		return r, e
	}
	if e = json.Unmarshal([]byte(raw), &r.Definition); e != nil {
		return r, e
	}
	r.Environment, e = loadRunEnvironment(tx, id)
	if e != nil {
		return r, e
	}
	r.NativeProcesses, e = loadSandboxNativeProcesses(tx, id)
	if e != nil {
		return r, e
	}
	r.MaxSteps = r.Definition.MaxSteps
	if err := tx.QueryRow(`SELECT max_steps FROM workflow_run_limits WHERE run_id=?`, id).Scan(&r.MaxSteps); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return r, err
	}
	var parameters string
	if err := tx.QueryRow(`SELECT parameters FROM workflow_run_parameters WHERE run_id=?`, id).Scan(&parameters); err == nil {
		if err = json.Unmarshal([]byte(parameters), &r.Parameters); err != nil {
			return r, err
		}
	} else if !errors.Is(err, sql.ErrNoRows) {
		return r, err
	}
	var executionTools string
	if err := tx.QueryRow(`SELECT definition FROM workflow_run_execution_tools WHERE run_id=?`, id).Scan(&executionTools); err == nil {
		if err = json.Unmarshal([]byte(executionTools), &r.ExecutionTools); err != nil {
			return r, err
		}
	} else if !errors.Is(err, sql.ErrNoRows) {
		return r, err
	}
	r.Connectors = map[string]Connector{}
	configs, e := tx.Query(`SELECT connector_id,definition FROM workflow_run_connectors WHERE run_id=?`, id)
	if e != nil {
		return r, e
	}
	for configs.Next() {
		var key, raw string
		var v Connector
		if e = configs.Scan(&key, &raw); e != nil {
			configs.Close()
			return r, e
		}
		if e = json.Unmarshal([]byte(raw), &v); e != nil {
			configs.Close()
			return r, e
		}
		r.Connectors[key] = v
	}
	e = configs.Err()
	configs.Close()
	if e != nil {
		return r, e
	}
	rows, e := tx.Query(`SELECT s.seq,s.node_id,s.status,s.conversation_id,s.result,s.error,s.created,s.updated,COALESCE(a.receipt,''),a.request IS NOT NULL,COALESCE(c.wait_kind,''),COALESCE(c.wait_reason,''),COALESCE(c.continuations,0),s.retry_attempt,s.retry_at FROM workflow_steps s LEFT JOIN workflow_connector_actions a ON a.run_id=s.run_id AND a.seq=s.seq LEFT JOIN workflow_node_controls c ON c.run_id=s.run_id AND c.seq=s.seq WHERE s.run_id=? ORDER BY s.seq`, id)
	if e != nil {
		return r, e
	}
	defer rows.Close()
	r.Steps = []WorkflowStep{}
	for rows.Next() {
		var step WorkflowStep
		var result, receipt string
		if e = rows.Scan(&step.Seq, &step.NodeID, &step.Status, &step.ConversationID, &result, &step.Error, &step.Created, &step.Updated, &receipt, &step.ConnectorDispatched, &step.WaitKind, &step.WaitReason, &step.Continuations, &step.RetryAttempt, &step.RetryAt); e != nil {
			return r, e
		}
		if receipt != "" {
			if e = json.Unmarshal([]byte(receipt), &step.Receipt); e != nil {
				return r, e
			}
		}
		if result != "" {
			if e = json.Unmarshal([]byte(result), &step.Result); e != nil {
				return r, e
			}
		}
		if r.Definition.node(step.NodeID).Kind == "execution" {
			step.ExecutionReceipt, step.Receipt = step.Receipt, nil
			step.ExecutionDispatched, step.ConnectorDispatched = step.ConnectorDispatched, false
		}
		r.Steps = append(r.Steps, step)
	}
	return r, rows.Err()
}
func runAllowed(c Caller, r WorkflowRun) bool {
	return c.Admin || c.UserID != "" && c.UserID == r.Owner
}
func (s *Store) WorkflowRun(c Caller, id string) (WorkflowRun, error) {
	tx, e := s.DB.Begin()
	if e != nil {
		return WorkflowRun{}, e
	}
	defer tx.Rollback()
	r, e := loadWorkflowRun(tx, id)
	if e == nil && !runAllowed(c, r) {
		return WorkflowRun{}, ErrForbidden
	}
	return r, e
}

// WorkflowRunGroup is a navigation summary from the latest visible frozen run.
// It does not grant access to the current workflow definition.
type WorkflowRunGroup struct {
	ID   string `json:"id"`
	Name string `json:"name"`
}

func (s *Store) WorkflowRunGroups(c Caller) ([]WorkflowRunGroup, error) {
	rows, err := s.DB.Query(`SELECT r.workflow_id,r.definition FROM workflow_runs r
 WHERE (r.owner=? OR ?) AND r.id=(SELECT x.id FROM workflow_runs x
 WHERE x.workflow_id=r.workflow_id AND (x.owner=? OR ?)
 ORDER BY rtrim(x.created,'Z') DESC,x.id DESC LIMIT 1)
 ORDER BY rtrim(r.created,'Z') DESC,r.id DESC`, c.UserID, c.Admin, c.UserID, c.Admin)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	groups := []WorkflowRunGroup{}
	for rows.Next() {
		var group WorkflowRunGroup
		var raw string
		if err := rows.Scan(&group.ID, &raw); err != nil {
			return nil, err
		}
		var frozen struct {
			Name string `json:"name"`
		}
		if err := json.Unmarshal([]byte(raw), &frozen); err != nil {
			return nil, err
		}
		group.Name = frozen.Name
		groups = append(groups, group)
	}
	return groups, rows.Err()
}

func (s *Store) WorkflowRuns(c Caller) ([]WorkflowRun, error) {
	return s.WorkflowRunsFor(c, "")
}
func (s *Store) WorkflowRunsFor(c Caller, workflowID string) ([]WorkflowRun, error) {
	return s.WorkflowRunsPage(c, workflowID, "")
}
func (s *Store) WorkflowRunsPage(c Caller, workflowID, before string) ([]WorkflowRun, error) {
	// Stored times are UTC RFC3339Nano. Remove the trailing Z for comparisons:
	// a shorter fractional prefix is earlier, whereas Z sorts after every digit.
	rows, e := s.DB.Query(`SELECT id FROM workflow_runs WHERE (owner=? OR ?) AND (?='' OR workflow_id=?) AND (?='' OR (rtrim(created,'Z'),id)<(SELECT rtrim(created,'Z'),id FROM workflow_runs WHERE id=?)) ORDER BY rtrim(created,'Z') DESC,id DESC LIMIT 200`, c.UserID, c.Admin, workflowID, workflowID, before, before)
	if e != nil {
		return nil, e
	}
	ids := []string{}
	for rows.Next() {
		var id string
		if e = rows.Scan(&id); e != nil {
			rows.Close()
			return nil, e
		}
		ids = append(ids, id)
	}
	e = rows.Err()
	rows.Close()
	if e != nil {
		return nil, e
	}
	out := []WorkflowRun{}
	for _, id := range ids {
		r, e := s.WorkflowRun(c, id)
		if e != nil {
			return nil, e
		}
		out = append(out, r)
	}
	return out, nil
}

// Every dispatch checks current account and Agent authorization, even for frozen graphs.
func (s *Store) workflowCaller(r WorkflowRun) (Caller, error) { return s.userCaller(r.Username) }
func (s *Store) StartWorkflow(c Caller, in WorkflowStart) (WorkflowRun, error) {
	var zero WorkflowRun
	if in.ExpectedEnvironment != "" && in.ExpectedEnvironment != "local" && in.ExpectedEnvironment != "opensandbox" {
		return zero, errors.New("invalid expected workflow environment")
	}
	if c.UserID == "" || c.Username == "" {
		return zero, ErrForbidden
	}
	if strings.TrimSpace(in.Input) == "" || len(in.Input) > 64000 || len(in.RequestID) > 256 {
		return zero, errors.New("input is required (up to 64000 bytes)")
	}
	if len(in.Parameters) > 32 {
		return zero, errors.New("too many workflow parameters")
	}
	for key, value := range in.Parameters {
		if !envName.MatchString(key) || len(key) > 64 || len(value) > 4096 || strings.ContainsRune(value, 0) {
			return zero, errors.New("invalid workflow parameter")
		}
	}
	tx, e := s.DB.Begin()
	if e != nil {
		return zero, e
	}
	defer tx.Rollback()
	if in.RequestID != "" {
		var id, hash string
		e = tx.QueryRow(`SELECT id,request_hash FROM workflow_runs WHERE owner=? AND request_key=?`, c.UserID, in.RequestID).Scan(&id, &hash)
		if e == nil {
			previous, err := loadWorkflowRun(tx, id)
			if err != nil {
				return zero, err
			}
			if !matchesWorkflowEnvironment(previous.Definition, in.ExpectedEnvironment) {
				return zero, ErrConflict
			}
			in.WorkspacePath, err = workflowStartupWorkspace(previous.Definition, in.WorkspacePath, s.Dir)
			if err != nil {
				return zero, err
			}
			in.Parameters, err = previous.Definition.startParameters(in.Parameters)
			if err != nil {
				return zero, err
			}
			fingerprint, _ := json.Marshal(in)
			if hash != hashText(string(fingerprint)) {
				return zero, ErrConflict
			}
			return loadWorkflowRun(tx, id)
		}
		if !errors.Is(e, sql.ErrNoRows) {
			return zero, e
		}
	}
	var raw string
	var w Workflow
	if e = tx.QueryRow(`SELECT definition FROM workflows WHERE id=? AND deleted=0`, in.WorkflowID).Scan(&raw); errors.Is(e, sql.ErrNoRows) {
		return zero, ErrNotFound
	} else if e != nil {
		return zero, e
	}
	if e = json.Unmarshal([]byte(raw), &w); e != nil {
		return zero, e
	}
	if !workflowAllowed(c, w) {
		return zero, ErrForbidden
	}
	if e = validateWorkflow(w); e != nil {
		return zero, e
	}
	if !w.Enabled {
		return zero, errors.New("workflow is disabled")
	}
	if !matchesWorkflowEnvironment(w, in.ExpectedEnvironment) {
		return zero, errors.New("workflow environment does not match the caller's expected environment")
	}
	path, e := workflowStartupWorkspace(w, in.WorkspacePath, s.Dir)
	if e != nil {
		return zero, e
	}
	in.WorkspacePath = path
	in.Parameters, e = w.startParameters(in.Parameters)
	if e != nil {
		return zero, e
	}
	fingerprint, _ := json.Marshal(in)
	if w.Environment == "opensandbox" {
		if s.sandbox == nil {
			return zero, errors.New("OpenSandbox service is not configured")
		}
	}

	executionTools, err := freezeExecutionTools(tx, w)
	if err != nil {
		return zero, err
	}
	connectors := map[string]Connector{}
	for _, n := range w.Nodes {
		if n.Kind == "connector" {
			v, err := loadConnector(tx, n.ConnectorID)
			if err != nil {
				return zero, err
			}
			if !connectorAllowed(c, v) {
				return zero, ErrForbidden
			}
			if !v.Enabled {
				return zero, errors.New("connector is disabled")
			}
			if err = connectorWorkspace(v, path); err != nil {
				return zero, err
			}
			if err = validateConnectorNode(v, n, w); err != nil {
				return zero, err
			}
			connectors[v.ID] = v
		}
		if n.Kind == "agent" {
			if n.Agent != nil {
				if w.Environment == "opensandbox" {
					if e = validateSandboxAgent(*n.Agent); e != nil {
						return zero, fmt.Errorf("node %s: %w", n.ID, e)
					}
				}
				continue
			}
			var cfg string
			var a Agent
			if e = tx.QueryRow(`SELECT config FROM agents WHERE id=?`, n.AgentID).Scan(&cfg); e != nil {
				return zero, e
			}
			if e = json.Unmarshal([]byte(cfg), &a); e != nil {
				return zero, e
			}
			if !allowed(c, a.ID) {
				return zero, ErrForbidden
			}
			if !a.Enabled {
				return zero, fmt.Errorf("Agent at node %s is disabled", n.ID)
			}
			if w.Environment == "opensandbox" {
				if e = validateSandboxAgent(a); e != nil {
					return zero, fmt.Errorf("node %s: %w", n.ID, e)
				}
			}
		}
	}
	for _, hook := range w.Hooks {
		v, err := loadConnector(tx, hook.ConnectorID)
		if err != nil {
			return zero, err
		}
		if !connectorAllowed(c, v) || !v.Enabled {
			return zero, ErrForbidden
		}
		if w.Environment != "opensandbox" {
			if err = connectorWorkspace(v, path); err != nil {
				return zero, err
			}
		}
		if err = validateHookAction(v, hook, w); err != nil {
			return zero, err
		}
		connectors[v.ID] = v
	}
	entry := w.Entry
	if in.StartNode != "" && in.StartNode != entry {
		if !slices.Contains(w.StartNodes, in.StartNode) {
			return zero, ErrForbidden
		}
		entry = in.StartNode
	}
	if w.Environment == "" {
		if e = workflowWorkspaceAvailable(tx, path, ""); e != nil {
			return zero, e
		}
	}
	id, stamp := newID(), now()
	var key any
	if in.RequestID != "" {
		key = in.RequestID
	}
	_, e = tx.Exec(`INSERT INTO workflow_runs(id,workflow_id,owner,username,definition,input,workspace,status,seq,created,updated,request_key,request_hash,archive_artifacts) VALUES(?,?,?,?,?,?,?,'running',1,?,?,?,?,1)`, id, w.ID, c.UserID, c.Username, raw, in.Input, path, stamp, stamp, key, hashText(string(fingerprint)))
	if e != nil {
		return zero, e
	}
	if w.Environment == "opensandbox" {
		if _, e = tx.Exec(`INSERT INTO workflow_run_environments(run_id,status,image,ttl,connection_hash,updated,memory_mib,cpu) VALUES(?,'pending',?,?,?,?,?,?)`, id, s.sandbox.image, s.sandbox.ttl, s.sandbox.connectionHash, stamp, s.sandbox.memoryMiB, s.sandbox.cpu); e != nil {
			return zero, e
		}
		if _, e = tx.Exec(`INSERT INTO workflow_environment_events(run_id,status,sandbox_id,error,created) VALUES(?,'pending','','',?)`, id, stamp); e != nil {
			return zero, e
		}
	}
	if len(in.Parameters) > 0 {
		rawParameters, _ := json.Marshal(in.Parameters)
		if _, e = tx.Exec(`INSERT INTO workflow_run_parameters(run_id,parameters) VALUES(?,?)`, id, string(rawParameters)); e != nil {
			return zero, e
		}
	}
	if len(executionTools) > 0 {
		frozen, err := json.Marshal(executionTools)
		if err != nil {
			return zero, err
		}
		if _, err = tx.Exec(`INSERT INTO workflow_run_execution_tools(run_id,definition) VALUES(?,?)`, id, string(frozen)); err != nil {
			return zero, err
		}
	}
	for key, v := range connectors {
		raw, _ := json.Marshal(v)
		if _, e = tx.Exec(`INSERT INTO workflow_run_connectors(run_id,connector_id,definition) VALUES(?,?,?)`, id, key, string(raw)); e != nil {
			return zero, e
		}
	}
	r := WorkflowRun{ID: id, Definition: w, Seq: 1, Parameters: in.Parameters}
	if e = insertWorkflowStep(tx, r, entry); e != nil {
		return zero, e
	}
	out, e := loadWorkflowRun(tx, id)
	if e != nil {
		return zero, e
	}
	return out, tx.Commit()
}

// Stopped/failed runs remain resumable and keep their workspace reservation.
// Starting and returning a completed run both acquire it inside their transaction.
func workflowWorkspaceAvailable(tx *sql.Tx, path, exceptID string) error {
	rows, err := tx.Query(`SELECT workspace FROM workflow_runs WHERE status NOT IN ('completed','cancelled') AND id != ? AND NOT EXISTS(SELECT 1 FROM workflow_run_environments env WHERE env.run_id=workflow_runs.id)`, exceptID)
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var occupied string
		if err = rows.Scan(&occupied); err != nil {
			return err
		}
		if containsPath(occupied, path) || containsPath(path, occupied) {
			return fmt.Errorf("%w: workspace overlaps an unfinished workflow; resume that run or use a separate checkout", ErrConflict)
		}
	}
	return rows.Err()
}

func insertWorkflowStep(tx *sql.Tx, r WorkflowRun, nodeID string) error {
	status, runStatus := "pending", "running"
	result := ""
	node := r.Definition.node(nodeID)
	switch node.Kind {
	case "approval":
		if route := node.skippedApprovalRoute(r.Parameters); route != "" {
			raw, err := json.Marshal(NodeResult{Route: route, Summary: "按任务提交时的选项跳过人工确认。"})
			if err != nil {
				return err
			}
			result, status = string(raw), "running"
		} else {
			status, runStatus = "waiting", "waiting"
		}
	case "end":
		status, runStatus = "completed", "completed"
	}
	stamp := now()
	_, e := tx.Exec(`INSERT INTO workflow_steps(run_id,seq,node_id,status,result,created,updated) VALUES(?,?,?,?,?,?,?)`, r.ID, r.Seq, nodeID, status, result, stamp, stamp)
	if e != nil {
		return e
	}
	_, e = tx.Exec(`UPDATE workflow_runs SET status=?,seq=?,error='',updated=? WHERE id=?`, runStatus, r.Seq, stamp, r.ID)
	return e
}
func (s *Store) CompleteWorkflowNode(c Caller, id string, seq int, result NodeResult) error {
	return s.completeWorkflowNode(c, id, seq, "", result)
}
func (s *Store) completeWorkflowNode(c Caller, id string, seq int, token string, result NodeResult) error {
	return s.submitWorkflowResult(c, id, seq, token, result, false)
}
func (s *Store) submitWorkflowResult(c Caller, id string, seq int, token string, result NodeResult, handoff bool) error {

	raw, e := json.Marshal(result)
	if e != nil {
		return e
	}
	if len(raw) > 64000 {
		return errors.New("node result exceeds 64000 bytes")
	}
	tx, e := s.DB.Begin()
	if e != nil {
		return e
	}
	defer tx.Rollback()
	r, e := loadWorkflowRun(tx, id)
	if e != nil {
		return e
	}
	if e = validateWorkflowHandoffs(r.Definition); e != nil {
		return e
	}
	if token == "" && !runAllowed(c, r) {
		return ErrForbidden
	}
	if seq != r.Seq || (r.Status != "running" && r.Status != "waiting") {
		return ErrConflict
	}
	step := r.Steps[len(r.Steps)-1]
	node := r.Definition.node(step.NodeID)
	if token != "" {
		var hash string
		if e = tx.QueryRow(`SELECT token_hash FROM workflow_steps WHERE run_id=? AND seq=?`, id, seq).Scan(&hash); e != nil {
			return e
		}
		if hash == "" || hash != hashText(token) || node.Kind != "agent" {
			return ErrForbidden
		}
	} else if node.Kind != "approval" {
		return errors.New("Agent nodes require their scoped completion tool")
	}
	if token != "" {
		if !handoff {
			return errors.New("Agent nodes require handoff")
		}
		raw, e = json.Marshal(result)
		if e != nil {
			return e
		}
	}

	if r.ArchiveArtifacts {
		if _, err := archivePaths(WorkflowStep{Result: &result}); err != nil {
			return err
		}
	}
	if r.Definition.target(step.NodeID, result.Route) == "" {
		return errors.New("route is not an outgoing edge of this node")
	}
	if step.Result != nil {
		previous, _ := json.Marshal(step.Result)
		if string(previous) == string(raw) {
			return nil
		}
		return ErrConflict
	}
	if step.Status != "running" && step.Status != "waiting" {
		return ErrConflict
	}
	if step.ConversationID != "" {
		var n int
		e = tx.QueryRow(`SELECT count(*) FROM messages WHERE conversation_id=? AND role='user' AND status IN ('queued','steering')`, step.ConversationID).Scan(&n)
		if e != nil {
			return e
		}
		if n > 0 {
			return fmt.Errorf("handoff not accepted: user input is already saved and pending delivery. End this turn normally so the platform can deliver it in this conversation; handle it before retrying handoff. Do not ask the user to resend it or poll the handoff tool: %w", ErrConflict)
		}
	}
	_, e = tx.Exec(`UPDATE workflow_steps SET result=?,updated=? WHERE run_id=? AND seq=?`, string(raw), now(), id, seq)
	if e != nil {
		return e
	}
	if _, e = tx.Exec(`UPDATE workflow_node_controls SET wait_kind='',wait_reason='',wait_message_id=0 WHERE run_id=? AND seq=?`, id, seq); e != nil {
		return e
	}
	return tx.Commit()
}

// Advances only after the old native execution is quiet. Closing the conversation
// in the same transaction prevents late input from racing the next node.
func (s *Store) advanceWorkflow(id string, seq int) error {
	tx, e := s.DB.Begin()
	if e != nil {
		return e
	}
	defer tx.Rollback()
	r, e := loadWorkflowRun(tx, id)
	if e != nil {
		return e
	}
	if e = validateWorkflowHandoffs(r.Definition); e != nil {
		return e
	}
	if r.Seq != seq || (r.Status != "running" && r.Status != "waiting") {
		return ErrConflict
	}
	step := r.Steps[len(r.Steps)-1]
	if step.Result == nil {
		return ErrConflict
	}
	if step.ConversationID != "" {
		var status string
		if e = tx.QueryRow(`SELECT status FROM conversations WHERE id=?`, step.ConversationID).Scan(&status); e != nil {
			return e
		}
		if status != "idle" {
			return ErrConflict
		}
		var n int
		if e = tx.QueryRow(`SELECT count(*) FROM messages WHERE conversation_id=? AND role='user' AND status IN ('queued','running','steering')`, step.ConversationID).Scan(&n); e != nil {
			return e
		}
		if n != 0 {
			return ErrConflict
		}
		if _, e = tx.Exec(`UPDATE conversations SET status='closed',updated=? WHERE id=?`, now(), step.ConversationID); e != nil {
			return e
		}
	}
	if _, e = tx.Exec(`UPDATE workflow_steps SET status='completed',updated=? WHERE run_id=? AND seq=?`, now(), id, seq); e != nil {
		return e
	}
	if r.atExecutionLimit() {
		_, e = tx.Exec(`UPDATE workflow_runs SET status='failed',error=?,updated=? WHERE id=?`, workflowExecutionLimitError, now(), id)
	} else {
		r.Seq++
		e = insertWorkflowStep(tx, r, r.Definition.target(step.NodeID, step.Result.Route))
	}
	if e != nil {
		return e
	}
	return tx.Commit()
}

// Used by all conversation input paths. The accepted handoff seals user input
// before the execution is quiet; it does not terminate the native Agent.
func workflowInputAllowed(tx *sql.Tx, conversationID string) error {
	var n int
	e := tx.QueryRow(`SELECT count(*) FROM workflow_steps s JOIN workflow_runs r ON r.id=s.run_id WHERE s.conversation_id=? AND (s.seq!=r.seq OR s.result!='' OR r.status NOT IN ('running','waiting'))`, conversationID).Scan(&n)
	if e != nil {
		return e
	}
	if n != 0 {
		return fmt.Errorf("workflow node is sealed; continue from its run page: %w", ErrConflict)
	}
	return workflowConversationHandoffAllowed(tx, conversationID)
}

func workflowConversationHandoffAllowed(q rowQuerier, id string) error {
	var raw string
	err := q.QueryRow(`SELECT r.definition FROM workflow_steps s JOIN workflow_runs r ON r.id=s.run_id WHERE s.conversation_id=?`, id).Scan(&raw)
	if errors.Is(err, sql.ErrNoRows) {
		return nil
	}
	if err != nil {
		return err
	}
	var w Workflow
	if err = json.Unmarshal([]byte(raw), &w); err != nil {
		return err
	}
	return validateWorkflowHandoffs(w)
}

// WorkflowRunByRequest resolves only the calling user's stable event key.
func (s *Store) WorkflowRunByRequest(c Caller, key string) (WorkflowRun, error) {
	if c.UserID == "" {
		return WorkflowRun{}, ErrForbidden
	}
	if key == "" || len(key) > 256 {
		return WorkflowRun{}, errors.New("request_id is required (up to 256 bytes)")
	}
	var id string
	err := s.DB.QueryRow(`SELECT id FROM workflow_runs WHERE owner=? AND request_key=?`, c.UserID, key).Scan(&id)
	if errors.Is(err, sql.ErrNoRows) {
		return WorkflowRun{}, ErrNotFound
	}
	if err != nil {
		return WorkflowRun{}, err
	}
	return s.WorkflowRun(c, id)
}

func workflowStartupWorkspace(w Workflow, workspace, dataDir string) (string, error) {
	if w.Environment == "opensandbox" {
		if workspace != "" && workspace != "/workspace" {
			return "", errors.New("OpenSandbox Runs use their own /workspace; host paths are not accepted")
		}
		return "/workspace", nil
	}
	if workspace == "" {
		return "", errors.New("choose an existing workspace directory")
	}
	resolved, err := normalizeWorkspace(workspace)
	if err != nil {
		return "", err
	}
	data, err := normalizeWorkspace(dataDir)
	if err != nil {
		return "", err
	}
	if containsPath(data, resolved) || containsPath(resolved, data) {
		return "", errors.New("workspace must be outside platform data")
	}
	return resolved, nil
}
