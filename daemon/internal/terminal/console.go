package terminal

import (
	"bufio"
	"bytes"
	"context"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"netstudio/daemon/internal/docker"
)

// The serial console of a vrnetlab node. QEMU serves the
// console of the VM in telnet on port ConsolePort of the container, to one client at a time:
// a second client is accepted and left silent, never refused. The launch script of the image
// holds that console while it boots and configures the VM (minutes), and writes what it reads
// there to the container output. So the console first shows that output, read-only, while a
// connection holds the port, then connects once the port is free: the daemon never queues
// behind the script, which would make the script wait for it and break the bootstrap.

// ConsolePort is the telnet port of the serial console in a vrnetlab container.
const ConsolePort = 5000

// Defaults of the console pace.
const (
	// DefaultConsolePoll spaces the checks of who holds the console.
	DefaultConsolePoll = 2 * time.Second
	// DefaultScriptGrace is how long after the container started the launch script may still
	// take the console: the console waits that long before connecting to a port nobody holds.
	DefaultScriptGrace = 90 * time.Second
	// freeChecks is the number of checks in a row the port must be free before connecting
	// (the script can close and open its connection again between two steps).
	freeChecks = 2
)

// ConsoleDocker is what Console needs from Docker (docker.Socket implements it).
type ConsoleDocker interface {
	ContainerRunState(ctx context.Context, container string) (docker.ContainerRun, error)
	FollowLogs(ctx context.Context, container string, since time.Time, tty bool) (io.ReadCloser, error)
}

// Console opens the serial console of a vrnetlab node.
type Console struct {
	Docker ConsoleDocker
	// ProcRoot is where the connections of the container are read (default /proc).
	ProcRoot string
	// Dial connects to the console (default a TCP dial).
	Dial func(ctx context.Context, address string) (net.Conn, error)
	// Poll and ScriptGrace tune the pace (tests shorten them).
	Poll        time.Duration
	ScriptGrace time.Duration
	// Port is the console port (default ConsolePort; tests use another).
	Port int
}

// Open finds the container of spec and starts its console: the output of the launch script
// while it holds the console, then the console itself.
func (c Console) Open(ctx context.Context, spec Spec) (Opened, error) {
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
	if run.Address == "" {
		return Opened{}, fmt.Errorf("container %s has no address", spec.Container)
	}
	port := c.Port
	if port == 0 {
		port = ConsolePort
	}
	address := net.JoinHostPort(run.Address, strconv.Itoa(port))
	shell := newConsoleShell(c, spec, target, run, address, port)
	go shell.run()
	return Opened{Shell: shell, Target: "serial console of " + spec.Container + " (" + address + ")"}, nil
}

func (c Console) poll() time.Duration {
	if c.Poll > 0 {
		return c.Poll
	}
	return DefaultConsolePoll
}

func (c Console) grace() time.Duration {
	if c.ScriptGrace > 0 {
		return c.ScriptGrace
	}
	return DefaultScriptGrace
}

func (c Console) dial(ctx context.Context, address string) (net.Conn, error) {
	if c.Dial != nil {
		return c.Dial(ctx, address)
	}
	return (&net.Dialer{Timeout: 10 * time.Second}).DialContext(ctx, "tcp", address)
}

// consoleShell is a Shell over the console: what is read is the output the user sees (the
// notes of NetStudio, the launch script output, then the console); what is written goes to
// the console once connected, and is dropped before.
type consoleShell struct {
	console Console
	spec    Spec
	target  string
	start   docker.ContainerRun
	address string
	port    int

	ctx    context.Context
	cancel context.CancelFunc
	reader *io.PipeReader
	writer *io.PipeWriter

	mu   sync.Mutex
	conn net.Conn
	// readOnly is set while the launch script output is shown; told once the user was told
	// that what they type is dropped meanwhile.
	readOnly bool
	told     bool
}

func newConsoleShell(c Console, spec Spec, target string, run docker.ContainerRun, address string, port int) *consoleShell {
	ctx, cancel := context.WithCancel(context.Background())
	reader, writer := io.Pipe()
	return &consoleShell{console: c, spec: spec, target: target, start: run, address: address, port: port,
		ctx: ctx, cancel: cancel, reader: reader, writer: writer}
}

func (s *consoleShell) Read(p []byte) (int, error) { return s.reader.Read(p) }

// Write sends the keystrokes to the console, the telnet escape doubled; before the console is
// connected they are dropped, and while the launch script holds it the user is told once.
func (s *consoleShell) Write(p []byte) (int, error) {
	s.mu.Lock()
	conn, tell := s.conn, s.readOnly && !s.told
	if tell {
		s.told = true
	}
	s.mu.Unlock()
	if conn == nil {
		if tell {
			go s.note("Read-only while the launch script holds the console: what you type is dropped.")
		}
		return len(p), nil
	}
	if _, err := conn.Write(escapeIAC(p)); err != nil {
		return 0, err
	}
	return len(p), nil
}

