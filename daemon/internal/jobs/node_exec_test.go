package jobs

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/terminal"
)

// fakeSSH plays the routers of node.exec: run gives the answer of a node.
type fakeSSH struct {
	mu      sync.Mutex
	specs   []terminal.Spec
	running int
	most    int
	run     func(ctx context.Context, spec terminal.Spec, commands []string) (terminal.CommandsRun, error)
}

func (f *fakeSSH) RunCommands(ctx context.Context, spec terminal.Spec, commands []string) (terminal.CommandsRun, error) {
	f.mu.Lock()
	f.specs = append(f.specs, spec)
	f.running++
	f.most = max(f.most, f.running)
	f.mu.Unlock()
	defer func() {
		f.mu.Lock()
		f.running--
		f.mu.Unlock()
	}()
	if f.run != nil {
		return f.run(ctx, spec, commands)
	}
	run := terminal.CommandsRun{HostKey: "SHA256:" + spec.Node}
	for _, c := range commands {
		run.Outputs = append(run.Outputs, spec.Node+" "+c+"\r\nline 2\r\n")
	}
	return run, nil
}

func newExecLabs() (*Labs, *fakeDocker, *fakeSSH) {
	d := newFakeDocker()
	d.execs = map[string]docker.ExecResult{}
	s := &fakeSSH{}
	return &Labs{Docker: d, SSH: s}, d, s
}

func sshNode(name string) map[string]any {
	return map[string]any{"node": name, "method": "ssh", "kind": "cisco_c8000v", "container": "clab-evpn-" + name,
		"container_id": "id-" + name, "address": "172.20.20.3", "port": 22, "username": "admin", "password": "s3cret-pw",
		"known_host_key": "SHA256:old"}
}

func execNodeOf(name string) map[string]any {
	return map[string]any{"node": name, "method": "exec", "kind": "linux", "container": "clab-evpn-" + name, "container_id": "id-" + name}
}

func execJob(nodes ...map[string]any) map[string]any {
	return map[string]any{"lab": "evpn", "commands": []string{"show version", "show ip int brief"}, "timeout_seconds": 60, "nodes": nodes}
}

func TestNodeExecSSHAndExecInPayloadOrder(t *testing.T) {
	l, d, s := newExecLabs()
	d.execs["id-app1"] = docker.ExecResult{Stdout: "hello\n", ExitCode: 0}
	d.execs["id-app2"] = docker.ExecResult{Stdout: "partial\n", ExitCode: 3}
	res, err, out := runJob(t, l, NodeExec, execJob(sshNode("r1"), execNodeOf("app1"), sshNode("r2"), execNodeOf("app2")))
	if err != nil {
		t.Fatal(err)
	}
	nodes := res.(ExecResult).Nodes
	if got := []string{nodes[0].Node, nodes[1].Node, nodes[2].Node, nodes[3].Node}; !reflect.DeepEqual(got, []string{"r1", "app1", "r2", "app2"}) {
		t.Fatalf("order %v", got)
	}
	r1 := nodes[0]
	want := "# show version\nr1 show version\nline 2\n# show ip int brief\nr1 show ip int brief\nline 2\n"
	if !r1.OK || r1.Output != want || r1.HostKey != "SHA256:r1" || r1.Error != "" {
		t.Errorf("r1 %+v", r1)
	}
	if app1 := nodes[1]; !app1.OK || app1.Output != "hello\n" || app1.HostKey != "" {
		t.Errorf("app1 %+v", app1)
	}
	if app2 := nodes[3]; app2.OK || app2.Error != "exit status 3" || app2.Output != "partial\n" {
		t.Errorf("app2 %+v", app2)
	}
	if !slicesContain(d.calls, "exec run id-app1 sh -c exec 2>&1\nshow version\nshow ip int brief") {
		t.Errorf("docker calls %q", d.calls)
	}
	var spec terminal.Spec
	for _, sp := range s.specs {
		if sp.Node == "r1" {
			spec = sp
		}
	}
	if spec.Username != "admin" || spec.Password != "s3cret-pw" || spec.Kind != "cisco_c8000v" || spec.Port != 22 ||
		spec.KnownHostKey != "SHA256:old" || spec.ConnectSeconds != 30 || spec.ContainerID != "id-r1" {
		t.Errorf("spec %+v", spec)
	}
	if !strings.Contains(strings.Join(out.lines, "\n"), "3 ok, 1 failed") {
		t.Errorf("log %q", out.lines)
	}
}

