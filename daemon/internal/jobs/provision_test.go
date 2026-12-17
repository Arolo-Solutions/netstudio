package jobs

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

// The real Docker client does what the provisioning asks.
var _ ProvisionDocker = (*docker.Socket)(nil)

// fakeProvisionDocker answers the commands of a tool and the health of its container.
type fakeProvisionDocker struct {
	mu sync.Mutex
	// states are the container lists returned one after the other (the last one repeats).
	states [][]docker.Container
	calls  int
	// results maps a command ("user create") to what it prints; missing: exit 0, no output.
	results map[string]docker.ExecResult
	ran     [][]string
	err     error
}

func (f *fakeProvisionDocker) ExecRun(_ context.Context, container string, cmd []string) (docker.ExecResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.ran = append(f.ran, append([]string{container}, cmd...))
	if f.err != nil {
		return docker.ExecResult{}, f.err
	}
	for prefix, result := range f.results {
		if strings.Contains(strings.Join(cmd, " "), prefix) {
			return result, nil
		}
	}
	return docker.ExecResult{}, nil
}

func (f *fakeProvisionDocker) ContainerList(context.Context, map[string]string) ([]docker.Container, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.states) == 0 {
		return nil, nil
	}
	i := min(f.calls, len(f.states)-1)
	f.calls++
	return f.states[i], nil
}

func healthy(name string) []docker.Container {
	return []docker.Container{{Name: "/" + name, State: "running", Health: docker.HealthHealthy}}
}

// toolServer is a tool with an API: it records the calls and answers by path.
type toolServer struct {
	mu       sync.Mutex
	requests []recorded
	answers  map[string]answer
}

type recorded struct {
	Method, Path, Auth, ContentType, Body string
}

type answer struct {
	status int
	body   string
}

func newToolServer(t *testing.T, answers map[string]answer) (*toolServer, *httptest.Server) {
	t.Helper()
	ts := &toolServer{answers: answers}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		data, _ := io.ReadAll(r.Body)
		ts.mu.Lock()
		ts.requests = append(ts.requests, recorded{
			Method: r.Method, Path: r.URL.Path, Auth: r.Header.Get("Authorization"),
			ContentType: r.Header.Get("Content-Type"), Body: string(data),
		})
		a, ok := ts.answers[r.Method+" "+r.URL.Path]
		ts.mu.Unlock()
		if !ok {
			a = answer{http.StatusOK, `{}`}
		}
		w.WriteHeader(a.status)
		_, _ = w.Write([]byte(a.body))
	}))
	t.Cleanup(server.Close)
	return ts, server
}

func runProvision(t *testing.T, p *Provisioner, payload ProvisionPayload) (ProvisionResult, error, *testOutput) {
	t.Helper()
	data, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	out := &testOutput{}
	result, runErr := p.Run(context.Background(), api.Job{ID: 1, Type: ToolProvision, Payload: data}, out)
	got, _ := result.(ProvisionResult)
	return got, runErr, out
}

// collectorSequence is the sequence of the Collector stack, as the stack form writes it.
func collectorSequence(base string) ProvisionPayload {
	return ProvisionPayload{
		Lab: "demo", Instance: "collector1", BaseURL: base, Auth: "Bearer ${capture:token}",
		Mask:    []string{"s3cret-pass"},
		Routers: []map[string]string{{"name": "pe1", "mgmt_ip": "172.20.3.21"}, {"name": "pe2", "mgmt_ip": "172.20.3.22"}},
		Steps: []ProvisionStep{
			{Type: StepWait, Container: "clab-demo-collector1", Timeout: 5},
			{Type: StepExec, Container: "clab-demo-collector1", AllowFailure: true, SkipIfKept: "token",
				Cmd: []string{"prelude-collector", "user", "create", "-u", "netstudio", "-e", "n@x", "-p", "s3cret-pass", "--keep-password"}},
			{Type: StepExec, Container: "clab-demo-collector1", SkipIfKept: "token",
				Cmd:  []string{"prelude-collector", "user", "token", "-u", "netstudio", "-d", "netstudio"},
				Keep: []ProvisionKeep{{Name: "token", From: "stdout", Secret: true}}},
			{Type: StepHTTP, Method: "POST", Path: "/api/v1/credential-sets", Body: `{"name": "lab"}`,
				Accept: []int{409}, Keep: []ProvisionKeep{{Name: "cs_id", From: "$.id"}}},
			{Type: StepForeach, Each: "routers", Steps: []ProvisionStep{
				{Type: StepHTTP, Method: "POST", Path: "/api/v1/devices", Body: `{"name": "${router:name}", "ip": "${router:mgmt_ip}", "cs": ${capture:cs_id}}`,
					Keep: []ProvisionKeep{{Name: "dev_id", From: "$.id"}}},
				{Type: StepHTTP, Method: "POST", Path: "/api/v1/devices/${capture:dev_id}/protocols", Body: `{"protocol": "cli"}`},
			}},
		},
	}
}

func fastProvisioner(d ProvisionDocker) *Provisioner {
	return &Provisioner{Docker: d, PollEvery: time.Millisecond, Second: time.Millisecond}
}