// Resize does nothing: a serial console has no size (the user sets it on the CLI).
func (s *consoleShell) Resize(cols, rows int) error { return nil }

// Close ends the console: the log stream, the connection, the output.
func (s *consoleShell) Close() error {
	s.cancel()
	s.mu.Lock()
	if s.conn != nil {
		_ = s.conn.Close()
	}
	s.mu.Unlock()
	_ = s.writer.Close()
	return s.reader.Close()
}

// note writes a line of NetStudio to the output.
func (s *consoleShell) note(text string) {
	_, _ = s.writer.Write([]byte("\r\n\x1b[2m[NetStudio] " + text + "\x1b[0m\r\n"))
}

// run shows the launch script output while it holds the console, then relays the console,
// until it ends or the shell is closed.
func (s *consoleShell) run() {
	defer s.writer.Close()
	if err := s.waitFree(); err != nil {
		if s.ctx.Err() == nil {
			s.note(err.Error())
		}
		return
	}
	conn, err := s.console.dial(s.ctx, s.address)
	if err != nil {
		if s.ctx.Err() == nil {
			s.note(fmt.Sprintf("Cannot connect to the serial console at %s: %v", s.address, err))
		}
		return
	}
	s.mu.Lock()
	if s.ctx.Err() != nil {
		s.mu.Unlock()
		_ = conn.Close()
		return
	}
	s.conn = conn
	s.mu.Unlock()
	t := &telnet{w: conn}
	buffer := make([]byte, readChunk)
	for {
		n, err := conn.Read(buffer)
		if n > 0 {
			if data := t.feed(buffer[:n]); len(data) > 0 {
				if _, werr := s.writer.Write(data); werr != nil {
					return
				}
			}
		}
		if err != nil {
			return
		}
	}
}

// waitFree returns once the console can be connected to: two checks in a row, poll apart,
// find nobody holding the port, the node not starting by its Docker health, and the start
// past the grace time (the launch script may not have taken the console yet). Until then, as
// soon as the console is found busy, the container output since its start is shown,
// read-only. Whatever cannot be told counts as busy: connecting while the script holds the
// console would break the boot. The container stopping or restarting ends the console.
func (s *consoleShell) waitFree() error {
	name := s.spec.Node
	opened := time.Now()
	reference := s.start.StartedAt
	if reference.IsZero() {
		reference = opened
	}
	ticker := time.NewTicker(s.console.poll())
	defer ticker.Stop()
	var stopLogs context.CancelFunc
	var copied chan struct{}
	defer func() {
		if stopLogs != nil {
			stopLogs()
		}
	}()
	for free := 0; ; {
		run, err := s.console.Docker.ContainerRunState(s.ctx, s.target)
		switch {
		case s.ctx.Err() != nil:
			return s.ctx.Err()
		case err == nil && !run.Running:
			return fmt.Errorf("%s stopped.", name)
		case err == nil && (run.Pid != s.start.Pid || !run.StartedAt.Equal(s.start.StartedAt)):
			return fmt.Errorf("%s restarted: open its console again to follow the new boot.", name)
		}
		held, herr := s.holders()
		if herr != nil {
			return fmt.Errorf("Cannot tell whether the serial console of %s is in use (%v): not connecting, "+
				"so as not to break its boot.", name, herr)
		}
		busy := err != nil || held > 0 || run.Health == "starting" || time.Since(reference) < s.console.grace()
		if !busy {
			free++
			if free >= freeChecks {
				break
			}
		} else {
			free = 0
			if stopLogs == nil {
				stopLogs, copied = s.showLogs(held > 0)
			}
		}
		select {
		case <-s.ctx.Done():
			return s.ctx.Err()
		case <-copied:
			// The log stream ended (the container stopped or restarted): check at once.
			copied = nil
		case <-ticker.C:
		}
	}
	if stopLogs != nil {
		stopLogs()
		if copied != nil {
			<-copied
		}
		s.note(fmt.Sprintf("The serial console of %s is free: connected. Press Enter for a prompt.", name))
	}
	return nil
}

// showLogs tells the user the console is busy and streams the container output since its
// start, read-only; it returns how to stop the stream and the channel closed when it ends.
func (s *consoleShell) showLogs(held bool) (context.CancelFunc, chan struct{}) {
	name := s.spec.Node
	if held {
		s.note(fmt.Sprintf("The serial console of %s is in use: the vrnetlab launch script boots and configures the "+
			"node with it. The container output follows, read-only: the console opens here once it is free.", name))
	} else {
		s.note(fmt.Sprintf("%s is booting: the vrnetlab launch script takes the serial console to boot it. "+
			"The boot output follows, read-only, until the console is free.", name))
	}
	s.setReadOnly(true)
	logCtx, cancel := context.WithCancel(s.ctx)
	stop := func() {
		cancel()
		s.setReadOnly(false)
	}
	copied := make(chan struct{})
	stream, err := s.console.Docker.FollowLogs(logCtx, s.target, s.start.StartedAt, s.start.Tty)
	if err != nil {
		s.note(fmt.Sprintf("The boot output cannot be shown: %v", err))
		close(copied)
		return stop, copied
	}
	go func() {
		defer close(copied)
		defer stream.Close()
		copyLines(s.writer, stream)
	}()
	return stop, copied
}

