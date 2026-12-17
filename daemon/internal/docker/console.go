package docker

import (
	"bufio"
	"context"
	"encoding/binary"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"time"
)

// What the serial console of a vrnetlab node needs from Docker:
// where the container is (its process, its address) and its output since it started, which
// holds what the launch script read on the console while it booted the VM.

// ContainerRun is the state of a container the console needs.
type ContainerRun struct {
	Running bool
	// Pid is the main process of the container on the host (its network namespace).
	Pid int
	// Address is the address of its first network, by name ("" when none).
	Address   string
	StartedAt time.Time
	// Health is the Docker health status ("starting", "healthy", "unhealthy"), "" without a
	// healthcheck: vrnetlab says healthy once its launch script is done with the console.
	Health string
	// Tty says the container has a TTY: its logs are then the raw stream, not frames.
	Tty bool
}

// ContainerRunState calls GET /containers/<id>/json.
func (s *Socket) ContainerRunState(ctx context.Context, container string) (ContainerRun, error) {
	var out struct {
		State struct {
			Running   bool   `json:"Running"`
			Pid       int    `json:"Pid"`
			StartedAt string `json:"StartedAt"`
			Health    *struct {
				Status string `json:"Status"`
			} `json:"Health"`
		} `json:"State"`
		Config struct {
			Tty bool `json:"Tty"`
		} `json:"Config"`
		NetworkSettings struct {
			Networks map[string]struct {
				IPAddress string `json:"IPAddress"`
			} `json:"Networks"`
		} `json:"NetworkSettings"`
	}
	path := "/containers/" + url.PathEscape(container) + "/json"
	if err := s.labCall(ctx, "container inspect", http.MethodGet, path, nil, &out); err != nil {
		return ContainerRun{}, err
	}
	networks := map[string]string{}
	for name, network := range out.NetworkSettings.Networks {
		networks[name] = network.IPAddress
	}
	started, _ := time.Parse(time.RFC3339Nano, out.State.StartedAt)
	health := ""
	if out.State.Health != nil {
		health = out.State.Health.Status
	}
	return ContainerRun{Health: health,
		Running: out.State.Running, Pid: out.State.Pid, Address: firstAddress(networks),
		StartedAt: started, Tty: out.Config.Tty,
	}, nil
}

// LogTail is the most lines of past output FollowLogs gives before following.
const LogTail = 5000

// FollowLogs streams the output of container since since (stdout and stderr, as written; at
// most the last LogTail lines of it), until ctx ends or the container stops. tty is the
// container's Config.Tty: without a TTY Docker frames each write (8-byte headers), which the
// reader removes.
func (s *Socket) FollowLogs(ctx context.Context, container string, since time.Time, tty bool) (io.ReadCloser, error) {
	query := url.Values{"follow": {"1"}, "stdout": {"1"}, "stderr": {"1"}, "tail": {strconv.Itoa(LogTail)}}
	if !since.IsZero() {
		query.Set("since", strconv.FormatInt(since.Unix(), 10))
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet,
		"http://docker/containers/"+url.PathEscape(container)+"/logs?"+query.Encode(), nil)
	if err != nil {
		return nil, err
	}
	resp, err := s.stream.Do(req)
	if err != nil {
		return nil, fmt.Errorf("Docker does not answer on %s: %w", s.Path, err)
	}
	if resp.StatusCode != http.StatusOK {
		data, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		_ = resp.Body.Close()
		return nil, &StatusError{Call: "logs", Status: resp.StatusCode, Message: dockerMessage(data)}
	}
	if tty {
		return resp.Body, nil
	}
	return &unframed{body: resp.Body, reader: bufio.NewReader(resp.Body)}, nil
}

// TailLogs returns the last lines of the output of container (stdout and stderr, as written),
// without following it. The caller bounds the size it keeps.
func (s *Socket) TailLogs(ctx context.Context, container string, lines int) ([]byte, error) {
	run, err := s.ContainerRunState(ctx, container)
	if err != nil {
		return nil, err
	}
	query := url.Values{"stdout": {"1"}, "stderr": {"1"}, "tail": {strconv.Itoa(lines)}}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet,
		"http://docker/containers/"+url.PathEscape(container)+"/logs?"+query.Encode(), nil)
	if err != nil {
		return nil, err
	}
	resp, err := s.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("Docker does not answer on %s: %w", s.Path, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		data, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		return nil, &StatusError{Call: "logs", Status: resp.StatusCode, Message: dockerMessage(data)}
	}
	var reader io.Reader = resp.Body
	if !run.Tty {
		reader = &unframed{body: resp.Body, reader: bufio.NewReader(resp.Body)}
	}
	return io.ReadAll(io.LimitReader(reader, 4<<20))
}

// unframed reads the stdout and stderr frames of a log stream as one stream.
type unframed struct {
	body   io.ReadCloser
	reader *bufio.Reader
	left   int
}

func (u *unframed) Read(p []byte) (int, error) {
	for u.left == 0 {
		var header [8]byte
		if _, err := io.ReadFull(u.reader, header[:]); err != nil {
			return 0, err
		}
		u.left = int(binary.BigEndian.Uint32(header[4:]))
	}
	n, err := u.reader.Read(p[:min(len(p), u.left)])
	u.left -= n
	return n, err
}

func (u *unframed) Close() error { return u.body.Close() }