func TestProvisionCollectorSequence(t *testing.T) {
	tool, server := newToolServer(t, map[string]answer{
		"POST /api/v1/credential-sets": {http.StatusCreated, `{"id": 7}`},
		"POST /api/v1/devices":         {http.StatusCreated, `{"id": 41}`},
	})
	dk := &fakeProvisionDocker{
		states: [][]docker.Container{
			{{Name: "/clab-demo-collector1", State: "running", Health: docker.HealthStarting}},
			healthy("clab-demo-collector1"),
		},
		results: map[string]docker.ExecResult{
			"user create": {ExitCode: 1, Stderr: "user exists"},
			"user token":  {Stdout: "tok-0123456789\n"},
		},
	}
	result, err, out := runProvision(t, fastProvisioner(dk), collectorSequence(server.URL))
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if result.Captured["token"] != "tok-0123456789" || result.Captured["cs_id"] != "7" {
		t.Errorf("captured %v", result.Captured)
	}
	if _, kept := result.Captured["dev_id"]; kept {
		t.Errorf("a value kept inside the loop is not a top-level value: %v", result.Captured)
	}
	tool.mu.Lock()
	defer tool.mu.Unlock()
	var paths []string
	for _, r := range tool.requests {
		paths = append(paths, r.Method+" "+r.Path)
		if r.Auth != "Bearer tok-0123456789" {
			t.Errorf("%s %s sent the authorization %q", r.Method, r.Path, r.Auth)
		}
	}
	want := "POST /api/v1/credential-sets,POST /api/v1/devices,POST /api/v1/devices/41/protocols,POST /api/v1/devices,POST /api/v1/devices/41/protocols"
	if strings.Join(paths, ",") != want {
		t.Errorf("calls %v", paths)
	}
	if !strings.Contains(tool.requests[1].Body, `"name": "pe1"`) || !strings.Contains(tool.requests[1].Body, `"cs": 7`) ||
		!strings.Contains(tool.requests[3].Body, `"name": "pe2"`) || !strings.Contains(tool.requests[3].Body, `172.20.3.22`) {
		t.Errorf("bodies %q %q", tool.requests[1].Body, tool.requests[3].Body)
	}
	if tool.requests[0].ContentType != "application/json" {
		t.Errorf("content type %q", tool.requests[0].ContentType)
	}
	log := out.text()
	for _, secret := range []string{"tok-0123456789", "s3cret-pass"} {
		if strings.Contains(log, secret) {
			t.Errorf("the log shows %q:\n%s", secret, log)
		}
	}
	if !strings.Contains(log, "router pe1") || !strings.Contains(log, "step 5.2") {
		t.Errorf("the log does not follow the loop:\n%s", log)
	}
	// The create command, then the token command, ran in the container of the tool.
	if len(dk.ran) != 2 || dk.ran[0][0] != "clab-demo-collector1" || dk.ran[1][3] != "token" {
		t.Errorf("commands %v", dk.ran)
	}
	if len(result.Steps) != 9 || result.Steps[0].Status != "ok" || result.Steps[8].Name != "foreach" {
		t.Errorf("steps %+v", result.Steps)
	}
}

func TestProvisionKeptTokenIsReused(t *testing.T) {
	tool, server := newToolServer(t, map[string]answer{"POST /api/v1/credential-sets": {http.StatusCreated, `{"id": 7}`}})
	dk := &fakeProvisionDocker{states: [][]docker.Container{healthy("clab-demo-collector1")}}
	payload := collectorSequence(server.URL)
	payload.Captured = map[string]string{"token": "kept-token-9876"}
	payload.Routers = nil
	result, err, out := runProvision(t, fastProvisioner(dk), payload)
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if len(dk.ran) != 0 {
		t.Errorf("the account commands ran again: %v", dk.ran)
	}
	if tool.requests[0].Auth != "Bearer kept-token-9876" {
		t.Errorf("authorization %q", tool.requests[0].Auth)
	}
	if result.Captured["token"] != "kept-token-9876" {
		t.Errorf("the kept token is lost: %v", result.Captured)
	}
	if result.Steps[1].Status != "skipped" || result.Steps[2].Status != "skipped" {
		t.Errorf("steps %+v", result.Steps)
	}
	if strings.Contains(out.text(), "kept-token-9876") {
		t.Errorf("the kept token is in the log:\n%s", out.text())
	}
}

func TestProvisionStopsAtTheFirstFailure(t *testing.T) {
	_, server := newToolServer(t, map[string]answer{
		"POST /api/v1/credential-sets": {http.StatusCreated, `{"id": 7}`},
		"POST /api/v1/devices":         {http.StatusUnprocessableEntity, `{"error": "device already exists, token tok-0123456789"}`},
	})
	dk := &fakeProvisionDocker{
		states:  [][]docker.Container{healthy("clab-demo-collector1")},
		results: map[string]docker.ExecResult{"user token": {Stdout: "tok-0123456789"}},
	}
	result, err, out := runProvision(t, fastProvisioner(dk), collectorSequence(server.URL))
	if err == nil {
		t.Fatal("a refused call did not fail the job")
	}
	for _, want := range []string{"step 5 (foreach", "router pe1", "step 5.1", "answered 422", "device already exists"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("error %q lacks %q", err, want)
		}
	}
	if strings.Contains(err.Error(), "tok-0123456789") || strings.Contains(out.text(), "tok-0123456789") {
		t.Errorf("a token shows in the error or the log: %v", err)
	}
	if result.Captured["token"] != "tok-0123456789" {
		t.Errorf("the values kept before the failure go with the result: %v", result.Captured)
	}
	last := result.Steps[len(result.Steps)-1]
	if last.Status != "failed" || last.Index != "5.1" {
		t.Errorf("last step %+v", last)
	}
	for _, step := range result.Steps {
		if strings.HasPrefix(step.Index, "5.2") || step.Index == "5.1" && step.Status == "ok" {
			t.Errorf("a step ran after the failure: %+v", step)
		}
	}
}

