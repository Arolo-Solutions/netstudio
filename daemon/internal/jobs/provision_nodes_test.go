package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/terminal"
)

// The SSH runner of the daemon answers the questions of a cli step.
var _ ProvisionSSH = terminal.SSH{}

// fakeProvisionSSH plays the CLI of the nodes: each command prints outputs[command] (or
// "out:<command>"); err fails the run after the commands.
type fakeProvisionSSH struct {
	mu       sync.Mutex
	specs    []terminal.Spec
	commands [][]string
	answers  [][]terminal.Answer
	deadline []time.Duration
	outputs  map[string]string
	err      error
}

func (f *fakeProvisionSSH) RunAnswering(ctx context.Context, spec terminal.Spec, commands []string, answers []terminal.Answer) (terminal.CommandsRun, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.specs = append(f.specs, spec)
	f.commands = append(f.commands, commands)
	f.answers = append(f.answers, answers)
	if d, ok := ctx.Deadline(); ok {
		f.deadline = append(f.deadline, time.Until(d))
	}
	run := terminal.CommandsRun{Target: spec.Username + "@" + spec.Address + ":22"}
	for _, c := range commands {
		out, ok := f.outputs[c]
		if !ok {
			out = "out:" + c
		}
		run.Outputs = append(run.Outputs, out)
	}
	return run, f.err
}

func nodeProvisioner(ssh *fakeProvisionSSH) *Provisioner {
	p := fastProvisioner(&fakeProvisionDocker{})
	p.SSH = ssh
	return p
}

func strPtr(s string) *string { return &s }

// firewallPayload is a stack of a firewall manager with two node phases (a FortiGate that
// makes its API token in its CLI, a PAN-OS whose key call fails) and a loop over the
// firewalls of the lab.
func firewallPayload(stack, fgt, pan string) ProvisionPayload {
	return ProvisionPayload{
		Lab: "fw", Instance: "manager", BaseURL: stack, Auth: "Bearer stack-token-123",
		Nodes: []ProvisionNode{
			{
				Name: "fw-fgt", Kind: "fortinet_fortigate", Address: "172.20.5.11", Username: "admin",
				Password: "NetStudio#2026", BaseURL: fgt, InsecureTLS: true, Captured: map[string]string{"serial": "FGVM01"},
				Steps: []ProvisionStep{
					{Type: StepCLI, Name: "api user", Commands: []string{"config system api-user", "execute api-user generate-key netstudio"},
						Answers: []ProvisionAnswer{{Prompt: "Do you want to continue? (y/n)", Send: "y"}},
						Keep:    []ProvisionKeep{{Name: "token", From: `regex:New API key: (\S+)`, Secret: true}}},
					{Type: StepHTTP, Name: "status", Method: "GET", Path: "/api/v2/monitor/system/status", Auth: "Bearer ${capture:token}",
						Retry: &ProvisionRetry{Every: 1, Timeout: 5},
						Keep:  []ProvisionKeep{{Name: "version", From: "xpath:/status/version"}}},
					{Type: StepHTTP, Name: "license", Method: "POST", Path: "/api/v2/monitor/system/vmlicense/upload", Body: "{}", SkipIfEmpty: strPtr("")},
				},
			},
			{
				Name: "fw-pan", Kind: "paloalto_panos", Address: "172.20.5.12", Username: "admin", Password: "PanPass-0001",
				BaseURL: pan, InsecureTLS: true,
				Steps: []ProvisionStep{
					{Type: StepHTTP, Name: "keygen", Method: "GET", Path: "/api/", Auth: AuthNone,
						Keep: []ProvisionKeep{{Name: "token", From: "xpath:/response/result/key", Secret: true}}},
				},
			},
		},
		Firewalls: []map[string]string{
			{"name": "fw-fgt", "mgmt_ip": "172.20.5.11", "kind": "fortinet_fortigate", "vendor": "Fortinet", "netos": "fortios", "scope": "root", "token": ""},
			{"name": "fw-pan", "mgmt_ip": "172.20.5.12", "kind": "paloalto_panos", "vendor": "Palo Alto", "netos": "panos", "scope": "vsys1", "token": ""},
			{"name": "fw-old", "mgmt_ip": "172.20.5.13", "kind": "fortinet_fortigate", "vendor": "Fortinet", "netos": "fortios", "scope": "root", "token": "kept-earlier-token"},
		},
		Steps: []ProvisionStep{
			{Type: StepHTTP, Name: "ping", Method: "GET", Path: "/ping"},
			{Type: StepForeach, Each: "firewalls", Name: "firewalls", Steps: []ProvisionStep{
				{Type: StepHTTP, Name: "device", Method: "POST", Path: "/devices",
					Body: `{"name": "${firewall:name}", "ip": "${firewall:mgmt_ip}", "os": "${firewall:netos}", "scope": "${firewall:scope}", "token": "${firewall:token}"}`},
			}},
		},
	}
}

