package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/clab"
)

// destroyUnmanagedPayloadOf returns the lab.destroy_unmanaged payload of
// tests/contract/destroy-unmanaged.json and its recorded result.
func destroyUnmanagedPayloadOf(t *testing.T) (json.RawMessage, json.RawMessage) {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "contract", "destroy-unmanaged.json"))
	if err != nil {
		t.Fatal(err)
	}
	var s struct {
		Steps []struct {
			Server  string          `json:"server"`
			Type    string          `json:"type"`
			Payload json.RawMessage `json:"payload"`
			Request *struct {
				Path string `json:"path"`
				Body struct {
					Result json.RawMessage `json:"result"`
				} `json:"body"`
			} `json:"request"`
		} `json:"steps"`
	}
	if err := json.Unmarshal(data, &s); err != nil {
		t.Fatal(err)
	}
	var payload, result json.RawMessage
	for _, step := range s.Steps {
		switch {
		case step.Server == "queue_job" && step.Type == LabDestroyUnmanaged:
			payload = step.Payload
		case step.Request != nil && strings.HasSuffix(step.Request.Path, "/result"):
			result = step.Request.Body.Result
		}
	}
	if payload == nil || result == nil {
		t.Fatal("no lab.destroy_unmanaged job in destroy-unmanaged.json")
	}
	return payload, result
}

// destroyHost is the hand-run host of read-topology.json with a fake containerlab whose
// destroy_keep removes the containers of the fake Docker (unless keep is set).
func destroyHost(t *testing.T, keep bool) (*Labs, *fakeDocker, *clab.Fake) {
	t.Helper()
	_, want, _ := readTopologyCase(t)
	l, d := handRunHost(t, want)
	fake := &clab.Fake{}
	fake.OnCall = func(call string) {
		if call == "destroy_keep" && !keep {
			d.mu.Lock()
			d.containers = nil
			d.mu.Unlock()
		}
	}
	l.Clab = fake
	return l, d, fake
}

func runDestroyUnmanaged(l *Labs, payload string) (any, error) {
	d := NewDispatcher(nil, quiet())
	l.Register(d)
	job := api.Job{ID: 1, Type: LabDestroyUnmanaged, Payload: json.RawMessage(payload)}
	return d.handlers[LabDestroyUnmanaged](context.Background(), job, &testOutput{})
}

const handDestroyPayload = `{"lab": "multivendor", "also": ["multivendor-r4"], "topology_file": "/opt/lab/topology.clab.yml"}`

// TestDestroyUnmanagedContract runs the payload of tests/contract/destroy-unmanaged.json.
func TestDestroyUnmanagedContract(t *testing.T) {
	payload, raw := destroyUnmanagedPayloadOf(t)
	l, d, fake := destroyHost(t, false)
	got, err := runDestroyUnmanaged(l, string(payload))
	if err != nil {
		t.Fatal(err)
	}
	gotJSON, _ := json.Marshal(got)
	if !jsonEqual(t, gotJSON, raw) {
		t.Errorf("result\n  %s\nwant\n  %s", gotJSON, raw)
	}
	if len(fake.Calls) == 0 || fake.Calls[0] != "destroy_keep /opt/lab/topology.clab.yml" {
		t.Errorf("containerlab calls %v: want one destroy_keep of the topology file", fake.Calls)
	}
	if len(d.containers) != 0 {
		t.Errorf("%d containers left", len(d.containers))
	}
}

// TestDestroyUnmanagedKeepsNothingButContainers: no cleanup call, no volume or network removal.
func TestDestroyUnmanagedKeepsVolumes(t *testing.T) {
	l, d, fake := destroyHost(t, false)
	if _, err := runDestroyUnmanaged(l, handDestroyPayload); err != nil {
		t.Fatal(err)
	}
	for _, call := range fake.Calls {
		if strings.HasPrefix(call, "destroy ") {
			t.Errorf("cleaning destroy called: %s", call)
		}
	}
	for _, call := range d.calls {
		if strings.Contains(call, "volume remove") || strings.Contains(call, "network remove") {
			t.Errorf("docker call %q", call)
		}
	}
}

func TestDestroyUnmanagedRefusals(t *testing.T) {
	cases := map[string]struct {
		payload string
		prepare func(*Labs, *fakeDocker)
		want    string
	}{
		"relative file": {
			payload: `{"lab": "multivendor", "topology_file": "topology.clab.yml"}`, want: "absolute path",
		},
		"not a yaml file": {
			payload: `{"lab": "multivendor", "topology_file": "/etc/shadow"}`, want: "absolute path",
		},
		"bad lab name": {
			payload: `{"lab": "../x", "topology_file": "/opt/lab/topology.clab.yml"}`, want: "not a valid containerlab lab name",
		},
		"unknown key": {
			payload: `{"lab": "multivendor", "topology_file": "/opt/lab/topology.clab.yml", "cleanup": true}`,
			want:    "payload cannot be read",
		},
		"netstudio label": {
			payload: handDestroyPayload, want: "NetStudio label netstudio.lab",
			prepare: func(_ *Labs, d *fakeDocker) { d.containers[0].Labels["netstudio.lab"] = "3" },
		},
		"another topology file": {
			payload: `{"lab": "multivendor", "topology_file": "/opt/lab/other.clab.yml"}`, want: "names the topology file",
		},
		"file gone": {
			payload: handDestroyPayload, want: "file gone",
			prepare: func(l *Labs, _ *fakeDocker) {
				_ = os.Remove(filepath.Join(l.HostRoot, "/opt/lab/topology.clab.yml"))
			},
		},
		"topology of another lab": {
			payload: handDestroyPayload, want: "is the one of lab",
			prepare: func(l *Labs, _ *fakeDocker) {
				path := filepath.Join(l.HostRoot, "/opt/lab/topology.clab.yml")
				_ = os.WriteFile(path, []byte("name: other\ntopology: {nodes: {}}\n"), 0o644)
			},
		},
		"inside a lab folder of NetStudio": {
			payload: handDestroyPayload, want: "lab folders of NetStudio",
			prepare: func(l *Labs, _ *fakeDocker) { l.Dir = "/opt" },
		},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			l, d, fake := destroyHost(t, false)
			if tc.prepare != nil {
				tc.prepare(l, d)
			}
			_, err := runDestroyUnmanaged(l, tc.payload)
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("error %v, want %q", err, tc.want)
			}
			if len(fake.Calls) != 0 {
				t.Errorf("containerlab called: %v", fake.Calls)
			}
		})
	}
}

func TestDestroyUnmanagedAlreadyGone(t *testing.T) {
	l, d, fake := destroyHost(t, false)
	d.containers = nil
	got, err := runDestroyUnmanaged(l, handDestroyPayload)
	if err != nil || !got.(DestroyResult).OK || len(fake.Calls) != 0 {
		t.Fatalf("result %v, error %v, calls %v", got, err, fake.Calls)
	}
}

func TestDestroyUnmanagedFailures(t *testing.T) {
	l, _, fake := destroyHost(t, false)
	fake.Errs = map[string]error{"destroy_keep": errors.New("docker said no")}
	if _, err := runDestroyUnmanaged(l, handDestroyPayload); err == nil || !strings.Contains(err.Error(), "docker said no") {
		t.Errorf("error %v", err)
	}
	// Containers still there after the destroy: the job fails and names them.
	l, _, _ = destroyHost(t, true)
	_, err := runDestroyUnmanaged(l, handDestroyPayload)
	if err == nil || !strings.Contains(err.Error(), "still on the host") || !strings.Contains(err.Error(), "clab-multivendor-r1-srl") {
		t.Errorf("error %v", err)
	}
}