func TestProvisionAcceptedStatus(t *testing.T) {
	_, server := newToolServer(t, map[string]answer{"POST /x": {http.StatusConflict, `{"error": "exists"}`}})
	step := ProvisionStep{Type: StepHTTP, Method: "POST", Path: "/x", Body: "{}"}
	payload := ProvisionPayload{BaseURL: server.URL + "/", Steps: []ProvisionStep{step}}
	if _, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload); err == nil || !strings.Contains(err.Error(), "409") {
		t.Errorf("409 without accept: %v", err)
	}
	payload.Steps[0].Accept = []int{409}
	if _, err, out := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload); err != nil {
		t.Errorf("409 accepted: %v\n%s", err, out.text())
	}
}

func TestProvisionWaitTimesOut(t *testing.T) {
	dk := &fakeProvisionDocker{states: [][]docker.Container{{{Name: "/c1", State: "running", Health: docker.HealthStarting}}}}
	payload := ProvisionPayload{Steps: []ProvisionStep{{Type: StepWait, Container: "c1", Timeout: 1}}}
	start := time.Now()
	_, err, _ := runProvision(t, fastProvisioner(dk), payload)
	if err == nil || !strings.Contains(err.Error(), "c1 is not ready after 1s") || !strings.Contains(err.Error(), "health starting") {
		t.Errorf("error %v", err)
	}
	if time.Since(start) > 3*time.Second {
		t.Errorf("the wait lasted %v", time.Since(start))
	}
	// A container with no healthcheck is ready once it runs; a missing one is said so.
	dk = &fakeProvisionDocker{states: [][]docker.Container{{{Name: "/c1", State: "running"}}}}
	if _, err, _ := runProvision(t, fastProvisioner(dk), payload); err != nil {
		t.Errorf("a running container without healthcheck: %v", err)
	}
	dk = &fakeProvisionDocker{}
	if _, err, _ := runProvision(t, fastProvisioner(dk), payload); err == nil || !strings.Contains(err.Error(), "not found") {
		t.Errorf("missing container: %v", err)
	}
}

func TestProvisionCommandFailures(t *testing.T) {
	step := ProvisionStep{Type: StepExec, Container: "c1", Cmd: []string{"tool", "run"}}
	dk := &fakeProvisionDocker{results: map[string]docker.ExecResult{"tool run": {ExitCode: 2, Stderr: "bad flag\nusage"}}}
	_, err, _ := runProvision(t, fastProvisioner(dk), ProvisionPayload{Steps: []ProvisionStep{step}})
	if err == nil || !strings.Contains(err.Error(), "exited with 2") || !strings.Contains(err.Error(), "bad flag") {
		t.Errorf("exit code: %v", err)
	}
	dk = &fakeProvisionDocker{err: errors.New("no such container")}
	_, err, _ = runProvision(t, fastProvisioner(dk), ProvisionPayload{Steps: []ProvisionStep{step}})
	if err == nil || !strings.Contains(err.Error(), "cannot run the command in c1") {
		t.Errorf("docker error: %v", err)
	}
	step.Keep = []ProvisionKeep{{Name: "x", From: "stdout"}}
	dk = &fakeProvisionDocker{}
	_, err, _ = runProvision(t, fastProvisioner(dk), ProvisionPayload{Steps: []ProvisionStep{step}})
	if err == nil || !strings.Contains(err.Error(), "keep x: stdout is empty") {
		t.Errorf("empty output kept: %v", err)
	}
}

func TestProvisionKeepsTheLastLineOfAnOutput(t *testing.T) {
	// The Collector dev-latest logs a line on stdout before the token.
	out := "2026-11-09T16:50:32Z [INFO] [_log_export] log export: failed to resolve collector token\nTOKEN-abc\n\n"
	step := ProvisionStep{Type: StepExec, Container: "c1", Cmd: []string{"tool", "token"},
		Keep: []ProvisionKeep{{Name: "token", From: "stdout", Secret: true}}}
	dk := &fakeProvisionDocker{results: map[string]docker.ExecResult{"tool token": {Stdout: out}}}
	res, err, _ := runProvision(t, fastProvisioner(dk), ProvisionPayload{Steps: []ProvisionStep{step}})
	if err != nil || res.Captured["token"] != "TOKEN-abc" {
		t.Fatalf("kept %q, err %v", res.Captured["token"], err)
	}
	dk = &fakeProvisionDocker{results: map[string]docker.ExecResult{"tool token": {Stdout: "id\tname\r\n"}}}
	res, err, _ = runProvision(t, fastProvisioner(dk), ProvisionPayload{Steps: []ProvisionStep{step}})
	if err != nil || res.Captured["token"] != "id\tname" {
		t.Fatalf("tab and CRLF: kept %q, err %v", res.Captured["token"], err)
	}
	dk = &fakeProvisionDocker{results: map[string]docker.ExecResult{"tool token": {Stdout: "TOK\x1bEN"}}}
	_, err, _ = runProvision(t, fastProvisioner(dk), ProvisionPayload{Steps: []ProvisionStep{step}})
	if err == nil || !strings.Contains(err.Error(), "keep token: stdout holds a control character") {
		t.Errorf("control character kept: %v", err)
	}
}

