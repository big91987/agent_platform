package platform

import (
	"context"
	"encoding/json"
	"net/url"
	"strconv"
	"strings"
)

func githubDiscussionRepository(input json.RawMessage) string {
	var request struct {
		URL string `json:"url"`
	}
	if json.Unmarshal(input, &request) != nil {
		return ""
	}
	address, err := url.Parse(request.URL)
	if err != nil || address.Scheme != "https" || !strings.EqualFold(address.Host, "github.com") ||
		address.User != nil || address.RawQuery != "" || address.ForceQuery || address.EscapedPath() != address.Path {
		return ""
	}
	parts := strings.Split(strings.TrimSuffix(strings.TrimPrefix(address.Path, "/"), "/"), "/")
	if len(parts) != 4 || (parts[2] != "issues" && parts[2] != "pull") {
		return ""
	}
	number, err := strconv.ParseUint(parts[3], 10, 64)
	if err != nil || number == 0 || strconv.FormatUint(number, 10) != parts[3] {
		return ""
	}
	repository := parts[0] + "/" + parts[1]
	if !githubRepo.MatchString(repository) || parts[0] == "." || parts[0] == ".." || parts[1] == "." || parts[1] == ".." {
		return ""
	}
	return repository
}

// Use the repository of the completed Issue connector in this conversation's
// active workflow. An Issue mentioned in model output is not a permission grant.
func (x *Claude) workflowGitHubReadAllowed(ctx context.Context, c Conversation, input json.RawMessage) bool {
	if x.Store == nil || !c.Snapshot.NetworkAccess {
		return false
	}
	repository := githubDiscussionRepository(input)
	if repository == "" {
		return false
	}
	var id string
	if err := x.Store.DB.QueryRowContext(ctx, `SELECT r.id FROM workflow_steps s JOIN workflow_runs r ON r.id=s.run_id
		WHERE s.conversation_id=? AND s.seq=r.seq AND r.status='running'`, c.ID).Scan(&id); err != nil {
		return false
	}
	run, err := x.Store.WorkflowRun(Caller{UserID: c.UserID}, id)
	if err != nil {
		return false
	}
	owner, err := x.Store.workflowCaller(run)
	if err != nil {
		return false
	}
	for _, step := range run.Steps {
		if step.Status != "completed" || step.Receipt == nil || step.Receipt.Kind != "github.issue" || step.Receipt.Number < 1 {
			continue
		}
		node := run.Definition.node(step.NodeID)
		frozen, ok := run.Connectors[node.ConnectorID]
		if !ok || frozen.Kind != "github.issue" || !strings.EqualFold(frozen.Repository, repository) {
			continue
		}
		live, err := x.Store.Connector(owner, frozen.ID)
		if err == nil && live.Enabled && live.Kind == frozen.Kind && strings.EqualFold(live.Repository, repository) {
			return true
		}
	}
	return false
}
