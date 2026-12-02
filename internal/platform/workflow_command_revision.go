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

// Administrative return can pin an installed revision. An explicit entry
// change can retire environment references, but cannot gain or remap them.
func pinCommandRevisions(tx *sql.Tx, run WorkflowRun, owner Caller, revisions map[string]int64, useInstalledArgs, useInstalledEntry bool) (string, error) {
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
			!filepath.IsAbs(current.Args[0]) || !filepath.IsAbs(prior.Args[0]) {
			return "", errors.New("command revision must retain the executable and workspace, with an absolute installed script")
		}
		sameRefs := maps.Equal(current.EnvRefs, prior.EnvRefs)
		if useInstalledEntry {
			for name, ref := range current.EnvRefs {
				if previous, ok := prior.EnvRefs[name]; !ok || previous != ref {
					return "", errors.New("an installed command entry can only remove environment references")
				}
			}
		} else if !sameRefs || filepath.Base(current.Args[0]) != filepath.Base(prior.Args[0]) {
			return "", errors.New("command revision must retain the script name and environment references")
		}
		argsChanged := !slices.Equal(current.Args[1:], prior.Args[1:])
		if !useInstalledArgs && (argsChanged || current.Args[0] == prior.Args[0]) {
			return "", errors.New("command revision must change only the versioned script path")
		}
		if useInstalledArgs && slices.Equal(current.Args, prior.Args) && sameRefs {
			return "", errors.New("command revision has no script, argument or environment reference changes")
		}
		if err = connectorWorkspace(frozen, run.WorkspacePath); err != nil {
			return "", err
		}
		next := prior
		next.Args = slices.Clone(current.Args)
		if useInstalledEntry {
			next.EnvRefs = maps.Clone(current.EnvRefs)
		}
		next.Revision = revision
		raw, err := json.Marshal(next)
		if err != nil {
			return "", err
		}
		if _, err = tx.Exec(`INSERT INTO workflow_run_command_revisions(run_id,seq,connector_id,definition) VALUES(?,?,?,?)`,
			run.ID, run.Seq+1, id, string(raw)); err != nil {
			return "", err
		}
		note := fmt.Sprintf("%s %d→%d", id, prior.Revision, revision)
		if useInstalledEntry {
			note += "（采用已登记命令入口）"
		} else if argsChanged {
			note += "（采用已登记命令参数）"
		}
		notes = append(notes, note)
	}
	sort.Strings(notes)
	return strings.Join(notes, ", "), nil
}
