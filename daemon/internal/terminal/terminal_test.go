package terminal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"strings"
	"sync"
	"testing"
	"time"

	ssh_client "github.com/Arolo-Solutions/ssh-client"

	"netstudio/daemon/internal/api"
)

// fakeRelay is NetStudio for the manager: the test queues input, sizes and closes; the
// output is kept per session.
type fakeRelay struct {
	mu       sync.Mutex
	input    map[int64][]api.TerminalChunk
	size     map[int64][2]int
	closing  map[int64]string
	output   map[int64]*strings.Builder
	lastSeq  map[int64]int64
	states   []api.TerminalOutput
	polls    int
	unlisted []int64
}

func newFakeRelay() *fakeRelay {
	return &fakeRelay{
		input: map[int64][]api.TerminalChunk{}, size: map[int64][2]int{}, closing: map[int64]string{},
		output: map[int64]*strings.Builder{}, lastSeq: map[int64]int64{},
	}
}

func (f *fakeRelay) type_(id int64, text string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	seq := int64(len(f.input[id]) + 1)
	f.input[id] = append(f.input[id], api.TerminalChunk{Seq: seq, Data: []byte(text)})
}

func (f *fakeRelay) resize(id int64, cols, rows int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.size[id] = [2]int{cols, rows}
}

func (f *fakeRelay) close(id int64, reason string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.closing[id] = reason
}

func (f *fakeRelay) out(id int64) string {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.output[id] == nil {
		return ""
	}
	return f.output[id].String()
}

func (f *fakeRelay) TerminalPoll(ctx context.Context, req api.TerminalPollRequest) (api.TerminalPollResponse, error) {
	deadline := time.Now().Add(50 * time.Millisecond)
	for {
		f.mu.Lock()
		f.polls++
		var resp api.TerminalPollResponse
		resp.Unlisted = f.unlisted
		for _, item := range req.Sessions {
			news := api.TerminalNews{ID: item.ID}
			for _, chunk := range f.input[item.ID] {
				if chunk.Seq > item.InputSeq {
					news.Input = append(news.Input, chunk)
				}
			}
			if size, ok := f.size[item.ID]; ok && (size[0] != item.Cols || size[1] != item.Rows) {
				news.Cols, news.Rows = size[0], size[1]
			}
			if reason, ok := f.closing[item.ID]; ok {
				news.Close, news.Reason = true, reason
			}
			if len(news.Input) > 0 || news.Cols > 0 || news.Close {
				resp.Sessions = append(resp.Sessions, news)
			}
		}
		f.mu.Unlock()
		if len(resp.Sessions) > 0 || time.Now().After(deadline) {
			return resp, nil
		}
		select {
		case <-ctx.Done():
			return api.TerminalPollResponse{}, ctx.Err()
		case <-time.After(5 * time.Millisecond):
		}
	}
}

func (f *fakeRelay) TerminalOutput(_ context.Context, req api.TerminalOutputRequest) (api.TerminalOutputResponse, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	var resp api.TerminalOutputResponse
	for _, item := range req.Sessions {
		if item.State != "" {
			f.states = append(f.states, item)
		}
		if item.Seq > f.lastSeq[item.ID] {
			if f.output[item.ID] == nil {
				f.output[item.ID] = &strings.Builder{}
			}
			f.output[item.ID].Write(item.Data)
			f.lastSeq[item.ID] = item.Seq
		}
		reason, closing := f.closing[item.ID]
		resp.Sessions = append(resp.Sessions, api.TerminalAck{ID: item.ID, Seq: f.lastSeq[item.ID], Close: closing, Reason: reason})
	}
	return resp, nil
}

// logOutput is the job log.
type logOutput struct {
	mu    sync.Mutex
	lines []string
}

func (o *logOutput) Log(format string, args ...any) {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.lines = append(o.lines, fmt.Sprintf(format, args...))
}

