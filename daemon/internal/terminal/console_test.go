package terminal

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"netstudio/daemon/internal/docker"
)

// fakeQEMU is the telnet server of a vrnetlab console: it offers its options, prints a login
// prompt and records what the client sends.
type fakeQEMU struct {
	listener net.Listener
	mu       sync.Mutex
	got      bytes.Buffer
	conns    int
}

func newFakeQEMU(t *testing.T) *fakeQEMU {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	q := &fakeQEMU{listener: listener}
	t.Cleanup(func() { _ = listener.Close() })
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			q.mu.Lock()
			q.conns++
			q.mu.Unlock()
			go q.serve(conn)
		}
	}()
	return q
}

func (q *fakeQEMU) serve(conn net.Conn) {
	defer conn.Close()
	// QEMU: WILL ECHO, WILL SGA, WILL BINARY, DO BINARY, then the console.
	_, _ = conn.Write([]byte{telnetIAC, telnetWILL, optEcho, telnetIAC, telnetWILL, optSGA, telnetIAC, telnetWILL, 0, telnetIAC, telnetDO, 0})
	_, _ = conn.Write([]byte("\r\nr5-nx login: "))
	buffer := make([]byte, 256)
	for {
		n, err := conn.Read(buffer)
		if n > 0 {
			q.mu.Lock()
			q.got.Write(buffer[:n])
			q.mu.Unlock()
		}
		if err != nil {
			return
		}
	}
}

func (q *fakeQEMU) port() int { return q.listener.Addr().(*net.TCPAddr).Port }

func (q *fakeQEMU) received() []byte {
	q.mu.Lock()
	defer q.mu.Unlock()
	return append([]byte(nil), q.got.Bytes()...)
}

func (q *fakeQEMU) connections() int {
	q.mu.Lock()
	defer q.mu.Unlock()
	return q.conns
}

// fakeConsoleDocker is Docker for the console: one container, its output written by the test.
type fakeConsoleDocker struct {
	mu      sync.Mutex
	run     docker.ContainerRun
	logs    *io.PipeReader
	writer  *io.PipeWriter
	since   time.Time
	follows int
}

func newFakeConsoleDocker(started time.Time) *fakeConsoleDocker {
	reader, writer := io.Pipe()
	return &fakeConsoleDocker{
		run:  docker.ContainerRun{Running: true, Pid: 4242, Address: "127.0.0.1", StartedAt: started, Tty: true},
		logs: reader, writer: writer,
	}
}

func (f *fakeConsoleDocker) ContainerRunState(context.Context, string) (docker.ContainerRun, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.run, nil
}

func (f *fakeConsoleDocker) FollowLogs(ctx context.Context, _ string, since time.Time, _ bool) (io.ReadCloser, error) {
	f.mu.Lock()
	f.since = since
	f.follows++
	f.mu.Unlock()
	context.AfterFunc(ctx, func() { _ = f.logs.CloseWithError(ctx.Err()) })
	return f.logs, nil
}

