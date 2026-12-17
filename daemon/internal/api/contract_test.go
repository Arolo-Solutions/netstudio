package api

// Go side of the daemon API contract (tests/contract/README.md). Each scenario file
// is replayed in order against a fake NetStudio that checks every request the typed client
// sends and answers the recorded response; the test then checks what the client read.
// Server steps (queue_job, revoke_daemon, add_image...) only act on Django and are skipped
// here, like the call steps marked "side": "django" (an answer the daemon never sees).

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"testing"
)

// contractDir holds the scenario files, at the repository root.
var contractDir = filepath.Join("..", "..", "..", "tests", "contract")

type scenario struct {
	Name  string          `json:"name"`
	Vars  map[string]any  `json:"vars"`
	Steps []scenarioStep  `json:"steps"`
	Setup json.RawMessage `json:"setup"`
}

type scenarioStep struct {
	Name     string            `json:"name"`
	Server   string            `json:"server"`
	Side     string            `json:"side"`
	Settings json.RawMessage   `json:"settings"`
	Request  *recordedRequest  `json:"request"`
	Response *recordedResponse `json:"response"`
}

type recordedRequest struct {
	Method  string            `json:"method"`
	Path    string            `json:"path"`
	Headers map[string]string `json:"headers"`
	Body    json.RawMessage   `json:"body"`
}

type recordedResponse struct {
	Status  int               `json:"status"`
	Headers map[string]string `json:"headers"`
	Body    json.RawMessage   `json:"body"`
	// BodyLength is the length of a binary body (an image archive); the fake serves that
	// many bytes.
	BodyLength *int64 `json:"body_length"`
}

var placeholder = regexp.MustCompile(`\$\{([a-z_]+)\}`)

// substitute replaces the ${name} placeholders of s with the example values of vars.
func substitute(s string, vars map[string]any) string {
	return placeholder.ReplaceAllStringFunc(s, func(m string) string {
		name := placeholder.FindStringSubmatch(m)[1]
		value, ok := vars[name]
		if !ok {
			return m
		}
		return fmt.Sprint(value)
	})
}

// substituteJSON replaces placeholders inside a JSON value; a string that is exactly
// "${name}" takes the value with its type (a number stays a number).
func substituteJSON(v any, vars map[string]any) any {
	switch v := v.(type) {
	case string:
		if m := placeholder.FindStringSubmatch(v); m != nil && m[0] == v {
			if value, ok := vars[m[1]]; ok {
				return value
			}
		}
		return substitute(v, vars)
	case []any:
		out := make([]any, len(v))
		for i, item := range v {
			out[i] = substituteJSON(item, vars)
		}
		return out
	case map[string]any:
		out := make(map[string]any, len(v))
		for key, item := range v {
			out[key] = substituteJSON(item, vars)
		}
		return out
	}
	return v
}

// isAbsent reports whether a recorded body is absent or null.
func isAbsent(body json.RawMessage) bool {
	trimmed := bytes.TrimSpace(body)
	return len(trimmed) == 0 || string(trimmed) == "null"
}

// rawText returns the text of a body recorded as a JSON string (a body that is not JSON).
func rawText(body json.RawMessage) (string, bool) {
	var text string
	if isAbsent(body) || json.Unmarshal(body, &text) != nil {
		return "", false
	}
	return text, true
}

// sameJSON compares two JSON documents as values.
func sameJSON(a, b []byte) bool {
	var va, vb any
	if json.Unmarshal(a, &va) != nil || json.Unmarshal(b, &vb) != nil {
		return false
	}
	return reflect.DeepEqual(va, vb)
}

// fakeServer answers each request with the response of the current step, after checking the
// request against the recorded one.
type fakeServer struct {
	t *testing.T

	mu       sync.Mutex
	step     string
	request  *recordedRequest
	body     []byte // recorded request body, placeholders replaced (nil when absent)
	response *recordedResponse
	calls    int
}

func (f *fakeServer) expect(name string, req *recordedRequest, body []byte, resp *recordedResponse) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.step, f.request, f.body, f.response, f.calls = name, req, body, resp, 0
}