func TestProvisionFilesAndBasicAuth(t *testing.T) {
	tool, server := newToolServer(t, map[string]answer{"POST /api/tokens": {http.StatusOK, `{"key": "nb-token-abcdef", "n": 3, "list": [{"id": "z"}]}`}})
	payload := ProvisionPayload{
		BaseURL: server.URL,
		Files:   map[string]string{"model.tar.gz": base64.StdEncoding.EncodeToString([]byte("TARDATA")), "raw.json": base64.StdEncoding.EncodeToString([]byte(`{"a":1}`))},
		Steps: []ProvisionStep{
			{Type: StepHTTP, Method: "POST", Path: "/api/tokens", Basic: &ProvisionBasic{User: "admin", Password: "pw-123456"},
				Keep: []ProvisionKeep{{Name: "api_token", From: "$.key", Secret: true}, {Name: "n", From: "$.n"}, {Name: "first", From: "$.list[0].id"}}},
			{Type: StepHTTP, Method: "POST", Path: "/api/models/import", File: "model.tar.gz", Field: "file", Auth: "Token ${capture:api_token}"},
			{Type: StepHTTP, Method: "PUT", Path: "/api/raw", File: "raw.json", ContentType: "application/json"},
		},
	}
	result, err, out := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload)
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if result.Captured["api_token"] != "nb-token-abcdef" || result.Captured["n"] != "3" || result.Captured["first"] != "z" {
		t.Errorf("captured %v", result.Captured)
	}
	if !strings.HasPrefix(tool.requests[0].Auth, "Basic ") {
		t.Errorf("basic auth: %q", tool.requests[0].Auth)
	}
	upload := tool.requests[1]
	if upload.Auth != "Token nb-token-abcdef" || !strings.HasPrefix(upload.ContentType, "multipart/form-data") ||
		!strings.Contains(upload.Body, `name="file"; filename="model.tar.gz"`) || !strings.Contains(upload.Body, "TARDATA") {
		t.Errorf("upload %+v", upload)
	}
	if tool.requests[2].Body != `{"a":1}` || tool.requests[2].Method != "PUT" {
		t.Errorf("raw file %+v", tool.requests[2])
	}
	for _, secret := range []string{"nb-token-abcdef", "pw-123456"} {
		if strings.Contains(out.text(), secret) {
			t.Errorf("the log shows %q", secret)
		}
	}
}

func TestProvisionRefusesABadSequence(t *testing.T) {
	cases := map[string]ProvisionPayload{
		"no step":       {},
		"unknown type":  {Steps: []ProvisionStep{{Type: "sleep"}}},
		"wait alone":    {Steps: []ProvisionStep{{Type: StepWait}}},
		"exec no cmd":   {Steps: []ProvisionStep{{Type: StepExec, Container: "c"}}},
		"http no slash": {Steps: []ProvisionStep{{Type: StepHTTP, Path: "api"}}},
		"missing file":  {Steps: []ProvisionStep{{Type: StepHTTP, Path: "/x", File: "nope"}}},
		"empty loop":    {Steps: []ProvisionStep{{Type: StepForeach, Each: "routers"}}},
		"other loop":    {Steps: []ProvisionStep{{Type: StepForeach, Each: "nodes", Steps: []ProvisionStep{{Type: StepWait, Container: "c"}}}}},
		"loop in loop": {Steps: []ProvisionStep{{Type: StepForeach, Each: "routers", Steps: []ProvisionStep{
			{Type: StepForeach, Each: "routers", Steps: []ProvisionStep{{Type: StepWait, Container: "c"}}}}}}},
	}
	for name, payload := range cases {
		t.Run(name, func(t *testing.T) {
			dk := &fakeProvisionDocker{}
			if _, err, _ := runProvision(t, fastProvisioner(dk), payload); !errors.Is(err, ErrInvalidPayload) {
				t.Errorf("error %v is not ErrInvalidPayload", err)
			}
			if len(dk.ran) != 0 {
				t.Errorf("a step ran before the check: %v", dk.ran)
			}
		})
	}
	p := fastProvisioner(&fakeProvisionDocker{})
	if _, err := p.Run(context.Background(), api.Job{Payload: json.RawMessage(`{`)}, &testOutput{}); !errors.Is(err, ErrInvalidPayload) {
		t.Errorf("unreadable payload: %v", err)
	}
	bad := ProvisionPayload{Files: map[string]string{"f": "***"}, Steps: []ProvisionStep{{Type: StepWait, Container: "c"}}}
	if _, err, _ := runProvision(t, p, bad); !errors.Is(err, ErrInvalidPayload) {
		t.Errorf("file not base64: %v", err)
	}
}