func (o *logOutput) text() string {
	o.mu.Lock()
	defer o.mu.Unlock()
	return strings.Join(o.lines, "\n")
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

func newManager(relay *fakeRelay) *Manager {
	return &Manager{Relay: relay, SSH: SSH{}, PollWait: 1, FlushDelay: time.Millisecond, RetryDelay: 10 * time.Millisecond}
}

func sshPayload(t *testing.T, node *fakeNode, id int64, kind, password, known string) json.RawMessage {
	t.Helper()
	host, port := node.address()
	data, err := json.Marshal(Spec{
		SessionID: id, Method: MethodSSH, Lab: "dc", Node: "r1", Kind: kind, Container: "clab-dc-r1",
		Address: host, Port: port, Username: node.user, Password: password, KnownHostKey: known,
		Cols: 100, Rows: 30, ConnectSeconds: 5,
	})
	if err != nil {
		t.Fatal(err)
	}
	return data
}

type runResult struct {
	result any
	err    error
}

func start(ctx context.Context, m *Manager, payload json.RawMessage, out Output) chan runResult {
	done := make(chan runResult, 1)
	go func() {
		result, err := m.Run(ctx, payload, out)
		done <- runResult{result, err}
	}()
	return done
}

func TestSSHSessionSignsInRelaysAndCloses(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	node := newFakeNode(t, "admin", "NokiaSrl1!", "admin@r1", "#")
	node.escape = true
	relay := newFakeRelay()
	m := newManager(relay)
	out := &logOutput{}
	// Typed before the shell opens: written once it does.
	relay.type_(7, "show early\r")
	done := start(ctx, m, sshPayload(t, node, 7, "nokia_srlinux", "NokiaSrl1!", ""), out)

	waitFor(t, "the early command answered", func() bool { return strings.Contains(relay.out(7), "out:early") })
	relay.type_(7, "show version\r")
	waitFor(t, "the answer", func() bool { return strings.Contains(relay.out(7), "out:version") })
	relay.resize(7, 132, 40)
	waitFor(t, "the resize", func() bool { return node.lastResize() == [2]int{132, 40} })
	relay.close(7, ReasonClosed)

	got := <-done
	if got.err != nil {
		t.Fatalf("Run failed: %v", got.err)
	}
	result := got.result.(Result)
	if result.Reason != ReasonClosed {
		t.Errorf("reason %q", result.Reason)
	}
	if result.HostKey != node.fingerprint || result.HostKeyChanged {
		t.Errorf("host key %q changed %v, want %q", result.HostKey, result.HostKeyChanged, node.fingerprint)
	}
	if result.Prompt != "A:admin@r1#" {
		t.Errorf("prompt %q", result.Prompt)
	}
	if result.BytesIn == 0 || result.BytesOut == 0 {
		t.Errorf("counts %d %d", result.BytesIn, result.BytesOut)
	}
	if size := node.ptySize(); size != [2]int{100, 30} {
		t.Errorf("pty %v", size)
	}
	if !strings.Contains(relay.out(7), "Welcome to the lab") {
		t.Errorf("banner not relayed: %q", relay.out(7))
	}
	relay.mu.Lock()
	states := relay.states
	relay.mu.Unlock()
	if len(states) != 1 || states[0].State != "open" || states[0].HostKey != node.fingerprint {
		t.Errorf("states %+v", states)
	}
	log := out.text()
	if strings.Contains(log, "NokiaSrl1!") {
		t.Errorf("the password is in the job log: %s", log)
	}
	if !strings.Contains(log, "Signed in, prompt") || !strings.Contains(log, "ended after") {
		t.Errorf("log %s", log)
	}
}

func TestSSHSessionEnableAndHostKeyChange(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	node := newFakeNode(t, "admin", "admin", "c8k", ">")
	relay := newFakeRelay()
	m := newManager(relay)
	out := &logOutput{}
	done := start(ctx, m, sshPayload(t, node, 8, "cisco_c8000v", "admin", "SHA256:previous"), out)

	waitFor(t, "the privileged prompt", func() bool { return strings.Contains(relay.out(8), "c8k#") })
	if typed := node.typedText(); !strings.HasPrefix(typed, "enable\radmin\r") {
		t.Errorf("typed %q", typed)
	}
	relay.type_(8, "exit\r")
	got := <-done
	if got.err != nil {
		t.Fatal(got.err)
	}
	result := got.result.(Result)
	if result.Reason != ReasonNodeClosed || !result.HostKeyChanged || result.Prompt != "c8k#" {
		t.Errorf("result %+v", result)
	}
	if !strings.Contains(out.text(), "host key changed") {
		t.Errorf("log %s", out.text())
	}
	if strings.Contains(relay.out(8), "admin\r") {
		t.Errorf("the enable password was echoed: %q", relay.out(8))
	}
}

func TestSSHSessionGenericPromptSendsNothing(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	node := newFakeNode(t, "admin", "admin", "FGT", " #")
	relay := newFakeRelay()
	m := newManager(relay)
	done := start(ctx, m, sshPayload(t, node, 9, "fortinet_fortigate", "admin", ""), &logOutput{})
	waitFor(t, "the prompt", func() bool { return strings.Contains(relay.out(9), "FGT #") })
	relay.close(9, "idle for 15 minutes")
	got := <-done
	if got.err != nil {
		t.Fatal(got.err)
	}
	if result := got.result.(Result); result.Reason != "idle for 15 minutes" || result.Prompt != "FGT #" {
		t.Errorf("result %+v", result)
	}
	if typed := node.typedText(); typed != "" {
		t.Errorf("the daemon typed %q", typed)
	}
}

func TestSSHOpenErrors(t *testing.T) {
	node := newFakeNode(t, "admin", "admin", "r1", "#")
	host, port := node.address()
	spec := Spec{SessionID: 1, Method: MethodSSH, Node: "r1", Address: host, Port: port, Username: "admin",
		Password: "wrong", Cols: 80, Rows: 24, ConnectSeconds: 5}
	_, err := SSH{}.Open(context.Background(), spec)
	if !errors.Is(err, ssh_client.ErrAuthentication) || strings.Contains(err.Error(), "wrong") {
		t.Errorf("wrong password: %v", err)
	}

	closed, _ := net.Listen("tcp", "127.0.0.1:0")
	refusedPort := closed.Addr().(*net.TCPAddr).Port
	_ = closed.Close()
	spec.Port, spec.Password = refusedPort, "admin"
	if _, err := (SSH{}).Open(context.Background(), spec); !errors.Is(err, ssh_client.ErrConnectionRefused) {
		t.Errorf("refused: %v", err)
	}

	silent, _ := net.Listen("tcp", "127.0.0.1:0")
	defer silent.Close()
	go func() {
		conn, err := silent.Accept()
		if err == nil {
			defer conn.Close()
			time.Sleep(3 * time.Second)
		}
	}()
	spec.Port, spec.ConnectSeconds = silent.Addr().(*net.TCPAddr).Port, 1
	started := time.Now()
	if _, err := (SSH{}).Open(context.Background(), spec); !errors.Is(err, ssh_client.ErrUnreachable) {
		t.Errorf("silent: %v", err)
	}
	if time.Since(started) > 2500*time.Millisecond {
		t.Errorf("the connect timeout did not hold: %s", time.Since(started))
	}
}

func TestRunFailsWithTheReasonAndCloseWhileConnecting(t *testing.T) {
	node := newFakeNode(t, "admin", "admin", "r1", "#")
	relay := newFakeRelay()
	m := newManager(relay)
	_, err := m.Run(context.Background(), sshPayload(t, node, 3, "arista_ceos", "bad", ""), &logOutput{})
	if err == nil || !strings.Contains(err.Error(), "refused the login") {
		t.Fatalf("err %v", err)
	}

	// A node that never answers, and the user closes the terminal.
	silent, _ := net.Listen("tcp", "127.0.0.1:0")
	defer silent.Close()
	go func() {
		conn, err := silent.Accept()
		if err == nil {
			defer conn.Close()
			time.Sleep(5 * time.Second)
		}
	}()
	data, _ := json.Marshal(Spec{SessionID: 4, Method: MethodSSH, Node: "r2", Address: "127.0.0.1",
		Port: silent.Addr().(*net.TCPAddr).Port, Username: "admin", Password: "x", ConnectSeconds: 30})
	relay.close(4, ReasonClosed)
	started := time.Now()
	result, err := m.Run(context.Background(), data, &logOutput{})
	if err != nil || result.(Result).Reason != ReasonClosed {
		t.Fatalf("result %+v err %v", result, err)
	}
	if time.Since(started) > 3*time.Second {
		t.Errorf("closing did not stop the connection: %s", time.Since(started))
	}
}

func TestParseSpec(t *testing.T) {
	for _, payload := range []string{
		`{}`, `{"session_id": 1, "method": "telnet"}`,
		`{"session_id": 1, "method": "ssh", "address": "10.0.0.1"}`,
		`{"session_id": 1, "method": "exec"}`,
		`{"session_id": 1, "method": "ssh", "address": "10.0.0.1", "username": "a", "port": 70000}`,
	} {
		if _, err := ParseSpec(json.RawMessage(payload)); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: %v", payload, err)
		}
	}
	spec, err := ParseSpec(json.RawMessage(`{"session_id": 1, "method": "ssh", "address": "10.0.0.1", "username": "a", "cols": 5000}`))
	if err != nil || spec.Port != 22 || spec.Cols != MaxCols || spec.Rows != 24 {
		t.Errorf("%+v %v", spec, err)
	}
	if spec.MaxLength() != MaxSessionLength || spec.ConnectTimeout() != DefaultConnectTimeout {
		t.Errorf("bounds %s %s", spec.MaxLength(), spec.ConnectTimeout())
	}
}