func (f *fakeServer) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls++
	t, want := f.t, f.request
	if want == nil {
		t.Errorf("unexpected request %s %s", r.Method, r.URL.RequestURI())
		http.Error(w, "unexpected", http.StatusInternalServerError)
		return
	}
	if r.Method != want.Method || r.URL.RequestURI() != want.Path {
		t.Errorf("%s: request %s %s, want %s %s", f.step, r.Method, r.URL.RequestURI(), want.Method, want.Path)
	}
	for name, value := range want.Headers {
		if got := r.Header.Get(name); got != value {
			t.Errorf("%s: header %s = %q, want %q", f.step, name, got, value)
		}
	}
	if _, ok := want.Headers["Authorization"]; !ok && r.Header.Get("Authorization") != "" {
		t.Errorf("%s: Authorization sent, the recording has none", f.step)
	}
	got, _ := io.ReadAll(r.Body)
	switch text, isText := rawText(want.Body); {
	case f.body == nil:
		if len(got) != 0 {
			t.Errorf("%s: body %s, want none", f.step, got)
		}
	case isText:
		if string(got) != text {
			t.Errorf("%s: body %q, want %q", f.step, got, text)
		}
	case !sameJSON(got, f.body):
		t.Errorf("%s: body\n  %s\nwant\n  %s", f.step, got, f.body)
	}

	for name, value := range f.response.Headers {
		w.Header().Set(name, value)
	}
	w.WriteHeader(f.response.Status)
	switch {
	case f.response.BodyLength != nil:
		_, _ = w.Write(bytes.Repeat([]byte{'x'}, int(*f.response.BodyLength)))
	case !isAbsent(f.response.Body):
		_, _ = w.Write(f.response.Body)
	}
}

// rawSteps are the recorded requests whose body the typed client cannot build (a body that is
// not JSON, a list sent as an object): they are sent as recorded, to check only how the client
// reads the answer. Any other body must decode into the typed request, so that a renamed or
// missing field fails the test instead of being sent raw.
var rawSteps = map[string]bool{
	"inventory.json/a list that is not a list": true,
	"job-errors.json/a body that is not JSON":  true,
	"stats.json/a list that is not a list":     true,
	"readiness.json/a list that is not a list": true,
}

var (
	nextPath       = regexp.MustCompile(`^/daemon/v1/jobs/next\?wait=(-?\d+)$`)
	archiveR       = regexp.MustCompile(`^/daemon/v1/images/(\d+)/archive$`)
	rangeR         = regexp.MustCompile(`^bytes=(\d+)-$`)
	jobPathR       = regexp.MustCompile(`^/daemon/v1/jobs/(\d+)/(claim|log|result)$`)
	buildFileR     = regexp.MustCompile(`^/daemon/v1/builds/(\d+)/(recipe|vendor-file)$`)
	buildArchiveR  = regexp.MustCompile(`^/daemon/v1/builds/(\d+)/archive$`)
	buildChunkR    = regexp.MustCompile(`^/daemon/v1/builds/(\d+)/archive\?offset=(\d+)$`)
	volumeArchiveR = regexp.MustCompile(`^/daemon/v1/volume-archives/(\d+)$`)
	volumeChunkR   = regexp.MustCompile(`^/daemon/v1/volume-archives/(\d+)\?offset=(\d+)$`)
	bearer         = regexp.MustCompile(`^Bearer (\d+)\.(.+)$`)
)

// decodeStrict decodes a recorded body into a typed request; it fails when the body has a
// shape the typed client cannot send (the contract also records bad bodies).
func decodeStrict(body []byte, into any) bool {
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.DisallowUnknownFields()
	return dec.Decode(into) == nil
}