// TestProvisionNodePhases: each node phase runs before the stack steps, with its own base URL
// and SSH login; a phase that fails is recorded, the others and the stack steps still run,
// and the job fails with the first phase error. The result gives each node its kept values.
func TestProvisionNodePhases(t *testing.T) {
	stack, stackServer := newToolServer(t, nil)
	fgt, fgtServer := newToolServer(t, map[string]answer{
		"GET /api/v2/monitor/system/status": {http.StatusOK, "<status><version> v7.6.4 </version></status>"},
	})
	pan, panServer := newToolServer(t, map[string]answer{"GET /api/": {http.StatusForbidden, "<response status='error'/>"}})
	ssh := &fakeProvisionSSH{outputs: map[string]string{
		"execute api-user generate-key netstudio": "New API key: fgt-api-token-0123456789\r\n",
	}}
	result, err, out := runProvision(t, nodeProvisioner(ssh), firewallPayload(stackServer.URL, fgtServer.URL, panServer.URL))
	if err == nil || !strings.HasPrefix(err.Error(), "node fw-pan: step 1 (keygen): ") || !strings.Contains(err.Error(), "403") {
		t.Fatalf("err = %v\n%s", err, out.text())
	}
	// The SSH login of the node, port 22, the driver of its kind; the answers as given.
	if len(ssh.specs) != 1 {
		t.Fatalf("ssh runs %d", len(ssh.specs))
	}
	spec := ssh.specs[0]
	if spec.Address != "172.20.5.11" || spec.Port != 22 || spec.Username != "admin" || spec.Password != "NetStudio#2026" ||
		spec.Kind != "fortinet_fortigate" || spec.Method != terminal.MethodSSH || spec.Node != "fw-fgt" {
		t.Errorf("spec %+v", spec)
	}
	if len(ssh.answers[0]) != 1 || ssh.answers[0][0] != (terminal.Answer{Prompt: "Do you want to continue? (y/n)", Send: "y"}) {
		t.Errorf("answers %+v", ssh.answers)
	}
	// Each phase calls its own node; the kept token authenticates the next call of the phase.
	if len(fgt.requests) != 1 || fgt.requests[0].Auth != "Bearer fgt-api-token-0123456789" {
		t.Errorf("fgt requests %+v", fgt.requests)
	}
	if len(pan.requests) != 1 || pan.requests[0].Auth != "" {
		t.Errorf("pan requests %+v", pan.requests)
	}
	// The stack steps ran after the phases, with the stack auth.
	if len(stack.requests) == 0 || stack.requests[0].Path != "/ping" || stack.requests[0].Auth != "Bearer stack-token-123" {
		t.Errorf("stack requests %+v", stack.requests)
	}
	var steps []string
	for _, s := range result.Steps {
		steps = append(steps, s.Index+"/"+s.Item+"/"+s.Status)
	}
	want := "fw-fgt.1/fw-fgt/ok fw-fgt.2/fw-fgt/ok fw-fgt.3/fw-fgt/skipped fw-pan.1/fw-pan/failed 1//ok 2.1/fw-fgt/ok 2.1/fw-old/ok 2//ok"
	if strings.Join(steps, " ") != want {
		t.Errorf("steps\n%s\nwant\n%s", strings.Join(steps, " "), want)
	}
	if len(result.Nodes) != 2 {
		t.Fatalf("nodes %+v", result.Nodes)
	}
	fgtNode, panNode := result.Nodes[0], result.Nodes[1]
	if fgtNode.Name != "fw-fgt" || fgtNode.Status != "ok" || fgtNode.Captured["token"] != "fgt-api-token-0123456789" ||
		fgtNode.Captured["version"] != "v7.6.4" || fgtNode.Captured["serial"] != "FGVM01" {
		t.Errorf("fgt node %+v", fgtNode)
	}
	if panNode.Name != "fw-pan" || panNode.Status != "failed" || len(panNode.Captured) != 0 {
		t.Errorf("pan node %+v", panNode)
	}
	if result.Captured == nil || result.Captured["token"] != "" {
		t.Errorf("the stack keeps its own values: %+v", result.Captured)
	}
}

