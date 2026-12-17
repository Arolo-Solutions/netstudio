package terminal

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

// fakeTcpdump is a shell script standing for nsenter + tcpdump: it writes the pcap, prints a
// line per packet, and at SIGINT prints its summary and ends, as tcpdump does.
const fakeTcpdump = `
file="$1"; filter="$2"
trap 'echo "3 packets captured" >&2; echo "3 packets received by filter" >&2; exit 0' INT
echo "tcpdump: listening on eth1, link-type EN10MB (Ethernet), snapshot length 262144 bytes" >&2
printf 'PCAPDATA' > "$file"
case "$filter" in swap*) rm -f "$file"; ln -s "$3" "$file";; esac
case "$filter" in move*) rm -f "$file"; printf 'OTHERFILE' > "$file";; esac
for i in 1 2 3; do echo "15:55:08.95431$i IP 10.0.6.0 > 10.0.6.1: ICMP echo request, seq $i"; done
case "$filter" in bad*) echo "tcpdump: can't parse filter expression: syntax error" >&2; exit 1;; esac
case "$filter" in big*) head -c 4096 /dev/zero >> "$file";; esac
while :; do sleep 0.05; done
`

// secretFile is what a taken-over tcpdump would point its pcap at (a file of the host).
var secretFile string

func fakeCommand(t *testing.T, calls *[][]string, mu *sync.Mutex) func(pid int, iface, file, filter string, keepRoot bool) *exec.Cmd {
	t.Helper()
	return func(pid int, iface, file, filter string, keepRoot bool) *exec.Cmd {
		mu.Lock()
		*calls = append(*calls, []string{iface, file, filter, strconv.FormatBool(keepRoot)})
		mu.Unlock()
		return exec.Command("sh", "-c", fakeTcpdump, "tcpdump", file, filter, secretFile)
	}
}

// captureRelay is the fake relay with the pcap upload of NetStudio.
type captureRelay struct {
	*fakeRelay
	mu      sync.Mutex
	uploads map[int64][]byte
	fail    error
	// delay holds each upload back, until its context ends.
	delay time.Duration
}

func (r *captureRelay) PutCapture(ctx context.Context, id int64, file io.ReaderAt, length int64) error {
	data, _ := io.ReadAll(io.NewSectionReader(file, 0, length))
	if r.delay > 0 {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(r.delay):
		}
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.fail != nil {
		return r.fail
	}
	if int64(len(data)) != length {
		return errors.New("short upload")
	}
	if r.uploads == nil {
		r.uploads = map[int64][]byte{}
	}
	r.uploads[id] = data
	return nil
}

func captureSetup(t *testing.T) (*Manager, *captureRelay, string, *[][]string) {
	t.Helper()
	root := t.TempDir()
	dir := filepath.Join(root, "4242", "net")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	dev := "Inter-|   Receive\n face |bytes\n    lo: 0 0\n  eth1: 100 2\n e1-1: 5 1\n"
	if err := os.WriteFile(filepath.Join(dir, "dev"), []byte(dev), 0o644); err != nil {
		t.Fatal(err)
	}
	relay := &captureRelay{fakeRelay: newFakeRelay()}
	m := &Manager{Relay: relay, PollWait: 1, FlushDelay: time.Millisecond, RetryDelay: 10 * time.Millisecond}
	var calls [][]string
	var mu sync.Mutex
	dockerFake := newFakeConsoleDocker(time.Now())
	pcaps := t.TempDir()
	m.Capture = Capture{Docker: dockerFake, Dir: pcaps, TcpdumpUser: "-", ProcRoot: root, Command: fakeCommand(t, &calls, &mu)}
	return m, relay, pcaps, &calls
}

func capturePayload(id int64, iface, filter string, maxBytes int64) json.RawMessage {
	data, _ := json.Marshal(Spec{SessionID: id, Method: MethodCapture, Node: "r5-nx", Container: "clab-mv-r5-nx",
		Interface: iface, Filter: filter, MaxBytes: maxBytes, ConnectSeconds: 5})
	return data
}