// replay sends one step through the client and returns what the client read: the decoded
// answer (nil when the call has none) and the error. An archive download returns the
// Download.
func replay(t *testing.T, ctx context.Context, c *Client, req recordedRequest, body []byte, raw bool) (any, error) {
	t.Helper()
	method, path := req.Method, req.Path
	if raw {
		return nil, c.call(ctx, call{method: method, path: strings.TrimPrefix(path, prefix), raw: body})
	}
	switch {
	case method == http.MethodPost && path == "/daemon/v1/enroll":
		var req EnrollRequest
		mustDecode(t, body, &req)
		out, err := c.Enroll(ctx, req)
		return out, err
	case method == http.MethodPost && path == "/daemon/v1/heartbeat":
		var req HeartbeatRequest
		mustDecode(t, body, &req)
		out, err := c.Heartbeat(ctx, req)
		return out, err
	case method == http.MethodPost && path == "/daemon/v1/inventory":
		var req Inventory
		mustDecode(t, body, &req)
		return nil, c.SendInventory(ctx, req)
	case method == http.MethodPost && path == "/daemon/v1/stats":
		var req StatsReport
		mustDecode(t, body, &req)
		return nil, c.SendStats(ctx, req)
	case method == http.MethodPost && path == "/daemon/v1/readiness":
		var req ReadinessReport
		mustDecode(t, body, &req)
		return nil, c.SendReadiness(ctx, req)
	case method == http.MethodPost && path == "/daemon/v1/terminals/poll":
		var req TerminalPollRequest
		mustDecode(t, body, &req)
		out, err := c.TerminalPoll(ctx, req)
		return out, err
	case method == http.MethodPost && path == "/daemon/v1/terminals/output":
		var req TerminalOutputRequest
		mustDecode(t, body, &req)
		out, err := c.TerminalOutput(ctx, req)
		return out, err
	case method == http.MethodGet && archiveR.MatchString(path):
		id, _ := strconv.ParseInt(archiveR.FindStringSubmatch(path)[1], 10, 64)
		var offset int64
		if r := req.Headers["Range"]; r != "" {
			m := rangeR.FindStringSubmatch(r)
			if m == nil {
				t.Fatalf("Range %q: the client only asks for bytes=<offset>-", r)
			}
			offset, _ = strconv.ParseInt(m[1], 10, 64)
		}
		out, err := c.DownloadArchive(ctx, id, offset, io.Discard)
		return out, err
	case method == http.MethodGet && buildFileR.MatchString(path):
		m := buildFileR.FindStringSubmatch(path)
		id, _ := strconv.ParseInt(m[1], 10, 64)
		var offset int64
		if r := req.Headers["Range"]; r != "" {
			offset, _ = strconv.ParseInt(rangeR.FindStringSubmatch(r)[1], 10, 64)
		}
		out, err := c.DownloadBuildFile(ctx, id, m[2], offset, io.Discard)
		return out, err
	case method == http.MethodPost && buildArchiveR.MatchString(path):
		id, _ := strconv.ParseInt(buildArchiveR.FindStringSubmatch(path)[1], 10, 64)
		var req UploadStartRequest
		mustDecode(t, body, &req)
		out, err := c.StartBuildUpload(ctx, id, req.SizeBytes)
		return out, err
	case method == http.MethodPut && buildChunkR.MatchString(path):
		m := buildChunkR.FindStringSubmatch(path)
		id, _ := strconv.ParseInt(m[1], 10, 64)
		offset, _ := strconv.ParseInt(m[2], 10, 64)
		out, err := c.PutBuildChunk(ctx, id, offset, bytes.NewReader(body), int64(len(body)))
		return out, err
	case method == http.MethodPost && volumeArchiveR.MatchString(path):
		id, _ := strconv.ParseInt(volumeArchiveR.FindStringSubmatch(path)[1], 10, 64)
		var req UploadStartRequest
		mustDecode(t, body, &req)
		out, err := c.StartVolumeUpload(ctx, id, req.SizeBytes)
		return out, err
	case method == http.MethodPut && volumeChunkR.MatchString(path):
		m := volumeChunkR.FindStringSubmatch(path)
		id, _ := strconv.ParseInt(m[1], 10, 64)
		offset, _ := strconv.ParseInt(m[2], 10, 64)
		out, err := c.PutVolumeChunk(ctx, id, offset, bytes.NewReader(body), int64(len(body)))
		return out, err
	case method == http.MethodGet && volumeArchiveR.MatchString(path):
		id, _ := strconv.ParseInt(volumeArchiveR.FindStringSubmatch(path)[1], 10, 64)
		var offset int64
		if r := req.Headers["Range"]; r != "" {
			offset, _ = strconv.ParseInt(rangeR.FindStringSubmatch(r)[1], 10, 64)
		}
		out, err := c.DownloadVolumeArchive(ctx, id, offset, io.Discard)
		return out, err
	case method == http.MethodGet && nextPath.MatchString(path):
		wait, _ := strconv.Atoi(nextPath.FindStringSubmatch(path)[1])
		job, err := c.NextJob(ctx, wait)
		if job == nil {
			return nil, err
		}
		return *job, err
	case method == http.MethodPost && jobPathR.MatchString(path):
		m := jobPathR.FindStringSubmatch(path)
		id, _ := strconv.ParseInt(m[1], 10, 64)
		switch m[2] {
		case "claim":
			out, err := c.Claim(ctx, id)
			return out, err
		case "log":
			var req LogRequest
			mustDecode(t, body, &req)
			return nil, c.Log(ctx, id, req.Seq, req.Lines)
		default:
			var req ResultRequest
			mustDecode(t, body, &req)
			out, err := c.Result(ctx, id, req)
			return out, err
		}
	}
	t.Fatalf("no client method for %s %s: add one to internal/api", method, path)
	return nil, nil
}