func TestDriverOfKinds(t *testing.T) {
	for kind, want := range map[string]string{
		"nokia_srlinux": "srlinux", "arista_ceos": "eos", "cisco_xrd": "ios-xr", "cisco_n9kv": "nxos",
		"cisco_c8000v": "ios-xe", "fortinet_fortigate": "", "paloalto_panos": "", "linux": "",
	} {
		if _, key := Driver(kind); key != want {
			t.Errorf("%s: %q, want %q", kind, key, want)
		}
	}
	driver, _ := Driver("paloalto_panos")
	if !driver.MatchPrompt("admin@PA-VM> ") && !driver.MatchPrompt(visible("admin@PA-VM> ")) {
		t.Errorf("PAN-OS prompt not matched")
	}
}

// pipeShell is the exec stream of a fake Docker: the test plays the container.
type fakeExec struct {
	mu      sync.Mutex
	created []string
	cmd     []string
	resized [2]int
	remote  net.Conn
	killed  int
}

func (f *fakeExec) ExecCreate(_ context.Context, container string, cmd, _ []string, _, _ int) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if container == "missing" {
		return "", errors.New("No such container: missing")
	}
	f.created = append(f.created, container)
	f.cmd = cmd
	return "exec-1", nil
}

func (f *fakeExec) ExecAttach(context.Context, string, int, int) (io.ReadWriteCloser, error) {
	local, remote := net.Pipe()
	f.mu.Lock()
	f.remote = remote
	f.mu.Unlock()
	go func() {
		_, _ = remote.Write([]byte("/ # "))
		buffer := make([]byte, 256)
		for {
			n, err := remote.Read(buffer)
			if err != nil {
				return
			}
			if strings.Contains(string(buffer[:n]), "exit") {
				_ = remote.Close()
				return
			}
			_, _ = remote.Write(buffer[:n])
		}
	}()
	return local, nil
}

