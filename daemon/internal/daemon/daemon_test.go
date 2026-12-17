package daemon

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/config"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/facts"
	"netstudio/daemon/internal/jobs"
	"netstudio/daemon/internal/version"
)

// netstudio is a small fake of the daemon API: one enrollment token, one queued host.facts
// job, and a revoke switch.
type netstudio struct {
	t *testing.T

	mu         sync.Mutex
	token      string
	tokenUsed  bool
	revoked    bool
	queued     []api.Job
	claimed    map[int64]bool
	heartbeats []api.HeartbeatRequest
	logs       []string
	results    map[int64]api.ResultRequest
	auths      []string
	minDaemon  string
	delivered  int
	inventory  []api.Inventory
	archives   map[int64][]byte
	jobs       map[int64]api.Job
	install    map[string][]byte
	// refuse answers 409 to the result of these jobs (cancelled or expired on NetStudio's side).
	refuse map[int64]bool
}

func newNetstudio(t *testing.T) (*netstudio, *httptest.Server) {
	n := &netstudio{
		t: t, token: "nse_test", claimed: map[int64]bool{}, results: map[int64]api.ResultRequest{},
		minDaemon: version.Daemon,
	}
	server := httptest.NewServer(n)
	t.Cleanup(server.Close)
	return n, server
}

func (n *netstudio) answer(w http.ResponseWriter, status int, body any) {
	w.Header().Set(api.HeaderVersion, "0.1.0")
	w.Header().Set(api.HeaderMinDaemonVersion, n.minDaemon)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	if body != nil {
		_ = json.NewEncoder(w).Encode(body)
	}
}

func (n *netstudio) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	n.mu.Lock()
	defer n.mu.Unlock()
	path := strings.TrimPrefix(r.URL.Path, "/daemon/v1")
	if path == "/enroll" {
		var req api.EnrollRequest
		_ = json.NewDecoder(r.Body).Decode(&req)
		if req.Token != n.token || n.tokenUsed {
			n.answer(w, 401, api.Error{Code: api.CodeTokenInvalid, Message: "The enrollment token is unknown."})
			return
		}
		if req.DaemonVersion != version.Daemon || req.Facts == nil {
			n.t.Errorf("enroll without report: %+v", req)
		}
		n.tokenUsed = true
		n.answer(w, 201, api.EnrollResponse{
			DaemonID: 7, Secret: "s3cret", Host: api.EnrollHost{ID: 3, Name: "lab-1"}, HeartbeatInterval: 15,
		})
		return
	}
	if name, ok := strings.CutPrefix(r.URL.Path, "/install/"); ok {
		body, found := n.install[name]
		if !found {
			n.answer(w, 404, api.Error{Code: "not_found", Message: "No such file."})
			return
		}
		_, _ = w.Write(body)
		return
	}
	n.auths = append(n.auths, r.Header.Get("Authorization"))
	if n.revoked || r.Header.Get("Authorization") != "Bearer 7.s3cret" {
		n.answer(w, 401, api.Error{Code: api.CodeUnauthorized, Message: "Unknown or revoked daemon credential."})
		return
	}
	switch {
	case path == "/heartbeat":
		var req api.HeartbeatRequest
		_ = json.NewDecoder(r.Body).Decode(&req)
		n.heartbeats = append(n.heartbeats, req)
		n.answer(w, 200, api.HeartbeatResponse{HostStatus: "online"})
	case path == "/jobs/next":
		if len(n.queued) == 0 {
			n.mu.Unlock()
			time.Sleep(10 * time.Millisecond) // a short long-poll
			n.mu.Lock()
			n.answer(w, 204, nil)
			return
		}
		// Like NetStudio, a queued job is given again until it is claimed.
		n.delivered++
		n.answer(w, 200, n.queued[0])
	case strings.HasSuffix(path, "/claim"):
		n.mu.Unlock()
		time.Sleep(30 * time.Millisecond) // a slow claim: the long-poll must wait for it
		n.mu.Lock()
		id := jobID(path)
		job := api.Job{ID: id, Type: "host.facts", Payload: json.RawMessage("{}")}
		for i, queued := range n.queued {
			if queued.ID == id {
				job = queued
				n.queued = append(n.queued[:i:i], n.queued[i+1:]...)
				break
			}
		}
		if n.jobs == nil {
			n.jobs = map[int64]api.Job{}
		}
		n.jobs[id] = job
		n.claimed[id] = true
		job.Attempt, job.Status = 1, "claimed"
		n.answer(w, 200, job)
	case path == "/inventory":
		var inv api.Inventory
		_ = json.NewDecoder(r.Body).Decode(&inv)
		n.inventory = append(n.inventory, inv)
		n.answer(w, 202, nil)
	case strings.HasPrefix(path, "/images/") && strings.HasSuffix(path, "/archive"):
		id, _ := strconv.ParseInt(strings.TrimSuffix(strings.TrimPrefix(path, "/images/"), "/archive"), 10, 64)
		archive, ok := n.archives[id]
		if !ok {
			n.answer(w, 404, api.Error{Code: "not_found", Message: "No archive."})
			return
		}
		w.Header().Set("Content-Type", "application/x-tar")
		_, _ = w.Write(archive)
	case strings.HasSuffix(path, "/log"):
		var req api.LogRequest
		_ = json.NewDecoder(r.Body).Decode(&req)
		n.logs = append(n.logs, req.Lines...)
		n.answer(w, 204, nil)
	case strings.HasSuffix(path, "/result"):
		var req api.ResultRequest
		_ = json.NewDecoder(r.Body).Decode(&req)
		id := jobID(path)
		if n.refuse[id] {
			n.answer(w, 409, api.Error{Code: "conflict", Message: "The job expired."})
			return
		}
		n.results[id] = req
		job := n.jobs[id]
		job.Attempt, job.Status = 1, req.Status
		n.answer(w, 200, job)
	default:
		n.answer(w, 404, api.Error{Code: "not_found", Message: path})
	}
}