// TestProvisionFirewallsLoop: the loop sees each firewall with the token its node phase kept
// in this run; one without a token is left out with a log line, one with a token from an
// earlier run is in.
func TestProvisionFirewallsLoop(t *testing.T) {
	stack, stackServer := newToolServer(t, nil)
	_, fgtServer := newToolServer(t, map[string]answer{"GET /api/v2/monitor/system/status": {http.StatusOK, "<status><version>7.6</version></status>"}})
	_, panServer := newToolServer(t, map[string]answer{"GET /api/": {http.StatusInternalServerError, "down"}})
	ssh := &fakeProvisionSSH{outputs: map[string]string{"execute api-user generate-key netstudio": "New API key: fgt-api-token-0123456789"}}
	_, _, out := runProvision(t, nodeProvisioner(ssh), firewallPayload(stackServer.URL, fgtServer.URL, panServer.URL))
	var bodies []string
	for _, r := range stack.requests {
		if r.Path == "/devices" {
			bodies = append(bodies, r.Body)
		}
	}
	want := []string{
		`{"name": "fw-fgt", "ip": "172.20.5.11", "os": "fortios", "scope": "root", "token": "fgt-api-token-0123456789"}`,
		`{"name": "fw-old", "ip": "172.20.5.13", "os": "fortios", "scope": "root", "token": "kept-earlier-token"}`,
	}
	if strings.Join(bodies, "\n") != strings.Join(want, "\n") {
		t.Errorf("bodies\n%s", strings.Join(bodies, "\n"))
	}
	if !strings.Contains(out.text(), "firewall fw-pan: no token kept, left out") {
		t.Errorf("log:\n%s", out.text())
	}
	if !strings.Contains(out.text(), "(2 firewalls)") && !strings.Contains(out.text(), "firewall fw-old (2 of 2)") {
		t.Errorf("log:\n%s", out.text())
	}
}

// TestProvisionLoopPlaceholdersStayInTheirLoop: ${router:..} reads only the router of a
// routers loop, ${firewall:..} only the firewall of a firewalls loop.
func TestProvisionLoopPlaceholdersStayInTheirLoop(t *testing.T) {
	_, server := newToolServer(t, nil)
	for name, tc := range map[string]struct {
		each, body, want string
	}{
		"router in firewalls": {"firewalls", `{"n": "${router:name}"}`, "${router:name}: not inside a loop over the routers"},
		"firewall in routers": {"routers", `{"n": "${firewall:name}"}`, "${firewall:name}: not inside a loop over the firewalls"},
		"firewall outside":    {"", `{"n": "${firewall:name}"}`, "${firewall:name}: not inside a loop over the firewalls"},
	} {
		t.Run(name, func(t *testing.T) {
			step := ProvisionStep{Type: StepHTTP, Method: "POST", Path: "/x", Body: tc.body}
			payload := ProvisionPayload{BaseURL: server.URL,
				Routers:   []map[string]string{{"name": "pe1"}},
				Firewalls: []map[string]string{{"name": "fw1", "token": "t"}},
				Steps:     []ProvisionStep{step}}
			if tc.each != "" {
				payload.Steps = []ProvisionStep{{Type: StepForeach, Each: tc.each, Steps: []ProvisionStep{step}}}
			}
			_, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload)
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Errorf("err = %v", err)
			}
		})
	}
}