// procTable writes the tcp6 table of pid 4242 under root: established connections to the
// console port when held.
func procTable(t *testing.T, root string, port int, held bool) {
	t.Helper()
	dir := filepath.Join(root, "4242", "net")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	lines := "  sl  local_address                         remote_address                        st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n" +
		fmt.Sprintf("   0: 00000000000000000000000000000000:%04X 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1 1 0 100 0 0 10 0\n", port)
	if held {
		lines += fmt.Sprintf("   1: 0000000000000000FFFF00000100007F:%04X 0000000000000000FFFF00000100007F:9FC2 01 00000000:00000000 00:00000000 00000000     0        0 2 1 0 20 4 30 10 -1\n", port)
	}
	tmp := filepath.Join(dir, "tcp6.tmp")
	if err := os.WriteFile(tmp, []byte(lines), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(tmp, filepath.Join(dir, "tcp6")); err != nil {
		t.Fatal(err)
	}
}

func consolePayload(id int64) json.RawMessage {
	data, _ := json.Marshal(Spec{SessionID: id, Method: MethodConsole, Node: "r5-nx", Kind: "cisco_n9kv",
		Container: "clab-mv-r5-nx", ContainerID: "c-r5", Cols: 100, Rows: 30, ConnectSeconds: 5})
	return data
}

func TestConsoleShowsTheBootThenConnects(t *testing.T) {
	qemu := newFakeQEMU(t)
	root := t.TempDir()
	procTable(t, root, qemu.port(), true)
	started := time.Now().Add(-3 * time.Minute)
	dockerFake := newFakeConsoleDocker(started)
	relay := newFakeRelay()
	m := newManager(relay)
	m.Console = Console{Docker: dockerFake, ProcRoot: root, Port: qemu.port(), Poll: 10 * time.Millisecond}
	out := &logOutput{}
	done := start(context.Background(), m, consolePayload(21), out)

	waitFor(t, "the read-only note", func() bool { return strings.Contains(relay.out(21), "The serial console of r5-nx is in use") })
	_, _ = dockerFake.writer.Write([]byte("Sysconf checksum failed. Using default values\nINIT: version 2.88 booting\r\n"))
	waitFor(t, "the boot output, line feeds as CR LF", func() bool {
		return strings.Contains(relay.out(21), "default values\r\nINIT: version 2.88 booting\r\n")
	})
	dockerFake.mu.Lock()
	since := dockerFake.since
	dockerFake.mu.Unlock()
	if !since.Equal(started) {
		t.Errorf("logs since %s, want the container start %s", since, started)
	}
	relay.type_(21, "show version\r")
	waitFor(t, "the input refused while read-only", func() bool { return strings.Contains(relay.out(21), "what you type is dropped") })
	if qemu.connections() != 0 {
		t.Fatal("connected while the launch script holds the console")
	}

	procTable(t, root, qemu.port(), false)
	waitFor(t, "connected once free", func() bool { return strings.Contains(relay.out(21), "r5-nx login: ") })
	if !strings.Contains(relay.out(21), "is free: connected") {
		t.Errorf("no note of the connection: %q", relay.out(21))
	}
	if strings.ContainsRune(relay.out(21), rune(telnetIAC)) {
		t.Errorf("telnet commands reach the browser: %q", relay.out(21))
	}
	relay.type_(21, "admin\r")
	waitFor(t, "the input on the console", func() bool { return bytes.Contains(qemu.received(), []byte("admin\r")) })
	// The answers to the options: DO ECHO, DO SGA, DONT BINARY, WONT BINARY.
	want := []byte{telnetIAC, telnetDO, optEcho, telnetIAC, telnetDO, optSGA, telnetIAC, telnetDONT, 0, telnetIAC, telnetWONT, 0}
	if !bytes.HasPrefix(qemu.received(), want) {
		t.Errorf("negotiation %v, want %v", qemu.received(), want)
	}
	relay.type_(21, "\xff")
	waitFor(t, "the escape doubled", func() bool { return bytes.Contains(qemu.received(), []byte{telnetIAC, telnetIAC}) })

	relay.close(21, ReasonClosed)
	got := <-done
	if got.err != nil || got.result.(Result).Reason != ReasonClosed {
		t.Fatalf("%+v", got)
	}
	if !strings.Contains(out.text(), "Opening the console of r5-nx: serial console of container clab-mv-r5-nx") {
		t.Errorf("log %q", out.text())
	}
}

func TestConsoleConnectsAtOnceToAFreeConsole(t *testing.T) {
	qemu := newFakeQEMU(t)
	root := t.TempDir()
	procTable(t, root, qemu.port(), false)
	dockerFake := newFakeConsoleDocker(time.Now().Add(-time.Hour))
	relay := newFakeRelay()
	m := newManager(relay)
	m.Console = Console{Docker: dockerFake, ProcRoot: root, Port: qemu.port(), Poll: 10 * time.Millisecond}
	done := start(context.Background(), m, consolePayload(22), &logOutput{})
	waitFor(t, "the prompt", func() bool { return strings.Contains(relay.out(22), "r5-nx login: ") })
	if strings.Contains(relay.out(22), "[NetStudio]") || dockerFake.follows != 0 {
		t.Errorf("a free console shows notes or logs: %q", relay.out(22))
	}
	relay.close(22, ReasonClosed)
	<-done
}

func TestConsoleWaitsForTheScriptAfterAStart(t *testing.T) {
	qemu := newFakeQEMU(t)
	root := t.TempDir()
	procTable(t, root, qemu.port(), false)
	// Just started, nobody holds the console yet: the script is about to take it.
	dockerFake := newFakeConsoleDocker(time.Now())
	relay := newFakeRelay()
	m := newManager(relay)
	m.Console = Console{Docker: dockerFake, ProcRoot: root, Port: qemu.port(), Poll: 10 * time.Millisecond, ScriptGrace: 300 * time.Millisecond}
	done := start(context.Background(), m, consolePayload(23), &logOutput{})
	waitFor(t, "the note of the boot", func() bool { return strings.Contains(relay.out(23), "r5-nx is booting") })
	procTable(t, root, qemu.port(), true)
	time.Sleep(400 * time.Millisecond)
	if qemu.connections() != 0 {
		t.Fatal("connected while the script holds the console")
	}
	procTable(t, root, qemu.port(), false)
	waitFor(t, "the prompt", func() bool { return strings.Contains(relay.out(23), "r5-nx login: ") })
	relay.close(23, ReasonClosed)
	<-done
}

func TestConsoleEndsWhenTheContainerStops(t *testing.T) {
	root := t.TempDir()
	procTable(t, root, 5000, true)
	dockerFake := newFakeConsoleDocker(time.Now().Add(-time.Minute))
	relay := newFakeRelay()
	m := newManager(relay)
	m.Console = Console{Docker: dockerFake, ProcRoot: root, Poll: 10 * time.Millisecond}
	done := start(context.Background(), m, consolePayload(24), &logOutput{})
	waitFor(t, "the read-only note", func() bool { return strings.Contains(relay.out(24), "read-only") })
	dockerFake.mu.Lock()
	dockerFake.run.Running = false
	dockerFake.mu.Unlock()
	_ = dockerFake.writer.Close()
	got := <-done
	if got.err != nil || got.result.(Result).Reason != ReasonNodeClosed || !strings.Contains(relay.out(24), "r5-nx stopped.") {
		t.Fatalf("%+v %q", got, relay.out(24))
	}
}

func TestConsoleWaitsWhileDockerSaysStarting(t *testing.T) {
	qemu := newFakeQEMU(t)
	root := t.TempDir()
	procTable(t, root, qemu.port(), false)
	dockerFake := newFakeConsoleDocker(time.Now().Add(-time.Hour))
	dockerFake.run.Health = "starting"
	relay := newFakeRelay()
	m := newManager(relay)
	m.Console = Console{Docker: dockerFake, ProcRoot: root, Port: qemu.port(), Poll: 10 * time.Millisecond}
	done := start(context.Background(), m, consolePayload(27), &logOutput{})
	waitFor(t, "the note of the boot", func() bool { return strings.Contains(relay.out(27), "r5-nx is booting") })
	time.Sleep(100 * time.Millisecond)
	if qemu.connections() != 0 {
		t.Fatal("connected while Docker says the node is starting")
	}
	dockerFake.mu.Lock()
	dockerFake.run.Health = "healthy"
	dockerFake.mu.Unlock()
	waitFor(t, "the prompt", func() bool { return strings.Contains(relay.out(27), "r5-nx login: ") })
	relay.close(27, ReasonClosed)
	<-done
}

func TestConsoleEndsWhenTheContainerRestarts(t *testing.T) {
	root := t.TempDir()
	procTable(t, root, 5000, true)
	dockerFake := newFakeConsoleDocker(time.Now().Add(-time.Hour))
	relay := newFakeRelay()
	m := newManager(relay)
	m.Console = Console{Docker: dockerFake, ProcRoot: root, Poll: 10 * time.Millisecond}
	done := start(context.Background(), m, consolePayload(28), &logOutput{})
	waitFor(t, "the read-only note", func() bool { return strings.Contains(relay.out(28), "read-only") })
	// docker restart keeps the container: same address, another process and start.
	dockerFake.mu.Lock()
	dockerFake.run.Pid, dockerFake.run.StartedAt = 5151, time.Now()
	dockerFake.mu.Unlock()
	got := <-done
	if got.err != nil || !strings.Contains(relay.out(28), "r5-nx restarted: open its console again") {
		t.Fatalf("%+v %q", got, relay.out(28))
	}
}

func TestConsoleDoesNotConnectWhenItCannotTell(t *testing.T) {
	qemu := newFakeQEMU(t)
	dockerFake := newFakeConsoleDocker(time.Now().Add(-time.Hour))
	relay := newFakeRelay()
	m := newManager(relay)
	// No /proc table for the process: who holds the console cannot be read.
	m.Console = Console{Docker: dockerFake, ProcRoot: t.TempDir(), Port: qemu.port(), Poll: 10 * time.Millisecond}
	done := start(context.Background(), m, consolePayload(29), &logOutput{})
	got := <-done
	if got.err != nil || !strings.Contains(relay.out(29), "Cannot tell whether the serial console of r5-nx is in use") || qemu.connections() != 0 {
		t.Fatalf("%+v %q", got, relay.out(29))
	}
}

func TestConsoleOpenErrors(t *testing.T) {
	dockerFake := newFakeConsoleDocker(time.Now())
	dockerFake.run.Running = false
	m := newManager(newFakeRelay())
	m.Console = Console{Docker: dockerFake}
	if _, err := m.Run(context.Background(), consolePayload(25), &logOutput{}); err == nil || !strings.Contains(err.Error(), "is not running") {
		t.Errorf("stopped container: %v", err)
	}
	dockerFake.run.Running, dockerFake.run.Address = true, ""
	if _, err := m.Run(context.Background(), consolePayload(26), &logOutput{}); err == nil || !strings.Contains(err.Error(), "no address") {
		t.Errorf("no address: %v", err)
	}
}

func TestCountEstablished(t *testing.T) {
	table := "  sl  local_address rem_address   st\n" +
		"   0: 00000000:1388 00000000:0000 0A\n" + // listening
		"   1: 0100007F:1388 0100007F:9FC2 01\n" + // the launch script, accepted
		"   2: 0100007F:9FC2 0100007F:1388 01\n" + // its own end (local port 40898)
		"   3: 0100007F:0FA0 0100007F:9FC3 01\n" // the monitor, port 4000
	if got := countEstablished(strings.NewReader(table), 5000); got != 1 {
		t.Errorf("%d holders, want 1", got)
	}
}

func TestTelnetFeed(t *testing.T) {
	var answers bytes.Buffer
	tn := &telnet{w: &answers}
	in := []byte{'a', telnetIAC, telnetWILL, optEcho, 'b', telnetIAC, telnetIAC, telnetIAC, telnetSB, 24, 1, telnetIAC, telnetSE, 'c', telnetIAC, telnetDO, 31}
	// Split anywhere, the data is the same.
	var out []byte
	for _, b := range in {
		out = append(out, tn.feed([]byte{b})...)
	}
	if string(out) != "ab\xffc" {
		t.Errorf("data %q", out)
	}
	if want := []byte{telnetIAC, telnetDO, optEcho, telnetIAC, telnetWONT, 31}; !bytes.Equal(answers.Bytes(), want) {
		t.Errorf("answers %v, want %v", answers.Bytes(), want)
	}
	if got := escapeIAC([]byte{1, telnetIAC, 2}); !bytes.Equal(got, []byte{1, telnetIAC, telnetIAC, 2}) {
		t.Errorf("escape %v", got)
	}
}

func TestCopyLines(t *testing.T) {
	var out bytes.Buffer
	copyLines(&out, iotest("one\ntwo\r\n", "\nthree"))
	if out.String() != "one\r\ntwo\r\n\r\nthree" {
		t.Errorf("%q", out.String())
	}
}

// iotest returns a reader that gives each part in its own read.
func iotest(parts ...string) io.Reader {
	readers := make([]io.Reader, len(parts))
	for i, part := range parts {
		readers[i] = strings.NewReader(part)
	}
	return io.MultiReader(readers...)
}

func TestCLIConsole(t *testing.T) {
	dockerFake := &fakeExec{}
	relay := newFakeRelay()
	m := newManager(relay)
	m.Exec = Exec{Docker: dockerFake}
	data, _ := json.Marshal(Spec{SessionID: 31, Method: MethodCLI, Node: "r2", Container: "clab-mv-r2", Command: []string{"Cli"}})
	out := &logOutput{}
	done := start(context.Background(), m, data, out)
	waitFor(t, "the CLI", func() bool { return strings.Contains(relay.out(31), "/ # ") })
	relay.close(31, ReasonClosed)
	<-done
	if strings.Join(dockerFake.cmd, " ") != "Cli" || !strings.Contains(out.text(), "Opening the console of r2: Cli in container clab-mv-r2") {
		t.Errorf("command %v, log %q", dockerFake.cmd, out.text())
	}
}

func TestParseConsoleSpecs(t *testing.T) {
	for _, payload := range []string{
		`{"session_id": 1, "method": "console"}`,
		`{"session_id": 1, "method": "cli", "container": "c"}`,
		`{"session_id": 1, "method": "cli", "container": "c", "command": [""]}`,
		`{"session_id": 1, "method": "exec", "container": "c", "command": ["sh"]}`,
	} {
		if _, err := ParseSpec(json.RawMessage(payload)); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: %v", payload, err)
		}
	}
	for _, payload := range []string{
		`{"session_id": 1, "method": "console", "container": "c"}`,
		`{"session_id": 1, "method": "cli", "container_id": "c", "command": ["sr_cli"]}`,
	} {
		if _, err := ParseSpec(json.RawMessage(payload)); err != nil {
			t.Errorf("%s: %v", payload, err)
		}
	}
}
