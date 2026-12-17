package docker

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"sync"
	"testing"
)

// TestExecShell plays Docker for an interactive exec: create, start hijacked into a raw
// stream (Tty), resize.
func TestExecShell(t *testing.T) {
	var mu sync.Mutex
	var created map[string]any
	resized := ""
	path := serveUnix(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/containers/clab-dc-app1/exec":
			mu.Lock()
			_ = json.NewDecoder(r.Body).Decode(&created)
			mu.Unlock()
			_, _ = w.Write([]byte(`{"Id": "e1"}`))
		case r.Method == http.MethodPost && r.URL.Path == "/exec/e1/start":
			if r.Header.Get("Upgrade") != "tcp" {
				http.Error(w, "no upgrade", http.StatusBadRequest)
				return
			}
			conn, buffered, err := w.(http.Hijacker).Hijack()
			if err != nil {
				return
			}
			defer conn.Close()
			_, _ = buffered.WriteString("HTTP/1.1 101 UPGRADED\r\nContent-Type: application/vnd.docker.raw-stream\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n/ # ")
			_ = buffered.Flush()
			line, _ := bufio.NewReader(conn).ReadString('\r')
			_, _ = io.WriteString(conn, "echo:"+line)
		case r.Method == http.MethodPost && r.URL.Path == "/exec/e1/resize":
			mu.Lock()
			resized = r.URL.RawQuery
			mu.Unlock()
		case r.Method == http.MethodGet && r.URL.Path == "/exec/e1/json":
			_, _ = w.Write([]byte(`{"Running": false, "Pid": 4242}`))
		case r.URL.Path == "/containers/missing/exec":
			w.WriteHeader(http.StatusNotFound)
			_, _ = w.Write([]byte(`{"message": "No such container: missing"}`))
		default:
			http.NotFound(w, r)
		}
	}))
	socket := NewSocket(path)
	ctx := context.Background()
	id, err := socket.ExecCreate(ctx, "clab-dc-app1", []string{"/bin/sh"}, []string{"TERM=xterm"}, 100, 30)
	if err != nil || id != "e1" {
		t.Fatalf("create %q %v", id, err)
	}
	mu.Lock()
	if created["Tty"] != true || created["ConsoleSize"].([]any)[0].(float64) != 30 {
		t.Errorf("create body %v", created)
	}
	mu.Unlock()
	stream, err := socket.ExecAttach(ctx, id, 100, 30)
	if err != nil {
		t.Fatal(err)
	}
	prompt := make([]byte, 4)
	if _, err := io.ReadFull(stream, prompt); err != nil || string(prompt) != "/ # " {
		t.Fatalf("prompt %q %v", prompt, err)
	}
	_, _ = stream.Write([]byte("ls\r"))
	rest, _ := io.ReadAll(stream)
	if string(rest) != "echo:ls\r" {
		t.Errorf("stream %q", rest)
	}
	_ = stream.Close()
	if err := socket.ExecResize(ctx, id, 120, 40); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	if resized != "h=40&w=120" {
		t.Errorf("resize %q", resized)
	}
	mu.Unlock()
	// The shell ended with its TTY: nothing to kill.
	if err := socket.ExecKill(ctx, id); err != nil {
		t.Errorf("kill: %v", err)
	}
	if _, err := socket.ExecCreate(ctx, "missing", []string{"/bin/sh"}, nil, 80, 24); err == nil || !strings.Contains(err.Error(), "No such container") {
		t.Errorf("missing: %v", err)
	}
}