func TestCaptureShowsPacketsAndUploadsThePcap(t *testing.T) {
	m, relay, pcaps, calls := captureSetup(t)
	out := &logOutput{}
	done := start(context.Background(), m, capturePayload(41, "eth1", "icmp", 1<<20), out)
	waitFor(t, "the packets", func() bool { return strings.Contains(relay.out(41), "seq 3\r\n") })
	if !strings.Contains(relay.out(41), "listening on eth1") {
		t.Errorf("no tcpdump note: %q", relay.out(41))
	}
	relay.type_(41, "q") // read-only: dropped
	relay.close(41, ReasonClosed)
	got := <-done
	if got.err != nil {
		t.Fatal(got.err)
	}
	result := got.result.(Result)
	if result.Reason != ReasonClosed || result.Packets != 3 || result.PcapBytes != 8 || result.PcapError != "" {
		t.Errorf("result %+v", result)
	}
	if !bytes.Equal(relay.uploads[41], []byte("PCAPDATA")) {
		t.Errorf("upload %q", relay.uploads[41])
	}
	if (*calls)[0][0] != "eth1" || (*calls)[0][2] != "icmp" || filepath.Dir((*calls)[0][1]) != pcaps {
		t.Errorf("command %v", *calls)
	}
	if _, err := os.Stat((*calls)[0][1]); !os.IsNotExist(err) {
		t.Errorf("the pcap is left on the host: %v", err)
	}
	if !strings.Contains(out.text(), "3 packets, pcap of 8 bytes sent to NetStudio") {
		t.Errorf("log %q", out.text())
	}
}

func TestCaptureEndsWhenTcpdumpFails(t *testing.T) {
	m, relay, _, _ := captureSetup(t)
	done := start(context.Background(), m, capturePayload(42, "eth1", "bad filter", 1<<20), &logOutput{})
	got := <-done
	result := got.result.(Result)
	if got.err != nil || result.Reason != "tcpdump ended: tcpdump: can't parse filter expression: syntax error" {
		t.Fatalf("%+v %v", result, got.err)
	}
	if result.PcapBytes != 8 || relay.uploads[42] == nil {
		t.Errorf("what was captured before the end is still sent: %+v", result)
	}
}

func TestCaptureStopsAtItsLargestSize(t *testing.T) {
	m, _, _, _ := captureSetup(t)
	done := start(context.Background(), m, capturePayload(43, "eth1", "big", 1024), &logOutput{})
	got := <-done
	result := got.result.(Result)
	if got.err != nil || !strings.Contains(result.Reason, "the largest capture") || result.Packets != 3 {
		t.Fatalf("%+v %v", result, got.err)
	}
	// The file went over the limit (8 + 4096 bytes, not a pcap): cut at the limit, not lost.
	if !result.PcapTruncated || result.PcapTotalBytes != 4104 || result.PcapBytes != 1024 || result.PcapError != "" {
		t.Errorf("cut %+v", result)
	}
}

func TestCaptureReportsAFailedUpload(t *testing.T) {
	m, relay, _, _ := captureSetup(t)
	relay.fail = &api.Error{Status: 409, Message: "the session is over"}
	done := start(context.Background(), m, capturePayload(44, "eth1", "", 1<<20), &logOutput{})
	waitFor(t, "the packets", func() bool { return strings.Contains(relay.out(44), "seq 3") })
	relay.close(44, ReasonClosed)
	result := (<-done).result.(Result)
	if !strings.Contains(result.PcapError, "the pcap could not be uploaded") {
		t.Errorf("%+v", result)
	}
}

func TestCaptureOpenErrors(t *testing.T) {
	m, _, _, _ := captureSetup(t)
	if _, err := m.Run(context.Background(), capturePayload(45, "eth9", "", 1<<20), &logOutput{}); err == nil ||
		!strings.Contains(err.Error(), "has no interface eth9") {
		t.Errorf("missing interface: %v", err)
	}
	m.Capture = Capture{Docker: &fakeConsoleDocker{run: docker.ContainerRun{}}, Dir: t.TempDir()}
	if _, err := m.Run(context.Background(), capturePayload(46, "eth1", "", 1<<20), &logOutput{}); err == nil ||
		!strings.Contains(err.Error(), "is not running") {
		t.Errorf("stopped container: %v", err)
	}
}

func TestParseCaptureSpecs(t *testing.T) {
	for _, payload := range []string{
		`{"session_id": 1, "method": "capture", "container": "c"}`,
		`{"session_id": 1, "method": "capture", "container": "c", "interface": "eth1; rm -rf /"}`,
		`{"session_id": 1, "method": "capture", "container": "c", "interface": "-w"}`,
		`{"session_id": 1, "method": "capture", "container": "c", "interface": "eth1", "filter": "icmp\n"}`,
		`{"session_id": 1, "method": "ssh", "address": "a", "username": "u", "interface": "eth1"}`,
	} {
		if _, err := ParseSpec(json.RawMessage(payload)); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: %v", payload, err)
		}
	}
	spec, err := ParseSpec(json.RawMessage(`{"session_id": 1, "method": "capture", "container": "c", "interface": "Gi0-0-0-1", "filter": "tcp port 179"}`))
	if err != nil || spec.MaxBytes != MaxCaptureBytes {
		t.Errorf("%+v %v", spec, err)
	}
}

