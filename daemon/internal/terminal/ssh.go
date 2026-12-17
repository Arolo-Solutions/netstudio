package terminal

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	ssh_client "github.com/Arolo-Solutions/ssh-client"
	"golang.org/x/crypto/ssh"
)

// Shell is an open interactive shell on a node: its output is read, keystrokes written.
type Shell interface {
	io.Reader
	io.Writer
	// Resize sets the size of the terminal.
	Resize(cols, rows int) error
	// Close ends the shell; a blocked Read then returns.
	Close() error
}

// Opened is a shell and what opening it learned.
type Opened struct {
	Shell Shell
	// HostKey is the SHA256 fingerprint the node presented (SSH only).
	HostKey string
	// Target names what the shell runs on, for the log: "admin@172.20.20.3:22".
	Target string
}

// Opener opens the shell of a Spec.
type Opener interface {
	Open(ctx context.Context, spec Spec) (Opened, error)
}

// ContainerLister finds the address of a container when NetStudio sent none
// (docker.Socket.ContainerList).
type ContainerLister interface {
	ContainerAddress(ctx context.Context, name string) (string, error)
}

// SSH opens SSH sessions from the host to the nodes.
type SSH struct {
	// Containers resolves the address of a node whose Spec has none; nil refuses them.
	Containers ContainerLister
}

// Open dials the node, signs in with the password of the spec (then keyboard-interactive
// with the same answer, as ssh-client does), accepts and records the host key (lab images
// are rebuilt at will: NetStudio warns when it changes), and opens a shell on an
// xterm-256color PTY of the spec's size. The connection and the sign-in are bounded by the
// connect timeout of the spec and by ctx.
func (s SSH) Open(ctx context.Context, spec Spec) (Opened, error) {
	address := spec.Address
	if address == "" {
		if s.Containers == nil {
			return Opened{}, fmt.Errorf("%w: no management address for %s", ErrInvalid, spec.Node)
		}
		found, err := s.Containers.ContainerAddress(ctx, spec.Container)
		if err != nil {
			return Opened{}, fmt.Errorf("no management address for %s: %w", spec.Node, err)
		}
		address = found
	}
	hostPort := net.JoinHostPort(address, strconv.Itoa(spec.Port))
	timeout := spec.ConnectTimeout()
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	var hostKey string
	password := spec.Password
	config := &ssh.ClientConfig{
		User: spec.Username,
		Auth: []ssh.AuthMethod{
			ssh.Password(password),
			ssh.KeyboardInteractive(func(_, _ string, questions []string, _ []bool) ([]string, error) {
				answers := make([]string, len(questions))
				for i := range questions {
					answers[i] = password
				}
				return answers, nil
			}),
		},
		HostKeyCallback: func(_ string, _ net.Addr, key ssh.PublicKey) error {
			hostKey = ssh.FingerprintSHA256(key)
			return nil
		},
		Timeout: timeout,
	}
	conn, err := (&net.Dialer{Timeout: timeout}).DialContext(ctx, "tcp", hostPort)
	if err != nil {
		return Opened{}, connectError(spec, hostPort, timeout, err)
	}
	// The deadline is on the socket: a port that accepts and never speaks SSH cannot hold the
	// key exchange; the end of ctx (the user closed the terminal) closes it too.
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer stop()
	deadline, _ := ctx.Deadline()
	_ = conn.SetDeadline(deadline)
	sshConn, channels, requests, err := ssh.NewClientConn(conn, hostPort, config)
	if err != nil {
		_ = conn.Close()
		if ctx.Err() != nil {
			// The socket deadline and the end of ctx come at the same time: when the
			// AfterFunc closes the socket first, the handshake reads "use of closed network
			// connection". The cause is the end of ctx (timeout or terminal closed).
			err = ctx.Err()
		}
		return Opened{}, connectError(spec, hostPort, timeout, err)
	}
	client := ssh.NewClient(sshConn, channels, requests)
	shell, err := openShell(client, spec.Cols, spec.Rows)
	if err != nil {
		_ = client.Close()
		return Opened{}, fmt.Errorf("signed in to %s, but the node refused a shell: %w", spec.Node, err)
	}
	if !stop() || ctx.Err() != nil {
		_ = shell.Close()
		return Opened{}, connectError(spec, hostPort, timeout, ctx.Err())
	}
	_ = conn.SetDeadline(time.Time{})
	return Opened{Shell: shell, HostKey: hostKey, Target: spec.Username + "@" + hostPort}, nil
}