// jobID reads the id of /jobs/<id>/<action>.
func jobID(path string) int64 {
	parts := strings.Split(path, "/")
	id, _ := strconv.ParseInt(parts[len(parts)-2], 10, 64)
	return id
}

func (n *netstudio) locked(f func()) {
	n.mu.Lock()
	defer n.mu.Unlock()
	f()
}

// logBuffer collects the JSON log lines of the daemon.
type logBuffer struct {
	mu  sync.Mutex
	buf strings.Builder
}

func (l *logBuffer) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.Write(p)
}

func (l *logBuffer) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.String()
}

func collector() *facts.Collector {
	return &facts.Collector{
		Docker:        &docker.Fake{DockerVersion: "29.0.2"},
		System:        &facts.Fake{Facts: facts.SystemFacts{CPUCount: 2, Kernel: "6.8"}},
		DaemonVersion: version.Daemon,
		ClabVersion:   version.Clab,
	}
}

func fastOptions() api.Options {
	return api.Options{
		Backoff: api.Backoff{Base: time.Millisecond, Max: 5 * time.Millisecond},
	}
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func enroll(t *testing.T, server *httptest.Server, stateDir string) {
	t.Helper()
	cfg := config.Config{ServerURL: server.URL}
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	if _, err := Enroll(context.Background(), NewClient(cfg, log, fastOptions()), stateDir, "nse_test", collector(), log); err != nil {
		t.Fatal(err)
	}
}

func TestEnrollSavesTheCredential(t *testing.T) {
	_, server := newNetstudio(t)
	stateDir := t.TempDir()
	enroll(t, server, stateDir)

	cred, err := config.LoadCredentials(stateDir)
	if err != nil || cred.DaemonID != 7 || cred.Secret != "s3cret" || cred.HostName != "lab-1" || cred.HeartbeatInterval != 15 {
		t.Fatalf("credential %+v, %v", cred, err)
	}

	// The token works once.
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	client := NewClient(config.Config{ServerURL: server.URL}, log, fastOptions())
	_, err = Enroll(context.Background(), client, stateDir, "nse_test", collector(), log)
	if err == nil || !strings.Contains(err.Error(), "enrollment refused: The enrollment token is unknown.") {
		t.Fatalf("second enroll: %v", err)
	}
	if _, err := Enroll(context.Background(), client, stateDir, " ", collector(), log); err == nil {
		t.Fatal("enroll without token")
	}
}

func TestRunWithoutCredential(t *testing.T) {
	a := &Daemon{StateDir: t.TempDir(), Log: slog.New(slog.NewJSONHandler(io.Discard, nil))}
	if err := a.Run(context.Background()); !errors.Is(err, config.ErrNotEnrolled) {
		t.Fatalf("run: %v", err)
	}
}

func TestRunHeartbeatsRunsAJobAndStopsOnRevocation(t *testing.T) {
	n, server := newNetstudio(t)
	stateDir := t.TempDir()
	enroll(t, server, stateDir)
	n.locked(func() {
		n.queued = []api.Job{{ID: 41, Type: "host.facts", Payload: json.RawMessage("{}"), OperationID: 12, Status: "queued"}}
	})

	logs := &logBuffer{}
	a := &Daemon{
		Config:        config.Config{ServerURL: server.URL},
		StateDir:      stateDir,
		Log:           slog.New(slog.NewJSONHandler(logs, nil)),
		Reporter:      collector(),
		PollWait:      1,
		Heartbeat:     20 * time.Millisecond,
		Backoff:       api.Backoff{Base: time.Millisecond, Max: 5 * time.Millisecond},
		ClientOptions: fastOptions(),
	}
	done := make(chan error, 1)
	go func() { done <- a.Run(context.Background()) }()

	waitFor(t, "the host.facts result", func() bool {
		var ok bool
		n.locked(func() { _, ok = n.results[41] })
		return ok
	})
	waitFor(t, "two heartbeats", func() bool {
		var count int
		n.locked(func() { count = len(n.heartbeats) })
		return count >= 2
	})
	n.locked(func() {
		res := n.results[41]
		var report api.Report
		if err := json.Unmarshal(res.Result, &report); err != nil || res.Status != "succeeded" ||
			report.DockerVersion != "29.0.2" || *report.Facts.CPUCount != 2 {
			t.Errorf("result %+v (%s)", res, res.Result)
		}
		hb := n.heartbeats[0]
		if hb.DaemonVersion != version.Daemon || hb.ClabVersion != version.Clab || hb.Jobs == nil {
			t.Errorf("heartbeat %+v", hb)
		}
		if n.delivered != 1 {
			t.Errorf("the queued job was given %d times, want 1 (poll waits for the claim)", n.delivered)
		}
		if got := strings.Join(n.logs, "|"); got != "reading facts|docker 29.0.2 answers" {
			t.Errorf("job log %q", got)
		}
		n.revoked = true
	})

	select {
	case err := <-done:
		if !errors.Is(err, ErrRevoked) {
			t.Fatalf("run ended with %v, want ErrRevoked", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("run did not stop after revocation")
	}
	out := logs.String()
	for _, want := range []string{`"msg":"daemon started"`, `"msg":"credential refused"`, "plain HTTP"} {
		if !strings.Contains(out, want) {
			t.Errorf("daemon log has no %s:\n%s", want, out)
		}
	}
	if strings.Contains(out, "s3cret") {
		t.Error("the secret is in the daemon log")
	}
}

func TestRunStopsWithTheContext(t *testing.T) {
	_, server := newNetstudio(t)
	stateDir := t.TempDir()
	enroll(t, server, stateDir)
	ctx, cancel := context.WithCancel(context.Background())
	a := &Daemon{
		Config: config.Config{ServerURL: server.URL}, StateDir: stateDir,
		Log: slog.New(slog.NewJSONHandler(io.Discard, nil)), Reporter: collector(), PollWait: 1,
		ClientOptions: fastOptions(),
	}
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx) }()
	time.Sleep(50 * time.Millisecond)
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("run: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("run did not stop")
	}
}

func TestPollBacksOffOnErrors(t *testing.T) {
	var mu sync.Mutex
	var calls []time.Time
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/jobs/next") {
			mu.Lock()
			calls = append(calls, time.Now())
			mu.Unlock()
		}
		if strings.HasSuffix(r.URL.Path, "/heartbeat") {
			_, _ = w.Write([]byte(`{"host_status": "online"}`))
			return
		}
		http.Error(w, "down", http.StatusServiceUnavailable)
	}))
	defer server.Close()
	stateDir := t.TempDir()
	if err := config.SaveCredentials(stateDir, config.Credentials{DaemonID: 7, Secret: "s3cret"}); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	a := &Daemon{
		Config: config.Config{ServerURL: server.URL}, StateDir: stateDir,
		Log: slog.New(slog.NewJSONHandler(io.Discard, nil)), Reporter: collector(), PollWait: 1,
		Backoff:       api.Backoff{Base: 40 * time.Millisecond, Max: 40 * time.Millisecond},
		ClientOptions: api.Options{Attempts: 1},
	}
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx) }()
	time.Sleep(250 * time.Millisecond)
	cancel()
	<-done
	mu.Lock()
	defer mu.Unlock()
	// 250 ms with at least 20 ms between polls: a handful, not a busy loop.
	if len(calls) < 2 || len(calls) > 12 {
		t.Fatalf("%d long-polls in 250 ms", len(calls))
	}
}

