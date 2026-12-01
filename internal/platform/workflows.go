package platform

import (
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"math"
	"net/http"
	"regexp"
	"slices"
	"strings"
)

// Workflow is a saved graph. A running instance will own its definition snapshot.
// Node names and routes have no built-in business-stage semantics.
type Workflow struct {
	Environment     string         `json:"environment,omitempty"`
	ContextVersion  int            `json:"context_version,omitempty"`
	Hooks           []WorkflowHook `json:"hooks,omitempty"`
	ID              string         `json:"id"`
	Name            string         `json:"name"`
	Revision        int64          `json:"revision"`
	Enabled         bool           `json:"enabled"`
	AuthorizedUsers []string       `json:"authorized_users"`
	Entry           string         `json:"entry"`
	StartNodes      []string       `json:"start_nodes"`
	MaxSteps        int            `json:"max_steps"`
	Nodes           []WorkflowNode `json:"nodes"`
	Edges           []WorkflowEdge `json:"edges"`
	Updated         string         `json:"updated_at"`

	InputChoices []WorkflowInputChoice `json:"input_choices,omitempty"`
}
type WorkflowInputChoice struct {
	Key     string                `json:"key"`
	Label   string                `json:"label"`
	Options []WorkflowInputOption `json:"options"`
}
type WorkflowInputOption struct {
	Value string `json:"value"`
	Label string `json:"label"`
}

func (w Workflow) startParameters(values map[string]string) (map[string]string, error) {
	if len(w.InputChoices) == 0 {
		return values, nil
	}
	result := maps.Clone(values)
	if result == nil {
		result = make(map[string]string)
	}
	for _, choice := range w.InputChoices {
		value, provided := result[choice.Key]
		if !provided {
			result[choice.Key] = choice.Options[0].Value
			continue
		}
		if !slices.ContainsFunc(choice.Options, func(option WorkflowInputOption) bool {
			return option.Value == value
		}) {
			return nil, fmt.Errorf("invalid choice for workflow parameter %s", choice.Key)
		}
	}
	if len(result) > 32 {
		return nil, errors.New("too many workflow parameters")
	}
	return result, nil
}

type HandoffParameters struct {
	Enabled      bool            `json:"enabled"`
	Schema       json.RawMessage `json:"schema,omitempty"`
	Instructions string          `json:"instructions,omitempty"`
}

type WorkflowApprovalSkip struct {
	Parameter string `json:"parameter"`
	Value     string `json:"value"`
	Route     string `json:"route"`
}

type WorkflowNode struct {
	SkipApproval                  *WorkflowApprovalSkip        `json:"skip_approval,omitempty"`
	HandoffParameters             map[string]HandoffParameters `json:"handoff_parameters,omitempty"`
	RetiredCompletionSchema       json.RawMessage              `json:"completion_schema,omitempty"`
	RetiredCompletionInstructions string                       `json:"completion_instructions,omitempty"`
	RuleHandoff                   *WorkflowRules               `json:"rule_handoff,omitempty"`
	ExecutionDrafts               json.RawMessage              `json:"execution_drafts,omitempty"`
	Execution                     *WorkflowExecution           `json:"execution,omitempty"`
	ExitMode                      string                       `json:"exit_mode,omitempty"`
	RetiredHandoffParams          *bool                        `json:"handoff_params,omitempty"`
	RetiredHandoffSchema          json.RawMessage              `json:"handoff_schema,omitempty"`
	RetiredHandoffInstructions    string                       `json:"handoff_instructions,omitempty"`
	AllowUserInput                *bool                        `json:"allow_user_input,omitempty"`
	ContinuationLimit             int                          `json:"continuation_limit,omitempty"`
	ExecutionTimeoutSeconds       int                          `json:"execution_timeout_seconds,omitempty"`
	ID                            string                       `json:"id"`
	Name                          string                       `json:"name"`
	Kind                          string                       `json:"kind"`
	AgentID                       string                       `json:"agent_id,omitempty"`
	Agent                         *Agent                       `json:"agent,omitempty"`
	ConnectorID                   string                       `json:"connector_id,omitempty"`
	ConnectorInput                ConnectorInput               `json:"connector_input,omitempty"`
	Prompt                        string                       `json:"prompt,omitempty"`
	X                             float64                      `json:"x"`
	Y                             float64                      `json:"y"`
}

func (n WorkflowNode) skippedApprovalRoute(parameters map[string]string) string {
	if skip := n.SkipApproval; n.Kind == "approval" && skip != nil && parameters[skip.Parameter] == skip.Value {
		return skip.Route
	}
	return ""
}

