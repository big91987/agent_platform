package platform

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var (
	claudeDiagnosticValue = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$`)
	claudeHTTPError       = regexp.MustCompile(`^API Error: ([45][0-9]{2})(?:[[:space:]:-]|$)`)
	claudeNetworkError    = regexp.MustCompile(`\b(ECONNRESET|ECONNREFUSED|ETIMEDOUT|ENOTFOUND|EAI_AGAIN|EPIPE)\b`)
)

func claudeProviderHost(env []string, redact func(string) string) string {
	for _, entry := range env {
		key, value, _ := strings.Cut(entry, "=")
		if key != "ANTHROPIC_BASE_URL" {
			continue
		}
		if u, err := url.Parse(value); err == nil && (u.Scheme == "http" || u.Scheme == "https") {
			return claudeDiagnosticLabel(strings.ToLower(u.Hostname()), redact)
		}
		return ""
	}
	return ""
}

func claudeDiagnosticLabel(value string, redact func(string) string) string {
	if claudeDiagnosticValue.MatchString(value) && redact(value) == value {
		return value
	}
	return ""
}

func claudeProxyConfigured(env []string) bool {
	for _, entry := range env {
		key, value, _ := strings.Cut(entry, "=")
		switch strings.ToUpper(key) {
		case "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY":
			if value != "" {
				return true
			}
		}
	}
	return false
}

type claudeDiagnostics struct {
	logger        *slog.Logger
	redact        func(string) string
	submitted     time.Time
	first         *int64
	model         string
	requestID     string
	retries       int
	reportedError bool
	duration      *int64
	apiTime       *int64
}

func (d *claudeDiagnostics) event(kind string, event map[string]json.RawMessage) {
	switch kind {
	case "system":
		var subtype string
		json.Unmarshal(event["subtype"], &subtype)
		switch subtype {
		case "init":
			var model string
			json.Unmarshal(event["model"], &model)
			d.model = claudeDiagnosticLabel(model, d.redact)
		case "api_retry":
			d.retries++
			fields := []any{"model", d.model}
			for _, key := range []string{"attempt", "max_retries", "retry_delay_ms", "error_status"} {
				var v *int64
				if json.Unmarshal(event[key], &v) == nil && v != nil && *v >= 0 {
					if key == "error_status" {
						if *v < 400 || *v > 599 {
							continue
						}
						key = "http_status"
					}
					fields = append(fields, key, *v)
				}
			}
			var code string
			json.Unmarshal(event["error"], &code)
			d.logger.Info("claude_api_retry", append(fields, "error_kind", claudeErrorKind(code))...)
		}
	case "assistant":
		var code, requestID string
		json.Unmarshal(event["error"], &code)
		json.Unmarshal(event["request_id"], &requestID)
		var message struct {
			Model   string `json:"model"`
			Content []struct {
				Type string `json:"type"`
				Text string `json:"text"`
			} `json:"content"`
		}
		json.Unmarshal(event["message"], &message)
		safeRequestID := claudeDiagnosticLabel(requestID, d.redact)
		if code == "" {
			if safeRequestID != "" {
				d.requestID = safeRequestID
			}
			if model := claudeDiagnosticLabel(message.Model, d.redact); model != "" {
				d.model = model
			}
			if d.first == nil && len(message.Content) > 0 && !d.submitted.IsZero() {
				ms := time.Since(d.submitted).Milliseconds()
				d.first = &ms
			}
			return
		}
		fields := []any{"model", d.model, "error_kind", claudeErrorKind(code)}
		if safeRequestID != "" {
			fields = append(fields, "request_id", safeRequestID)
		}
		for _, block := range message.Content {
			if block.Type != "text" {
				continue
			}
			if details := claudeErrorDetails(block.Text); details != nil {
				fields = append(fields, details...)
				break
			}
		}
		d.logger.Info("claude_api_error", fields...)
		d.reportedError = true
	case "result":
		json.Unmarshal(event["duration_ms"], &d.duration)
		json.Unmarshal(event["duration_api_ms"], &d.apiTime)
		var failed bool
		json.Unmarshal(event["is_error"], &failed)
		if failed && !d.reportedError {
			var messages []string
			json.Unmarshal(event["errors"], &messages)
			for _, message := range messages {
				if details := claudeErrorDetails(message); details != nil {
					d.logger.Info("claude_api_error", append([]any{"model", d.model}, details...)...)
					break
				}
			}
		}
	}
}

// The CLI can expose transport details only inside a native error message.
// Copy the status or an allowlisted network code and discard the rest.
func claudeErrorDetails(message string) []any {
	if status := claudeHTTPError.FindStringSubmatch(message); len(status) > 0 {
		value, _ := strconv.Atoi(status[1])
		return []any{"http_status", value}
	}
	if network := claudeNetworkError.FindString(message); network != "" {
		return []any{"network_error", network}
	}
	return nil
}

func claudeErrorKind(code string) string {
	switch code {
	case "authentication_failed", "billing_error", "rate_limit", "invalid_request",
		"server_error", "overloaded", "max_output_tokens", "model_not_found",
		"connection_error", "timeout", "refusal":
		return code
	default:
		return "unknown"
	}
}

func (d *claudeDiagnostics) finish(ctxErr, runErr error) {
	outcome := "completed"
	if errors.Is(ctxErr, context.DeadlineExceeded) {
		outcome = "deadline_exceeded"
	} else if ctxErr != nil {
		outcome = "cancelled"
	} else if runErr != nil {
		outcome = "failed"
	}
	fields := []any{"outcome", outcome, "model", d.model, "turn_wall_ms", time.Since(d.submitted).Milliseconds(),
		"observed_api_retries", d.retries}
	for _, timing := range []struct {
		name  string
		value *int64
	}{
		{"first_model_message_ms", d.first},
		{"native_duration_ms", d.duration},
		{"native_api_duration_ms", d.apiTime},
	} {
		if timing.value != nil {
			fields = append(fields, timing.name, *timing.value)
		}
	}
	if d.requestID != "" {
		fields = append(fields, "last_model_request_id", d.requestID)
	}
	d.logger.Info("claude_turn_diagnostics", fields...)
}