func slicesContain(list []string, v string) bool {
	for _, x := range list {
		if x == v {
			return true
		}
	}
	return false
}

func TestNodeExecPerNodeFailureKeepsTheOthersAndMasks(t *testing.T) {
	l, _, s := newExecLabs()
	s.run = func(_ context.Context, spec terminal.Spec, commands []string) (terminal.CommandsRun, error) {
		if spec.Node == "r2" {
			return terminal.CommandsRun{Outputs: []string{"token T0K3N-abcdef\n"}, HostKey: "SHA256:k"},
				errors.New(`"show ip int brief" on r2: refused T0K3N-abcdef`)
		}
		return terminal.CommandsRun{Outputs: []string{"key T0K3N-abcdef", "x"}}, nil
	}
	payload := execJob(sshNode("r1"), sshNode("r2"))
	payload["mask"] = []string{"T0K3N-abcdef", "ab"}
	res, err, _ := runJob(t, l, NodeExec, payload)
	if err != nil {
		t.Fatal(err)
	}
	nodes := res.(ExecResult).Nodes
	if !nodes[0].OK || nodes[0].Output != "# show version\nkey ***\n# show ip int brief\nx\n" {
		t.Errorf("r1 %+v", nodes[0])
	}
	r2 := nodes[1]
	if r2.OK || strings.Contains(r2.Error+r2.Output, "T0K3N") || r2.Error != `"show ip int brief" on r2: refused ***` ||
		r2.Output != "# show version\ntoken ***\n" || r2.HostKey != "SHA256:k" {
		t.Errorf("r2 %+v", r2)
	}
}

func TestNodeExecParallelCap(t *testing.T) {
	l, _, s := newExecLabs()
	s.run = func(context.Context, terminal.Spec, []string) (terminal.CommandsRun, error) {
		time.Sleep(20 * time.Millisecond)
		return terminal.CommandsRun{Outputs: []string{"a", "b"}}, nil
	}
	var nodes []map[string]any
	for i := range maxExecNodes {
		nodes = append(nodes, sshNode("r"+string(rune('a'+i%26))+string(rune('a'+i/26))))
	}
	res, err, _ := runJob(t, l, NodeExec, execJob(nodes...))
	if err != nil {
		t.Fatal(err)
	}
	if got := len(res.(ExecResult).Nodes); got != maxExecNodes {
		t.Errorf("%d results", got)
	}
	if s.most != execParallel {
		t.Errorf("at most %d nodes at a time, want %d", s.most, execParallel)
	}
}

func TestNodeExecTimeout(t *testing.T) {
	old := execSecond
	execSecond = 10 * time.Millisecond
	defer func() { execSecond = old }()
	l, _, s := newExecLabs()
	s.run = func(ctx context.Context, spec terminal.Spec, _ []string) (terminal.CommandsRun, error) {
		if spec.Node == "fast" {
			return terminal.CommandsRun{Outputs: []string{"1", "2"}}, nil
		}
		<-ctx.Done()
		return terminal.CommandsRun{Outputs: []string{"first done", "half"}}, ctx.Err()
	}
	start := time.Now()
	res, err, _ := runJob(t, l, NodeExec, execJob(sshNode("slow"), sshNode("fast")))
	if err != nil {
		t.Fatal(err)
	}
	if time.Since(start) > 2*time.Second {
		t.Errorf("took %s", time.Since(start))
	}
	nodes := res.(ExecResult).Nodes
	slow := nodes[0]
	if slow.OK || slow.Error != "slow did not finish within 60 s" || !strings.Contains(slow.Output, "first done\n# show ip int brief\nhalf\n") {
		t.Errorf("slow %+v", slow)
	}
	if !nodes[1].OK {
		t.Errorf("fast %+v", nodes[1])
	}
}

