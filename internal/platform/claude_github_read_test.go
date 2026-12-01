package platform

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestClaudeAutomaticallyReadsDiscussionsInItsWorkflowRepository(t *testing.T) {
	s := testStore(t)
	owner, connector, workflow, dir := connectorFixture(t, s, Connector{
		Name: "Issue", Kind: "github.issue", Enabled: true,
		Repository: "owner/repo", TokenEnv: "TEST_GITHUB_TOKEN", TimeoutSeconds: 3,
	})
	t.Setenv("TEST_GITHUB_TOKEN", "test")
	original := githubClient
	t.Cleanup(func() { githubClient = original })
	githubClient = &http.Client{Transport: connectorTransport(func(req *http.Request) (*http.Response, error) {
		if req.Method != "GET" || req.URL.Path != "/repos/owner/repo/issues/42" {
			t.Errorf("unexpected request %s %s", req.Method, req.URL.Path)
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(
			`{"number":42,"html_url":"https://github.com/owner/repo/issues/42"}`)), Header: http.Header{}}, nil
	})}
	workflow.Nodes[0].ConnectorInput.IssueParameter = "issue_number"
	workflow.Nodes[1] = WorkflowNode{ID: "done", Name: "Read issue", Kind: "agent",
		Agent: &Agent{Executor: "claude", Sandbox: "workspace-write", NetworkAccess: true}}
	workflow.Nodes = append(workflow.Nodes, WorkflowNode{ID: "end", Name: "End", Kind: "end"})
	workflow.Edges = append(workflow.Edges, WorkflowEdge{Source: "done", Route: "next", Target: "end", Mode: "handoff"})
	workflow, err := s.SaveWorkflow(owner, workflow)
	if err != nil {
		t.Fatal(err)
	}
	run, err := s.StartWorkflow(owner, WorkflowStart{WorkflowID: workflow.ID, Input: "check linked issue",
		WorkspacePath: dir, Parameters: map[string]string{"issue_number": "42"}})
	if err != nil {
		t.Fatal(err)
	}
	engine := NewWorkflowEngine(s, nil, "")
	var conversationID string
	for deadline := time.Now().Add(4 * time.Second); time.Now().Before(deadline); {
		engine.Tick(context.Background())
		run, err = s.WorkflowRun(owner, run.ID)
		if err != nil {
			t.Fatal(err)
		}
		step := run.Steps[len(run.Steps)-1]
		if step.NodeID == "done" && step.ConversationID != "" {
			conversationID = step.ConversationID
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	c, err := s.Conversation(conversationID)
	if err != nil {
		t.Fatal(err)
	}
	claude := &Claude{Store: s}
	check := func(c Conversation, url string, want bool) {
		t.Helper()
		raw, _ := json.Marshal(map[string]string{"url": url})
		if got := claude.workflowGitHubReadAllowed(context.Background(), c, raw); got != want {
			t.Errorf("WebFetch %s allowed=%v, want %v", url, got, want)
		}
	}
	check(c, "https://github.com/OWNER/repo/issues/87", true)
	check(c, "https://github.com/owner/repo/pull/19#issuecomment-1", true)
	for _, url := range []string{
		"https://github.com/other/repo/issues/87",
		"https://github.com/owner/repo/issues/87?data=example",
		"https://github.com/owner/repo/issues/%38%37",
		"https://github.com/owner/repo/../../other/issues/87",
		"https://github.com/owner/repo/actions/runs/19",
		"https://github.com.example.org/owner/repo/issues/87",
		"http://github.com/owner/repo/issues/87",
	} {
		check(c, url, false)
	}
	offline := c
	offline.Snapshot.NetworkAccess = false
	check(offline, "https://github.com/owner/repo/issues/87", false)
	standalone := c
	standalone.ID = newID()
	check(standalone, "https://github.com/owner/repo/issues/87", false)
	connector.Enabled = false
	if _, err := s.SaveConnector(owner, connector); err != nil {
		t.Fatal(err)
	}
	check(c, "https://github.com/owner/repo/issues/87", false)
}
