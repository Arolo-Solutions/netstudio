package docker

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"testing"
)

func frame(stream byte, text string) []byte {
	head := make([]byte, 8)
	head[0] = stream
	binary.BigEndian.PutUint32(head[4:], uint32(len(text)))
	return append(head, text...)
}

func TestExecRun(t *testing.T) {
	var created map[string]any
	path := serveUnix(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/containers/clab-dc-app1/exec":
			_ = json.NewDecoder(r.Body).Decode(&created)
			_, _ = w.Write([]byte(`{"Id": "e7"}`))
		case r.Method == http.MethodPost && r.URL.Path == "/exec/e7/start":
			var out bytes.Buffer
			out.Write(frame(1, "tok"))
			out.Write(frame(2, "warning\n"))
			out.Write(frame(1, "en\n"))
			_, _ = w.Write(out.Bytes())
		case r.Method == http.MethodGet && r.URL.Path == "/exec/e7/json":
			_, _ = w.Write([]byte(`{"Running": false, "ExitCode": 3}`))
		case r.URL.Path == "/containers/missing/exec":
			w.WriteHeader(http.StatusNotFound)
			_, _ = w.Write([]byte(`{"message": "No such container: missing"}`))
		default:
			http.NotFound(w, r)
		}
	}))
	socket := NewSocket(path)
	result, err := socket.ExecRun(context.Background(), "clab-dc-app1", []string{"prelude-collector", "user", "token"})
	if err != nil {
		t.Fatal(err)
	}
	if result.Stdout != "token\n" || result.Stderr != "warning\n" || result.ExitCode != 3 {
		t.Errorf("result %+v", result)
	}
	if created["Tty"] != false || created["AttachStdin"] != false {
		t.Errorf("create body %v: no TTY, no stdin", created)
	}
	if _, ok := created["User"]; ok {
		t.Errorf("create body %v: the user of the image", created)
	}
	cmd, _ := created["Cmd"].([]any)
	if len(cmd) != 3 || cmd[0] != "prelude-collector" {
		t.Errorf("cmd %v", cmd)
	}
	if _, err := socket.ExecRunAs(context.Background(), "clab-dc-app1", "0", []string{"cli", "show", "conf"}); err != nil {
		t.Fatal(err)
	}
	if created["User"] != "0" {
		t.Errorf("create body %v: User 0", created)
	}
	_, err = socket.ExecRun(context.Background(), "missing", []string{"true"})
	if !errors.Is(err, ErrNotFound) {
		t.Errorf("missing container: %v", err)
	}
}

func TestDemux(t *testing.T) {
	// A frame cut short keeps what came; a header alone gives nothing; a long stream is cut,
	// read to its end, and says so.
	cut := frame(1, "abcdef")[:11]
	if r, over, err := demux(bytes.NewReader(cut)); r.Stdout != "abc" || over || err != nil {
		t.Errorf("cut frame: %q %v %v", r.Stdout, over, err)
	}
	if r, over, err := demux(bytes.NewReader([]byte{1, 0, 0})); r.Stdout != "" || r.Stderr != "" || over || err != nil {
		t.Errorf("short header: %+v %v %v", r, over, err)
	}
	long := bytes.NewReader(append(frame(1, strings.Repeat("x", MaxExecOutput+10)), frame(2, "after")...))
	if r, over, err := demux(long); len(r.Stdout) != MaxExecOutput || r.Stderr != "after" || !over || err != nil {
		t.Errorf("long output kept %d bytes, stderr %q, over %v, %v", len(r.Stdout), r.Stderr, over, err)
	}
}

// TestExecRunOutputOverTheLimit: a command that writes more than MaxExecOutput is read to its
// end (Docker is not left blocked on a full pipe), and the call fails: a cut configuration
// must not be stored as saved.
func TestExecRunOutputOverTheLimit(t *testing.T) {
	var inspected bool
	path := serveUnix(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/containers/n1/exec":
			_, _ = w.Write([]byte(`{"Id": "e8"}`))
		case r.URL.Path == "/exec/e8/start":
			// 3 MiB in 64 KiB frames, then the end of the configuration.
			for range 48 {
				_, _ = w.Write(frame(1, strings.Repeat("x", 64<<10)))
			}
			_, _ = w.Write(frame(1, "end\n"))
		case r.URL.Path == "/exec/e8/json":
			inspected = true
			_, _ = w.Write([]byte(`{"Running": false, "ExitCode": 0}`))
		default:
			http.NotFound(w, r)
		}
	}))
	result, err := NewSocket(path).ExecRun(context.Background(), "n1", []string{"cat", "config"})
	if !errors.Is(err, ErrExecOutputCut) || !strings.Contains(err.Error(), "more than 1 MiB") {
		t.Fatalf("error %v", err)
	}
	if len(result.Stdout) != MaxExecOutput || result.ExitCode != 0 || !inspected {
		t.Errorf("kept %d bytes, exit %d, inspected %v", len(result.Stdout), result.ExitCode, inspected)
	}
}
