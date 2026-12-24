package platform

import (
	"fmt"
	"os"
	"path/filepath"
	"time"
)

type EventCompactOptions struct {
	PruneNoisySystem bool
	OlderThanDays    int
	Vacuum           bool
}

type EventCompactReport struct {
	DeletedNoisyEvents int64 `json:"deleted_noisy_events"`
	DeletedOldEvents   int64 `json:"deleted_old_events"`
	BytesBefore        int64 `json:"bytes_before"`
	BytesAfter         int64 `json:"bytes_after"`
	Vacuumed           bool  `json:"vacuumed"`
}

func (s *Store) dbSizeBytes() int64 {
	var total int64
	for _, suffix := range []string{"", "-wal", "-shm"} {
		if info, err := os.Stat(filepath.Join(s.Dir, "platform.db"+suffix)); err == nil {
			total += info.Size()
		}
	}
	return total
}

// CompactEvents prunes high-frequency ephemeral telemetry rows and optionally
// verbose events from aged idle/terminal conversations, then checkpoints and
// vacuums SQLite to return freed pages to the OS. Messages and run records are
// preserved intact.
func (s *Store) CompactEvents(opts EventCompactOptions) (EventCompactReport, error) {
	if opts.OlderThanDays < 0 {
		return EventCompactReport{}, fmt.Errorf("older-than-days must be nonnegative")
	}
	report := EventCompactReport{BytesBefore: s.dbSizeBytes()}
	if opts.PruneNoisySystem {
		res, err := s.DB.Exec(
			`DELETE FROM events WHERE type='claude.system' AND json_extract(raw, '$.native.subtype')='thinking_tokens'`,
		)
		if err != nil {
			return report, err
		}
		if n, err := res.RowsAffected(); err == nil {
			report.DeletedNoisyEvents = n
		}
	}
	if opts.OlderThanDays > 0 {
		cutoff := time.Now().UTC().AddDate(0, 0, -opts.OlderThanDays).Format(time.RFC3339Nano)
		res, err := s.DB.Exec(`
			DELETE FROM events
			WHERE conversation_id IN (
				SELECT id FROM conversations
				WHERE status NOT IN ('running', 'queued', 'stopping')
				  AND updated < ?
			)
			AND type NOT LIKE 'platform.%'
			AND type NOT IN ('thread.started', 'turn.started', 'turn.completed', 'turn.failed', 'claude.result')`,
			cutoff,
		)
		if err != nil {
			return report, err
		}
		if n, err := res.RowsAffected(); err == nil {
			report.DeletedOldEvents = n
		}
	}
	if opts.Vacuum && (report.DeletedNoisyEvents > 0 || report.DeletedOldEvents > 0) {
		if _, err := s.DB.Exec(`PRAGMA wal_checkpoint(TRUNCATE)`); err != nil {
			return report, err
		}
		if _, err := s.DB.Exec(`VACUUM`); err != nil {
			return report, err
		}
		report.Vacuumed = true
	}
	report.BytesAfter = s.dbSizeBytes()
	return report, nil
}