func (f *fakeExec) ExecKill(context.Context, string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.killed++
	return nil
}

func (f *fakeExec) ExecResize(_ context.Context, _ string, cols, rows int) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.resized = [2]int{cols, rows}
	return nil
}

func TestExecSession(t *testing.T) {
	docker := &fakeExec{}
	relay := newFakeRelay()
	m := newManager(relay)
	m.Exec = Exec{Docker: docker}
	data, _ := json.Marshal(Spec{SessionID: 11, Method: MethodExec, Node: "app1", Container: "clab-dc-app1", Cols: 90, Rows: 20})
	done := start(context.Background(), m, data, &logOutput{})
	waitFor(t, "the shell prompt", func() bool { return strings.Contains(relay.out(11), "/ # ") })
	relay.type_(11, "ls\r")
	waitFor(t, "the echo", func() bool { return strings.Contains(relay.out(11), "ls\r") })
	relay.resize(11, 120, 33)
	waitFor(t, "the resize", func() bool {
		docker.mu.Lock()
		defer docker.mu.Unlock()
		return docker.resized == [2]int{120, 33}
	})
	relay.type_(11, "exit\r")
	got := <-done
	if got.err != nil || got.result.(Result).Reason != ReasonNodeClosed {
		t.Fatalf("%+v", got)
	}
	if docker.created[0] != "clab-dc-app1" || docker.cmd[0] != "/bin/sh" {
		t.Errorf("exec %v %v", docker.created, docker.cmd)
	}
	waitFor(t, "the lingering shell killed", func() bool {
		docker.mu.Lock()
		defer docker.mu.Unlock()
		return docker.killed == 1
	})
	// The container id, when NetStudio knows it, is the target rather than the name.
	data, _ = json.Marshal(Spec{SessionID: 13, Method: MethodExec, Node: "app1", Container: "clab-dc-app1", ContainerID: "4f2a9c"})
	done = start(context.Background(), m, data, &logOutput{})
	waitFor(t, "the second shell", func() bool { return strings.Contains(relay.out(13), "/ # ") })
	relay.close(13, ReasonClosed)
	<-done
	if docker.created[1] != "4f2a9c" {
		t.Errorf("exec target %v", docker.created)
	}

	data, _ = json.Marshal(Spec{SessionID: 12, Method: MethodExec, Node: "x", Container: "missing"})
	if _, err := m.Run(context.Background(), data, &logOutput{}); err == nil || !strings.Contains(err.Error(), "No such container") {
		t.Errorf("missing container: %v", err)
	}
}