func TestOlderThan(t *testing.T) {
	for _, c := range []struct {
		v, min string
		want   bool
	}{
		{"0.1.0", "0.1.0", false},
		{"0.1.0", "0.2.0", true},
		{"0.9.0", "0.10.0", true},
		{"1.0.0", "0.10.0", false},
		{"0.1", "0.1.1", true},
		{"v0.2.0-rc1", "0.2.0", false},
		{"0.1.0+3f2a9c1", "0.1.0", false},
		{"0.1.0+dev", "0.1.1", true},
	} {
		if got := olderThan(c.v, c.min); got != c.want {
			t.Errorf("olderThan(%q, %q) = %v", c.v, c.min, got)
		}
	}
}

func TestOldDaemonIsLogged(t *testing.T) {
	n, server := newNetstudio(t)
	n.minDaemon = "99.0.0"
	logs := &logBuffer{}
	log := slog.New(slog.NewJSONHandler(logs, nil))
	client := NewClient(config.Config{ServerURL: server.URL}, log, fastOptions())
	if _, err := Enroll(context.Background(), client, t.TempDir(), "nse_test", collector(), log); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(logs.String(), "older than the minimum") {
		t.Fatalf("no warning in\n%s", logs.String())
	}
}

func TestRunLoadsAnImageAndSendsTheInventory(t *testing.T) {
	n, server := newNetstudio(t)
	stateDir := t.TempDir()
	enroll(t, server, stateDir)
	layers := []string{"sha256:97e4ece8f8a4d01b66df2c55c1f1e8a2860597b54dffbbc0df2f9942062cb34d"}
	archive, imageID := docker.BuildArchive([]string{"ghcr.io/srl-labs/network-multitool:latest"}, layers)
	payload, _ := json.Marshal(map[string]any{"images": []map[string]any{{
		"id": 3, "reference": "ghcr.io/srl-labs/network-multitool:latest", "image_id": imageID,
		"layers": layers, "size_bytes": len(archive), "url": server.URL + "/daemon/v1/images/3/archive",
	}}})
	n.locked(func() {
		n.archives = map[int64][]byte{3: archive}
		n.queued = []api.Job{{ID: 52, Type: jobs.ImagesEnsure, Payload: payload, OperationID: 12, Status: "queued"}}
	})
	dockerFake := &docker.Fake{DockerVersion: "29.0.2"}
	dockerFake.Add(docker.Image{ID: "sha256:old", RepoTags: []string{"alpine:3.22"}, Size: 8, Layers: []string{"sha256:a"}})
	dataDir := t.TempDir()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	a := &Daemon{
		Config:        config.Config{ServerURL: server.URL, DataDir: dataDir},
		StateDir:      stateDir,
		Log:           slog.New(slog.NewJSONHandler(io.Discard, nil)),
		Reporter:      collector(),
		Docker:        dockerFake,
		PollWait:      1,
		Heartbeat:     time.Hour,
		Inventory:     time.Hour,
		ClientOptions: fastOptions(),
	}
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx) }()

	waitFor(t, "the inventory after the job", func() bool {
		var count int
		n.locked(func() { count = len(n.inventory) })
		return count >= 2
	})
	cancel()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	n.locked(func() {
		res := n.results[52]
		if res.Status != "succeeded" || string(res.Result) != `{"images":[{"id":3,"status":"loaded"}]}` {
			t.Errorf("result %+v (%s)", res, res.Result)
		}
		first, last := n.inventory[0], n.inventory[len(n.inventory)-1]
		if len(first.Images) != 1 || first.Images[0].Reference != "alpine:3.22" {
			t.Errorf("inventory at start %+v", first.Images)
		}
		if len(last.Images) != 2 || last.Images[1].Reference != "ghcr.io/srl-labs/network-multitool:latest" ||
			last.Images[1].ID != imageID || len(last.Images[1].Layers) != 1 {
			t.Errorf("inventory after the job %+v", last.Images)
		}
		if !strings.Contains(strings.Join(n.logs, "|"), "network-multitool:latest: loaded") {
			t.Errorf("job log %q", n.logs)
		}
	})
	if entries, err := os.ReadDir(filepath.Join(dataDir, "images")); err != nil || len(entries) != 0 {
		t.Errorf("download folder %v, %v", entries, err)
	}
}

