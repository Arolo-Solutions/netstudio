package daemon

import (
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/inventory"
)

// bootingDocker is a Docker with one lab container whose health the test changes.
type bootingDocker struct {
	docker.Fake
	mu     sync.Mutex
	health string
}

func (d *bootingDocker) setHealth(h string) {
	d.mu.Lock()
	d.health = h
	d.mu.Unlock()
}

func (d *bootingDocker) ContainerList(context.Context, map[string]string) ([]docker.Container, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	return []docker.Container{{ID: "c1", Name: "clab-dc-r4", State: "running", Health: d.health,
		Labels:   map[string]string{"containerlab": "dc", "clab-node-name": "r4"},
		Networks: map[string]string{"lab-dc": "172.20.0.11"}}}, nil
}

func (*bootingDocker) NetworkInspect(context.Context, string) (docker.Network, error) {
	return docker.Network{Name: "lab-dc", Labels: map[string]string{"netstudio.lab": "12"}}, nil
}

func (*bootingDocker) VolumeList(context.Context, map[string]string) ([]docker.Volume, error) {
	return nil, nil
}

func (*bootingDocker) VolumeUsage(context.Context) (map[string]docker.VolumeUsage, error) {
	return nil, nil
}

// sshUp answers SSH ready for every address.
type sshUp struct{}

func (sshUp) Probe(_ context.Context, addrs []string) map[string]bool {
	out := map[string]bool{}
	for _, a := range addrs {
		out[a] = true
	}
	return out
}

func (u sshUp) Open(ctx context.Context, targets []string) map[string]bool {
	return u.Probe(ctx, targets)
}

func (u sshUp) SNMP(ctx context.Context, addrs []string) map[string]bool {
	return u.Probe(ctx, addrs)
}

func readinessServer(t *testing.T, status *int, mu *sync.Mutex, reports *[]api.ReadinessReport) *httptest.Server {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/daemon/v1/readiness" || r.Method != http.MethodPost {
			t.Errorf("call %s %s", r.Method, r.URL.Path)
		}
		var report api.ReadinessReport
		_ = json.NewDecoder(r.Body).Decode(&report)
		mu.Lock()
		*reports = append(*reports, report)
		code := *status
		mu.Unlock()
		w.WriteHeader(code)
	}))
	t.Cleanup(server.Close)
	return server
}

func TestReadinessLoopWhileBooting(t *testing.T) {
	var mu sync.Mutex
	var reports []api.ReadinessReport
	status := http.StatusAccepted
	server := readinessServer(t, &status, &mu, &reports)
	d := &bootingDocker{health: docker.HealthStarting}
	a := &Daemon{Docker: d, Log: slog.New(slog.NewJSONHandler(&logBuffer{}, nil)), Readiness: 20 * time.Millisecond}
	a.collector = &inventory.Collector{Docker: d, Labs: d, Prober: sshUp{}}
	a.pending.Store(true) // set by the inventory
	client := api.New(server.URL, api.Options{Attempts: 1})
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		a.readinessLoop(ctx, client, nil, func(err error) { t.Errorf("revoked: %v", err) })
		close(done)
	}()
	count := func() int {
		mu.Lock()
		defer mu.Unlock()
		return len(reports)
	}
	waitFor(t, "two reports while booting", func() bool { return count() >= 2 })
	d.setHealth(docker.HealthHealthy)
	waitFor(t, "the fast cadence ends", func() bool { return !a.pending.Load() })
	// The loop clears the flag before it sends the report that made every node ready: wait for
	// that report, then count what comes after it.
	waitFor(t, "the ready report arrives", func() bool {
		mu.Lock()
		defer mu.Unlock()
		last := reports[len(reports)-1].Containers
		return len(last) == 1 && last[0].Health == "healthy"
	})
	sent := count()
	time.Sleep(100 * time.Millisecond)
	if count() != sent {
		t.Errorf("%d reports after every node is ready", count()-sent)
	}
	cancel()
	<-done
	mu.Lock()
	defer mu.Unlock()
	first := reports[0].Containers
	if len(first) != 1 || first[0].Node != "r4" || first[0].Health != "starting" || first[0].LabID == nil ||
		*first[0].LabID != 12 || first[0].SSHReady == nil || !*first[0].SSHReady {
		t.Errorf("report %+v", first)
	}
	last := reports[len(reports)-1].Containers
	if last[0].Health != "healthy" {
		t.Errorf("last report %+v: the ready state is sent once", last)
	}
}

func TestReadinessLoopOlderServer(t *testing.T) {
	var mu sync.Mutex
	var reports []api.ReadinessReport
	status := http.StatusNotFound
	server := readinessServer(t, &status, &mu, &reports)
	d := &bootingDocker{health: docker.HealthStarting}
	logs := &logBuffer{}
	a := &Daemon{Docker: d, Log: slog.New(slog.NewJSONHandler(logs, nil)), Readiness: 20 * time.Millisecond}
	a.collector = &inventory.Collector{Docker: d, Labs: d}
	a.pending.Store(true)
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	a.readinessLoop(ctx, api.New(server.URL, api.Options{Attempts: 1}), nil, func(err error) { t.Errorf("revoked: %v", err) })
	mu.Lock()
	defer mu.Unlock()
	if len(reports) != 1 {
		t.Errorf("%d reports to an older server, want one then none until the next inventory", len(reports))
	}
	if n := strings.Count(logs.String(), "does not take readiness reports"); n != 1 {
		t.Errorf("logged %d times", n)
	}
}
