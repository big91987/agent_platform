package platform

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestStoreCompactEventsPrunesNoisyAndAgedVerboseEvents(t *testing.T) {
	s, err := OpenStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()

	agent, err := s.SaveAgent(Agent{Name: "Claude", Executor: "claude", Enabled: true})
	if err != nil {
		t.Fatal(err)
	}
	caller := Caller{Admin: true, Source: "api", UserID: "admin"}
	oldReceipt, err := s.Submit(caller, Input{AgentID: agent.ID, UserID: "admin", Message: "old task"})
	if err != nil {
		t.Fatal(err)
	}
	activeReceipt, err := s.Submit(caller, Input{AgentID: agent.ID, UserID: "admin", Message: "active task"})
	if err != nil {
		t.Fatal(err)
	}

	// Mark old conversation completed and aged 30 days; mark active conversation running.
	aged := time.Now().UTC().AddDate(0, 0, -30).Format(time.RFC3339Nano)
	if _, err := s.DB.Exec(`UPDATE conversations SET status='idle', updated=? WHERE id=?`, aged, oldReceipt.ConversationID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.DB.Exec(`UPDATE conversations SET status='running', updated=? WHERE id=?`, aged, activeReceipt.ConversationID); err != nil {
		t.Fatal(err)
	}

	padding := strings.Repeat("x", 4096)
	for i := 0; i < 40; i++ {
		raw, _ := json.Marshal(map[string]any{
			"type": "claude.system",
			"native": map[string]any{
				"type":                   "system",
				"subtype":                "thinking_tokens",
				"estimated_tokens":       i + 1,
				"estimated_tokens_delta": 1,
				"pad":                    padding,
			},
		})
		if err := s.RecordEvent(oldReceipt.ConversationID, oldReceipt.MessageID, raw); err != nil {
			t.Fatal(err)
		}
	}
	// Keep non-ephemeral system init, lifecycle, and result events, plus a verbose claude.user event.
	for _, ev := range []map[string]any{
		{"type": "claude.system", "native": map[string]any{"type": "system", "subtype": "init", "model": "fixture"}},
		{"type": "claude.user", "native": map[string]any{"type": "user", "blob": padding}},
		{"type": "claude.result", "native": map[string]any{"type": "result", "duration_api_ms": 120}},
		{"type": "platform.execution.completed", "message_id": oldReceipt.MessageID},
	} {
		raw, _ := json.Marshal(ev)
		if err := s.RecordEvent(oldReceipt.ConversationID, oldReceipt.MessageID, raw); err != nil {
			t.Fatal(err)
		}
	}
	// Active conversation has both a noisy thinking_tokens event and a verbose claude.user event.
	for _, ev := range []map[string]any{
		{"type": "claude.system", "native": map[string]any{"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 5}},
		{"type": "claude.user", "native": map[string]any{"type": "user", "blob": padding}},
	} {
		raw, _ := json.Marshal(ev)
		if err := s.RecordEvent(activeReceipt.ConversationID, activeReceipt.MessageID, raw); err != nil {
			t.Fatal(err)
		}
	}

	report, err := s.CompactEvents(EventCompactOptions{
		PruneNoisySystem: true,
		OlderThanDays:    14,
		Vacuum:           true,
	})
	if err != nil {
		t.Fatal(err)
	}
	if report.DeletedNoisyEvents != 41 {
		t.Fatalf("DeletedNoisyEvents = %d, want 41", report.DeletedNoisyEvents)
	}
	if report.DeletedOldEvents != 2 {
		// old conversation's claude.system(init) + claude.user are pruned when aged > 14d;
		// claude.result and platform.execution.completed are preserved.
		t.Fatalf("DeletedOldEvents = %d, want 2", report.DeletedOldEvents)
	}
	if !report.Vacuumed || report.BytesAfter >= report.BytesBefore {
		t.Fatalf("expected vacuum to shrink db: %+v", report)
	}

	oldEvents, err := s.Events(oldReceipt.ConversationID, 0)
	if err != nil {
		t.Fatal(err)
	}
	if len(oldEvents) != 2 || oldEvents[0].Type != "claude.result" || oldEvents[1].Type != "platform.execution.completed" {
		t.Fatalf("unexpected remaining events in aged conversation: %+v", oldEvents)
	}

	activeEvents, err := s.Events(activeReceipt.ConversationID, 0)
	if err != nil {
		t.Fatal(err)
	}
	if len(activeEvents) != 1 || activeEvents[0].Type != "claude.user" {
		t.Fatalf("active conversation verbose events should be preserved: %+v", activeEvents)
	}
}