type WorkflowEdge struct {
	Title       string `json:"title,omitempty"`
	Mode        string `json:"mode,omitempty"`
	Description string `json:"description,omitempty"`
	Source      string `json:"source"`
	Route       string `json:"route"`
	Target      string `json:"target"`
}

var workflowKey = regexp.MustCompile(`^[a-zA-Z][a-zA-Z0-9_-]{0,63}$`)

func validateWorkflow(w Workflow) error {
	w.projectRuleEdges()
	if len(w.InputChoices) > 8 {
		return errors.New("too many workflow input choices")
	}
	keys := make(map[string]bool)
	for _, choice := range w.InputChoices {
		if len(choice.Key) > 64 || !envName.MatchString(choice.Key) || keys[choice.Key] ||
			strings.TrimSpace(choice.Label) == "" || len(choice.Label) > 160 ||
			len(choice.Options) == 0 || len(choice.Options) > 12 {
			return errors.New("invalid workflow input choice")
		}
		keys[choice.Key] = true
		values := make(map[string]bool)
		for _, option := range choice.Options {
			if !workflowKey.MatchString(option.Value) || values[option.Value] ||
				strings.TrimSpace(option.Label) == "" || len(option.Label) > 160 {
				return fmt.Errorf("invalid option for workflow parameter %s", choice.Key)
			}
			values[option.Value] = true
		}
	}
	if w.Environment != "" && w.Environment != "opensandbox" {
		return errors.New("unsupported workflow environment")
	}
	if w.Environment == "opensandbox" {
		for _, n := range w.Nodes {
			if n.Kind == "connector" {
				return errors.New("host Connector nodes cannot run in OpenSandbox")
			}
		}
	}
	if strings.TrimSpace(w.Name) == "" || len(w.Name) > 200 {
		return errors.New("workflow name is required (up to 200 bytes)")
	}
	if len(w.Nodes) == 0 || len(w.Nodes) > 128 || len(w.Edges) > 512 {
		return errors.New("workflow needs 1–128 nodes and at most 512 edges")
	}
	if w.MaxSteps < 1 || w.MaxSteps > 1000 {
		return errors.New("max_steps must be between 1 and 1000")
	}
	if w.ContextVersion < 0 || w.ContextVersion > 2 {
		return errors.New("unsupported context_version")
	}
	nodes := map[string]WorkflowNode{}
	for _, n := range w.Nodes {
		if !workflowKey.MatchString(n.ID) {
			return fmt.Errorf("invalid node key: %s", n.ID)
		}
		if _, ok := nodes[n.ID]; ok {
			return fmt.Errorf("duplicate node: %s", n.ID)
		}
		if strings.TrimSpace(n.Name) == "" || len(n.Name) > 200 || len(n.Prompt) > 32000 {
			return fmt.Errorf("invalid name or prompt for node %s", n.ID)
		}
		for _, v := range []float64{n.X, n.Y} {
			if math.IsNaN(v) || math.IsInf(v, 0) || v < 0 || v > 10000 {
				return fmt.Errorf("invalid position for node %s", n.ID)
			}
		}
		if n.Kind != "execution" && n.Execution != nil {
			return errors.New("execution settings require an execution node")
		}
		switch n.Kind {
		case "execution":
			if n.Agent != nil || n.AgentID != "" || n.ConnectorID != "" || n.ConnectorInput != (ConnectorInput{}) || n.Prompt != "" || n.ContinuationLimit != 0 || n.AllowUserInput != nil {
				return errors.New("execution node contains settings for another node kind")
			}
			if err := validateWorkflowExecution(n.Execution); err != nil {
				return fmt.Errorf("node %s: %w", n.ID, err)
			}
			if n.Execution.Mode != "mcp" && w.Environment != "opensandbox" {
				return errors.New("code and project commands require an OpenSandbox Run environment")
			}
		case "agent":
			if (n.AgentID == "") == (n.Agent == nil) || n.ConnectorID != "" {
				return fmt.Errorf("node %s requires one agent", n.ID)
			}
			if w.ContextVersion == 2 && n.Agent != nil && n.Agent.SeedDir != "" {
				return fmt.Errorf("node %s: set the shared workspace when starting the Run, not a node seed_dir", n.ID)
			}
		case "connector":
			if n.ConnectorID == "" || n.AgentID != "" || n.Agent != nil {
				return fmt.Errorf("node %s requires one connector", n.ID)
			}
		case "approval", "end":
			if n.AgentID != "" || n.ConnectorID != "" || n.Agent != nil {
				return fmt.Errorf("node %s cannot reference an executor", n.ID)
			}
		default:
			return fmt.Errorf("unsupported node kind: %s", n.Kind)
		}
		if n.ContinuationLimit < 0 || n.ContinuationLimit > 10 || n.ExecutionTimeoutSeconds < 0 || n.ExecutionTimeoutSeconds > 86400 {
			return fmt.Errorf("invalid continuation limits for node %s", n.ID)
		}
		if err := validateRuleHandoff(w, n); err != nil {
			return fmt.Errorf("node %s: %w", n.ID, err)
		}
		if err := validateCompletionConfig(w, n); err != nil {
			return fmt.Errorf("node %s: %w", n.ID, err)
		}
		nodes[n.ID] = n
	}
	if _, ok := nodes[w.Entry]; !ok {
		return errors.New("entry node does not exist")
	}
	for _, node := range w.Nodes {
		if node.Execution == nil {
			continue
		}
		for _, binding := range node.Execution.Bindings {
			if binding.Node != "" {
				if _, ok := nodes[binding.Node]; !ok {
					return fmt.Errorf("node %s references a missing result node", node.ID)
				}
			}
		}
	}
	for _, id := range w.StartNodes {
		if _, ok := nodes[id]; !ok {
			return fmt.Errorf("start node does not exist: %s", id)
		}
	}
	forward, reverse := map[string][]string{}, map[string][]string{}
	routes := map[[2]string]bool{}
	for _, e := range w.Edges {
		source, ok := nodes[e.Source]
		if !ok {
			return fmt.Errorf("edge source missing: %s", e.Source)
		}
		if _, ok := nodes[e.Target]; !ok {
			return fmt.Errorf("edge target missing: %s", e.Target)
		}
		if source.Kind == "end" {
			return fmt.Errorf("end node %s cannot have outgoing edges", source.ID)
		}
		if !workflowKey.MatchString(e.Route) {
			return fmt.Errorf("invalid route: %s", e.Route)
		}
		if e.Mode != "" && e.Mode != "handoff" && e.Mode != "automatic" {
			return fmt.Errorf("invalid edge mode: %s", e.Mode)
		}
		if len(e.Description) > 4000 {
			return errors.New("edge description exceeds 4000 bytes")
		}
		if e.Mode == "handoff" && source.Kind != "agent" {
			return errors.New("only Agent nodes can choose handoff edges")
		}

		key := [2]string{e.Source, e.Route}
		if routes[key] {
			return fmt.Errorf("ambiguous route %s on %s", e.Route, e.Source)
		}
		routes[key] = true
		forward[e.Source] = append(forward[e.Source], e.Target)
		reverse[e.Target] = append(reverse[e.Target], e.Source)
	}
	for _, n := range w.Nodes {
		skip := n.SkipApproval
		if skip == nil {
			continue
		}
		if n.Kind != "approval" || !routes[[2]string{n.ID, skip.Route}] {
			return fmt.Errorf("node %s: skipping approval requires an approval node with an outgoing route", n.ID)
		}
		if !slices.ContainsFunc(w.InputChoices, func(choice WorkflowInputChoice) bool {
			return choice.Key == skip.Parameter && slices.ContainsFunc(choice.Options, func(option WorkflowInputOption) bool {
				return option.Value == skip.Value
			})
		}) {
			return fmt.Errorf("node %s: skipping approval requires a declared workflow input option", n.ID)
		}
	}
	walk := func(starts []string, graph map[string][]string) map[string]bool {
		seen := map[string]bool{}
		queue := append([]string(nil), starts...)
		for len(queue) > 0 {
			id := queue[0]
			queue = queue[1:]
			if seen[id] {
				continue
			}
			seen[id] = true
			queue = append(queue, graph[id]...)
		}
		return seen
	}
	reachable := walk([]string{w.Entry}, forward)
	ends := []string{}
	for _, n := range w.Nodes {
		if n.Kind == "end" {
			ends = append(ends, n.ID)
		}
	}
	canFinish := walk(ends, reverse)
	for _, n := range w.Nodes {
		if !reachable[n.ID] {
			return fmt.Errorf("unreachable node: %s", n.ID)
		}
		if !canFinish[n.ID] {
			return fmt.Errorf("node %s has no path to an end", n.ID)
		}
	}
	if w.ContextVersion >= 1 {
		for _, n := range w.Nodes {
			if n.Kind == "agent" {
				if _, err := workflowNodeInstructions(w, n); err != nil {
					return err
				}
			}
		}
	}
	return validateWorkflowHooks(w)
}