func TestTcpdumpCommand(t *testing.T) {
	got := strings.Join(TcpdumpCommand(4242, "eth1", "/var/lib/a/1.pcap", "-w /etc/x", false).Args, " ")
	// No -Z root: tcpdump drops to its own user before it reads a packet.
	want := "nsenter -t 4242 -n -- tcpdump -i eth1 -w /var/lib/a/1.pcap --print -n -l -U -- -w /etc/x"
	if got != want {
		t.Errorf("%s", got)
	}
	// A host without a tcpdump user: tcpdump keeps root (it could not drop to a missing user).
	got = strings.Join(TcpdumpCommand(4242, "eth1", "/var/lib/a/1.pcap", "", true).Args, " ")
	if want := "nsenter -t 4242 -n -- tcpdump -i eth1 -w /var/lib/a/1.pcap --print -n -l -U -Z root"; got != want {
		t.Errorf("%s", got)
	}
}

func TestCaptureRefusesAReplacedPcap(t *testing.T) {
	secret := filepath.Join(t.TempDir(), "shadow")
	if err := os.WriteFile(secret, []byte("root:$6$secret"), 0o600); err != nil {
		t.Fatal(err)
	}
	secretFile = secret
	defer func() { secretFile = "" }()
	for i, filter := range []string{"swap", "move"} {
		m, relay, _, _ := captureSetup(t)
		id := int64(60 + i)
		done := start(context.Background(), m, capturePayload(id, "eth1", filter, 1<<20), &logOutput{})
		waitFor(t, "the packets", func() bool { return strings.Contains(relay.out(id), "seq 3") })
		relay.close(id, ReasonClosed)
		result := (<-done).result.(Result)
		if result.PcapError != "the pcap file was replaced: not sent" || relay.uploads[id] != nil {
			t.Errorf("%s: %+v, upload %q", filter, result, relay.uploads[id])
		}
	}
	if data, _ := os.ReadFile(secret); string(data) != "root:$6$secret" {
		t.Errorf("the target of the link changed: %q", data)
	}
}

func TestCaptureCreatesThePcapForTcpdump(t *testing.T) {
	m, relay, pcaps, calls := captureSetup(t)
	done := start(context.Background(), m, capturePayload(65, "eth1", "", 1<<20), &logOutput{})
	waitFor(t, "the packets", func() bool { return strings.Contains(relay.out(65), "seq 3") })
	info, err := os.Lstat(filepath.Join(pcaps, "65.pcap"))
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm() != 0o600 {
		t.Errorf("pcap %v %v", info, err)
	}
	relay.close(65, ReasonClosed)
	<-done
	// The tests leave the files to the daemon ("-"): tcpdump drops root as usual.
	if (*calls)[0][3] != "false" {
		t.Errorf("keepRoot %v", *calls)
	}
}

// pcapFile builds a pcap: the global header in order with magic, then one record per size.
func pcapFile(order binary.ByteOrder, magic uint32, sizes ...int) []byte {
	var out bytes.Buffer
	header := make([]byte, 24)
	order.PutUint32(header, magic)
	out.Write(header)
	for _, size := range sizes {
		record := make([]byte, 16)
		order.PutUint32(record[8:], uint32(size))
		order.PutUint32(record[12:], uint32(size))
		out.Write(record)
		out.Write(bytes.Repeat([]byte{0xab}, size))
	}
	return out.Bytes()
}

func TestPcapCutEndsOnAWholePacket(t *testing.T) {
	for _, tc := range []struct {
		name  string
		order binary.ByteOrder
		magic uint32
	}{
		{"little endian", binary.LittleEndian, pcapMagicMicro},
		{"big endian", binary.BigEndian, pcapMagicMicro},
		{"nanoseconds", binary.LittleEndian, pcapMagicNano},
	} {
		data := pcapFile(tc.order, tc.magic, 100, 100, 100) // records end at 140, 256, 372
		reader := bytes.NewReader(data)
		size := int64(len(data))
		for limit, want := range map[int64]int64{372: 372, 371: 256, 300: 256, 256: 256, 139: 24, 23: 0, 1000: 372} {
			if got := PcapCut(reader, size, limit); got != want {
				t.Errorf("%s: cut at %d = %d, want %d", tc.name, limit, got, want)
			}
		}
	}
	// A record cut by tcpdump being killed: the whole ones only.
	data := pcapFile(binary.LittleEndian, pcapMagicMicro, 100, 100)[:200]
	if got := PcapCut(bytes.NewReader(data), 200, 150); got != 140 {
		t.Errorf("partial record: %d", got)
	}
	if got := PcapCut(bytes.NewReader([]byte("not a pcap at all, just bytes")), 29, 10); got != 10 {
		t.Errorf("not a pcap: %d", got)
	}
}