func TestDaemonStopEndsTheSession(t *testing.T) {
	node := newFakeNode(t, "admin", "admin", "r1", "#")
	relay := newFakeRelay()
	m := newManager(relay)
	ctx, cancel := context.WithCancel(context.Background())
	done := start(ctx, m, sshPayload(t, node, 5, "arista_ceos", "admin", ""), &logOutput{})
	waitFor(t, "the prompt", func() bool { return strings.Contains(relay.out(5), "r1#") })
	cancel()
	got := <-done
	if got.err != nil || got.result.(Result).Reason != ReasonDaemonStopped {
		t.Fatalf("%+v", got)
	}
}

func TestOutputIsBoundedWhileNetStudioDoesNotTakeIt(t *testing.T) {
	s := newSession(Spec{SessionID: 1, Cols: 80, Rows: 24})
	reader, writer := io.Pipe()
	s.shell = &pipeShell{reader: reader}
	done := make(chan error, 1)
	go func() { done <- s.readLoop(nil, func() {}) }()
	chunk := make([]byte, 64<<10)
	wrote := make(chan int, 1)
	go func() {
		total := 0
		for i := 0; i < 8; i++ {
			n, err := writer.Write(chunk)
			total += n
			if err != nil {
				break
			}
		}
		wrote <- total
	}()
	time.Sleep(100 * time.Millisecond)
	s.mu.Lock()
	pending := len(s.out)
	s.mu.Unlock()
	if pending > MaxPendingOutput+readChunk {
		t.Errorf("%d bytes pending", pending)
	}
	// Sending makes room.
	for i := 0; i < 20; i++ {
		if item, ok := s.nextOutput(); ok {
			s.ack(api.TerminalAck{ID: 1, Seq: item.Seq})
		}
		time.Sleep(5 * time.Millisecond)
	}
	if total := <-wrote; total != 8*len(chunk) {
		t.Errorf("wrote %d", total)
	}
	_ = writer.Close()
	<-done
}

type pipeShell struct{ reader io.Reader }

func (p *pipeShell) Read(b []byte) (int, error)  { return p.reader.Read(b) }
func (p *pipeShell) Write(b []byte) (int, error) { return len(b), nil }
func (p *pipeShell) Resize(int, int) error       { return nil }
func (p *pipeShell) Close() error                { return nil }

func TestLoginAnswersTheDialogsOfTheDriver(t *testing.T) {
	var sent []string
	ready := ""
	l := newLogin("mikrotik_ros", "pw", func(text string) { sent = append(sent, text) }, func(p string) { ready = p })
	l.feed([]byte("Do you want to see the software license? [Y/n]: "))
	l.feed([]byte("\r\n[admin@MikroTik] > "))
	if ready == "" {
		t.Errorf("no prompt seen, sent %q", sent)
	}
}

func TestApplyKeepsTheOrderWhenTheNodeDoesNotRead(t *testing.T) {
	s := newSession(Spec{SessionID: 1, Cols: 80, Rows: 24})
	s.shell = &pipeShell{reader: strings.NewReader("")}
	for i := 0; i < MaxInputQueue-1; i++ {
		s.input <- []byte("x")
	}
	news := api.TerminalNews{ID: 1, Input: []api.TerminalChunk{{Seq: 1, Data: []byte("a")}, {Seq: 2, Data: []byte("b")}, {Seq: 3, Data: []byte("c")}}}
	if s.apply(news) {
		t.Fatal("apply took input the queue had no room for")
	}
	if item := s.pollItem(); item.InputSeq != 1 {
		t.Fatalf("input_seq %d: chunk 2 refused, chunk 3 must not be taken", item.InputSeq)
	}
	for len(s.input) > 0 {
		<-s.input
	}
	// NetStudio gives 2 and 3 again: written after 1, in order.
	if !s.apply(news) || s.pollItem().InputSeq != 3 {
		t.Fatalf("second apply: input_seq %d", s.pollItem().InputSeq)
	}
	if got := string(<-s.input) + string(<-s.input); got != "bc" {
		t.Errorf("order %q", got)
	}
}