func TestNodeExecOutputCut(t *testing.T) {
	l, d, _ := newExecLabs()
	d.execs["id-app1"] = docker.ExecResult{Stdout: strings.Repeat("é", 40<<10) + "THE END\n"}
	res, err, _ := runJob(t, l, NodeExec, execJob(execNodeOf("app1")))
	if err != nil {
		t.Fatal(err)
	}
	r := res.(ExecResult).Nodes[0]
	if len(r.Output) > maxExecOutput || !strings.HasSuffix(r.Output, "\n[output cut at 64 KB]\n") ||
		!strings.HasPrefix(r.Output, "éé") || strings.Contains(r.Output, "THE END") || !r.OK {
		t.Errorf("len %d tail %q", len(r.Output), r.Output[len(r.Output)-40:])
	}
	if !strings.HasPrefix(r.Output[len(r.Output)-len(execCutLine)-3:], "é\n") {
		t.Errorf("cut inside a character: %q", r.Output[len(r.Output)-40:])
	}
}

// TestNodeExecOutputOverTheExecLimit: the output of node.exec is cut far below the limit of
// ExecRun, so an output ExecRun cut is shown cut, with the exit status of the command.
func TestNodeExecOutputOverTheExecLimit(t *testing.T) {
	l, d, _ := newExecLabs()
	d.execs["id-app1"] = docker.ExecResult{Stdout: strings.Repeat("x", docker.MaxExecOutput)}
	d.errs["exec run"] = fmt.Errorf("%w (exit status 0)", docker.ErrExecOutputCut)
	res, err, _ := runJob(t, l, NodeExec, execJob(execNodeOf("app1")))
	if err != nil {
		t.Fatal(err)
	}
	if r := res.(ExecResult).Nodes[0]; !r.OK || !strings.HasSuffix(r.Output, execCutLine) {
		t.Errorf("node %+v", r.Error)
	}
}

func TestNodeExecPayload(t *testing.T) {
	l, _, _ := newExecLabs()
	long := strings.Repeat("x", maxExecCommandLength+1)
	many := make([]string, maxExecCommands+1)
	for i := range many {
		many[i] = "ls"
	}
	var tooMany []map[string]any
	for i := range maxExecNodes + 1 {
		tooMany = append(tooMany, execNodeOf("n"+strings.Repeat("x", i)))
	}
	with := func(key string, value any, nodes ...map[string]any) map[string]any {
		if len(nodes) == 0 {
			nodes = []map[string]any{execNodeOf("app1")}
		}
		p := execJob(nodes...)
		p[key] = value
		return p
	}
	node := func(key string, value any) map[string]any {
		n := sshNode("r1")
		n[key] = value
		return n
	}
	noAddress := node("address", "")
	noAddress["container"] = ""
	for name, payload := range map[string]map[string]any{
		"no lab":           with("lab", ""),
		"bad lab":          with("lab", "../x"),
		"no command":       with("commands", []string{}),
		"too many":         with("commands", many),
		"empty command":    with("commands", []string{""}),
		"long command":     with("commands", []string{long}),
		"NUL":              with("commands", []string{"ls\x00"}),
		"no node":          with("nodes", []any{}),
		"too many nodes":   with("nodes", tooMany),
		"unknown method":   execJob(node("method", "telnet")),
		"no username":      execJob(node("username", "")),
		"no address":       execJob(noAddress),
		"bad port":         execJob(node("port", 70000)),
		"no container":     execJob(map[string]any{"node": "app1", "method": "exec"}),
		"twice":            execJob(execNodeOf("a"), execNodeOf("a")),
		"no name":          execJob(execNodeOf("")),
		"unknown key":      with("extra", 1),
		"unknown node key": execJob(node("shell", "bash")),
	} {
		_, err, _ := runJob(t, l, NodeExec, payload)
		if err == nil || !errors.Is(err, ErrInvalidPayload) {
			t.Errorf("%s: %v", name, err)
		}
	}
	// A command of 500 characters (not bytes) passes.
	if _, err, _ := runJob(t, l, NodeExec, with("commands", []string{strings.Repeat("é", maxExecCommandLength)})); err != nil {
		t.Errorf("500 characters: %v", err)
	}
}

