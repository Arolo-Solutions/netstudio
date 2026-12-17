package docker

import (
	"context"
	"errors"
	"testing"
)

func TestContainerStatsCgroupV2(t *testing.T) {
	rec, s := newRecorder(t, map[string]answer{
		"GET /containers/abc/stats": {200, `{
			"cpu_stats": {"cpu_usage": {"total_usage": 5000}, "system_cpu_usage": 90000, "online_cpus": 4},
			"memory_stats": {"usage": 1000, "limit": 4096, "stats": {"inactive_file": 200}}}`},
	})
	got, err := s.ContainerStats(context.Background(), "abc")
	if err != nil {
		t.Fatal(err)
	}
	want := ContainerStats{CPUTotal: 5000, SystemCPU: 90000, OnlineCPUs: 4, MemoryUsed: 800, MemoryLimit: 4096}
	if got != want {
		t.Errorf("stats %+v, want %+v", got, want)
	}
	if q := rec.queries["GET /containers/abc/stats"]; q != "stream=false&one-shot=true" {
		t.Errorf("query %q: one reading, no stream", q)
	}
}

func TestContainerStatsCgroupV1AndCores(t *testing.T) {
	_, s := newRecorder(t, map[string]answer{
		"GET /containers/abc/stats": {200, `{
			"cpu_stats": {"cpu_usage": {"total_usage": 1, "percpu_usage": [1, 0]}, "system_cpu_usage": 2},
			"memory_stats": {"usage": 1000, "limit": 0, "stats": {"total_inactive_file": 100}}}`},
	})
	got, err := s.ContainerStats(context.Background(), "abc")
	if err != nil {
		t.Fatal(err)
	}
	if got.OnlineCPUs != 2 || got.MemoryUsed != 900 {
		t.Errorf("stats %+v: cores from percpu_usage, cache of cgroup v1 left out", got)
	}
}

func TestContainerStatsGone(t *testing.T) {
	_, s := newRecorder(t, map[string]answer{
		"GET /containers/abc/stats": {404, `{"message": "No such container: abc"}`},
	})
	if _, err := s.ContainerStats(context.Background(), "abc"); !errors.Is(err, ErrNotFound) {
		t.Errorf("error %v, want ErrNotFound", err)
	}
}