func (s *Store) initWorkflows() error {
	_, e := s.DB.Exec(`CREATE TABLE IF NOT EXISTS workflows(id TEXT PRIMARY KEY,revision INTEGER NOT NULL,definition TEXT NOT NULL)`)
	if e != nil {
		return e
	}
	// Keep deleted definitions solely for existing conversation authorization.
	var deletedColumn int
	if e = s.DB.QueryRow(`SELECT count(*) FROM pragma_table_info('workflows') WHERE name='deleted'`).Scan(&deletedColumn); e != nil {
		return e
	}
	if deletedColumn == 0 {
		if _, e = s.DB.Exec(`ALTER TABLE workflows ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0`); e != nil {
			return e
		}
	}
	if e = s.initWorkflowRuns(); e != nil {
		return e
	}
	if e = s.initConnectors(); e != nil {
		return e
	}
	if e = s.initWorkflowHooks(); e != nil {
		return e
	}
	return s.initRunEnvironments()
}
func workflowAllowed(c Caller, w Workflow) bool {
	return c.Admin || c.UserID != "" && slices.Contains(w.AuthorizedUsers, c.UserID)
}
func (s *Store) Workflow(c Caller, id string) (Workflow, error) { return editableWorkflow(s.DB, c, id) }

// Shared by reads and transactional recovery checks; deleted workflows cannot
// start or resume work, while their stored grants still protect native history.
func editableWorkflow(q rowQuerier, c Caller, id string) (Workflow, error) {
	var w Workflow
	var raw string
	e := q.QueryRow(`SELECT definition FROM workflows WHERE id=? AND deleted=0`, id).Scan(&raw)
	if errors.Is(e, sql.ErrNoRows) {
		return w, ErrNotFound
	}
	if e != nil {
		return w, e
	}
	if e = json.Unmarshal([]byte(raw), &w); e != nil {
		return w, e
	}
	if !workflowAllowed(c, w) {
		return Workflow{}, ErrForbidden
	}
	return w, nil
}
func (s *Store) Workflows(c Caller) ([]Workflow, error) {
	rows, e := s.DB.Query(`SELECT definition FROM workflows WHERE deleted=0 ORDER BY id`)
	if e != nil {
		return nil, e
	}
	defer rows.Close()
	result := []Workflow{}
	for rows.Next() {
		var raw string
		var w Workflow
		if e = rows.Scan(&raw); e != nil {
			return nil, e
		}
		if e = json.Unmarshal([]byte(raw), &w); e != nil {
			return nil, e
		}
		if workflowAllowed(c, w) {
			result = append(result, w)
		}
	}
	return result, rows.Err()
}
func (s *Store) SaveWorkflow(c Caller, w Workflow) (Workflow, error) {
	if !c.Admin {
		return w, ErrForbidden
	}
	w.projectRuleEdges()
	w.Name = strings.TrimSpace(w.Name)
	if w.MaxSteps == 0 {
		w.MaxSteps = 100
	}
	if e := validateWorkflow(w); e != nil {
		return w, e
	}
	if w.ID == "" {
		if w.Revision != 0 {
			return w, ErrConflict
		}
		w.ID = newID()
	} else if !regexp.MustCompile(`^[a-f0-9]{32}$`).MatchString(w.ID) || w.Revision < 1 {
		return w, ErrConflict
	}
	tx, e := s.DB.Begin()
	if e != nil {
		return w, e
	}
	defer tx.Rollback()
	for _, id := range w.AuthorizedUsers {
		var n int
		if e = tx.QueryRow(`SELECT count(*) FROM users WHERE user_id=?`, id).Scan(&n); e != nil {
			return w, e
		}
		if n != 1 {
			return w, fmt.Errorf("authorized user does not exist: %s", id)
		}
	}
	if _, err := freezeExecutionTools(tx, w); err != nil {
		return w, err
	}
	for _, n := range w.Nodes {
		if n.Kind == "connector" {
			v, err := loadConnector(tx, n.ConnectorID)
			if err != nil {
				return w, err
			}
			if err = validateConnectorNode(v, n, w); err != nil {
				return w, fmt.Errorf("node %s: %w", n.ID, err)
			}
		}
		if n.Kind == "agent" {
			if n.Agent != nil {
				if err := validateWorkflowAgent(tx, *n.Agent); err != nil {
					return w, fmt.Errorf("node %s: %w", n.ID, err)
				}
				continue
			}
			var count int
			if e = tx.QueryRow(`SELECT count(*) FROM agents WHERE id=?`, n.AgentID).Scan(&count); e != nil {
				return w, e
			}
			if count != 1 {
				return w, fmt.Errorf("agent does not exist for node %s", n.ID)
			}
		}
	}
	for _, hook := range w.Hooks {
		v, err := loadConnector(tx, hook.ConnectorID)
		if err != nil {
			return w, err
		}
		if err = validateHookAction(v, hook, w); err != nil {
			return w, err
		}
	}
	previous := w.Revision
	w.Revision++
	w.Updated = now()
	raw, e := json.Marshal(w)
	if e != nil {
		return w, e
	}
	if previous == 0 {
		_, e = tx.Exec(`INSERT INTO workflows(id,revision,definition) VALUES(?,?,?)`, w.ID, w.Revision, string(raw))
	} else {
		var result sql.Result
		result, e = tx.Exec(`UPDATE workflows SET revision=?,definition=? WHERE id=? AND revision=? AND deleted=0`, w.Revision, string(raw), w.ID, previous)
		if e == nil {
			var count int64
			count, e = result.RowsAffected()
			if e == nil && count != 1 {
				return w, fmt.Errorf("%w: workflow changed; reload before saving", ErrConflict)
			}
		}
	}
	if e != nil {
		return w, e
	}
	return w, tx.Commit()
}