func TestNodeExecTimeoutClamp(t *testing.T) {
	for in, want := range map[int]int{0: 60, -3: 60, 1: 5, 5: 5, 120: 120, 301: 300, 9999: 300} {
		data, _ := json.Marshal(map[string]any{"lab": "evpn", "commands": []string{"ls"}, "timeout_seconds": in,
			"nodes": []any{execNodeOf("a")}})
		p, err := readExecPayload(api.Job{Type: NodeExec, Payload: data})
		if err != nil || p.TimeoutSeconds != want {
			t.Errorf("%d: %d %v, want %d", in, p.TimeoutSeconds, err, want)
		}
	}
	// The connect part is capped by the terminal's default, and never longer than the node.
	l, _, s := newExecLabs()
	payload := execJob(sshNode("r1"))
	payload["timeout_seconds"] = 10
	if _, err, _ := runJob(t, l, NodeExec, payload); err != nil {
		t.Fatal(err)
	}
	if s.specs[0].ConnectSeconds != 10 {
		t.Errorf("connect %d s", s.specs[0].ConnectSeconds)
	}
}

func TestNodeExecWithoutSSH(t *testing.T) {
	l, _, _ := newExecLabs()
	l.SSH = nil
	res, err, _ := runJob(t, l, NodeExec, execJob(sshNode("r1")))
	if err != nil {
		t.Fatal(err)
	}
	if r := res.(ExecResult).Nodes[0]; r.OK || !strings.Contains(r.Error, "not available") {
		t.Errorf("%+v", r)
	}
}

// TestNodeExecContract decodes the node.exec payload and result of tests/contract/node-exec.json
// into the daemon types, unknown keys refused, encodes them back the same, and runs the payload.
func TestNodeExecContract(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "contract", "node-exec.json"))
	if err != nil {
		t.Fatal(err)
	}
	var scenario struct {
		Steps []struct {
			Request *struct {
				Path string          `json:"path"`
				Body json.RawMessage `json:"body"`
			} `json:"request"`
			Response *struct {
				Body struct {
					Type    string          `json:"type"`
					Payload json.RawMessage `json:"payload"`
				} `json:"body"`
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
			t.Fatalf("%s into %T: %v", raw, into, err)
		}
		again, _ := json.Marshal(into)
		var a, b any
		_ = json.Unmarshal(raw, &a)
		_ = json.Unmarshal(again, &b)
		if !reflect.DeepEqual(a, b) {
			t.Errorf("%T encodes\n  %s\nthe contract has\n  %s", into, again, raw)
		}
	}
	payloads, results := 0, 0
	for _, step := range scenario.Steps {
		if step.Response != nil && step.Response.Body.Type == NodeExec && len(step.Response.Body.Payload) > 0 {
			var p execPayload
			strict(step.Response.Body.Payload, &p)
			l, d, _ := newExecLabs()
			d.execs["def456"] = docker.ExecResult{Stdout: "ok\n"}
			res, err := runJobRaw(l, step.Response.Body.Payload)
			if err != nil {
				t.Errorf("payload refused: %v", err)
			} else if n := len(res.(ExecResult).Nodes); n != len(p.Nodes) {
				t.Errorf("%d results", n)
			}
			payloads++
		}
		if step.Request != nil && strings.HasSuffix(step.Request.Path, "/result") {
			var body struct {
				Result json.RawMessage `json:"result"`
			}
			if err := json.Unmarshal(step.Request.Body, &body); err != nil {
				t.Fatal(err)
			}
			var r ExecResult
			strict(body.Result, &r)
			results++
		}
	}
	if payloads == 0 || results == 0 {
		t.Errorf("%d payloads, %d results in the contract", payloads, results)
	}
}

func runJobRaw(l *Labs, payload json.RawMessage) (any, error) {
	d := NewDispatcher(nil, quiet())
	l.Register(d)
	return d.handlers[NodeExec](context.Background(), api.Job{ID: 1, Type: NodeExec, Payload: payload}, &testOutput{})
}