func TestInventoryIsNotSentWithoutDocker(t *testing.T) {
	n, server := newNetstudio(t)
	stateDir := t.TempDir()
	enroll(t, server, stateDir)
	logs := &logBuffer{}
	ctx, cancel := context.WithCancel(context.Background())
	a := &Daemon{
		Config: config.Config{ServerURL: server.URL}, StateDir: stateDir,
		Log: slog.New(slog.NewJSONHandler(logs, nil)), Reporter: collector(), PollWait: 1,
		Docker:        &docker.Fake{Err: errors.New("Docker does not answer on /var/run/docker.sock")},
		Heartbeat:     time.Hour,
		ClientOptions: fastOptions(),
	}
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx) }()
	waitFor(t, "the inventory warning", func() bool { return strings.Contains(logs.String(), "inventory not sent") })
	cancel()
	<-done
	n.locked(func() {
		if len(n.inventory) != 0 {
			t.Errorf("inventory sent without Docker: %+v", n.inventory)
		}
	})
}

// TestInventoryAfterJobs: the jobs that create or remove containers send an inventory when
// they end, or NetStudio keeps stale container ids until the next periodic one.
func TestInventoryAfterJobs(t *testing.T) {
	for _, typ := range []string{jobs.LabDeploy, jobs.LabDestroy, jobs.LabRecreateNodes, jobs.LabDestroyUnmanaged,
		jobs.ToolProvision, jobs.ImagesEnsure, jobs.VolumesRemove} {
		if !inventoryAfter(typ) {
			t.Errorf("no inventory after %s", typ)
		}
	}
	if inventoryAfter(jobs.LabInspect) {
		t.Error("an inventory after a read job")
	}
}

