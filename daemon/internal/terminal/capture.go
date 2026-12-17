package terminal

import (
	"bufio"
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"netstudio/daemon/internal/docker"
)

// The packet capture of a link end: tcpdump runs from the
// host in the network namespace of the container (nsenter), nothing needed in the node image.
// It writes the pcap and prints one line per packet at once (`-w <file> --print -l`): the
// lines go to the browser through the terminal relay (a read-only session), and at the end
// the daemon uploads the pcap to NetStudio and removes its copy.
//
// tcpdump drops root for its own user before it reads a packet (its dissectors parse traffic
// any lab user can craft), so the folder of the pcaps belongs to that user. Its output is read
// at once into a bounded buffer: a browser that reads slower than the link loses lines, never
// packets (tcpdump would otherwise block on its output and the kernel drop packets).

// Bounds of a capture the payload cannot raise.
const (
	// MaxCaptureBytes is the largest pcap whatever NetStudio says (it says less).
	MaxCaptureBytes = 1 << 30
	// MaxFilterLength bounds the tcpdump filter.
	MaxFilterLength = 500
	// captureStop bounds the end of tcpdump after SIGINT, before SIGKILL.
	captureStop = 5 * time.Second
	// sizeCheck spaces the checks of the pcap size.
	sizeCheck = 500 * time.Millisecond
	// uploadTimeout bounds the upload of the pcap.
	uploadTimeout = 10 * time.Minute
	// tailSize is the end of the tcpdump output kept for its summary and its errors.
	tailSize = 4096
	// pendingOutput is the tcpdump output kept for the browser; over it, lines are dropped.
	pendingOutput = 256 << 10
	// DefaultTcpdumpUser is the user tcpdump drops to (Debian, Ubuntu, RHEL packages).
	DefaultTcpdumpUser = "tcpdump"
)