func (s *consoleShell) setReadOnly(on bool) {
	s.mu.Lock()
	s.readOnly = on
	s.mu.Unlock()
}

// holders counts the connections established to the console port in the network namespace
// of the container (the accepted ones and the ones queued for QEMU to accept).
func (s *consoleShell) holders() (int, error) {
	root := s.console.ProcRoot
	if root == "" {
		root = "/proc"
	}
	count, read := 0, 0
	for _, name := range []string{"tcp", "tcp6"} {
		file, err := os.Open(filepath.Join(root, strconv.Itoa(s.start.Pid), "net", name))
		if err != nil {
			continue
		}
		read++
		count += countEstablished(file, s.port)
		_ = file.Close()
	}
	if read == 0 {
		return 0, fmt.Errorf("cannot read the connections of process %d", s.start.Pid)
	}
	return count, nil
}

// countEstablished counts the lines of a /proc/<pid>/net/tcp* table whose local port is port
// and state ESTABLISHED (01).
func countEstablished(table io.Reader, port int) int {
	want := fmt.Sprintf(":%04X", port)
	count := 0
	scanner := bufio.NewScanner(table)
	for scanner.Scan() {
		fields := strings.Fields(scanner.Text())
		if len(fields) < 4 || fields[3] != "01" {
			continue
		}
		if strings.HasSuffix(strings.ToUpper(fields[1]), want) {
			count++
		}
	}
	return count
}

// copyLines copies the container output to w, each bare line feed turned into CR LF for the
// terminal, until the stream ends or w is closed.
func copyLines(w io.Writer, r io.Reader) {
	buffer := make([]byte, readChunk)
	var last byte
	for {
		n, err := r.Read(buffer)
		if n > 0 {
			out := make([]byte, 0, n+n/8)
			for _, b := range buffer[:n] {
				if b == '\n' && last != '\r' {
					out = append(out, '\r')
				}
				out = append(out, b)
				last = b
			}
			if _, werr := w.Write(out); werr != nil {
				return
			}
		}
		if err != nil {
			return
		}
	}
}

// Telnet bytes (RFC 854, 855).
const (
	telnetIAC  = 255
	telnetDONT = 254
	telnetDO   = 253
	telnetWONT = 252
	telnetWILL = 251
	telnetSB   = 250
	telnetSE   = 240
	optEcho    = 1
	optSGA     = 3
)

// escapeIAC doubles the telnet escape byte in the input.
func escapeIAC(p []byte) []byte {
	if bytes.IndexByte(p, telnetIAC) < 0 {
		return p
	}
	out := make([]byte, 0, len(p)+4)
	for _, b := range p {
		out = append(out, b)
		if b == telnetIAC {
			out = append(out, telnetIAC)
		}
	}
	return out
}

// telnet removes the telnet commands from what the console sends and answers its options as
// a plain client does: it lets the server echo and suppress go-ahead, and refuses
// every other option.
type telnet struct {
	w     io.Writer
	state int
	cmd   byte
}

// States of the telnet reader.
const (
	tnData = iota
	tnIAC
	tnOption
	tnSub
	tnSubIAC
)

// feed returns the data of in, the commands taken out (and answered).
func (t *telnet) feed(in []byte) []byte {
	out := make([]byte, 0, len(in))
	for _, b := range in {
		switch t.state {
		case tnData:
			if b == telnetIAC {
				t.state = tnIAC
			} else {
				out = append(out, b)
			}
		case tnIAC:
			switch b {
			case telnetIAC:
				out = append(out, b)
				t.state = tnData
			case telnetDO, telnetDONT, telnetWILL, telnetWONT:
				t.cmd, t.state = b, tnOption
			case telnetSB:
				t.state = tnSub
			default:
				t.state = tnData
			}
		case tnOption:
			t.answer(t.cmd, b)
			t.state = tnData
		case tnSub:
			if b == telnetIAC {
				t.state = tnSubIAC
			}
		case tnSubIAC:
			if b == telnetSE {
				t.state = tnData
			} else {
				t.state = tnSub
			}
		}
	}
	return out
}

func (t *telnet) answer(cmd, option byte) {
	var reply byte
	switch cmd {
	case telnetDO:
		reply = telnetWONT
		if option == optSGA {
			reply = telnetWILL
		}
	case telnetWILL:
		reply = telnetDONT
		if option == optEcho || option == optSGA {
			reply = telnetDO
		}
	default:
		return
	}
	_, _ = t.w.Write([]byte{telnetIAC, reply, option})
}