// TestProvisionValidation: a sequence the daemon cannot run is refused before any step runs.
func TestProvisionValidation(t *testing.T) {
	http1 := func(mod func(*ProvisionStep)) ProvisionStep {
		s := ProvisionStep{Type: StepHTTP, Path: "/x"}
		mod(&s)
		return s
	}
	cli := ProvisionStep{Type: StepCLI, Commands: []string{"show"}}
	node := func(steps ...ProvisionStep) []ProvisionNode {
		return []ProvisionNode{{Name: "fw1", Address: "10.0.0.1", Username: "admin", Steps: steps}}
	}
	ok := ProvisionStep{Type: StepHTTP, Path: "/ok"}
	for name, tc := range map[string]struct {
		payload ProvisionPayload
		want    string // "" accepted
	}{
		"cli in a stack step":     {ProvisionPayload{Steps: []ProvisionStep{cli}}, "runs only in the section of a node"},
		"cli in a stack loop":     {ProvisionPayload{Steps: []ProvisionStep{{Type: StepForeach, Each: "firewalls", Steps: []ProvisionStep{cli}}}}, "runs only in the section of a node"},
		"cli in a node":           {ProvisionPayload{Nodes: node(cli)}, ""},
		"cli without command":     {ProvisionPayload{Nodes: node(ProvisionStep{Type: StepCLI})}, "needs commands"},
		"cli answer no prompt":    {ProvisionPayload{Nodes: node(ProvisionStep{Type: StepCLI, Commands: []string{"x"}, Answers: []ProvisionAnswer{{Send: "y"}}})}, "an answer needs a prompt"},
		"cli node no address":     {ProvisionPayload{Nodes: []ProvisionNode{{Name: "fw1", Username: "admin", Steps: []ProvisionStep{cli}}}}, "needs the address and the username"},
		"node without name":       {ProvisionPayload{Nodes: []ProvisionNode{{Steps: []ProvisionStep{ok}}}}, "node 1 has no name"},
		"node twice":              {ProvisionPayload{Nodes: append(node(ok), node(ok)...)}, "fw1 is given twice"},
		"node without step":       {ProvisionPayload{Nodes: node()}, "has no step"},
		"nothing to run":          {ProvisionPayload{}, "the sequence has no step"},
		"foreach firewalls":       {ProvisionPayload{Steps: []ProvisionStep{{Type: StepForeach, Each: "firewalls", Steps: []ProvisionStep{ok}}}}, ""},
		"foreach other":           {ProvisionPayload{Steps: []ProvisionStep{{Type: StepForeach, Each: "switches", Steps: []ProvisionStep{ok}}}}, "each=routers or each=firewalls"},
		"retry ok":                {ProvisionPayload{Steps: []ProvisionStep{http1(func(s *ProvisionStep) { s.Retry = &ProvisionRetry{Every: 1, Timeout: 1} })}}, ""},
		"retry max":               {ProvisionPayload{Steps: []ProvisionStep{http1(func(s *ProvisionStep) { s.Retry = &ProvisionRetry{Every: 300, Timeout: 3600} })}}, ""},
		"retry every 0":           {ProvisionPayload{Steps: []ProvisionStep{http1(func(s *ProvisionStep) { s.Retry = &ProvisionRetry{Every: 0, Timeout: 10} })}}, "retry"},
		"retry every 301":         {ProvisionPayload{Steps: []ProvisionStep{http1(func(s *ProvisionStep) { s.Retry = &ProvisionRetry{Every: 301, Timeout: 3600} })}}, "retry"},
		"retry timeout < every":   {ProvisionPayload{Steps: []ProvisionStep{http1(func(s *ProvisionStep) { s.Retry = &ProvisionRetry{Every: 10, Timeout: 9} })}}, "retry"},
		"retry timeout 3601":      {ProvisionPayload{Steps: []ProvisionStep{http1(func(s *ProvisionStep) { s.Retry = &ProvisionRetry{Every: 10, Timeout: 3601} })}}, "retry"},
		"retry on exec":           {ProvisionPayload{Steps: []ProvisionStep{{Type: StepExec, Container: "c", Cmd: []string{"x"}, Retry: &ProvisionRetry{Every: 1, Timeout: 2}}}}, "retry is only for http"},
		"regex ok":                {ProvisionPayload{Steps: []ProvisionStep{http1(func(s *ProvisionStep) { s.Keep = []ProvisionKeep{{Name: "k", From: `regex:id=(\d+)`}} })}}, ""},
		"regex invalid":           {ProvisionPayload{Steps: []ProvisionStep{http1(func(s *ProvisionStep) { s.Keep = []ProvisionKeep{{Name: "k", From: "regex:a(b"}} })}}, "is not a valid regular expression"},
		"regex in a node invalid": {ProvisionPayload{Nodes: node(ProvisionStep{Type: StepCLI, Commands: []string{"x"}, Keep: []ProvisionKeep{{Name: "k", From: "regex:["}}})}, "is not a valid regular expression"},
		"xpath ok":                {ProvisionPayload{Steps: []ProvisionStep{http1(func(s *ProvisionStep) { s.Keep = []ProvisionKeep{{Name: "k", From: "xpath:/a/b"}} })}}, ""},
		"xpath relative":          {ProvisionPayload{Steps: []ProvisionStep{http1(func(s *ProvisionStep) { s.Keep = []ProvisionKeep{{Name: "k", From: "xpath:a/b"}} })}}, "absolute path of element names"},
		"xpath empty segment":     {ProvisionPayload{Steps: []ProvisionStep{http1(func(s *ProvisionStep) { s.Keep = []ProvisionKeep{{Name: "k", From: "xpath:/a//b"}} })}}, "absolute path of element names"},
		"xpath on exec":           {ProvisionPayload{Steps: []ProvisionStep{{Type: StepExec, Container: "c", Cmd: []string{"x"}, Keep: []ProvisionKeep{{Name: "k", From: "xpath:/a"}}}}}, "xpath reads an http answer"},
	} {
		t.Run(name, func(t *testing.T) {
			ssh := &fakeProvisionSSH{}
			_, server := newToolServer(t, nil)
			tc.payload.BaseURL = server.URL
			for i := range tc.payload.Nodes {
				tc.payload.Nodes[i].BaseURL = server.URL
			}
			_, err, _ := runProvision(t, nodeProvisioner(ssh), tc.payload)
			if tc.want == "" {
				if errors.Is(err, ErrInvalidPayload) {
					t.Errorf("refused: %v", err)
				}
				return
			}
			if !errors.Is(err, ErrInvalidPayload) || !strings.Contains(err.Error(), tc.want) {
				t.Errorf("err = %v, want %q", err, tc.want)
			}
			if len(ssh.specs) != 0 {
				t.Error("a step ran before the validation")
			}
		})
	}
}