func TestProvisionUnresolvedPlaceholders(t *testing.T) {
	_, server := newToolServer(t, nil)
	cases := map[string]ProvisionStep{
		"capture before it is kept": {Type: StepHTTP, Path: "/x/${capture:nope}"},
		"router outside a loop":     {Type: StepHTTP, Path: "/x/${router:name}"},
		"left by NetStudio":         {Type: StepHTTP, Path: "/x/${node:db}"},
	}
	for name, step := range cases {
		t.Run(name, func(t *testing.T) {
			payload := ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{step}}
			if _, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload); err == nil || !strings.Contains(err.Error(), "${") {
				t.Errorf("error %v", err)
			}
		})
	}
}

func TestProvisionStopsWhenTheJobIsCancelled(t *testing.T) {
	dk := &fakeProvisionDocker{states: [][]docker.Container{{{Name: "/c1", State: "running", Health: docker.HealthStarting}}}}
	ctx, cancel := context.WithCancel(context.Background())
	data, _ := json.Marshal(ProvisionPayload{Steps: []ProvisionStep{{Type: StepWait, Container: "c1", Timeout: 60}}})
	done := make(chan error, 1)
	go func() {
		_, err := fastProvisioner(dk).Run(ctx, api.Job{Payload: data}, &testOutput{})
		done <- err
	}()
	time.Sleep(20 * time.Millisecond)
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Errorf("error %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("the wait goes on after the cancel")
	}
}

func TestJSONPath(t *testing.T) {
	var doc any
	_ = json.Unmarshal([]byte(`{"id": 5, "name": "x", "ok": true, "data": {"items": [{"k": "a"}, {"k": "b"}]}, "none": null}`), &doc)
	for path, want := range map[string]string{
		"$.name": "x", "$.data.items[1].k": "b", "$.ok": "true", "$.data.items[0]": `{"k":"a"}`, "$": "",
	} {
		got, ok := jsonPath(doc, path)
		if path == "$" {
			if !ok || !strings.Contains(got, `"id":5`) {
				t.Errorf("%s -> %q %v", path, got, ok)
			}
			continue
		}
		if !ok || got != want {
			t.Errorf("%s -> %q %v, want %q", path, got, ok, want)
		}
	}
	for _, path := range []string{"$.missing", "$.data.items[9]", "$.name.deeper", "$.none", "$.data..x"} {
		if got, ok := jsonPath(doc, path); ok {
			t.Errorf("%s -> %q, want not found", path, got)
		}
	}
}

// TestContractPayloadDecodes checks that the payload of the contract fixture (the shape
// NetStudio builds, tests/contract/provision.json) decodes strictly into ProvisionPayload and is
// accepted by the validation: a field renamed on one side only fails here.
func TestContractPayloadDecodes(t *testing.T) {
	data, err := os.ReadFile("../../../tests/contract/provision.json")
	if err != nil {
		t.Fatal(err)
	}
	var scenario struct {
		Steps []struct {
			Type    string          `json:"type"`
			Payload json.RawMessage `json:"payload"`
		} `json:"steps"`
	}
	if err := json.Unmarshal(data, &scenario); err != nil {
		t.Fatal(err)
	}
	found := false
	for _, step := range scenario.Steps {
		if step.Type != ToolProvision {
			continue
		}
		found = true
		decoder := json.NewDecoder(bytes.NewReader(step.Payload))
		decoder.DisallowUnknownFields()
		var payload ProvisionPayload
		if err := decoder.Decode(&payload); err != nil {
			t.Fatalf("the fixture payload does not decode strictly: %v", err)
		}
		run := &provisionRun{payload: payload, files: map[string][]byte{"m.json": []byte("{}")}}
		if err := run.validatePayload(); err != nil {
			t.Fatalf("the fixture sequence is refused: %v", err)
		}
		if len(payload.Routers) != 1 || payload.Routers[0]["mgmt_ip"] == "" {
			t.Fatalf("routers = %v", payload.Routers)
		}
		// A node phase with a cli step (answers, regex keep) and an http step (retry,
		// skip_if_empty, xpath keep); the firewalls and a loop over them.
		if len(payload.Nodes) != 1 || len(payload.Nodes[0].Steps) != 2 || payload.Firewalls[0]["token"] != "" {
			t.Fatalf("nodes = %+v, firewalls = %v", payload.Nodes, payload.Firewalls)
		}
		cli, call := payload.Nodes[0].Steps[0], payload.Nodes[0].Steps[1]
		if cli.Type != StepCLI || len(cli.Answers) != 1 || !strings.HasPrefix(cli.Keep[0].From, keepRegex) ||
			call.Retry == nil || call.SkipIfEmpty == nil || !strings.HasPrefix(call.Keep[0].From, keepXPath) {
			t.Fatalf("node steps = %+v", payload.Nodes[0].Steps)
		}
		if last := payload.Steps[len(payload.Steps)-1]; last.Type != StepForeach || last.Each != EachFirewalls {
			t.Fatalf("last step = %+v", last)
		}
	}
	if !found {
		t.Fatal("no tool.provision step in the fixture")
	}
	// The result the daemon posts decodes strictly into ProvisionResult.
	var posted struct {
		Steps []struct {
			Request struct {
				Body struct {
					Result json.RawMessage `json:"result"`
				} `json:"body"`
			} `json:"request"`
		} `json:"steps"`
	}
	if err := json.Unmarshal(data, &posted); err != nil {
		t.Fatal(err)
	}
	results := 0
	for _, step := range posted.Steps {
		if len(step.Request.Body.Result) == 0 {
			continue
		}
		results++
		decoder := json.NewDecoder(bytes.NewReader(step.Request.Body.Result))
		decoder.DisallowUnknownFields()
		var result ProvisionResult
		if err := decoder.Decode(&result); err != nil {
			t.Fatalf("the fixture result does not decode strictly: %v", err)
		}
		if len(result.Nodes) != 1 || result.Nodes[0].Status != "ok" || result.Nodes[0].Captured["token"] == "" {
			t.Fatalf("result nodes = %+v", result.Nodes)
		}
	}
	if results != 1 {
		t.Fatalf("%d results in the fixture", results)
	}
}

