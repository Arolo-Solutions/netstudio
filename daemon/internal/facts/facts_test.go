package facts

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"netstudio/daemon/internal/docker"
)

func TestParseMeminfo(t *testing.T) {
	data, _ := os.ReadFile("testdata/proc/meminfo")
	total, free := parseMeminfo(string(data))
	if total == nil || *total != 4194304*1024 || free == nil || *free != 2097152*1024 {
		t.Fatalf("total %v free %v", total, free)
	}
	_, free = parseMeminfo("MemTotal: 10 kB\nMemFree: 4 kB\n")
	if free == nil || *free != 4096 {
		t.Errorf("free without MemAvailable %v, want MemFree", free)
	}
}

func TestParseStat(t *testing.T) {
	data, _ := os.ReadFile("testdata/proc/stat")
	s, err := parseStat(string(data))
	if err != nil || s.total != 1000 || s.idle != 800 {
		t.Fatalf("sample %+v, %v", s, err)
	}
	if _, err := parseStat("intr 1\n"); err == nil {
		t.Error("no error without a cpu line")
	}
}

func TestPercentSince(t *testing.T) {
	got := cpuSample{total: 2000, idle: 1550}.percentSince(cpuSample{total: 1000, idle: 800})
	if got == nil || *got != 25 {
		t.Fatalf("percent %v, want 25", got)
	}
	if (cpuSample{total: 5}).percentSince(cpuSample{total: 5}) != nil {
		t.Error("a percent with no time passed")
	}
}

func TestProcRead(t *testing.T) {
	root := t.TempDir()
	if err := os.CopyFS(root, os.DirFS("testdata/proc")); err != nil {
		t.Fatal(err)
	}
	p := &Proc{Root: root, DiskPath: root}
	first := p.Read(context.Background())
	if first.Kernel != "6.8.12-4-pve" || first.CPUCount <= 0 || *first.MemoryTotalBytes != 4194304*1024 {
		t.Fatalf("facts %+v", first)
	}
	if first.CPUPercent != nil {
		t.Errorf("cpu percent %v from a /proc/stat that did not move", *first.CPUPercent)
	}
	// The next read covers the time since the previous one.
	stat := "cpu  400 0 100 1200 300 0 0 0 0 0\n"
	if err := os.WriteFile(filepath.Join(root, "stat"), []byte(stat), 0o644); err != nil {
		t.Fatal(err)
	}
	second := p.Read(context.Background())
	if second.CPUPercent == nil || *second.CPUPercent != 30 {
		t.Fatalf("cpu percent %v, want 30", second.CPUPercent)
	}
}

func TestProcReadWithoutProc(t *testing.T) {
	p := &Proc{Root: filepath.Join(t.TempDir(), "none"), DiskPath: "/nonexistent"}
	got := p.Read(context.Background())
	if got.Kernel != "" || got.MemoryTotalBytes != nil || got.CPUPercent != nil || got.DiskTotalBytes != nil {
		t.Fatalf("facts %+v, want only the CPU count", got)
	}
}

func TestCollectorReport(t *testing.T) {
	sys := &Fake{Facts: SystemFacts{CPUCount: 4, Kernel: "6.8"}}
	c := &Collector{
		Docker: &docker.Fake{DockerVersion: "29.0.2"}, System: sys,
		DaemonVersion: "0.1.0", ClabVersion: "0.81.1",
	}
	data, _ := json.Marshal(c.Report(context.Background()))
	want := `{"daemon_version":"0.1.0","docker_version":"29.0.2","clab_version":"0.81.1",` +
		`"facts":{"cpu_count":4,"kernel":"6.8","docker_ok":true,"destroy_checks_lab_id":true}}`
	if string(data) != want {
		t.Errorf("report\n  %s\nwant\n  %s", data, want)
	}

	c.Docker = &docker.Fake{Err: errors.New("Docker does not answer on /var/run/docker.sock")}
	data, _ = json.Marshal(c.Report(context.Background()))
	want = `{"daemon_version":"0.1.0","clab_version":"0.81.1","facts":{"cpu_count":4,"kernel":"6.8",` +
		`"docker_ok":false,"docker_error":"Docker does not answer on /var/run/docker.sock","destroy_checks_lab_id":true}}`
	if string(data) != want {
		t.Errorf("report\n  %s\nwant\n  %s", data, want)
	}
}