// flakyServer fails failures times with status (0: closes the connection), then answers ok.
func flakyServer(t *testing.T, failures, status int, ok string) (*int, *httptest.Server) {
	t.Helper()
	var mu sync.Mutex
	calls := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		mu.Lock()
		calls++
		n := calls
		mu.Unlock()
		if n <= failures {
			if status == 0 {
				conn, _, _ := w.(http.Hijacker).Hijack()
				_ = conn.Close()
				return
			}
			w.WriteHeader(status)
			_, _ = w.Write([]byte("not yet"))
			return
		}
		_, _ = w.Write([]byte(ok))
	}))
	t.Cleanup(server.Close)
	return &calls, server
}

// TestProvisionHTTPRetry: a call with retry is repeated while it fails (a transport error, a
// status neither 2xx nor accepted) until its timeout, then fails with the last error; a keep
// that does not find its value fails at once.
func TestProvisionHTTPRetry(t *testing.T) {
	retry := &ProvisionRetry{Every: 1, Timeout: 50} // milliseconds in the tests
	step := ProvisionStep{Type: StepHTTP, Method: "GET", Path: "/status", Retry: retry,
		Keep: []ProvisionKeep{{Name: "state", From: "$.state"}}}

	t.Run("status then ok", func(t *testing.T) {
		calls, server := flakyServer(t, 3, http.StatusServiceUnavailable, `{"state": "up"}`)
		result, err, out := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{step}})
		if err != nil || *calls != 4 || result.Captured["state"] != "up" {
			t.Fatalf("%v calls=%d %+v\n%s", err, *calls, result, out.text())
		}
		if !strings.Contains(out.text(), "answered 503") || !strings.Contains(out.text(), "again in") {
			t.Errorf("the log says the attempts:\n%s", out.text())
		}
	})
	t.Run("transport error then ok", func(t *testing.T) {
		calls, server := flakyServer(t, 2, 0, `{"state": "up"}`)
		_, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{step}})
		if err != nil || *calls != 3 {
			t.Fatalf("%v calls=%d", err, *calls)
		}
	})
	t.Run("accepted status is not retried", func(t *testing.T) {
		calls, server := flakyServer(t, 5, http.StatusConflict, `{}`)
		s := step
		s.Keep = nil
		s.Accept = []int{409}
		_, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{s}})
		if err != nil || *calls != 1 {
			t.Fatalf("%v calls=%d", err, *calls)
		}
	})
	t.Run("timeout gives the last error", func(t *testing.T) {
		calls, server := flakyServer(t, 1<<30, http.StatusBadGateway, ``)
		s := step
		s.Retry = &ProvisionRetry{Every: 5, Timeout: 20}
		_, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{s}})
		if err == nil || !strings.Contains(err.Error(), "answered 502") || *calls < 2 || *calls > 10 {
			t.Fatalf("%v calls=%d", err, *calls)
		}
	})
	t.Run("keep not found fails at once", func(t *testing.T) {
		calls, server := flakyServer(t, 0, 0, `{"other": 1}`)
		_, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{step}})
		if err == nil || !strings.Contains(err.Error(), "$.state is not in the answer") || *calls != 1 {
			t.Fatalf("%v calls=%d", err, *calls)
		}
	})
	t.Run("allow failure after the retries", func(t *testing.T) {
		_, server := flakyServer(t, 1<<30, http.StatusBadGateway, ``)
		s := step
		s.AllowFailure = true
		result, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{s}})
		if err != nil || result.Steps[0].Detail != "failed, allowed" {
			t.Fatalf("%v %+v", err, result.Steps)
		}
	})
	t.Run("cancel stops the wait", func(t *testing.T) {
		_, server := flakyServer(t, 1<<30, http.StatusBadGateway, ``)
		p := fastProvisioner(&fakeProvisionDocker{})
		p.Second = time.Second
		s := step
		s.Retry = &ProvisionRetry{Every: 60, Timeout: 600}
		data, _ := json.Marshal(ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{s}})
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		go func() {
			_, err := p.Run(ctx, api.Job{Payload: data}, &testOutput{})
			done <- err
		}()
		time.Sleep(50 * time.Millisecond)
		cancel()
		select {
		case err := <-done:
			if !errors.Is(err, context.Canceled) {
				t.Errorf("err = %v", err)
			}
		case <-time.After(2 * time.Second):
			t.Fatal("the retry goes on after the cancel")
		}
	})
}

