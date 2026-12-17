package terminal

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// TestTerminalContract decodes the recorded terminal.session payload and result
// (tests/contract/terminals.json) into the daemon types, unknown keys refused: NetStudio and
// the daemon agree on every key.
func TestTerminalContract(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "contract", "terminals.json"))
	if err != nil {
		t.Fatal(err)
	}
	var scenario struct {
		Steps []struct {
			Name    string `json:"name"`
			Request *struct {
				Path string          `json:"path"`
				Body json.RawMessage `json:"body"`
			} `json:"request"`
			Response *struct {
				Body json.RawMessage `json:"body"`
			} `json:"response"`
		} `json:"steps"`
	}
	if err := json.Unmarshal(data, &scenario); err != nil {
		t.Fatal(err)
	}
	strict := func(raw json.RawMessage, into any) {
		t.Helper()
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.DisallowUnknownFields()
		if err := dec.Decode(into); err != nil {
			t.Fatalf("decode %s into %T: %v", raw, into, err)
		}
	}
	payloads, results := 0, 0
	for _, step := range scenario.Steps {
		if step.Request == nil || step.Response == nil {
			continue
		}
		if step.Request.Path == "/daemon/v1/jobs/next?wait=0" {
			var job struct {
				Payload json.RawMessage `json:"payload"`
			}
			_ = json.Unmarshal(step.Response.Body, &job)
			var spec Spec
			strict(job.Payload, &spec)
			parsed, err := ParseSpec(job.Payload)
			if err != nil || parsed.Method != MethodSSH || parsed.Password == "" {
				t.Errorf("payload %+v: %v", parsed, err)
			}
			payloads++
		}
		if filepath.Base(step.Request.Path) == "result" {
			var body struct {
				Result json.RawMessage `json:"result"`
			}
			_ = json.Unmarshal(step.Request.Body, &body)
			var result Result
			strict(body.Result, &result)
			results++
		}
	}
	if payloads != 1 || results != 1 {
		t.Fatalf("%d payloads and %d results in the scenario", payloads, results)
	}
}
