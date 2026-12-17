package stats

import (
	"context"
	"errors"
	"testing"

	"netstudio/daemon/internal/docker"
)

// fakeSource lists containers and answers their stats from a map; a missing id is gone.
type fakeSource struct {
	containers []docker.Container
	readings   map[string]docker.ContainerStats
	listErr    error
	labels     map[string]string
}

func (f *fakeSource) ContainerList(_ context.Context, labels map[string]string) ([]docker.Container, error) {
	f.labels = labels
	return f.containers, f.listErr
}

func (f *fakeSource) ContainerStats(_ context.Context, id string) (docker.ContainerStats, error) {
	r, ok := f.readings[id]
	if !ok {
		return docker.ContainerStats{}, &docker.StatusError{Call: "container stats", Status: 404}
	}
	return r, nil
}

func lab(id, lab, node, state string) docker.Container {
	return docker.Container{
		ID: id, Name: "clab-" + lab + "-" + node, State: state,
		Labels: map[string]string{"containerlab": lab, "clab-node-name": node},
	}
}

func TestCollectCPUFromTwoReadings(t *testing.T) {
	src := &fakeSource{
		containers: []docker.Container{lab("b", "dc", "spine", "running"), lab("a", "dc", "leaf", "running"),
			lab("c", "dc", "off", "exited"), lab("d", "dc", "gone", "running")},
		readings: map[string]docker.ContainerStats{
			"a": {CPUTotal: 1000, SystemCPU: 10000, OnlineCPUs: 4, MemoryUsed: 500, MemoryLimit: 2000},
			"b": {CPUTotal: 0, SystemCPU: 10000, OnlineCPUs: 4, MemoryUsed: 700},
		},
	}
	c := &Collector{Docker: src}
	first, err := c.Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if v, ok := src.labels["containerlab"]; !ok || v != "" {
		t.Errorf("labels %v: only the containerlab containers", src.labels)
	}
	if len(first.Containers) != 2 || first.Containers[0].Node != "leaf" || first.Containers[1].Node != "spine" {
		t.Fatalf("first report %+v: the running containers that answer, by node", first.Containers)
	}
	leaf := first.Containers[0]
	if leaf.CPUPercent != nil || leaf.MemoryBytes != 500 || leaf.MemoryLimitBytes != 2000 || leaf.Lab != "dc" ||
		leaf.Name != "clab-dc-leaf" || leaf.ID != "a" {
		t.Errorf("leaf %+v: no CPU without a previous reading", leaf)
	}

	src.readings["a"] = docker.ContainerStats{CPUTotal: 1500, SystemCPU: 20000, OnlineCPUs: 4, MemoryUsed: 600}
	src.readings["b"] = docker.ContainerStats{CPUTotal: 0, SystemCPU: 10000, OnlineCPUs: 4, MemoryUsed: 700}
	second, err := c.Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	leaf, spine := second.Containers[0], second.Containers[1]
	// 500 ns of 10000 ns of the host, 4 cores: 20 % of one core.
	if leaf.CPUPercent == nil || *leaf.CPUPercent != 20 {
		t.Errorf("leaf CPU %v, want 20", leaf.CPUPercent)
	}
	if spine.CPUPercent != nil {
		t.Errorf("spine CPU %v: the host counter did not move", *spine.CPUPercent)
	}
}

func TestCollectRestartedContainer(t *testing.T) {
	src := &fakeSource{
		containers: []docker.Container{lab("a", "dc", "leaf", "running")},
		readings:   map[string]docker.ContainerStats{"a": {CPUTotal: 9000, SystemCPU: 10000, OnlineCPUs: 1}},
	}
	c := &Collector{Docker: src}
	_, _ = c.Collect(context.Background())
	src.readings["a"] = docker.ContainerStats{CPUTotal: 10, SystemCPU: 20000, OnlineCPUs: 1}
	report, _ := c.Collect(context.Background())
	if report.Containers[0].CPUPercent != nil {
		t.Errorf("CPU %v after the counter went back", *report.Containers[0].CPUPercent)
	}
}

func TestCollectListError(t *testing.T) {
	c := &Collector{Docker: &fakeSource{listErr: errors.New("Docker does not answer")}}
	if _, err := c.Collect(context.Background()); err == nil {
		t.Fatal("no error when the containers cannot be listed")
	}
}

func TestCollectEmptyIsAList(t *testing.T) {
	report, err := (&Collector{Docker: &fakeSource{}}).Collect(context.Background())
	if err != nil || report.Containers == nil {
		t.Fatalf("report %+v, %v: an empty list, not null", report, err)
	}
}