// TestProvisionSkipIfEmpty: a step whose skip_if_empty is "" is skipped; a text or no key at
// all runs it. The JSON key absent and the key with "" differ.
func TestProvisionSkipIfEmpty(t *testing.T) {
	ts, server := newToolServer(t, nil)
	data := []byte(`{"base_url": "` + server.URL + `", "steps": [
		{"type": "http", "path": "/a", "name": "license", "skip_if_empty": ""},
		{"type": "http", "path": "/b", "skip_if_empty": "LICENSE-TEXT"},
		{"type": "http", "path": "/c"}]}`)
	out := &testOutput{}
	res, err := fastProvisioner(&fakeProvisionDocker{}).Run(context.Background(), api.Job{Payload: data}, out)
	if err != nil {
		t.Fatal(err)
	}
	result := res.(ProvisionResult)
	if len(ts.requests) != 2 || ts.requests[0].Path != "/b" || ts.requests[1].Path != "/c" {
		t.Errorf("requests %+v", ts.requests)
	}
	if result.Steps[0].Status != "skipped" || result.Steps[0].Detail != "license is empty" {
		t.Errorf("steps %+v", result.Steps)
	}
	if !strings.Contains(out.text(), "step 1 license: skipped, license is empty") {
		t.Errorf("log:\n%s", out.text())
	}
}

