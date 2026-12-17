package docker

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"syscall"
	"time"
)

// Interactive exec in a container, for the web terminal of the apps: a command with
// a TTY whose stream is the hijacked connection of POST /exec/<id>/start. With a TTY Docker
// sends the raw stream, not the multiplexed stdout/stderr frames.

// ExecCreate prepares cmd in container with a TTY of cols x rows and returns the exec id.
// The command and its environment are given as arrays: no shell runs on the host.
func (s *Socket) ExecCreate(ctx context.Context, container string, cmd, env []string, cols, rows int) (string, error) {
	body := map[string]any{
		"AttachStdin": true, "AttachStdout": true, "AttachStderr": true,
		"Tty": true, "Cmd": cmd, "Env": env, "ConsoleSize": []int{rows, cols},
	}
	var out struct {
		ID string `json:"Id"`
	}
	path := "/containers/" + url.PathEscape(container) + "/exec"
	if err := s.labCall(ctx, "exec create", http.MethodPost, path, body, &out); err != nil {
		return "", err
	}
	if out.ID == "" {
		return "", fmt.Errorf("Docker exec create on %s: no id in the answer", container)
	}
	return out.ID, nil
}

// ExecAttach starts exec id and returns its stream: what is read is the output of the
// command, what is written its input; closing it ends the attachment (the command gets a
// hang-up). ctx bounds the start only.
func (s *Socket) ExecAttach(ctx context.Context, id string, cols, rows int) (io.ReadWriteCloser, error) {
	conn, err := (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "unix", s.Path)
	if err != nil {
		return nil, fmt.Errorf("Docker does not answer on %s: %w", s.Path, err)
	}
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer stop()
	body, _ := json.Marshal(map[string]any{"Detach": false, "Tty": true, "ConsoleSize": []int{rows, cols}})
	req, err := http.NewRequest(http.MethodPost, "http://docker/exec/"+url.PathEscape(id)+"/start", bytes.NewReader(body))
	if err != nil {
		_ = conn.Close()
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Connection", "Upgrade")
	req.Header.Set("Upgrade", "tcp")
	if err := req.Write(conn); err != nil {
		_ = conn.Close()
		return nil, fmt.Errorf("Docker exec start: %w", err)
	}
	reader := bufio.NewReader(conn)
	resp, err := http.ReadResponse(reader, req)
	if err != nil {
		_ = conn.Close()
		return nil, fmt.Errorf("Docker exec start: %w", err)
	}
	if resp.StatusCode != http.StatusSwitchingProtocols && resp.StatusCode != http.StatusOK {
		data, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		_ = conn.Close()
		return nil, &StatusError{Call: "exec start", Status: resp.StatusCode, Message: dockerMessage(data)}
	}
	if !stop() {
		_ = conn.Close()
		return nil, ctx.Err()
	}
	return &hijacked{Conn: conn, reader: reader}, nil
}

// ExecResize sets the TTY size of exec id.
func (s *Socket) ExecResize(ctx context.Context, id string, cols, rows int) error {
	path := "/exec/" + url.PathEscape(id) + "/resize?h=" + strconv.Itoa(rows) + "&w=" + strconv.Itoa(cols)
	return s.labCall(ctx, "exec resize", http.MethodPost, path, nil, nil)
}

// ExecKill ends the command of exec id when it still runs: SIGHUP, as a terminal hang-up,
// then SIGKILL a second later. The Pid that GET /exec/<id>/json gives is the one of the host
// (the daemon runs as root there); Docker has no call to stop an exec.
func (s *Socket) ExecKill(ctx context.Context, id string) error {
	for _, signal := range []syscall.Signal{syscall.SIGHUP, syscall.SIGKILL} {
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
		_ = syscall.Kill(state.Pid, signal)
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(time.Second):
		}
	}
	return nil
}

// ContainerAddress returns the address of container name (the containers named so, any
// state): the one of its only network, else of the first by name.
func (s *Socket) ContainerAddress(ctx context.Context, name string) (string, error) {
	containers, err := s.ContainerList(ctx, map[string]string{"containerlab": ""})
	if err != nil {
		return "", err
	}
	for _, c := range containers {
		if c.Name != name {
			continue
		}
		if address := firstAddress(c.Networks); address != "" {
			return address, nil
		}
		return "", fmt.Errorf("container %s has no address", name)
	}
	return "", fmt.Errorf("no container %s on the host", name)
}

// firstAddress is the address of the first network, by name, that has one.
func firstAddress(networks map[string]string) string {
	best, address := "", ""
	for name, ip := range networks {
		if ip != "" && (address == "" || name < best) {
			best, address = name, ip
		}
	}
	return address
}

// hijacked is the stream of an exec: reads go through the buffer that read the answer.
type hijacked struct {
	net.Conn
	reader *bufio.Reader
}

func (h *hijacked) Read(p []byte) (int, error) { return h.reader.Read(p) }