// DeleteWorkflow removes only the editable definition. Runs retain their frozen
// definitions and evidence. Revision checking protects a concurrently edited graph.
func (s *Store) DeleteWorkflow(c Caller, id string, revision int64) error {
	if !c.Admin {
		return ErrForbidden
	}
	if revision < 1 {
		return errors.New("workflow revision is required")
	}
	tx, err := s.DB.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	var current int64
	if err = tx.QueryRow(`SELECT revision FROM workflows WHERE id=? AND deleted=0`, id).Scan(&current); errors.Is(err, sql.ErrNoRows) {
		return ErrNotFound
	} else if err != nil {
		return err
	}
	if current != revision {
		return fmt.Errorf("%w: 工作流已更新，请刷新后再删除", ErrConflict)
	}
	var active int
	if err = tx.QueryRow(`SELECT count(*) FROM workflow_runs WHERE workflow_id=? AND status NOT IN ('completed','cancelled','failed','stopped')`, id).Scan(&active); err != nil {
		return err
	}
	if active != 0 {
		return fmt.Errorf("%w: 工作流有进行中或等待中的运行，请先停止运行", ErrConflict)
	}
	if _, err = tx.Exec(`UPDATE workflows SET deleted=1 WHERE id=? AND revision=?`, id, revision); err != nil {
		return err
	}
	return tx.Commit()
}

