package facts

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"netstudio/daemon/internal/docker"
)

func TestParseUIDMap(t *testing.T) {
	cases := map[string]bool{
		"         0          0 4294967295\n": false,
		"0 0 4294967295":                     false,
		"         0     100000      65536\n": true,
		"0 1000 1\n":                         true,
	}
	for data, want := range cases {
		if got := parseUIDMap(data); got != want {
			t.Errorf("parseUIDMap(%q) = %v, want %v", data, got, want)
		}
	}
}

// virtProc returns a Proc on a fixture tree: uid_map as given, /dev/kvm present or not, and a
// DetectVirt that counts its calls.
func virtProc(t *testing.T, uidMap string, kvm bool, virt string, calls *int) *Proc {
	t.Helper()
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "self"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "self", "uid_map"), []byte(uidMap), 0o644); err != nil {
		t.Fatal(err)
	}
	kvmPath := filepath.Join(root, "kvm")
	if kvm {
		if err := os.WriteFile(kvmPath, nil, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return &Proc{
		Root: root, DiskPath: root, KVMPath: kvmPath,
		DetectVirt: func(context.Context) string { *calls++; return virt },
	}
}

func TestProcReadVirt(t *testing.T) {
	calls := 0
	p := virtProc(t, "0 100000 65536\n", false, "lxc", &calls)
	got := p.Read(context.Background())
	if got.Virtualization != "lxc" || got.UserNamespace == nil || !*got.UserNamespace ||
		got.KVM == nil || *got.KVM {
		t.Fatalf("facts %+v, want an unprivileged LXC without /dev/kvm", got)
	}
	p.Read(context.Background())
	if calls != 1 {
		t.Errorf("DetectVirt called %d times, want once (cached)", calls)
	}

	calls = 0
	vm := virtProc(t, "0 0 4294967295\n", true, "kvm", &calls).Read(context.Background())
	if vm.Virtualization != "kvm" || *vm.UserNamespace || !*vm.KVM {
		t.Fatalf("facts %+v, want a KVM VM with /dev/kvm", vm)
	}
}

func TestReadContainerFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "container")
	if got := readContainerFile(path); got != "" {
		t.Errorf("missing file gave %q", got)
	}
	if err := os.WriteFile(path, []byte("lxc\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := readContainerFile(path); got != "lxc" {
		t.Errorf("got %q, want lxc", got)
	}
}

func TestCollectorReportVirt(t *testing.T) {
	userns, kvm := true, false
	sys := &Fake{Facts: SystemFacts{
		CPUCount: 4, Virtualization: "lxc", UserNamespace: &userns, KVM: &kvm,
	}}
	c := &Collector{Docker: &docker.Fake{DockerVersion: "29.0.2"}, System: sys, DaemonVersion: "0.1.0"}
	data, _ := json.Marshal(c.Report(context.Background()))
	want := `{"daemon_version":"0.1.0","docker_version":"29.0.2","facts":{"cpu_count":4,` +
		`"docker_ok":true,"virtualization":"lxc","user_namespace":true,"kvm":false,"destroy_checks_lab_id":true}}`
	if string(data) != want {
		t.Errorf("report\n  %s\nwant\n  %s", data, want)
	}
}

func TestProcReadInotify(t *testing.T) {
	calls := 0
	p := virtProc(t, "0 0 4294967295\n", true, "kvm", &calls)
	if got := p.Read(context.Background()); got.InotifyInstances != nil || got.InotifyWatches != nil {
		t.Fatalf("no /proc/sys/fs/inotify: %v %v, want nil", got.InotifyInstances, got.InotifyWatches)
	}
	dir := filepath.Join(p.Root, "sys", "fs", "inotify")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	for name, value := range map[string]string{"max_user_instances": "128\n", "max_user_watches": "489593\n"} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(value), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	got := p.Read(context.Background())
	if got.InotifyInstances == nil || *got.InotifyInstances != 128 || got.InotifyWatches == nil || *got.InotifyWatches != 489593 {
		t.Fatalf("inotify %v %v, want 128 and 489593", got.InotifyInstances, got.InotifyWatches)
	}
	c := &Collector{Docker: &docker.Fake{DockerVersion: "29.0.2"}, System: &Fake{Facts: got}, DaemonVersion: "0.1.0"}
	data, _ := json.Marshal(c.Report(context.Background()))
	if !strings.Contains(string(data), `"inotify_max_user_instances":128,"inotify_max_user_watches":489593`) {
		t.Errorf("report %s", data)
	}
}
