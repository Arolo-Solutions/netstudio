package terminal

import (
	"context"
	"fmt"
	"io"
	"strings"
	"sync"
	"time"
)

// ExecDocker is what Exec needs from Docker (docker.Socket implements it).
type ExecDocker interface {
	ExecCreate(ctx context.Context, container string, cmd, env []string, cols, rows int) (string, error)
	ExecAttach(ctx context.Context, id string, cols, rows int) (io.ReadWriteCloser, error)
	ExecResize(ctx context.Context, id string, cols, rows int) error
	// ExecKill ends the command of exec id if it still runs (a shell a closed TTY left).
	ExecKill(ctx context.Context, id string) error
}

// ShellCommand is the command of an app terminal: bash when the image has it, else sh, as a
// login shell. It is fixed: nothing of the payload or of the user goes into it.
var ShellCommand = []string{"/bin/sh", "-c", "if command -v bash >/dev/null 2>&1; then exec bash -l; fi; exec sh -l"}

// Exec opens a shell in the container of an app node (docker exec with a TTY), or the CLI of
// a native node for its Console (MethodCLI: the command of the spec).
type Exec struct {
	Docker ExecDocker
}

// Open starts ShellCommand, or the command of a CLI console, in the container of the spec.
func (e Exec) Open(ctx context.Context, spec Spec) (Opened, error) {
	ctx, cancel := context.WithTimeout(ctx, spec.ConnectTimeout())
	defer cancel()
	target := spec.ContainerID
	if target == "" {
		target = spec.Container
	}
	command, what, where := ShellCommand, "a shell", "container "+spec.Container
	if spec.Method == MethodCLI {
		command, what = spec.Command, strings.Join(spec.Command, " ")
		where = what + " in container " + spec.Container
	}
	id, err := e.Docker.ExecCreate(ctx, target, command, []string{"TERM=xterm-256color"}, spec.Cols, spec.Rows)
	if err != nil {
		return Opened{}, fmt.Errorf("cannot start %s in %s: %w", what, spec.Container, err)
	}
	stream, err := e.Docker.ExecAttach(ctx, id, spec.Cols, spec.Rows)
	if err != nil {
		e.kill(id)
		return Opened{}, fmt.Errorf("cannot attach to %s in %s: %w", what, spec.Container, err)
	}
	return Opened{Shell: &execShell{docker: e.Docker, id: id, stream: stream}, Target: where}, nil
}

// execShell is a Shell over the stream of a docker exec.
type execShell struct {
	docker ExecDocker
	id     string
	stream io.ReadWriteCloser
	once   sync.Once
}

// killTimeout bounds the end of a lingering exec shell.
const killTimeout = 10 * time.Second

func (s *execShell) Read(p []byte) (int, error)  { return s.stream.Read(p) }
func (s *execShell) Write(p []byte) (int, error) { return s.stream.Write(p) }

// Close ends the attachment, then the shell if it still runs: closing a TTY exec does not
// always end its command, which would stay in the container.
func (s *execShell) Close() error {
	err := s.stream.Close()
	s.once.Do(func() { go Exec{Docker: s.docker}.kill(s.id) })
	return err
}

// kill ends the command of exec id, bounded in time (best effort).
func (e Exec) kill(id string) {
	ctx, cancel := context.WithTimeout(context.Background(), killTimeout)
	defer cancel()
	_ = e.Docker.ExecKill(ctx, id)
}

func (s *execShell) Resize(cols, rows int) error {
	ctx, cancel := context.WithTimeout(context.Background(), resizeTimeout)
	defer cancel()
	return s.docker.ExecResize(ctx, s.id, cols, rows)
}