func (h *Server) workflowRoutes() {
	h.workflowRuleRoutes()
	h.mux.HandleFunc("GET /api/workflows", h.protect(false, func(w http.ResponseWriter, r *http.Request, c Caller) {
		v, e := h.store.Workflows(c)
		if e != nil {
			fail(w, e)
			return
		}
		respond(w, 200, workflowHTTPValue(c, v))
	}))
	h.mux.HandleFunc("GET /api/workflows/{id}", h.protect(false, func(w http.ResponseWriter, r *http.Request, c Caller) {
		v, e := h.store.Workflow(c, r.PathValue("id"))
		if e != nil {
			fail(w, e)
			return
		}
		respond(w, 200, workflowHTTPValue(c, v))
	}))
	save := h.protect(true, func(w http.ResponseWriter, r *http.Request, c Caller) {
		var v Workflow
		if e := decode(w, r, &v); e != nil {
			fail(w, e)
			return
		}
		if r.Method == "POST" {
			if v.ID != "" || v.Revision != 0 {
				fail(w, errors.New("new workflow must not include id or revision"))
				return
			}
		} else {
			if v.ID != "" && v.ID != r.PathValue("id") {
				fail(w, errors.New("workflow id differs from URL"))
				return
			}
			v.ID = r.PathValue("id")
		}
		v, e := h.store.SaveWorkflow(c, v)
		if e != nil {
			fail(w, e)
			return
		}
		code := 200
		if r.Method == "POST" {
			code = 201
		}
		respond(w, code, workflowHTTPValue(c, v))
	})
	h.mux.HandleFunc("DELETE /api/workflows/{id}", h.protect(true, func(w http.ResponseWriter, r *http.Request, c Caller) {
		var in struct {
			Revision int64 `json:"revision"`
		}
		if err := decode(w, r, &in); err != nil {
			fail(w, err)
			return
		}
		if err := h.store.DeleteWorkflow(c, r.PathValue("id"), in.Revision); err != nil {
			fail(w, err)
			return
		}
		respond(w, 200, map[string]bool{"deleted": true})
	}))
	h.mux.HandleFunc("POST /api/workflows", save)
	h.mux.HandleFunc("PUT /api/workflows/{id}", save)
}