// openShell opens a session with a PTY and a shell on client.
func openShell(client *ssh.Client, cols, rows int) (*sshShell, error) {
	session, err := client.NewSession()
	if err != nil {
		return nil, err
	}
	modes := ssh.TerminalModes{ssh.ECHO: 1, ssh.TTY_OP_ISPEED: 38400, ssh.TTY_OP_OSPEED: 38400}
	if err := session.RequestPty("xterm-256color", rows, cols, modes); err != nil {
		_ = session.Close()
		return nil, err
	}
	stdin, err := session.StdinPipe()
	if err != nil {
		_ = session.Close()
		return nil, err
	}
	stdout, err := session.StdoutPipe()
	if err != nil {
		_ = session.Close()
		return nil, err
	}
	// With a PTY the node writes everything on stdout; a stray stderr is shown too.
	session.Stderr = io.Discard
	if err := session.Shell(); err != nil {
		_ = session.Close()
		return nil, err
	}
	shell := &sshShell{client: client, session: session, stdin: stdin, stdout: stdout, done: make(chan struct{})}
	// The settings are read here, not in the goroutine: a test that changes them does not race
	// with the keepalives of a shell opened before.
	go shell.keepalive(KeepaliveInterval, KeepaliveTimeout, KeepaliveFailures)
	return shell, nil
}

// SSH keepalives (keepalive@openssh.com, as OpenSSH's ServerAliveInterval): a node that stops
// answering KeepaliveFailures in a row, each within KeepaliveTimeout, is lost and the session
// ends instead of hanging on a dead TCP connection. Variables for the tests.
var (
	KeepaliveInterval = 20 * time.Second
	KeepaliveTimeout  = 10 * time.Second
	KeepaliveFailures = 3
)

// keepalive sends the keepalives until the shell closes; it closes a lost one.
func (s *sshShell) keepalive(interval, timeout time.Duration, maxFailures int) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	failures := 0
	for {
		select {
		case <-s.done:
			return
		case <-ticker.C:
		}
		reply := make(chan error, 1)
		go func() {
			// A reply of any kind (servers answer false to an unknown request) is a sign of life.
			_, _, err := s.client.SendRequest("keepalive@openssh.com", true, nil)
			reply <- err
		}()
		select {
		case <-s.done:
			return
		case err := <-reply:
			if err != nil {
				failures++
			} else {
				failures = 0
			}
		case <-time.After(timeout):
			failures++
		}
		if failures >= maxFailures {
			s.lost.Store(true)
			// The connection first: closing the session sends a message the dead node never
			// takes.
			_ = s.client.Close()
			_ = s.Close()
			return
		}
	}
}

// Lost says the node stopped answering the keepalives.
func (s *sshShell) Lost() bool { return s.lost.Load() }

// sshShell is a Shell over an SSH session.
type sshShell struct {
	client  *ssh.Client
	session *ssh.Session
	stdin   io.WriteCloser
	stdout  io.Reader

	done      chan struct{}
	closeOnce sync.Once
	lost      atomic.Bool
}

func (s *sshShell) Read(p []byte) (int, error)  { return s.stdout.Read(p) }
func (s *sshShell) Write(p []byte) (int, error) { return s.stdin.Write(p) }

func (s *sshShell) Resize(cols, rows int) error {
	return s.session.WindowChange(rows, cols)
}

func (s *sshShell) Close() error {
	s.closeOnce.Do(func() { close(s.done) })
	if s.lost.Load() {
		return s.client.Close()
	}
	_ = s.session.Close()
	return s.client.Close()
}

// connectError says in plain words why the SSH connection to the node failed. The kinds are
// ssh-client's (ErrAuthentication, ErrConnectionRefused, ErrUnreachable), so that callers
// sort them with errors.Is as they do for ssh-client connections.
func connectError(spec Spec, hostPort string, timeout time.Duration, err error) error {
	var netErr net.Error
	switch {
	case err != nil && strings.Contains(err.Error(), "unable to authenticate"):
		return &ssh_client.ConnectError{Kind: ssh_client.ErrAuthentication, Err: fmt.Errorf(
			"%s refused the login %q: check the credentials of the node or of its template", spec.Node, spec.Username)}
	case errors.Is(err, syscall.ECONNREFUSED):
		return &ssh_client.ConnectError{Kind: ssh_client.ErrConnectionRefused, Err: fmt.Errorf(
			"%s (%s) refused the connection: its SSH server is not started yet, or the node has none", spec.Node, hostPort)}
	case errors.Is(err, context.DeadlineExceeded), errors.As(err, &netErr) && netErr.Timeout(),
		errors.Is(err, syscall.EHOSTUNREACH), errors.Is(err, syscall.ENETUNREACH):
		return &ssh_client.ConnectError{Kind: ssh_client.ErrUnreachable, Err: fmt.Errorf(
			"%s (%s) did not answer SSH within %s", spec.Node, hostPort, timeout)}
	case errors.Is(err, context.Canceled):
		return fmt.Errorf("the terminal was closed before %s answered", spec.Node)
	default:
		return fmt.Errorf("SSH to %s (%s) failed: %w", spec.Node, hostPort, err)
	}
}
