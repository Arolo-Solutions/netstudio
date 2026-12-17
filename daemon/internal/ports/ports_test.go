package ports

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"netstudio/daemon/internal/docker"
)

const netHeader = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"

// fakeProc writes a /proc with the given /proc/net files and processes (pid -> comm and
// socket inodes).
func fakeProc(t *testing.T, net map[string]string, procs map[string]proc) string {
	t.Helper()
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "net"), 0o755); err != nil {
		t.Fatal(err)
	}
	for name, lines := range net {
		if err := os.WriteFile(filepath.Join(root, "net", name), []byte(netHeader+lines), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	for pid, p := range procs {
		fd := filepath.Join(root, pid, "fd")
		if err := os.MkdirAll(fd, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(root, pid, "comm"), []byte(p.comm+"\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		_ = os.Symlink("/dev/null", filepath.Join(fd, "0"))
		for i, inode := range p.inodes {
			if err := os.Symlink("socket:["+inode+"]", filepath.Join(fd, string(rune('3'+i)))); err != nil {
				t.Fatal(err)
			}
		}
	}
	return root
}

type proc struct {
	comm   string
	inodes []string
}

type fakeContainers struct {
	list []docker.Container
	err  error
}

func (f *fakeContainers) ContainerList(_ context.Context, labels map[string]string) ([]docker.Container, error) {
	if len(labels) > 0 {
		panic("the port listing needs every container")
	}
	return f.list, f.err
}

// Lines of /proc/net: 0.0.0.0:22 listening (sshd), 127.0.0.1:20001 listening (nc), an
// outgoing connection from local port 20002 (not a bound port), [::]:20022 listening and
// 0.0.0.0:20022 listening (docker-proxy of a container), UDP 0.0.0.0:20161 (docker-proxy) and
// 0.0.0.0:5353 (avahi), UDP [::]:20003 owned by no process found.
var hostNet = map[string]string{
	"tcp": "   0: 00000000:0016 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1001 1 0 100 0 0 10 0\n" +
		"   1: 0100007F:4E21 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1002 1 0 100 0 0 10 0\n" +
		"   2: 1600100A:4E22 1600100A:0016 01 00000000:00000000 00:00000000 00000000     0        0 1003 1 0 100 0 0 10 0\n" +
		"   3: 00000000:4E36 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1004 1 0 100 0 0 10 0\n",
	"tcp6": "   0: 00000000000000000000000000000000:4E36 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1005 1 0 100 0 0 10 0\n",
	"udp": "   0: 00000000:4EC1 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 1006 2 0 0\n" +
		"   1: 00000000:14E9 00000000:0000 07 00000000:00000000 00:00000000 00000000   104        0 1007 2 0 0\n",
	"udp6": "   0: 00000000000000000000000000000000:4E23 00000000000000000000000000000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 1008 2 0 0\n",
}

var hostProcs = map[string]proc{
	"1":    {"systemd", nil},
	"812":  {"sshd", []string{"1001"}},
	"905":  {"avahi-daemon", []string{"1007"}},
	"931":  {"docker-proxy", []string{"1004"}},
	"932":  {"docker-proxy", []string{"1005"}},
	"933":  {"docker-proxy", []string{"1006"}},
	"4242": {"nc", []string{"1002", "1003"}},
}

func TestBoundPortsOfProcessesAndContainers(t *testing.T) {
	l := &Lister{
		Proc: fakeProc(t, hostNet, hostProcs),
		Docker: &fakeContainers{list: []docker.Container{
			{Name: "clab-demo-n1", State: "running", Labels: map[string]string{"containerlab": "demo"},
				Ports: []docker.PublishedPort{{HostPort: 20022, Protocol: "tcp"}, {HostPort: 20161, Protocol: "udp"}}},
			{Name: "web", State: "running", Ports: []docker.PublishedPort{{HostPort: 8080, Protocol: "tcp"}}},
			{Name: "clab-demo-n2", State: "exited", Labels: map[string]string{"containerlab": "demo"}},
		}},
	}
	got, err := l.Bound(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	want := []Bound{
		{22, "tcp", "sshd (pid 812)", "", ""},
		{8080, "tcp", "container web", "web", ""},
		{20001, "tcp", "nc (pid 4242)", "", ""},
		{20022, "tcp", "container clab-demo-n1", "clab-demo-n1", "demo"},
		{5353, "udp", "avahi-daemon (pid 905)", "", ""},
		{20003, "udp", "unknown process", "", ""},
		{20161, "udp", "container clab-demo-n1", "clab-demo-n1", "demo"},
	}
	if len(got) != len(want) {
		t.Fatalf("bound %+v\nwant  %+v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Errorf("item %d: %+v, want %+v", i, got[i], want[i])
		}
	}
	if got[0].Key() != "22/tcp" {
		t.Errorf("key %q", got[0].Key())
	}
}

func TestBoundWithoutProcNet(t *testing.T) {
	got, err := (&Lister{Proc: t.TempDir()}).Bound(context.Background())
	if err != nil || len(got) != 0 {
		t.Fatalf("bound %+v %v: a host without /proc/net has no socket", got, err)
	}
}

func TestBoundWithoutDocker(t *testing.T) {
	l := &Lister{Proc: fakeProc(t, hostNet, hostProcs), Docker: &fakeContainers{err: errors.New("no socket")}}
	if _, err := l.Bound(context.Background()); err == nil {
		t.Fatal("no error when Docker does not answer: container ports would be missed")
	}
}

func TestBoundUnreadableNetFile(t *testing.T) {
	root := fakeProc(t, nil, nil)
	if err := os.Mkdir(filepath.Join(root, "net", "tcp"), 0o755); err != nil { // a folder: read fails
		t.Fatal(err)
	}
	if _, err := (&Lister{Proc: root}).Bound(context.Background()); err == nil {
		t.Fatal("no error on an unreadable /proc/net/tcp")
	}
}
