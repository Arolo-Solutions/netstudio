package docker

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"syscall"
	"time"
)

// ExecResult is the end of a command run by ExecRun.
type ExecResult struct {
	// ExitCode is the exit code of the command.
	ExitCode int
	// Stdout and Stderr are what the command wrote, cut at MaxExecOutput bytes each.
	Stdout string
	Stderr string
}

// MaxExecOutput bounds what ExecRun keeps of each stream.
const MaxExecOutput = 1 << 20

// ErrExecOutputCut: the command wrote more than MaxExecOutput on stdout or stderr. ExecRun
// still returns the cut output and the exit code, but a caller that stores the output (a
// saved configuration) must not take it as complete.
var ErrExecOutputCut = errors.New("the command wrote more than 1 MiB: its output was cut")

// ExecRun runs cmd in container without a TTY and waits for it: the provisioning of a tool
// (lab tools, brique 2) runs the commands of the tool (user create, user token) this way. The
// command is an array: no shell runs on the host. Docker multiplexes stdout and stderr in
// frames (8-byte header: stream, 3 zero bytes, big-endian size), read here.
func (s *Socket) ExecRun(ctx context.Context, container string, cmd []string) (ExecResult, error) {
	return s.ExecRunAs(ctx, container, "", cmd)
}

// ExecRunAs is ExecRun as user (a name or uid); "" is the user of the image.
func (s *Socket) ExecRunAs(ctx context.Context, container, user string, cmd []string) (ExecResult, error) {
	body := map[string]any{"AttachStdin": false, "AttachStdout": true, "AttachStderr": true, "Tty": false, "Cmd": cmd}
	if user != "" {
		body["User"] = user
	}
	var created struct {
		ID string `json:"Id"`
	}
	if err := s.labCall(ctx, "exec create", http.MethodPost, "/containers/"+url.PathEscape(container)+"/exec", body, &created); err != nil {
		return ExecResult{}, err
	}
	if created.ID == "" {
		return ExecResult{}, fmt.Errorf("Docker exec create on %s: no id in the answer", container)
	}
	start := map[string]any{"Detach": false, "Tty": false}
	result, over, err := s.execStream(ctx, "/exec/"+url.PathEscape(created.ID)+"/start", start)
	if err != nil {
		if ctx.Err() != nil {
			// The caller gave up (a time limit): the command must not run on in the container.
			kill, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			_ = s.ExecKillTree(kill, created.ID)
			cancel()
		}
		return ExecResult{}, err
	}
	var state struct {
		ExitCode int  `json:"ExitCode"`
		Running  bool `json:"Running"`
	}
	if err := s.labCall(ctx, "exec inspect", http.MethodGet, "/exec/"+url.PathEscape(created.ID)+"/json", nil, &state); err != nil {
		return ExecResult{}, err
	}
	result.ExitCode = state.ExitCode
	if over {
		return result, fmt.Errorf("%w (exit status %d)", ErrExecOutputCut, state.ExitCode)
	}
	return result, nil
}

// execStream starts an exec with a JSON body and reads its multiplexed output to the end (see
// demux): stopping at the limit would leave the command blocked on a full pipe, still running
// when it is inspected.
func (s *Socket) execStream(ctx context.Context, path string, body any) (ExecResult, bool, error) {
	var buf bytes.Buffer
	if err := jsonEncode(&buf, body); err != nil {
		return ExecResult{}, false, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://docker"+path, &buf)
	if err != nil {
		return ExecResult{}, false, err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := s.stream.Do(req)
	if err != nil {
		return ExecResult{}, false, fmt.Errorf("Docker does not answer on %s: %w", s.Path, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		data, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
		return ExecResult{}, false, &StatusError{Call: "exec start", Status: resp.StatusCode, Message: dockerMessage(data)}
	}
	result, over, err := demux(resp.Body)
	if err != nil {
		return ExecResult{}, false, fmt.Errorf("Docker exec start: %w", err)
	}
	return result, over, nil
}

// demux reads a multiplexed stream to its end and splits it into stdout (stream 1) and stderr
// (stream 2), each cut at MaxExecOutput bytes; over says that a stream was cut. A frame cut
// short keeps what came.
func demux(r io.Reader) (result ExecResult, over bool, err error) {
	var stdout, stderr bytes.Buffer
	head := make([]byte, 8)
	for {
		if _, err := io.ReadFull(r, head); err != nil {
			if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
				break
			}
			return ExecResult{}, false, err
		}
		size := int64(binary.BigEndian.Uint32(head[4:8]))
		target := &stdout
		if head[0] == 2 {
			target = &stderr
		}
		keep := min(size, int64(max(MaxExecOutput-target.Len(), 0)))
		_, err := io.CopyN(target, r, keep)
		if err == nil && keep < size {
			over = true
			_, err = io.CopyN(io.Discard, r, size-keep)
		}
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return ExecResult{}, false, err
		}
	}
	return ExecResult{Stdout: stdout.String(), Stderr: stderr.String()}, over, nil
}

func jsonEncode(w io.Writer, v any) error {
	return json.NewEncoder(w).Encode(v)
}

// ExecKillTree ends the command of exec id and every process it started (SIGKILL), when it
// still runs: a shell killed alone leaves its children running in the container. The Pid of
// GET /exec/<id>/json is the one of the host, where the daemon runs as root.
func (s *Socket) ExecKillTree(ctx context.Context, id string) error {
	var state struct {
		Running bool `json:"Running"`
		Pid     int  `json:"Pid"`
	}
	if err := s.labCall(ctx, "exec inspect", http.MethodGet, "/exec/"+url.PathEscape(id)+"/json", nil, &state); err != nil {
		return err
	}
	if !state.Running || state.Pid <= 1 {
		return nil
	}
	// Stop the shell first so that it starts nothing more, then its processes.
	_ = syscall.Kill(state.Pid, syscall.SIGSTOP)
	for _, pid := range descendants(state.Pid) {
		_ = syscall.Kill(pid, syscall.SIGKILL)
	}
	_ = syscall.Kill(state.Pid, syscall.SIGKILL)
	return nil
}