// TestProvisionKeepPathNamesTheRouter: a path to read can carry a variable, so a loop finds the
// object it created, or that was there already, by the name of its router.
func TestProvisionKeepPathNamesTheRouter(t *testing.T) {
	list := `{"items": [{"id": 5, "name": "pe1"}, {"id": 6, "name": "pe2"}]}`
	ts, server := newToolServer(t, map[string]answer{
		"POST /api/v1/credential-sets": {http.StatusUnprocessableEntity, `{"error": "name taken"}`},
		"GET /api/v1/credential-sets":  {http.StatusOK, list},
	})
	payload := ProvisionPayload{
		Lab: "demo", Instance: "c1", BaseURL: server.URL,
		Routers: []map[string]string{{"name": "pe1"}, {"name": "pe2"}},
		Steps: []ProvisionStep{{Type: StepForeach, Each: "routers", Steps: []ProvisionStep{
			{Type: StepHTTP, Method: "POST", Path: "/api/v1/credential-sets", Body: `{"name": "${router:name}"}`, Accept: []int{422}},
			{Type: StepHTTP, Method: "GET", Path: "/api/v1/credential-sets",
				Keep: []ProvisionKeep{{Name: "cs", From: "$.items[?name=${router:name}].id"}}},
			{Type: StepHTTP, Method: "POST", Path: "/api/v1/devices", Body: `{"cs": ${capture:cs}}`},
		}}},
	}
	_, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload)
	if err != nil {
		t.Fatal(err)
	}
	var bodies []string
	for _, r := range ts.requests {
		if r.Path == "/api/v1/devices" {
			bodies = append(bodies, r.Body)
		}
	}
	if len(bodies) != 2 || bodies[0] != `{"cs": 5}` || bodies[1] != `{"cs": 6}` {
		t.Fatalf("device bodies = %v", bodies)
	}

	// A router the list does not have is an error that names the path.
	payload.Routers = []map[string]string{{"name": "pe9"}}
	_, err, _ = runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload)
	if err == nil || !strings.Contains(err.Error(), "name=pe9") {
		t.Fatalf("err = %v", err)
	}
}

// TestProvisionStepWithoutAuth: auth "none" sends no authentication header on that call only.
func TestProvisionStepWithoutAuth(t *testing.T) {
	ts, server := newToolServer(t, map[string]answer{"POST /token": {http.StatusCreated, `{"key": "abc12345"}`}})
	payload := ProvisionPayload{
		Lab: "demo", Instance: "c1", BaseURL: server.URL, Auth: "Token ${capture:token}",
		Steps: []ProvisionStep{
			{Type: StepHTTP, Method: "POST", Path: "/token", Auth: AuthNone,
				Keep: []ProvisionKeep{{Name: "token", From: "$.key", Secret: true}}},
			{Type: StepHTTP, Method: "GET", Path: "/devices"},
		},
	}
	_, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload)
	if err != nil {
		t.Fatal(err)
	}
	if len(ts.requests) != 2 || ts.requests[0].Auth != "" || ts.requests[1].Auth != "Token abc12345" {
		t.Fatalf("auth headers = %q, %q", ts.requests[0].Auth, ts.requests[1].Auth)
	}
}

// TestProvisionLoopResultsNameTheRouter: a step of a loop says which router it ran for, so the
// result reads as "credential set of pe1, of pe2"; a step outside a loop has no item.
func TestProvisionLoopResultsNameTheRouter(t *testing.T) {
	_, server := newToolServer(t, nil)
	payload := ProvisionPayload{
		Lab: "demo", Instance: "c1", BaseURL: server.URL,
		Routers: []map[string]string{{"name": "pe1"}, {"name": "pe2"}},
		Steps: []ProvisionStep{
			{Type: StepHTTP, Method: "GET", Path: "/ping", Name: "ping"},
			{Type: StepForeach, Each: "routers", Name: "routers", Steps: []ProvisionStep{
				{Type: StepHTTP, Method: "POST", Path: "/dev", Name: "device", Body: `{}`},
			}},
		},
	}
	result, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload)
	if err != nil {
		t.Fatal(err)
	}
	var items []string
	for _, s := range result.Steps {
		items = append(items, s.Name+":"+s.Item)
	}
	want := []string{"ping:", "device:pe1", "device:pe2", "routers:"}
	if strings.Join(items, " ") != strings.Join(want, " ") {
		t.Fatalf("results %v, want %v", items, want)
	}
}