// interfaceName is a Linux interface name (IFNAMSIZ 16, with the NUL).
var interfaceName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:@-]{0,14}$`)

// packetsCaptured is the summary tcpdump prints at its end.
var packetsCaptured = regexp.MustCompile(`(\d+) packets? captured`)

// CaptureUploader sends the pcap of a capture to NetStudio (api.Client implements it): length
// bytes of file, read again from the start at each attempt.
type CaptureUploader interface {
	PutCapture(ctx context.Context, sessionID int64, file io.ReaderAt, length int64) error
}

// CaptureDocker is what Capture needs from Docker (docker.Socket implements it).
type CaptureDocker interface {
	ContainerRunState(ctx context.Context, container string) (docker.ContainerRun, error)
}

// Capture runs the packet captures.
type Capture struct {
	Docker CaptureDocker
	// Dir holds the pcaps while they are written (the daemon's data folder, "captures").
	Dir string
	// TcpdumpUser owns each pcap the daemon creates for tcpdump, which writes it after dropping
	// root (default DefaultTcpdumpUser; "-" leaves the files to the daemon, as the tests do).
	// When that user does not exist, tcpdump keeps root (-Z root).
	TcpdumpUser string
	// ProcRoot is where the interfaces of the container are read (default /proc).
	ProcRoot string
	// Command builds the tcpdump process (default nsenter + tcpdump; tests give a fake one);
	// keepRoot asks tcpdump not to drop root (no tcpdump user on the host).
	Command func(pid int, iface, file, filter string, keepRoot bool) *exec.Cmd
}

// TcpdumpCommand is the capture: tcpdump in the network namespace of pid, writing file and
// printing each packet; argv only, the filter one word after "--" (no shell, no option).
// -U writes each packet at once (the size limit sees it). tcpdump drops root for its user
// before it reads packets, unless keepRoot (-Z root: the host has no tcpdump user); the
// AppArmor profile of tcpdump allows a *.pcap name anywhere.
func TcpdumpCommand(pid int, iface, file, filter string, keepRoot bool) *exec.Cmd {
	args := []string{"-t", strconv.Itoa(pid), "-n", "--", "tcpdump", "-i", iface, "-w", file,
		"--print", "-n", "-l", "-U"}
	if keepRoot {
		args = append(args, "-Z", "root")
	}
	if filter != "" {
		args = append(args, "--", filter)
	}
	return exec.Command("nsenter", args...)
}

// RemoveLeftovers deletes the pcaps a previous run of the daemon left (no capture survives the
// daemon: its session ended with it). It returns how many it removed.
func (c Capture) RemoveLeftovers() int {
	if c.Dir == "" {
		return 0
	}
	files, _ := filepath.Glob(filepath.Join(c.Dir, "*.pcap"))
	removed := 0
	for _, file := range files {
		if os.Remove(file) == nil {
			removed++
		}
	}
	return removed
}

// pcapOwner is the user tcpdump writes the pcap as; nil leaves it to the daemon.
type pcapOwner struct{ uid, gid int }

// prepareDir creates Dir, owned by the daemon (root) with mode 0711: the tcpdump user can
// reach a file in it but neither list nor create one, so tcpdump writes only the pcap the
// daemon created for it, whatever the modes of the folders above. It returns the owner of the
// pcaps and whether tcpdump must keep root (no tcpdump user on the host).
func (c Capture) prepareDir() (*pcapOwner, bool, error) {
	if err := os.MkdirAll(c.Dir, 0o711); err != nil {
		return nil, false, fmt.Errorf("cannot create %s: %w", c.Dir, err)
	}
	if err := os.Chmod(c.Dir, 0o711); err != nil {
		return nil, false, err
	}
	// The folder is the daemon's (root's): an earlier version gave it to the tcpdump user, who
	// could then put files in it. tcpdump only writes the pcap the daemon creates for it.
	if os.Geteuid() == 0 {
		if err := os.Chown(c.Dir, 0, 0); err != nil {
			return nil, false, err
		}
	}
	name := c.TcpdumpUser
	if name == "" {
		name = DefaultTcpdumpUser
	}
	if name == "-" {
		return nil, false, nil
	}
	account, err := user.Lookup(name)
	if err != nil {
		// No such user: tcpdump keeps root and writes the daemon's file.
		return nil, true, nil
	}
	uid, uerr := strconv.Atoi(account.Uid)
	gid, gerr := strconv.Atoi(account.Gid)
	if uerr != nil || gerr != nil {
		return nil, true, nil
	}
	return &pcapOwner{uid: uid, gid: gid}, false, nil
}

// pcapIdentity is the device and inode of the pcap the daemon created: Finish sends only that
// file, never one tcpdump (or what took it over) put in its place.
type pcapIdentity struct{ dev, ino uint64 }

// createPcap creates file empty (0600, never through a link, never an existing one), owned by
// owner when given, and returns its identity with the file still open. The caller keeps it open
// until the capture ends: an inode in use is never given to another file, so a pcap deleted and
// recreated in its place (Linux reuses a freed inode at once) cannot pass for it.
func createPcap(file string, owner *pcapOwner) (pcapIdentity, *os.File, error) {
	_ = os.Remove(file)
	f, err := os.OpenFile(file, os.O_WRONLY|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, 0o600)
	if err != nil {
		return pcapIdentity{}, nil, fmt.Errorf("cannot create %s: %w", file, err)
	}
	if owner != nil {
		if err := f.Chown(owner.uid, owner.gid); err != nil {
			_ = f.Close()
			_ = os.Remove(file)
			return pcapIdentity{}, nil, fmt.Errorf("cannot give %s to the tcpdump user: %w", file, err)
		}
	}
	info, err := f.Stat()
	if err != nil {
		_ = f.Close()
		_ = os.Remove(file)
		return pcapIdentity{}, nil, err
	}
	return identityOf(info), f, nil
}

// identityOf returns the device and inode of info ({0, 0} when the system gives none).
func identityOf(info os.FileInfo) pcapIdentity {
	if st, ok := info.Sys().(*syscall.Stat_t); ok {
		return pcapIdentity{dev: uint64(st.Dev), ino: uint64(st.Ino)}
	}
	return pcapIdentity{}
}

// Open starts the capture of spec: the container must run and have the interface.
func (c Capture) Open(ctx context.Context, spec Spec) (Opened, error) {
	ctx, cancel := context.WithTimeout(ctx, spec.ConnectTimeout())
	defer cancel()
	target := spec.ContainerID
	if target == "" {
		target = spec.Container
	}
	run, err := c.Docker.ContainerRunState(ctx, target)
	if err != nil {
		return Opened{}, fmt.Errorf("cannot find container %s: %w", spec.Container, err)
	}
	if !run.Running || run.Pid <= 0 {
		return Opened{}, fmt.Errorf("container %s is not running", spec.Container)
	}
	if err := c.hasInterface(run.Pid, spec.Interface); err != nil {
		return Opened{}, err
	}
	owner, keepRoot, err := c.prepareDir()
	if err != nil {
		return Opened{}, err
	}
	file := filepath.Join(c.Dir, strconv.FormatInt(spec.SessionID, 10)+".pcap")
	identity, held, err := createPcap(file, owner)
	if err != nil {
		return Opened{}, err
	}
	build := c.Command
	if build == nil {
		build = TcpdumpCommand
	}
	cmd := build(run.Pid, spec.Interface, file, spec.Filter, keepRoot)
	reader, writer, err := os.Pipe()
	if err != nil {
		_ = held.Close()
		_ = os.Remove(file)
		return Opened{}, err
	}
	cmd.Stdout, cmd.Stderr = writer, writer
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		_ = reader.Close()
		_ = writer.Close()
		_ = held.Close()
		_ = os.Remove(file)
		if errors.Is(err, exec.ErrNotFound) {
			return Opened{}, errors.New("nsenter is not installed on the host (util-linux)")
		}
		return Opened{}, fmt.Errorf("cannot start tcpdump: %w", err)
	}
	_ = writer.Close()
	shell := &captureShell{spec: spec, cmd: cmd, output: reader, file: file, identity: identity, held: held,
		exited: make(chan struct{}), pumped: make(chan struct{})}
	shell.cond = sync.NewCond(&shell.mu)
	go shell.wait()
	go shell.pump()
	go shell.watchSize()
	what := spec.Node + " " + spec.Interface
	if spec.Filter != "" {
		what += " (filter " + spec.Filter + ")"
	}
	return Opened{Shell: shell, Target: "capture on " + what}, nil
}

// hasInterface checks iface is an interface of the network namespace of pid.
func (c Capture) hasInterface(pid int, iface string) error {
	root := c.ProcRoot
	if root == "" {
		root = "/proc"
	}
	file, err := os.Open(filepath.Join(root, strconv.Itoa(pid), "net", "dev"))
	if err != nil {
		return fmt.Errorf("cannot read the interfaces of the container: %w", err)
	}
	defer file.Close()
	scanner := bufio.NewScanner(file)
	for scanner.Scan() {
		name, _, found := strings.Cut(scanner.Text(), ":")
		if found && strings.TrimSpace(name) == iface {
			return nil
		}
	}
	return fmt.Errorf("the container has no interface %s (is its link deployed?)", iface)
}

// captureShell is a Shell over a running tcpdump: what is read is its output (the packets,
// its notes); what is written is dropped (the capture is read-only).
type captureShell struct {
	spec   Spec
	cmd    *exec.Cmd
	output *os.File
	file   string
	// identity is the pcap the daemon created; another file there is not sent. held keeps it
	// open until Finish, so that its inode cannot be reused by a file put in its place.
	identity pcapIdentity
	held     *os.File
	exited   chan struct{}
	// pumped is closed once the whole output of tcpdump was read.
	pumped chan struct{}

	mu       sync.Mutex
	cond     *sync.Cond
	stopped  bool
	sizeHit  bool
	exitErr  error
	tail     []byte
	last     byte
	pending  []byte
	dropped  int
	eof      bool
	closed   bool
	stopOnce sync.Once
}

// pump reads the output of tcpdump as it comes, so tcpdump never waits on it: into pending
// (line feeds as CR LF), or counted as dropped lines while pending is full.
func (s *captureShell) pump() {
	defer close(s.pumped)
	buffer := make([]byte, 32<<10)
	for {
		n, err := s.output.Read(buffer)
		if n > 0 {
			s.take(buffer[:n])
		}
		if err != nil {
			s.mu.Lock()
			s.flushDropped(true)
			s.eof = true
			s.cond.Broadcast()
			s.mu.Unlock()
			return
		}
	}
}

// take adds data to the output for the browser, or drops its lines when the browser is late.
func (s *captureShell) take(data []byte) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.tail = append(s.tail, data...)
	if len(s.tail) > tailSize {
		s.tail = s.tail[len(s.tail)-tailSize:]
	}
	out := make([]byte, 0, len(data)+len(data)/8)
	for _, b := range data {
		if b == '\n' && s.last != '\r' {
			out = append(out, '\r')
		}
		out = append(out, b)
		s.last = b
	}
	s.flushDropped(false)
	if s.dropped == 0 && len(s.pending)+len(out) <= pendingOutput {
		s.pending = append(s.pending, out...)
	} else {
		s.dropped += max(1, bytes.Count(out, []byte{'\n'}))
	}
	s.cond.Broadcast()
}

// flushDropped writes the note of the dropped lines once there is room (or at the end, then
// with tcpdump's summary, which the dropped part may have held). Called with mu held.
func (s *captureShell) flushDropped(atEnd bool) {
	if s.dropped == 0 {
		return
	}
	if !atEnd && len(s.pending) > pendingOutput/2 {
		return
	}
	note := fmt.Sprintf("\r\n\x1b[2m[NetStudio] %d lines not shown (the browser reads slower than the link); "+
		"the pcap has the packets.\x1b[0m\r\n", s.dropped)
	s.pending = append(s.pending, note...)
	s.dropped = 0
	if atEnd {
		for _, line := range strings.Split(strings.ReplaceAll(string(s.tail), "\r", ""), "\n") {
			if strings.Contains(line, "packets captured") || strings.Contains(line, "received by filter") ||
				strings.Contains(line, "dropped by kernel") {
				s.pending = append(s.pending, []byte(strings.TrimSpace(line)+"\r\n")...)
			}
		}
	}
}

// Read gives the output of tcpdump kept for the browser, waiting for some; io.EOF once
// tcpdump ended and everything was read.
func (s *captureShell) Read(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for len(s.pending) == 0 && !s.eof && !s.closed {
		s.cond.Wait()
	}
	if len(s.pending) == 0 {
		return 0, io.EOF
	}
	n := copy(p, s.pending)
	s.pending = s.pending[n:]
	if len(s.pending) == 0 {
		s.pending = nil
	}
	return n, nil
}

// Write drops the input: a capture is read-only.
func (s *captureShell) Write(p []byte) (int, error) { return len(p), nil }

// Resize does nothing.
func (s *captureShell) Resize(cols, rows int) error { return nil }

// Close stops tcpdump (SIGINT: it writes its summary and closes the pcap), then kills it if
// it does not end within captureStop.
func (s *captureShell) Close() error {
	s.stop()
	return nil
}

func (s *captureShell) stop() {
	s.stopOnce.Do(func() {
		s.mu.Lock()
		s.stopped = true
		s.mu.Unlock()
		_ = s.cmd.Process.Signal(syscall.SIGINT)
		go func() {
			select {
			case <-s.exited:
			case <-time.After(captureStop):
				_ = syscall.Kill(-s.cmd.Process.Pid, syscall.SIGKILL)
			}
		}()
	})
}

func (s *captureShell) wait() {
	err := s.cmd.Wait()
	s.mu.Lock()
	s.exitErr = err
	s.mu.Unlock()
	close(s.exited)
}

// watchSize stops the capture when the pcap reaches the largest size.
func (s *captureShell) watchSize() {
	ticker := time.NewTicker(sizeCheck)
	defer ticker.Stop()
	for {
		select {
		case <-s.exited:
			return
		case <-ticker.C:
		}
		if info, err := os.Stat(s.file); err == nil && s.spec.MaxBytes > 0 && info.Size() >= s.spec.MaxBytes {
			s.mu.Lock()
			s.sizeHit = true
			s.mu.Unlock()
			s.stop()
			return
		}
	}
}

// EndReason says why the capture ended when it ended by itself: the size limit, or tcpdump
// stopping (an error: the interface went away, a filter it cannot read). "" when it was
// stopped (the user, a limit of NetStudio, the daemon).
func (s *captureShell) EndReason() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.sizeHit {
		return fmt.Sprintf("the largest capture (%d MB) was reached", s.spec.MaxBytes>>20)
	}
	if s.stopped {
		return ""
	}
	line := captureErrorLine(string(s.tail))
	if line == "" {
		return "tcpdump ended"
	}
	return "tcpdump ended: " + line
}

// captureErrorLine returns the last line of text that is not tcpdump's summary.
func captureErrorLine(text string) string {
	lines := strings.Split(strings.ReplaceAll(text, "\r", ""), "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		line := strings.TrimSpace(lines[i])
		if line == "" || strings.Contains(line, "packets captured") || strings.Contains(line, "received by filter") ||
			strings.Contains(line, "dropped by kernel") {
			continue
		}
		return line
	}
	return ""
}

// CaptureResult is what a capture adds to the result of its job.
type CaptureResult struct {
	Packets   int64
	PcapBytes int64
	PcapError string
	// Truncated says the pcap was cut at the largest size; TotalBytes is what tcpdump wrote.
	Truncated  bool
	TotalBytes int64
}

// Finish waits for tcpdump to end, reads its packet count, uploads the pcap (cut at the last
// whole packet within MaxBytes) and removes it.
func (s *captureShell) Finish(ctx context.Context, upload CaptureUploader) CaptureResult {
	s.stop()
	select {
	case <-s.exited:
	case <-time.After(captureStop + time.Second):
	}
	select {
	case <-s.pumped:
	case <-time.After(time.Second):
	}
	_ = s.output.Close()
	s.mu.Lock()
	s.closed = true
	s.cond.Broadcast()
	s.mu.Unlock()
	defer os.Remove(s.file)
	defer s.held.Close()
	var result CaptureResult
	s.mu.Lock()
	if match := packetsCaptured.FindStringSubmatch(string(s.tail)); match != nil {
		result.Packets, _ = strconv.ParseInt(match[1], 10, 64)
	}
	s.mu.Unlock()
	// Never through a link, and only the file the daemon created: tcpdump runs as its own user
	// and could have put something else in its place.
	file, err := os.OpenFile(s.file, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		if errors.Is(err, syscall.ELOOP) {
			result.PcapError = "the pcap file was replaced: not sent"
		} else {
			result.PcapError = "no pcap was written"
		}
		return result
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil || !info.Mode().IsRegular() || identityOf(info) != s.identity {
		result.PcapError = "the pcap file was replaced: not sent"
		return result
	}
	if info.Size() == 0 {
		result.PcapError = "no pcap was written"
		return result
	}
	length := info.Size()
	if s.spec.MaxBytes > 0 && length > s.spec.MaxBytes {
		result.Truncated, result.TotalBytes = true, length
		length = PcapCut(file, length, s.spec.MaxBytes)
	}
	result.PcapBytes = length
	if upload == nil {
		result.PcapError = "this daemon cannot upload the pcap"
		return result
	}
	ctx, cancel := context.WithTimeout(ctx, uploadTimeout)
	defer cancel()
	if err := upload.PutCapture(ctx, s.spec.SessionID, file, length); err != nil {
		result.PcapError = "the pcap could not be uploaded: " + err.Error()
	}
	return result
}

// pcap magic numbers (microsecond and nanosecond timestamps), as written in big-endian order.
const (
	pcapMagicMicro = 0xa1b2c3d4
	pcapMagicNano  = 0xa1b23c4d
	pcapHeader     = 24
	pcapRecord     = 16
)

// PcapCut returns how many bytes of the pcap file (size bytes) to keep so that it holds at
// most limit bytes and ends on a whole packet record. A file that is not a pcap is cut at
// limit.
func PcapCut(file io.ReaderAt, size, limit int64) int64 {
	if size <= limit {
		return size
	}
	header := make([]byte, pcapHeader)
	if size < pcapHeader {
		return limit
	}
	if _, err := file.ReadAt(header, 0); err != nil {
		return limit
	}
	var order binary.ByteOrder
	switch binary.BigEndian.Uint32(header) {
	case pcapMagicMicro, pcapMagicNano:
		order = binary.BigEndian
	default:
		switch binary.LittleEndian.Uint32(header) {
		case pcapMagicMicro, pcapMagicNano:
			order = binary.LittleEndian
		default:
			return limit
		}
	}
	if limit < pcapHeader {
		return 0
	}
	// Walk the records through a buffer: one small read per packet would be a million reads
	// for a 100 MB pcap of small packets.
	reader := bufio.NewReaderSize(io.NewSectionReader(file, pcapHeader, size-pcapHeader), 1<<20)
	record := make([]byte, pcapRecord)
	offset := int64(pcapHeader)
	for offset+pcapRecord <= size {
		if _, err := io.ReadFull(reader, record); err != nil {
			break
		}
		length := int64(order.Uint32(record[8:12]))
		next := offset + pcapRecord + length
		if next > limit || next > size {
			break
		}
		if _, err := reader.Discard(int(length)); err != nil {
			break
		}
		offset = next
	}
	return offset
}