func mustDecode(t *testing.T, body []byte, into any) {
	t.Helper()
	if body == nil {
		return
	}
	if !decodeStrict(body, into) {
		t.Fatalf("decode %s into %T", body, into)
	}
}

// typedShape reports whether the typed client can send body for this call.
func typedShape(method, path string, body []byte) bool {
	if body == nil {
		return true
	}
	var into any
	switch {
	case path == "/daemon/v1/enroll":
		into = &EnrollRequest{}
	case path == "/daemon/v1/heartbeat":
		into = &HeartbeatRequest{}
	case path == "/daemon/v1/inventory":
		into = &Inventory{}
	case path == "/daemon/v1/stats":
		into = &StatsReport{}
	case path == "/daemon/v1/readiness":
		into = &ReadinessReport{}
	case path == "/daemon/v1/terminals/poll":
		into = &TerminalPollRequest{}
	case path == "/daemon/v1/terminals/output":
		into = &TerminalOutputRequest{}
	case buildArchiveR.MatchString(path):
		into = &UploadStartRequest{}
	case jobPathR.MatchString(path):
		switch jobPathR.FindStringSubmatch(path)[2] {
		case "log":
			into = &LogRequest{}
		case "result":
			into = &ResultRequest{}
		default:
			return false
		}
	default:
		return method != http.MethodGet
	}
	return decodeStrict(body, into)
}

func loadScenarios(t *testing.T) map[string]scenario {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(contractDir, "*.json"))
	if err != nil || len(files) == 0 {
		t.Fatalf("no contract scenario in %s (%v)", contractDir, err)
	}
	scenarios := map[string]scenario{}
	for _, file := range files {
		data, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		var s scenario
		dec := json.NewDecoder(bytes.NewReader(data))
		dec.UseNumber()
		if err := dec.Decode(&s); err != nil {
			t.Fatalf("%s: %v", file, err)
		}
		// Numbers decoded with UseNumber keep their JSON text in placeholders.
		scenarios[filepath.Base(file)] = s
	}
	return scenarios
}