// TestJSONPathBareList: an answer that is a list with no envelope (Maestro, the Topology
// Engine) is read with $[...] directly: $[?name=x].id, $[0].k, $[1].
func TestJSONPathBareList(t *testing.T) {
	var doc any
	_ = json.Unmarshal([]byte(`[{"id": "a", "name": "demo_vpn-vrfs", "n": {"k": 1}}, {"id": "b", "name": "other"}, {"id": 7, "name": "7"}]`), &doc)
	for path, want := range map[string]string{
		"$[?name=demo_vpn-vrfs].id":  "a",
		"$[?name=other].id":          "b",
		"$[?name=7].id":              "7",
		"$[0].id":                    "a",
		"$[1].name":                  "other",
		"$[0].n.k":                   "1",
		"$[?name=demo_vpn-vrfs].n.k": "1",
	} {
		got, ok := jsonPath(doc, path)
		if !ok || got != want {
			t.Errorf("%s -> %q %v, want %q", path, got, ok, want)
		}
	}
	for _, path := range []string{"$[?name=nothere].id", "$[9].id", "$[?name=other].missing", "$.id", "$[?name=].id"} {
		if got, ok := jsonPath(doc, path); ok {
			t.Errorf("%s -> %q, want not found", path, got)
		}
	}
	// An object answer is not a list: the bare form finds nothing in it, the dotted one works.
	var obj any
	_ = json.Unmarshal([]byte(`{"items": [{"id": 1, "hostname": "pe1"}]}`), &obj)
	if _, ok := jsonPath(obj, "$[?hostname=pe1].id"); ok {
		t.Error("the bare form read an object")
	}
	if got, ok := jsonPath(obj, "$.items[?hostname=pe1].id"); !ok || got != "1" {
		t.Errorf("enveloped form -> %q %v", got, ok)
	}
}

func TestProvisionLogsTheStatusAndBodyOfAnAcceptedStatus(t *testing.T) {
	long := strings.Repeat("x", 500)
	for name, tc := range map[string]struct {
		body      string
		want      []string
		wantNot   []string
		maskedVal string
	}{
		"already there": {
			body: `{"code": "validation_failed", "field-errors": {"hostname": "A device with this hostname already exists"}}`,
			want: []string{"answered 400, accepted by the step", "A device with this hostname already exists"},
		},
		"invalid": {
			body: `{"field-errors": {"netos": "Unsupported network OS"}}`,
			want: []string{"answered 400, accepted by the step", "Unsupported network OS"},
		},
		"empty":         {body: ``, want: []string{"answered 400, accepted by the step: (empty answer)"}},
		"cut at 300":    {body: long, want: []string{strings.Repeat("x", 300) + "..."}, wantNot: []string{strings.Repeat("x", 301)}},
		"on one line":   {body: "line one\n\n   line two\n", want: []string{"line one line two"}},
		"secret hidden": {body: `{"echo": "the password is s3cret-pass"}`, want: []string{"the password is ••••"}, wantNot: []string{"s3cret-pass"}},
	} {
		t.Run(name, func(t *testing.T) {
			_, server := newToolServer(t, map[string]answer{"POST /x": {http.StatusBadRequest, tc.body}})
			payload := ProvisionPayload{
				BaseURL: server.URL, Mask: []string{"s3cret-pass"},
				Steps: []ProvisionStep{{Type: StepHTTP, Method: "POST", Path: "/x", Body: "{}", Accept: []int{400}}},
			}
			_, err, out := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload)
			if err != nil {
				t.Fatalf("%v\n%s", err, out.text())
			}
			for _, w := range tc.want {
				if !strings.Contains(out.text(), w) {
					t.Errorf("log lacks %q:\n%s", w, out.text())
				}
			}
			for _, w := range tc.wantNot {
				if strings.Contains(out.text(), w) {
					t.Errorf("log holds %q:\n%s", w, out.text())
				}
			}
		})
	}
}

func TestProvisionAPlainSuccessLogsNoBody(t *testing.T) {
	_, server := newToolServer(t, map[string]answer{"POST /x": {http.StatusCreated, `{"id": 7, "secret": "do-not-log"}`}})
	payload := ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{{Type: StepHTTP, Method: "POST", Path: "/x", Body: "{}"}}}
	_, err, out := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload)
	if err != nil || strings.Contains(out.text(), "do-not-log") || strings.Contains(out.text(), "accepted by the step") {
		t.Errorf("%v\n%s", err, out.text())
	}
}

