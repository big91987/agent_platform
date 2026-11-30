package platform

import (
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"path/filepath"
	"slices"
	"sort"
	"strings"
)

func effectiveRunCommand(q interface{ QueryRow(string, ...any) *sql.Row }, run string, seq int, frozen Connector) (Connector, error) {
	var raw string
	err := q.QueryRow(`SELECT definition FROM workflow_run_command_revisions
		WHERE run_id=? AND connector_id=? AND seq<=? ORDER BY seq DESC LIMIT 1`, run, frozen.ID, seq).Scan(&raw)
	if errors.Is(err, sql.ErrNoRows) {
		return frozen, nil
	}
	if err != nil {
		return frozen, err
	}
	var current Connector
	err = json.Unmarshal([]byte(raw), &current)
	return current, err
}

// Only a versioned script at the same entry point can replace the previous
// implementation. The frozen arguments, workspace and grants stay in force.
func pinCommandRevisions(tx *sql.Tx, run WorkflowRun, owner Caller, revisions map[string]int64) (string, error) {
	var notes []string
	for id, revision := range revisions {
		frozen, ok := run.Connectors[id]
		if !ok || frozen.Kind != "command" || len(frozen.Args) == 0 {
			return "", errors.New("can update only a frozen command script")
		}
		prior, err := effectiveRunCommand(tx, run.ID, run.Seq, frozen)
		if err != nil {
			return "", err
		}
		current, err := loadConnector(tx, id)
		if err != nil {
			return "", err
		}
		if current.Revision != revision || revision <= prior.Revision || !current.Enabled || !connectorAllowed(owner, current) {
			return "", ErrConflict
		}
		if current.Kind != "command" || current.Executable != frozen.Executable ||
			current.WorkspaceRoot != frozen.WorkspaceRoot || len(current.Args) == 0 ||
			!slices.Equal(current.Args[1:], frozen.Args[1:]) || !maps.Equal(current.EnvRefs, frozen.EnvRefs) ||
			!filepath.IsAbs(current.Args[0]) || !filepath.IsAbs(frozen.Args[0]) ||
			filepath.Base(current.Args[0]) != filepath.Base(frozen.Args[0]) || current.Args[0] == prior.Args[0] {
			return "", errors.New("command revision must change only the versioned script path")
		}
		if err = connectorWorkspace(frozen, run.WorkspacePath); err != nil {
			return "", err
		}
		next := frozen
		next.Args = append([]string{current.Args[0]}, frozen.Args[1:]...)
		next.Revision = revision
		raw, err := json.Marshal(next)
		if err != nil {
			return "", err
		}
		if _, err = tx.Exec(`INSERT INTO workflow_run_command_revisions(run_id,seq,connector_id,definition) VALUES(?,?,?,?)`,
			run.ID, run.Seq+1, id, string(raw)); err != nil {
			return "", err
		}
		notes = append(notes, fmt.Sprintf("%s %d→%d", id, prior.Revision, revision))
	}
	sort.Strings(notes)
	return strings.Join(notes, ", "), nil
}