// TestContract replays every scenario of tests/contract/ against the typed client.
func TestContract(t *testing.T) {
	for file, s := range loadScenarios(t) {
		t.Run(file, func(t *testing.T) {
			fake := &fakeServer{t: t}
			server := httptest.NewServer(fake)
			defer server.Close()
			client := New(server.URL, Options{Attempts: 1})
			ctx := context.Background()
			replayed := 0

			for _, step := range s.Steps {
				if step.Server != "" || step.Side == "django" {
					continue
				}
				if step.Request == nil || step.Response == nil {
					t.Fatalf("step %q has no request or response", step.Name)
				}
				req := *step.Request
				req.Path = substitute(req.Path, s.Vars)
				req.Headers = map[string]string{}
				for name, value := range step.Request.Headers {
					req.Headers[name] = substitute(value, s.Vars)
				}
				var body []byte
				text, isText := rawText(req.Body)
				switch {
				case isText:
					body = []byte(text)
				case !isAbsent(req.Body):
					var value any
					dec := json.NewDecoder(bytes.NewReader(req.Body))
					dec.UseNumber()
					if err := dec.Decode(&value); err != nil {
						t.Fatalf("step %q: %v", step.Name, err)
					}
					body, _ = json.Marshal(substituteJSON(value, s.Vars))
				}

				// The credential the recording shows: none, or Bearer <id>.<secret>.
				client.SetCredential(nil)
				if m := bearer.FindStringSubmatch(req.Headers["Authorization"]); m != nil {
					id, _ := strconv.ParseInt(m[1], 10, 64)
					client.SetCredential(&Credential{DaemonID: id, Secret: m[2]})
				}

				raw := rawSteps[file+"/"+step.Name]
				// A raw binary body (an archive chunk) is what the typed client sends there.
				binary := isText && req.Method == http.MethodPut &&
					(buildChunkR.MatchString(req.Path) || volumeChunkR.MatchString(req.Path))
				if typed := binary || (!isText && typedShape(req.Method, req.Path, body)); typed == raw {
					t.Fatalf("step %q: typed client can build the body: %v; listed in rawSteps: %v",
						step.Name, typed, raw)
				}
				fake.expect(step.Name, &req, body, step.Response)
				got, err := replay(t, ctx, client, req, body, raw)
				if fake.calls != 1 {
					t.Errorf("step %q: %d requests, want 1", step.Name, fake.calls)
				}
				checkAnswer(t, step, got, err, raw)
				checkVersions(t, step, client.Versions())
				replayed++
			}
			if replayed == 0 {
				t.Fatalf("scenario %s has no daemon call", s.Name)
			}
		})
	}
}

// checkAnswer compares what the client read with the recorded response.
func checkAnswer(t *testing.T, step scenarioStep, got any, err error, raw bool) {
	t.Helper()
	resp := step.Response
	if resp.Status >= 300 {
		var apiErr *Error
		if !errors.As(err, &apiErr) {
			t.Errorf("step %q: error %v, want an API error %d", step.Name, err, resp.Status)
			return
		}
		var want Error
		if err := json.Unmarshal(resp.Body, &want); err != nil {
			t.Fatalf("step %q: recorded error body: %v", step.Name, err)
		}
		want.Status = resp.Status
		if *apiErr != want {
			t.Errorf("step %q: error %+v, want %+v", step.Name, *apiErr, want)
		}
		return
	}
	if err != nil {
		t.Errorf("step %q: %v", step.Name, err)
		return
	}
	if raw {
		return
	}
	if resp.BodyLength != nil {
		download, ok := got.(Download)
		if !ok || download.Written != *resp.BodyLength || download.Status != resp.Status {
			t.Errorf("step %q: read %+v, want %d bytes with %d", step.Name, got, *resp.BodyLength, resp.Status)
		}
		return
	}
	switch {
	case isAbsent(resp.Body) && got != nil:
		t.Errorf("step %q: read %+v from an empty answer", step.Name, got)
	case !isAbsent(resp.Body):
		if got == nil {
			t.Errorf("step %q: read nothing, want %s", step.Name, resp.Body)
			return
		}
		data, _ := json.Marshal(got)
		if !sameJSON(data, withoutLegacyKeys(resp.Body)) {
			t.Errorf("step %q: read\n  %s\nwant\n  %s", step.Name, data, resp.Body)
		}
	}
}

// legacyKeys are the keys a response also carries under their name from before the rename,
// for the agents not upgraded yet (agent_id next to daemon_id). The daemon reads only the new
// names, so they are left out of the comparison.
var legacyKeys = []string{"agent_id", "agent_version"}

// withoutLegacyKeys returns the JSON object body without its top-level legacyKeys.
func withoutLegacyKeys(body []byte) []byte {
	var obj map[string]json.RawMessage
	if json.Unmarshal(body, &obj) != nil {
		return body
	}
	for _, key := range legacyKeys {
		delete(obj, key)
	}
	out, err := json.Marshal(obj)
	if err != nil {
		return body
	}
	return out
}

// checkVersions compares the version headers the client kept with the recorded ones.
func checkVersions(t *testing.T, step scenarioStep, v Versions) {
	t.Helper()
	want := Versions{
		Server:    step.Response.Headers[HeaderVersion],
		MinDaemon: step.Response.Headers[HeaderMinDaemonVersion],
	}
	if want != (Versions{}) && v != want {
		t.Errorf("step %q: versions %+v, want %+v", step.Name, v, want)
	}
}