// A server whose certificate comes from a private authority is trusted through ca_file, and
// only through it.
func TestClientTrustsTheCAFile(t *testing.T) {
	n := &netstudio{
		t: t, token: "nse_test", claimed: map[int64]bool{}, results: map[int64]api.ResultRequest{},
		minDaemon: version.Daemon,
	}
	server := httptest.NewTLSServer(n)
	t.Cleanup(server.Close)
	ca := filepath.Join(t.TempDir(), "ca.pem")
	certPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw})
	if err := os.WriteFile(ca, certPEM, 0o644); err != nil {
		t.Fatal(err)
	}
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	opts := fastOptions()
	opts.Attempts = 1

	plain := writeConfig(t, "server_url: "+server.URL+"\n")
	if _, err := Enroll(context.Background(), NewClient(plain, log, opts), t.TempDir(), "nse_test", collector(), log); err == nil ||
		!strings.Contains(err.Error(), "certificate") {
		t.Fatalf("enroll without ca_file: %v, want a certificate error", err)
	}
	withCA := writeConfig(t, "server_url: "+server.URL+"\nca_file: "+ca+"\n")
	if _, err := Enroll(context.Background(), NewClient(withCA, log, opts), t.TempDir(), "nse_test", collector(), log); err != nil {
		t.Fatalf("enroll with ca_file: %v", err)
	}
	// The binary and the unit of daemon.upgrade come through the same client (Run gives it to
	// the upgrader), so through ca_file too.
	n.locked(func() { n.install = map[string][]byte{jobs.UnitName: []byte("[Service]\n")} })
	var unit strings.Builder
	if _, err := NewClient(withCA, log, opts).DownloadInstallFile(context.Background(), jobs.UnitName, &unit); err != nil ||
		unit.String() != "[Service]\n" {
		t.Fatalf("install download with ca_file: %q, %v", unit.String(), err)
	}
	if _, err := NewClient(plain, log, opts).DownloadInstallFile(context.Background(), jobs.UnitName, io.Discard); err == nil ||
		!strings.Contains(err.Error(), "certificate") {
		t.Fatalf("install download without ca_file: %v, want a certificate error", err)
	}
}

func writeConfig(t *testing.T, content string) config.Config {
	t.Helper()
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := config.Load(path)
	if err != nil {
		t.Fatal(err)
	}
	return cfg
}