// slowTcpdump prints many packet lines at once, then its summary at SIGINT.
const slowTcpdump = `
file="$1"
trap 'echo "5000 packets captured" >&2; echo "0 packets dropped by kernel" >&2; exit 0' INT
printf 'PCAPDATA' > "$file"
i=0; while [ $i -lt 5000 ]; do echo "15:55:08.000000 IP 10.0.6.0 > 10.0.6.1: ICMP echo request, a long line to fill the buffer of the browser quickly $i"; i=$((i+1)); done
echo "lines done" >&2
while :; do sleep 0.05; done
`

func TestCaptureNeverWaitsForTheBrowser(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "4242", "net")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "dev"), []byte("  eth1: 1 2\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	capture := Capture{Docker: newFakeConsoleDocker(time.Now()), Dir: t.TempDir(), TcpdumpUser: "-", ProcRoot: root,
		Command: func(pid int, iface, file, filter string, _ bool) *exec.Cmd {
			return exec.Command("sh", "-c", slowTcpdump, "tcpdump", file)
		}}
	opened, err := capture.Open(context.Background(), Spec{SessionID: 51, Method: MethodCapture, Interface: "eth1", MaxBytes: 1 << 20})
	if err != nil {
		t.Fatal(err)
	}
	shell := opened.Shell.(*captureShell)
	// Nobody reads: tcpdump still writes all its lines (they are dropped, not waited for).
	waitFor(t, "tcpdump done with its lines", func() bool {
		shell.mu.Lock()
		defer shell.mu.Unlock()
		return strings.Contains(string(shell.tail), "lines done")
	})
	_ = shell.Close()
	var out bytes.Buffer
	_, _ = io.Copy(&out, shell)
	text := out.String()
	if len(text) > pendingOutput+4096 {
		t.Errorf("%d bytes kept for the browser", len(text))
	}
	if !strings.Contains(text, "lines not shown (the browser reads slower than the link)") ||
		!strings.Contains(text, "5000 packets captured") {
		t.Errorf("no note or no summary at the end: %q", text[max(0, len(text)-400):])
	}
	result := shell.Finish(context.Background(), nil)
	if result.Packets != 5000 {
		t.Errorf("%+v", result)
	}
}

func TestCaptureFolderAndLeftovers(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "captures")
	capture := Capture{Dir: dir, TcpdumpUser: "no-such-user-here"}
	owner, keepRoot, err := capture.prepareDir()
	if err != nil {
		t.Fatal(err)
	}
	// No tcpdump user: the files stay the daemon's and tcpdump keeps root.
	if owner != nil || !keepRoot {
		t.Errorf("owner %v keepRoot %v", owner, keepRoot)
	}
	info, err := os.Stat(dir)
	if err != nil || info.Mode().Perm() != 0o711 {
		t.Fatalf("%v %v", info, err)
	}
	for _, name := range []string{"7.pcap", "8.pcap", "keep.txt"} {
		_ = os.WriteFile(filepath.Join(dir, name), []byte("x"), 0o600)
	}
	if removed := capture.RemoveLeftovers(); removed != 2 {
		t.Errorf("removed %d", removed)
	}
	if _, err := os.Stat(filepath.Join(dir, "keep.txt")); err != nil {
		t.Errorf("another file was removed: %v", err)
	}
}

func TestCaptureUploadOutlivesItsJob(t *testing.T) {
	m, relay, _, _ := captureSetup(t)
	relay.delay = 300 * time.Millisecond
	m.UploadGrace = 20 * time.Millisecond
	life, stopDaemon := context.WithCancel(context.Background())
	defer stopDaemon()
	m.Start(life)
	job, expire := context.WithCancel(context.Background())
	done := start(job, m, capturePayload(66, "eth1", "", 1<<20), &logOutput{})
	waitFor(t, "the packets", func() bool { return strings.Contains(relay.out(66), "seq 3") })
	// NetStudio expires the job (a 409 on its log): the session ends, the upload goes on.
	expire()
	result := (<-done).result.(Result)
	if result.PcapError != "" || relay.uploads[66] == nil {
		t.Errorf("%+v", result)
	}
}

func TestCaptureUploadStopsSoonAfterTheDaemon(t *testing.T) {
	m, relay, _, _ := captureSetup(t)
	// An upload held back 10 s: without the grace it would end 10 s after the session.
	relay.delay = 10 * time.Second
	m.UploadGrace = 20 * time.Millisecond
	life, stopDaemon := context.WithCancel(context.Background())
	m.Start(life)
	done := start(life, m, capturePayload(67, "eth1", "", 1<<20), &logOutput{})
	waitFor(t, "the packets", func() bool { return strings.Contains(relay.out(67), "seq 3") })
	began := time.Now()
	stopDaemon()
	result := (<-done).result.(Result)
	if !strings.Contains(result.PcapError, "could not be uploaded") || time.Since(began) > 8*time.Second {
		t.Errorf("%+v after %s", result, time.Since(began))
	}
}
