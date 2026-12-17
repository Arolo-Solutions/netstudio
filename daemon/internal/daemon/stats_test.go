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
)

// statsDocker is a Docker with one running lab container whose stats always answer.
type statsDocker struct {
	docker.Fake
}

func (*statsDocker) ContainerList(context.Context, map[string]string) ([]docker.Container, error) {
	return []docker.Container{{ID: "c1", Name: "clab-dc-leaf1", State: "running",
		Labels: map[string]string{"containerlab": "dc", "clab-node-name": "leaf1"}}}, nil
}

func (*statsDocker) ContainerStats(context.Context, string) (docker.ContainerStats, error) {
	return docker.ContainerStats{MemoryUsed: 42, MemoryLimit: 100, OnlineCPUs: 1}, nil
}

func TestStatsLoopSendsReports(t *testing.T) {
	var mu sync.Mutex
	var reports []api.StatsReport
	status := http.StatusAccepted
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/daemon/v1/stats" || r.Method != http.MethodPost {
			t.Errorf("call %s %s", r.Method, r.URL.Path)
		}
		var report api.StatsReport
		_ = json.NewDecoder(r.Body).Decode(&report)
		mu.Lock()
		reports = append(reports, report)
		code := status
		mu.Unlock()
		w.WriteHeader(code)
	}))
	defer server.Close()

	logs := &logBuffer{}
	a := &Daemon{Docker: &statsDocker{}, Log: slog.New(slog.NewJSONHandler(logs, nil)), Stats: 20 * time.Millisecond}
	client := api.New(server.URL, api.Options{Attempts: 1})
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	mu.Lock()
	status = http.StatusNotFound // an older NetStudio first
	mu.Unlock()
	go func() {
		time.Sleep(50 * time.Millisecond)
		mu.Lock()
		status = http.StatusAccepted
		mu.Unlock()
	}()
	a.statsLoop(ctx, client, nil, func(err error) { t.Errorf("revoked: %v", err) })

	mu.Lock()
	defer mu.Unlock()
	if len(reports) < 3 {
		t.Fatalf("%d reports, want one per interval", len(reports))
	}
	got := reports[len(reports)-1].Containers
	if len(got) != 1 || got[0].Lab != "dc" || got[0].Node != "leaf1" || got[0].MemoryBytes != 42 {
		t.Errorf("report %+v", got)
	}
	if n := strings.Count(logs.String(), "does not take resource reports"); n != 1 {
		t.Errorf("the older server is logged %d times, want once", n)
	}
}

func TestStatsLoopWithoutStatsDocker(t *testing.T) {
	a := &Daemon{Docker: &docker.Fake{}, Log: slog.New(slog.NewJSONHandler(&logBuffer{}, nil))}
	done := make(chan struct{})
	go func() {
		a.statsLoop(context.Background(), nil, nil, nil)
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("the loop must end at once when Docker cannot give stats")
	}
}