func TestRunUpgradesItselfThenEndsWithErrUpgrade(t *testing.T) {
	n, server := newNetstudio(t)
	stateDir := t.TempDir()
	enroll(t, server, stateDir)
	bin := filepath.Join(t.TempDir(), "netstudio-daemon")
	if err := os.WriteFile(bin, []byte("old"), 0o755); err != nil {
		t.Fatal(err)
	}
	newBin := []byte("new daemon binary")
	sum := sha256.Sum256(newBin)
	payload, _ := json.Marshal(jobs.UpgradePayload{
		Version: "0.4.0+abc", Files: map[string]string{"netstudio-daemon-linux-" + runtime.GOARCH: hex.EncodeToString(sum[:])},
	})
	n.locked(func() {
		n.install = map[string][]byte{"netstudio-daemon-linux-" + runtime.GOARCH: newBin}
		n.queued = []api.Job{{ID: 51, Type: jobs.DaemonUpgrade, Payload: payload, OperationID: 9, Status: "queued"}}
	})
	a := &Daemon{
		Config: config.Config{ServerURL: server.URL}, StateDir: stateDir,
		Log: slog.New(slog.NewJSONHandler(io.Discard, nil)), Reporter: collector(), PollWait: 1,
		Heartbeat: 20 * time.Millisecond, ClientOptions: fastOptions(),
		Upgrade: func(u *jobs.Upgrader) {
			u.Binary = bin
			u.UnitPath = filepath.Join(t.TempDir(), jobs.UnitName)
			u.Version = func(context.Context, string) (string, error) {
				return "netstudio-daemon 0.4.0+abc (containerlab 0.81.1)", nil
			}
		},
	}
	done := make(chan error, 1)
	go func() { done <- a.Run(context.Background()) }()
	select {
	case err := <-done:
		if !errors.Is(err, ErrUpgrade) {
			t.Fatalf("run ended with %v, want ErrUpgrade", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("run did not end after the upgrade")
	}
	n.locked(func() {
		res, ok := n.results[51]
		if !ok || res.Status != "succeeded" || !strings.Contains(string(res.Result), `"restart":true`) {
			t.Errorf("result %+v (%s): it must be posted before the restart", res, res.Result)
		}
		if len(n.heartbeats) == 0 || !slices.Contains(n.heartbeats[0].JobTypes, jobs.DaemonUpgrade) {
			t.Errorf("heartbeat job types %v, want daemon.upgrade among them", n.heartbeats)
		}
	})
	if got, _ := os.ReadFile(bin); string(got) != string(newBin) {
		t.Errorf("binary %q, want the new one", got)
	}
}

// B9: the restart follows the swap, not the delivery of the result. A result NetStudio refuses
// (the job expired during a long cut) still restarts the daemon into its new binary.
func TestRunRestartsAfterTheSwapWhenTheResultIsRefused(t *testing.T) {
	n, server := newNetstudio(t)
	stateDir := t.TempDir()
	enroll(t, server, stateDir)
	bin := filepath.Join(t.TempDir(), "netstudio-daemon")
	if err := os.WriteFile(bin, []byte("old"), 0o755); err != nil {
		t.Fatal(err)
	}
	newBin := []byte("new daemon binary")
	sum := sha256.Sum256(newBin)
	payload, _ := json.Marshal(jobs.UpgradePayload{
		Version: "0.4.0+abc", Files: map[string]string{"netstudio-daemon-linux-" + runtime.GOARCH: hex.EncodeToString(sum[:])},
	})
	n.locked(func() {
		n.install = map[string][]byte{"netstudio-daemon-linux-" + runtime.GOARCH: newBin}
		n.queued = []api.Job{{ID: 53, Type: jobs.DaemonUpgrade, Payload: payload, OperationID: 9, Status: "queued"}}
		n.refuse = map[int64]bool{53: true}
	})
	a := &Daemon{
		Config: config.Config{ServerURL: server.URL}, StateDir: stateDir,
		Log: slog.New(slog.NewJSONHandler(io.Discard, nil)), Reporter: collector(), PollWait: 1,
		Heartbeat: 20 * time.Millisecond, ClientOptions: fastOptions(),
		Upgrade: func(u *jobs.Upgrader) {
			u.Binary = bin
			u.UnitPath = filepath.Join(t.TempDir(), jobs.UnitName)
			u.Version = func(context.Context, string) (string, error) {
				return "netstudio-daemon 0.4.0+abc (containerlab 0.81.1)", nil
			}
		},
	}
	done := make(chan error, 1)
	go func() { done <- a.Run(context.Background()) }()
	select {
	case err := <-done:
		if !errors.Is(err, ErrUpgrade) {
			t.Fatalf("run ended with %v, want ErrUpgrade", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("run did not restart after a swap whose result was refused")
	}
}

// upgradeDaemon queues a daemon.upgrade job (id 60) after the given jobs and returns a daemon
// whose upgrade swaps bin.
func upgradeDaemon(t *testing.T, n *netstudio, server *httptest.Server, before ...api.Job) (*Daemon, string) {
	t.Helper()
	stateDir := t.TempDir()
	enroll(t, server, stateDir)
	bin := filepath.Join(t.TempDir(), "netstudio-daemon")
	if err := os.WriteFile(bin, []byte("old"), 0o755); err != nil {
		t.Fatal(err)
	}
	newBin := []byte("new daemon binary")
	sum := sha256.Sum256(newBin)
	payload, _ := json.Marshal(jobs.UpgradePayload{
		Version: "0.4.0+abc", Files: map[string]string{"netstudio-daemon-linux-" + runtime.GOARCH: hex.EncodeToString(sum[:])},
	})
	n.locked(func() {
		n.install = map[string][]byte{"netstudio-daemon-linux-" + runtime.GOARCH: newBin}
		n.queued = append(before, api.Job{ID: 60, Type: jobs.DaemonUpgrade, Payload: payload, OperationID: 9, Status: "queued"})
	})
	return &Daemon{
		Config: config.Config{ServerURL: server.URL}, StateDir: stateDir,
		Log: slog.New(slog.NewJSONHandler(io.Discard, nil)), Reporter: collector(), PollWait: 1,
		Heartbeat: 20 * time.Millisecond, ClientOptions: fastOptions(),
		Upgrade: func(u *jobs.Upgrader) {
			u.Binary = bin
			u.UnitPath = filepath.Join(t.TempDir(), jobs.UnitName)
			u.Version = func(context.Context, string) (string, error) {
				return "netstudio-daemon 0.4.0+abc (containerlab 0.81.1)", nil
			}
		},
	}, bin
}

// B4: after the swap the daemon takes no new job and waits for the running ones before it
// restarts; a web terminal is cut, not waited for.
func TestUpgradeRestartWaitsForTheRunningJobs(t *testing.T) {
	n, server := newNetstudio(t)
	release := make(chan struct{})
	var slowCancelled, sessionCancelled atomic.Bool
	a, _ := upgradeDaemon(t, n, server,
		api.Job{ID: 58, Type: "test.slow", Payload: json.RawMessage("{}"), Status: "queued"},
		api.Job{ID: 59, Type: jobs.TerminalSession, Payload: json.RawMessage("{}"), Status: "queued"},
	)
	a.Handlers = func(d *jobs.Dispatcher) {
		d.Register("test.slow", func(ctx context.Context, _ api.Job, _ jobs.Output) (any, error) {
			select {
			case <-release:
				return map[string]any{}, nil
			case <-ctx.Done():
				slowCancelled.Store(true)
				return nil, ctx.Err()
			}
		})
		d.Register(jobs.TerminalSession, func(ctx context.Context, _ api.Job, _ jobs.Output) (any, error) {
			<-ctx.Done()
			sessionCancelled.Store(true)
			return map[string]any{}, nil
		})
	}
	done := make(chan error, 1)
	go func() { done <- a.Run(context.Background()) }()
	waitFor(t, "the upgrade result", func() bool {
		var ok bool
		n.locked(func() { _, ok = n.results[60] })
		return ok
	})
	// A job queued after the swap is not taken by the old daemon.
	n.locked(func() {
		n.queued = append(n.queued, api.Job{ID: 61, Type: jobs.HostFacts, Payload: json.RawMessage("{}"), Status: "queued"})
	})
	select {
	case err := <-done:
		t.Fatalf("run ended with %v while a job runs", err)
	case <-time.After(300 * time.Millisecond):
	}
	close(release)
	select {
	case err := <-done:
		if !errors.Is(err, ErrUpgrade) {
			t.Fatalf("run ended with %v, want ErrUpgrade", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("run did not restart once the job ended")
	}
	if slowCancelled.Load() {
		t.Error("the running job was cancelled by the upgrade")
	}
	if !sessionCancelled.Load() {
		t.Error("the web terminal was not cut by the restart")
	}
	n.locked(func() {
		if res := n.results[58]; res.Status != "succeeded" {
			t.Errorf("slow job result %+v", res)
		}
		if n.claimed[61] {
			t.Error("a job queued after the swap was claimed by the old daemon")
		}
	})
}

// B10: a job that does not end, even cancelled, does not keep the old daemon alive: the drain
// and the stop are bounded, then the new binary starts.
func TestUpgradeRestartIsBounded(t *testing.T) {
	n, server := newNetstudio(t)
	hung := make(chan struct{})
	t.Cleanup(func() { close(hung) })
	a, _ := upgradeDaemon(t, n, server,
		api.Job{ID: 58, Type: "test.hung", Payload: json.RawMessage("{}"), Status: "queued"})
	a.UpgradeDrain, a.UpgradeStop = 200*time.Millisecond, 200*time.Millisecond
	a.Handlers = func(d *jobs.Dispatcher) {
		d.Register("test.hung", func(context.Context, api.Job, jobs.Output) (any, error) {
			<-hung // ignores its context
			return nil, nil
		})
	}
	done := make(chan error, 1)
	go func() { done <- a.Run(context.Background()) }()
	select {
	case err := <-done:
		if !errors.Is(err, ErrUpgrade) {
			t.Fatalf("run ended with %v, want ErrUpgrade", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("a hung job held the daemon after the upgrade")
	}
}

// Connected runs once, after the first heartbeat NetStudio took (the probation of a new binary
// ends there, B5).
func TestConnectedRunsOnceAfterTheFirstHeartbeat(t *testing.T) {
	n, server := newNetstudio(t)
	stateDir := t.TempDir()
	enroll(t, server, stateDir)
	var calls atomic.Int32
	ctx, cancel := context.WithCancel(context.Background())
	a := &Daemon{
		Config: config.Config{ServerURL: server.URL}, StateDir: stateDir,
		Log: slog.New(slog.NewJSONHandler(io.Discard, nil)), Reporter: collector(), PollWait: 1,
		Heartbeat: 10 * time.Millisecond, ClientOptions: fastOptions(),
		Connected: func() { calls.Add(1) },
	}
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx) }()
	waitFor(t, "three heartbeats", func() bool {
		var count int
		n.locked(func() { count = len(n.heartbeats) })
		return count >= 3
	})
	cancel()
	<-done
	if got := calls.Load(); got != 1 {
		t.Errorf("Connected called %d times, want 1", got)
	}
}

func TestRunKeepsRunningWhenTheUpgradeFails(t *testing.T) {
	n, server := newNetstudio(t)
	stateDir := t.TempDir()
	enroll(t, server, stateDir)
	bin := filepath.Join(t.TempDir(), "netstudio-daemon")
	if err := os.WriteFile(bin, []byte("old"), 0o755); err != nil {
		t.Fatal(err)
	}
	payload, _ := json.Marshal(jobs.UpgradePayload{
		Version: "0.4.0+abc", Files: map[string]string{"netstudio-daemon-linux-" + runtime.GOARCH: strings.Repeat("0", 64)},
	})
	n.locked(func() {
		n.install = map[string][]byte{"netstudio-daemon-linux-" + runtime.GOARCH: []byte("tampered")}
		n.queued = []api.Job{{ID: 52, Type: jobs.DaemonUpgrade, Payload: payload, OperationID: 9, Status: "queued"}}
	})
	ctx, cancel := context.WithCancel(context.Background())
	a := &Daemon{
		Config: config.Config{ServerURL: server.URL}, StateDir: stateDir,
		Log: slog.New(slog.NewJSONHandler(io.Discard, nil)), Reporter: collector(), PollWait: 1,
		ClientOptions: fastOptions(),
		Upgrade:       func(u *jobs.Upgrader) { u.Binary, u.UnitPath = bin, filepath.Join(t.TempDir(), jobs.UnitName) },
	}
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx) }()
	waitFor(t, "the failed upgrade result", func() bool {
		var ok bool
		n.locked(func() { _, ok = n.results[52] })
		return ok
	})
	n.locked(func() {
		if res := n.results[52]; res.Status != "failed" || !strings.Contains(res.Error, "SHA-256") {
			t.Errorf("result %+v", res)
		}
	})
	select {
	case err := <-done:
		t.Fatalf("run ended with %v after a failed upgrade", err)
	case <-time.After(100 * time.Millisecond):
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatalf("run: %v", err)
	}
	if got, _ := os.ReadFile(bin); string(got) != "old" {
		t.Errorf("binary %q changed", got)
	}
}