// TestKeepTextCases replays the cases shared with the Python side (tests/rules/keep-text.json):
// what keep regex:<re> and xpath:/a/b read from the text of an output.
func TestKeepTextCases(t *testing.T) {
	data, err := os.ReadFile("../../../tests/rules/keep-text.json")
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Cases []struct {
			Source string  `json:"source"`
			Text   string  `json:"text"`
			From   string  `json:"from"`
			Value  *string `json:"value"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(data, &file); err != nil {
		t.Fatal(err)
	}
	if len(file.Cases) == 0 {
		t.Fatal("no case")
	}
	for _, c := range file.Cases {
		got, ok := keepText(c.Source, c.Text, c.From)
		switch {
		case c.Value == nil && ok:
			t.Errorf("%s %s on %q -> %q, want not found", c.Source, c.From, c.Text, got)
		case c.Value != nil && (!ok || got != *c.Value):
			t.Errorf("%s %s on %q -> %q %v, want %q", c.Source, c.From, c.Text, got, ok, *c.Value)
		}
	}
}

// TestProvisionKeepRegexAndXPath: regex reads stdout of a command and the body of an answer,
// xpath an XML answer; nothing found fails the step.
func TestProvisionKeepRegexAndXPath(t *testing.T) {
	_, server := newToolServer(t, map[string]answer{
		"GET /text": {http.StatusOK, "serial: FGVM-77\nstate: up"},
		"GET /xml":  {http.StatusOK, `<?xml version="1.0"?><response status="success"><result><key>LUFRPT1</key></result></response>`},
	})
	dk := &fakeProvisionDocker{results: map[string]docker.ExecResult{"show id": {Stdout: "booting\nid=42\n"}}}
	payload := ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{
		{Type: StepExec, Container: "c", Cmd: []string{"show", "id"}, Keep: []ProvisionKeep{{Name: "id", From: `regex:id=(\d+)`}}},
		{Type: StepHTTP, Path: "/text", Keep: []ProvisionKeep{{Name: "serial", From: `regex:serial: (\S+)`}, {Name: "line", From: `regex:state: \w+`}}},
		{Type: StepHTTP, Path: "/xml", Keep: []ProvisionKeep{{Name: "key", From: "xpath:/response/result/key"}}},
	}}
	result, err, out := runProvision(t, fastProvisioner(dk), payload)
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	for name, want := range map[string]string{"id": "42", "serial": "FGVM-77", "line": "state: up", "key": "LUFRPT1"} {
		if result.Captured[name] != want {
			t.Errorf("%s = %q, want %q", name, result.Captured[name], want)
		}
	}
	for from, want := range map[string]string{
		`regex:nothing (\d+)`:     "regex:nothing (\\d+) found nothing",
		"xpath:/response/missing": "xpath:/response/missing found nothing",
	} {
		path := "/text"
		if strings.HasPrefix(from, "xpath") {
			path = "/xml"
		}
		payload := ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{{Type: StepHTTP, Path: path, Keep: []ProvisionKeep{{Name: "v", From: from}}}}}
		if _, err, _ := runProvision(t, fastProvisioner(dk), payload); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: err = %v", from, err)
		}
	}
}

// TestProvisionNodeMasks: the log never shows a node password, a secret kept value, or a
// node value kept by an earlier run of 8 characters or more.
func TestProvisionNodeMasks(t *testing.T) {
	_, server := newToolServer(t, map[string]answer{"POST /echo": {http.StatusBadRequest,
		"pw NetStudio#2026 old old-node-secret-1 short abc new fgt-api-token-0123456789"}})
	ssh := &fakeProvisionSSH{outputs: map[string]string{"gen": "New API key: fgt-api-token-0123456789"}}
	payload := ProvisionPayload{Nodes: []ProvisionNode{{
		Name: "fw1", Kind: "fortinet_fortigate", Address: "10.0.0.1", Username: "admin", Password: "NetStudio#2026",
		BaseURL: server.URL, Captured: map[string]string{"old": "old-node-secret-1", "short": "abc"},
		Steps: []ProvisionStep{
			{Type: StepCLI, Commands: []string{"gen"}, Keep: []ProvisionKeep{{Name: "token", From: `regex:key: (\S+)`, Secret: true}}},
			{Type: StepHTTP, Method: "POST", Path: "/echo", Body: "{}", Accept: []int{400}},
		},
	}}}
	_, err, out := runProvision(t, nodeProvisioner(ssh), payload)
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	for _, secret := range []string{"NetStudio#2026", "old-node-secret-1", "fgt-api-token-0123456789"} {
		if strings.Contains(out.text(), secret) {
			t.Errorf("the log shows %q:\n%s", secret, out.text())
		}
	}
	if !strings.Contains(out.text(), "short abc") {
		t.Errorf("a short value is not hidden:\n%s", out.text())
	}
}

// TestProvisionCLI: the text kept from is every output joined with "\n"; a failing run fails
// the step unless allow_failure; the step is bounded by its timeout (default 120 s).
func TestProvisionCLI(t *testing.T) {
	node := func(steps ...ProvisionStep) ProvisionPayload {
		return ProvisionPayload{Lab: "fw", Nodes: []ProvisionNode{{Name: "fw1", Kind: "paloalto_panos", Address: "10.0.0.1",
			Username: "admin", Password: "pw", Steps: steps}}}
	}
	t.Run("outputs joined", func(t *testing.T) {
		ssh := &fakeProvisionSSH{outputs: map[string]string{"a": "first\r\nline", "b": "second"}}
		step := ProvisionStep{Type: StepCLI, Commands: []string{"a", "b"},
			Keep: []ProvisionKeep{{Name: "both", From: `regex:(?s)line\nsecond`}}}
		result, err, _ := runProvision(t, nodeProvisioner(ssh), node(step))
		if err != nil || result.Nodes[0].Captured["both"] != "line\nsecond" {
			t.Fatalf("%v %+v", err, result.Nodes)
		}
		if len(ssh.deadline) != 1 || ssh.deadline[0] > 120*time.Millisecond || ssh.deadline[0] < 100*time.Millisecond {
			t.Errorf("default timeout 120 s: %v", ssh.deadline)
		}
		if ssh.specs[0].Lab != "fw" {
			t.Errorf("spec %+v", ssh.specs[0])
		}
	})
	t.Run("timeout of the step", func(t *testing.T) {
		ssh := &fakeProvisionSSH{}
		_, err, _ := runProvision(t, nodeProvisioner(ssh), node(ProvisionStep{Type: StepCLI, Commands: []string{"a"}, Timeout: 600}))
		if err != nil || ssh.deadline[0] < 500*time.Millisecond {
			t.Fatalf("%v %v", err, ssh.deadline)
		}
	})
	t.Run("failure", func(t *testing.T) {
		ssh := &fakeProvisionSSH{err: errors.New(`"a" on fw1: refused`)}
		result, err, _ := runProvision(t, nodeProvisioner(ssh), node(ProvisionStep{Type: StepCLI, Commands: []string{"a"}}))
		if err == nil || !strings.Contains(err.Error(), "node fw1: step 1") || !strings.Contains(err.Error(), "refused") || result.Nodes[0].Status != "failed" {
			t.Fatalf("%v %+v", err, result)
		}
	})
	t.Run("allowed failure", func(t *testing.T) {
		ssh := &fakeProvisionSSH{err: errors.New("refused")}
		step := ProvisionStep{Type: StepCLI, Commands: []string{"a"}, AllowFailure: true, Keep: []ProvisionKeep{{Name: "k", From: "regex:x"}}}
		result, err, _ := runProvision(t, nodeProvisioner(ssh), node(step))
		if err != nil || result.Steps[0].Detail != "failed, allowed" || result.Nodes[0].Status != "ok" {
			t.Fatalf("%v %+v", err, result)
		}
	})
	t.Run("no SSH on the daemon", func(t *testing.T) {
		_, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), node(ProvisionStep{Type: StepCLI, Commands: []string{"a"}}))
		if err == nil || !strings.Contains(err.Error(), "SSH to the nodes is not available") {
			t.Fatalf("%v", err)
		}
	})
}

// TestProvisionNodePhaseWaitsForItsNode: a phase with a container first waits for it to run
// and be healthy (a booting VM answers neither SSH nor its API); a node not ready in time
// fails its phase at step "<node>.0" and its steps do not run.
func TestProvisionNodePhaseWaitsForItsNode(t *testing.T) {
	stack, stackServer := newToolServer(t, nil)
	_ = stack
	fgt, fgtServer := newToolServer(t, map[string]answer{
		"GET /api/v2/monitor/system/status": {http.StatusOK, "<status><version>v7.6</version></status>"},
	})
	_ = fgt
	starting := []docker.Container{{Name: "/clab-fw-fw-fgt", State: "running", Health: "starting"}}
	ssh := &fakeProvisionSSH{outputs: map[string]string{
		"execute api-user generate-key netstudio": "New API key: fgt-api-token-0123456789\r\n",
	}}
	payload := firewallPayload(stackServer.URL, fgtServer.URL, "")
	payload.Nodes = payload.Nodes[:1]
	payload.Nodes[0].Container, payload.Nodes[0].ReadyTimeout = "clab-fw-fw-fgt", 1

	// Starting, then healthy: the phase waits, then runs.
	p := nodeProvisioner(ssh)
	p.Docker = &fakeProvisionDocker{states: [][]docker.Container{starting, healthy("clab-fw-fw-fgt")}}
	result, err, out := runProvision(t, p, payload)
	if err != nil {
		t.Fatalf("err = %v\n%s", err, out.text())
	}
	first := result.Steps[0]
	if first.Index != "fw-fgt.0" || first.Status != "ok" || first.Item != "fw-fgt" || len(ssh.specs) != 1 {
		t.Errorf("first %+v, ssh runs %d", first, len(ssh.specs))
	}

	// Never healthy: the phase fails at its wait, no SSH, the stack steps still run.
	ssh.specs = nil
	p.Docker = &fakeProvisionDocker{states: [][]docker.Container{starting}}
	result, err, out = runProvision(t, p, payload)
	if err == nil || !strings.HasPrefix(err.Error(), "node fw-fgt: step fw-fgt.0 (wait for fw-fgt): ") ||
		!strings.Contains(err.Error(), "health starting") {
		t.Fatalf("err = %v\n%s", err, out.text())
	}
	if len(ssh.specs) != 0 || result.Steps[0].Status != "failed" || result.Nodes[0].Status != "failed" {
		t.Errorf("ssh %d, steps %+v, nodes %+v", len(ssh.specs), result.Steps, result.Nodes)
	}
	if !strings.Contains(out.text(), "step 1 ping: ok") {
		t.Errorf("the stack steps did not run:\n%s", out.text())
	}
}