func TestProvisionHTTPAllowFailure(t *testing.T) {
	// A lookup that finds nothing (a status, or an answer without the value) lets the sequence
	// go on when the step allows it; a call that fails without that permission stops it.
	_, server := newToolServer(t, map[string]answer{
		"GET /devices": {http.StatusOK, `[{"id": 1, "hostname": "other"}]`},
		"GET /broken":  {http.StatusInternalServerError, `oops`},
	})
	lookup := ProvisionStep{Type: StepHTTP, Method: "GET", Path: "/devices", AllowFailure: true,
		Keep: []ProvisionKeep{{Name: "device", From: "$[?hostname=r1].id"}}}
	create := ProvisionStep{Type: StepHTTP, Method: "POST", Path: "/devices", Body: "{}", SkipIfKept: "device"}
	payload := ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{lookup, create}}
	result, err, out := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload)
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if len(result.Steps) != 2 || result.Steps[0].Status != "ok" || result.Steps[1].Status != "ok" {
		t.Errorf("steps %+v: the lookup is allowed to fail, so the create runs", result.Steps)
	}
	if !strings.Contains(out.text(), "allowed to fail") || !strings.Contains(out.text(), "is not in the answer") {
		t.Errorf("the log says why the lookup found nothing:\n%s", out.text())
	}
	// Found: the create is skipped.
	_, server2 := newToolServer(t, map[string]answer{"GET /devices": {http.StatusOK, `[{"id": 4, "hostname": "r1"}]`}})
	payload.BaseURL = server2.URL
	result, err, _ = runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload)
	if err != nil || result.Steps[1].Status != "skipped" {
		t.Errorf("found: %v %+v", err, result.Steps)
	}
	// A status that is not accepted: allowed on the step that says so, fatal otherwise.
	broken := ProvisionStep{Type: StepHTTP, Method: "GET", Path: "/broken", AllowFailure: true}
	payload = ProvisionPayload{BaseURL: server.URL, Steps: []ProvisionStep{broken, {Type: StepHTTP, Method: "GET", Path: "/devices"}}}
	if _, err, out := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload); err != nil {
		t.Errorf("500 allowed: %v\n%s", err, out.text())
	}
	broken.AllowFailure = false
	payload.Steps[0] = broken
	if _, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), payload); err == nil || !strings.Contains(err.Error(), "500") {
		t.Errorf("500 not allowed: %v", err)
	}
	// A connection that fails.
	down := ProvisionStep{Type: StepHTTP, Method: "GET", Path: "/x", AllowFailure: true}
	if _, err, _ := runProvision(t, fastProvisioner(&fakeProvisionDocker{}), ProvisionPayload{BaseURL: "http://127.0.0.1:1", Steps: []ProvisionStep{down}}); err != nil {
		t.Errorf("a refused connection is allowed on that step: %v", err)
	}
}

// TestProvisionManagementServices runs the sequence Django builds to enable the management
// services of a node after a start (apps/operations/services/mgmt_services.py): no tool API,
// a wait for the router, then each enable line wrapped in the retry loop of NetStudio, its
// $ signs left alone; a line that still fails is reported, the run goes on.
func TestProvisionManagementServices(t *testing.T) {
	retry := `n=0; until sh -c "$1"; do n=$((n+1)); [ "$n" -ge 60 ] && exit 1; sleep 10; done`
	payload := ProvisionPayload{
		Lab: "lab1", Instance: "management services", Auth: AuthNone,
		Steps: []ProvisionStep{
			{Type: StepWait, Name: "pe1: ready", Container: "clab-lab1-pe1", Timeout: 5},
			{Type: StepExec, Name: "pe1: gNMI", Container: "clab-lab1-pe1", AllowFailure: true,
				Cmd: []string{"sh", "-c", retry, "netstudio", `sr_cli -ec "set / system gnmi-server admin-state enable"`}},
			{Type: StepExec, Name: "pe1: SNMP", Container: "clab-lab1-pe1", AllowFailure: true,
				Cmd: []string{"sh", "-c", retry, "netstudio", "snmp on $HOST"}},
		},
	}
	dk := &fakeProvisionDocker{
		states:  [][]docker.Container{healthy("clab-lab1-pe1")},
		results: map[string]docker.ExecResult{"snmp on": {ExitCode: 1}},
	}
	result, err, _ := runProvision(t, fastProvisioner(dk), payload)
	if err != nil {
		t.Fatalf("run: %v", err)
	}
	if len(dk.ran) != 2 || dk.ran[0][3] != retry || dk.ran[1][5] != "snmp on $HOST" {
		t.Fatalf("commands: %q", dk.ran)
	}
	if len(result.Steps) != 3 || result.Steps[2].Detail != "exit 1, allowed" || result.Steps[1].Detail != "" {
		t.Errorf("steps: %+v", result.Steps)
	}
}

// TestKeepPathCases replays the cases shared with the Keep tester of the steps editor
// (tests/rules/keep-paths.json, apps/catalog/services/keep_path.py): the server says what a
// path keeps from an example answer with the rule the daemon runs.
func TestKeepPathCases(t *testing.T) {
	data, err := os.ReadFile("../../../tests/rules/keep-paths.json")
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Cases []struct {
			Answer string  `json:"answer"`
			Path   string  `json:"path"`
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
		// The answer is decoded as the run decodes it (numbers as written).
		decoder := json.NewDecoder(strings.NewReader(c.Answer))
		decoder.UseNumber()
		var answer any
		if err := decoder.Decode(&answer); err != nil {
			t.Fatalf("%s: %v", c.Answer, err)
		}
		got, ok := jsonPath(answer, c.Path)
		switch {
		case c.Value == nil && ok:
			t.Errorf("%s on %s -> %q, want not found", c.Path, c.Answer, got)
		case c.Value != nil && (!ok || got != *c.Value):
			t.Errorf("%s on %s -> %q %v, want %q", c.Path, c.Answer, got, ok, *c.Value)
		}
	}
}