// stuckShell is a node that never reads its input and whose resize hangs.
type stuckShell struct {
	block chan struct{}
}

func (s *stuckShell) Read(p []byte) (int, error)  { <-s.block; return 0, io.EOF }
func (s *stuckShell) Write(p []byte) (int, error) { <-s.block; return 0, io.EOF }
func (s *stuckShell) Resize(int, int) error       { <-s.block; return nil }
func (s *stuckShell) Close() error {
	select {
	case <-s.block:
	default:
		close(s.block)
	}
	return nil
}

type stuckOpener struct{ shell *stuckShell }

func (o stuckOpener) Open(context.Context, Spec) (Opened, error) {
	return Opened{Shell: o.shell, Target: "stuck"}, nil
}

func TestPollBacksOffWhileTheNodeDoesNotRead(t *testing.T) {
	relay := newFakeRelay()
	m := newManager(relay)
	m.Exec = stuckOpener{&stuckShell{block: make(chan struct{})}}
	data, _ := json.Marshal(Spec{SessionID: 21, Method: MethodExec, Container: "c"})
	for i := 0; i < MaxInputQueue+50; i++ {
		relay.type_(21, "x")
	}
	done := start(context.Background(), m, data, &logOutput{})
	time.Sleep(100 * time.Millisecond)
	relay.mu.Lock()
	before := relay.polls
	relay.mu.Unlock()
	// A resize that hangs does not hold the poll loop either.
	relay.resize(21, 100, 30)
	time.Sleep(time.Second)
	relay.mu.Lock()
	polls := relay.polls - before
	relay.mu.Unlock()
	if polls > 10 {
		t.Errorf("%d polls in a second while the node does not read: the loop spins", polls)
	}
	relay.close(21, ReasonClosed)
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("the session did not end: the poll loop is stuck")
	}
}

func TestKeepalivesEndADeadNode(t *testing.T) {
	interval, timeout := KeepaliveInterval, KeepaliveTimeout
	KeepaliveInterval, KeepaliveTimeout = 50*time.Millisecond, 500*time.Millisecond
	defer func() { KeepaliveInterval, KeepaliveTimeout = interval, timeout }()
	node := newFakeNode(t, "admin", "admin", "r1", "#")
	relay := newFakeRelay()
	m := newManager(relay)
	done := start(context.Background(), m, sshPayload(t, node, 31, "arista_ceos", "admin", ""), &logOutput{})
	waitFor(t, "the prompt", func() bool { return strings.Contains(relay.out(31), "r1#") })
	waitFor(t, "keepalives", func() bool {
		node.mu.Lock()
		defer node.mu.Unlock()
		return node.keepalives >= 2
	})
	node.mu.Lock()
	node.deaf = true
	node.mu.Unlock()
	select {
	case got := <-done:
		if got.err != nil || got.result.(Result).Reason != ReasonNodeLost {
			t.Fatalf("%+v", got)
		}
	case <-time.After(30 * time.Second): // three timeouts of half a second, when the machine is idle; a loaded one (race detector, every package at once) is slower
		node.mu.Lock()
		k := node.keepalives
		node.mu.Unlock()
		t.Fatalf("a node that stopped answering kept its session (%d keepalives)", k)
	}
}

func TestEnablePasswordOnlyToItsQuestion(t *testing.T) {
	for name, tc := range map[string]struct {
		typed bool
		late  bool
		want  []string
	}{
		"answered":             {want: []string{"enable\r", "pw\r"}},
		"the user typed":       {typed: true, want: []string{"enable\r"}},
		"the question is late": {late: true, want: []string{"enable\r"}},
	} {
		t.Run(name, func(t *testing.T) {
			var sent []string
			l := newLogin("cisco_c8000v", "pw", func(text string) { sent = append(sent, text) }, func(string) {})
			l.typedSince = func(time.Time) bool { return tc.typed }
			l.feed([]byte("\r\nc8k>"))
			if tc.late {
				l.enableAt = time.Now().Add(-2 * EnableWindow)
			}
			l.feed([]byte("enable\r\nPassword: "))
			l.feed([]byte("\r\nPassword: "))
			if fmt.Sprint(sent) != fmt.Sprint(tc.want) {
				t.Errorf("sent %q, want %q", sent, tc.want)
			}
		})
	}
}
