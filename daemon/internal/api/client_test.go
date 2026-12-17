package api

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// noSleep records the delays instead of waiting.
type noSleep struct{ delays []time.Duration }

func (n *noSleep) sleep(ctx context.Context, d time.Duration) error {
	n.delays = append(n.delays, d)
	return ctx.Err()
}

// counting answers with the statuses in order, then 200 {"host_status": "online"}.
func counting(statuses ...int) (http.Handler, *atomic.Int32) {
	var n atomic.Int32
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		i := int(n.Add(1)) - 1
		w.Header().Set(HeaderVersion, "0.1.0")
		w.Header().Set(HeaderMinDaemonVersion, "0.1.0")
		if i < len(statuses) {
			w.WriteHeader(statuses[i])
			code := "x"
			if statuses[i] == http.StatusUnauthorized {
				code = CodeUnauthorized
			}
			_, _ = w.Write([]byte(`{"code": "` + code + `", "message": "status"}`))
			return
		}
		_, _ = w.Write([]byte(`{"host_status": "online"}`))
	}), &n
}

func TestRetryOnServerErrorsWithBackoff(t *testing.T) {
	handler, n := counting(http.StatusBadGateway, http.StatusServiceUnavailable)
	server := httptest.NewServer(handler)
	defer server.Close()
	sleeper := &noSleep{}
	c := New(server.URL, Options{Sleep: sleeper.sleep, Backoff: Backoff{Base: time.Second, Max: 4 * time.Second}})

	out, err := c.Heartbeat(context.Background(), HeartbeatRequest{})
	if err != nil || out.HostStatus != "online" {
		t.Fatalf("heartbeat: %+v, %v", out, err)
	}
	if n.Load() != 3 {
		t.Errorf("%d requests, want 3", n.Load())
	}
	if len(sleeper.delays) != 2 {
		t.Fatalf("delays %v, want 2", sleeper.delays)
	}
	if d := sleeper.delays[0]; d < 500*time.Millisecond || d > time.Second {
		t.Errorf("first delay %v, want between 0.5 s and 1 s", d)
	}
	if d := sleeper.delays[1]; d < time.Second || d > 2*time.Second {
		t.Errorf("second delay %v, want between 1 s and 2 s", d)
	}
}

func TestNoRetryOnClientErrors(t *testing.T) {
	handler, n := counting(http.StatusConflict)
	server := httptest.NewServer(handler)
	defer server.Close()
	c := New(server.URL, Options{Sleep: (&noSleep{}).sleep})

	_, err := c.Claim(context.Background(), 41)
	if StatusOf(err) != http.StatusConflict || n.Load() != 1 {
		t.Fatalf("claim: %v after %d requests, want one 409", err, n.Load())
	}
}

func TestEnrollIsSentOnce(t *testing.T) {
	handler, n := counting(http.StatusBadGateway)
	server := httptest.NewServer(handler)
	defer server.Close()
	c := New(server.URL, Options{Sleep: (&noSleep{}).sleep})

	if _, err := c.Enroll(context.Background(), EnrollRequest{Token: "t"}); StatusOf(err) != 502 {
		t.Fatalf("enroll: %v, want 502", err)
	}
	if n.Load() != 1 {
		t.Errorf("%d requests, want 1", n.Load())
	}
}

func TestGiveUpAfterAttempts(t *testing.T) {
	handler, n := counting(500, 500, 500, 500, 500, 500)
	server := httptest.NewServer(handler)
	defer server.Close()
	c := New(server.URL, Options{Sleep: (&noSleep{}).sleep, Attempts: 3})

	if _, err := c.Heartbeat(context.Background(), HeartbeatRequest{}); StatusOf(err) != 500 {
		t.Fatalf("heartbeat: %v, want 500", err)
	}
	if n.Load() != 3 {
		t.Errorf("%d requests, want 3", n.Load())
	}
}

func TestUnauthorizedAndVersions(t *testing.T) {
	handler, _ := counting(http.StatusUnauthorized)
	server := httptest.NewServer(handler)
	defer server.Close()
	var seen []Versions
	c := New(server.URL, Options{OnVersions: func(v Versions) { seen = append(seen, v) }})

	_, err := c.Heartbeat(context.Background(), HeartbeatRequest{})
	if !IsUnauthorized(err) {
		t.Fatalf("heartbeat: %v, want 401", err)
	}
	if _, err := c.Heartbeat(context.Background(), HeartbeatRequest{}); err != nil {
		t.Fatal(err)
	}
	if len(seen) != 1 || seen[0] != (Versions{Server: "0.1.0", MinDaemon: "0.1.0"}) {
		t.Errorf("OnVersions calls %+v, want one with 0.1.0", seen)
	}
}

func TestNetworkErrorIsRetried(t *testing.T) {
	server := httptest.NewServer(http.NotFoundHandler())
	url := server.URL
	server.Close() // nothing listens any more
	sleeper := &noSleep{}
	c := New(url, Options{Sleep: sleeper.sleep, Attempts: 2})

	_, err := c.NextJob(context.Background(), 0)
	var apiErr *Error
	if err == nil || errors.As(err, &apiErr) {
		t.Fatalf("next job: %v, want a network error", err)
	}
	if len(sleeper.delays) != 1 {
		t.Errorf("delays %v, want one retry", sleeper.delays)
	}
}

func TestErrorPageIsKeptAsMessage(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "<html>bad gateway</html>", http.StatusBadGateway)
	}))
	defer server.Close()
	c := New(server.URL, Options{Attempts: 1})

	_, err := c.Heartbeat(context.Background(), HeartbeatRequest{})
	var apiErr *Error
	if !errors.As(err, &apiErr) || apiErr.Code != "bad_gateway" || apiErr.Message != "<html>bad gateway</html>" {
		t.Fatalf("error %#v", err)
	}
}

func TestBackoffDelayIsCapped(t *testing.T) {
	b := Backoff{Base: time.Second, Max: 8 * time.Second}
	for attempt := 0; attempt < 40; attempt++ {
		if d := b.Delay(attempt); d > 8*time.Second || d < 0 {
			t.Fatalf("attempt %d: delay %v", attempt, d)
		}
	}
	if d := b.Delay(10); d < 4*time.Second {
		t.Errorf("late delay %v, want at least half of the cap", d)
	}
}

func TestDownloadArchiveResumes(t *testing.T) {
	archive := []byte("0123456789abcdefghij")
	var ranges []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/daemon/v1/images/3/archive" || r.Header.Get("Authorization") != "Bearer 7.s" {
			t.Errorf("request %s %s", r.URL.Path, r.Header.Get("Authorization"))
		}
		ranges = append(ranges, r.Header.Get("Range"))
		switch r.Header.Get("Range") {
		case "":
			_, _ = w.Write(archive)
		case "bytes=12-":
			w.Header().Set("Content-Range", "bytes 12-19/20")
			w.WriteHeader(http.StatusPartialContent)
			_, _ = w.Write(archive[12:])
		default:
			w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
			_, _ = w.Write([]byte(`{"code": "range_not_satisfiable", "message": "outside"}`))
		}
	}))
	defer server.Close()
	c := New(server.URL, Options{})
	c.SetCredential(&Credential{DaemonID: 7, Secret: "s"})
	ctx := context.Background()

	var whole bytes.Buffer
	d, err := c.DownloadArchive(ctx, 3, 0, &whole)
	if err != nil || d.Status != http.StatusOK || d.Written != 20 || d.Size != 20 || whole.String() != string(archive) {
		t.Fatalf("whole: %+v %v %q", d, err, whole.String())
	}
	part := bytes.NewBuffer(append([]byte(nil), archive[:12]...))
	d, err = c.DownloadArchive(ctx, 3, 12, part)
	if err != nil || d.Status != http.StatusPartialContent || d.Written != 8 || d.Size != 20 || part.String() != string(archive) {
		t.Fatalf("resume: %+v %v %q", d, err, part.String())
	}
	_, err = c.DownloadArchive(ctx, 3, 50, io.Discard)
	if StatusOf(err) != http.StatusRequestedRangeNotSatisfiable {
		t.Fatalf("past the end: %v", err)
	}
	if got := strings.Join(ranges, ","); got != ",bytes=12-,bytes=50-" {
		t.Errorf("ranges %q", got)
	}
}

// restartBuffer is a buffer that counts its restarts.
type restartBuffer struct {
	bytes.Buffer
	restarts int
}

func (b *restartBuffer) Restart() error {
	b.restarts++
	b.Reset()
	return nil
}

func TestDownloadArchiveRestartsOnWhole(t *testing.T) {
	archive := []byte("0123456789")
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(archive) // ignores Range
	}))
	defer server.Close()
	c := New(server.URL, Options{})
	buf := &restartBuffer{}
	buf.WriteString("01234")
	d, err := c.DownloadArchive(context.Background(), 3, 5, buf)
	if err != nil || d.Status != http.StatusOK || buf.restarts != 1 || buf.String() != string(archive) {
		t.Fatalf("%+v %v restarts %d %q", d, err, buf.restarts, buf.String())
	}
}

// TestVersionsFromAnOlderServer: a server older than the rename sends only the
// X-NetStudio-Min-Agent-Version header; the new header wins when both are there.
func TestVersionsFromAnOlderServer(t *testing.T) {
	for _, tc := range []struct {
		headers map[string]string
		want    string
	}{
		{map[string]string{HeaderMinAgentVersion: "0.1.0"}, "0.1.0"},
		{map[string]string{HeaderMinAgentVersion: "0.1.0", HeaderMinDaemonVersion: "0.2.0"}, "0.2.0"},
	} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set(HeaderVersion, "0.2.0")
			for k, v := range tc.headers {
				w.Header().Set(k, v)
			}
			_, _ = w.Write([]byte(`{"host_status": "online"}`))
		}))
		var seen []Versions
		c := New(server.URL, Options{OnVersions: func(v Versions) { seen = append(seen, v) }})
		if _, err := c.Heartbeat(context.Background(), HeartbeatRequest{}); err != nil {
			t.Fatal(err)
		}
		server.Close()
		if len(seen) != 1 || seen[0].MinDaemon != tc.want {
			t.Errorf("headers %v: OnVersions %+v, want min %s", tc.headers, seen, tc.want)
		}
	}
}

// TestUnauthorizedOnlyFromNetStudio: a 401 stops the daemon for good, so only NetStudio's own
// answer counts as a refused credential. A 401 page of a proxy or of a maintenance page is
// sent again like a server error.
func TestUnauthorizedOnlyFromNetStudio(t *testing.T) {
	var n atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if n.Add(1) <= 2 {
			w.Header().Set("Content-Type", "text/html")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte("<html>401 Authorization Required</html>"))
			return
		}
		_, _ = w.Write([]byte(`{"host_status": "online"}`))
	}))
	defer server.Close()
	c := New(server.URL, Options{Sleep: (&noSleep{}).sleep})

	out, err := c.Heartbeat(context.Background(), HeartbeatRequest{})
	if err != nil || out.HostStatus != "online" || n.Load() != 3 {
		t.Fatalf("heartbeat: %+v, %v after %d requests, want online after 3", out, err, n.Load())
	}

	for name, tc := range map[string]struct {
		body string
		want bool
	}{
		"netstudio":  {`{"code": "unauthorized", "message": "Unknown or revoked daemon credential."}`, true},
		"proxy page": {"<html>401 Authorization Required</html>", false},
		"empty":      {"", false},
		"other json": {`{"error": "unauthorized"}`, false},
		"other code": {`{"code": "token_invalid", "message": "x"}`, false},
	} {
		err := answerError(http.StatusUnauthorized, []byte(tc.body))
		if IsUnauthorized(err) != tc.want || IsRetryable(err) == tc.want {
			t.Errorf("%s: unauthorized %v, retryable %v, want unauthorized %v", name, IsUnauthorized(err), IsRetryable(err), tc.want)
		}
	}
}

// TestDownloadStallIsCut: a download that receives nothing for DownloadIdle is cut, with what
// it wrote, so that the caller resumes it (a retryable error) instead of holding a transfer
// slot for ever. A stall before the headers is cut the same way.
func TestDownloadStallIsCut(t *testing.T) {
	release := make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/daemon/v1/images/4/archive" {
			<-release // nothing at all, not even the headers
			return
		}
		w.Header().Set("Content-Length", "100")
		_, _ = w.Write([]byte("0123456789"))
		w.(http.Flusher).Flush()
		<-release
	}))
	defer server.Close()
	defer close(release) // before the server closes: it waits for its handlers
	c := New(server.URL, Options{DownloadIdle: 100 * time.Millisecond})

	for id, written := range map[int64]int64{3: 10, 4: 0} {
		done := make(chan struct{})
		var d Download
		var err error
		go func() {
			defer close(done)
			d, err = c.DownloadArchive(context.Background(), id, 0, io.Discard)
		}()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Fatalf("archive %d: the stalled download is still waiting", id)
		}
		if err == nil || !IsRetryable(err) || !strings.Contains(err.Error(), "nothing received for 100ms") || d.Written != written {
			t.Errorf("archive %d: wrote %d, %v", id, d.Written, err)
		}
	}
}

func TestVolumeArchivePaths(t *testing.T) {
	var calls []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls = append(calls, r.Method+" "+r.URL.RequestURI()+" "+r.Header.Get("Range"))
		switch r.Method {
		case http.MethodPost:
			_, _ = w.Write([]byte(`{"status": "receiving", "received_bytes": 0, "chunk_size": 4}`))
		case http.MethodPut:
			body, _ := io.ReadAll(r.Body)
			_, _ = fmt.Fprintf(w, `{"status": "verifying", "received_bytes": %d, "chunk_size": 4}`, len(body))
		default:
			_, _ = w.Write([]byte("tar"))
		}
	}))
	defer server.Close()
	c := New(server.URL, Options{})
	c.SetCredential(&Credential{DaemonID: 7, Secret: "s"})
	ctx := context.Background()

	state, err := c.StartVolumeUpload(ctx, 5, 4)
	if err != nil || state.Status != "receiving" || state.ChunkSize != 4 {
		t.Fatalf("start: %+v %v", state, err)
	}
	state, err = c.PutVolumeChunk(ctx, 5, 0, strings.NewReader("abcd"), 4)
	if err != nil || state.Status != "verifying" || state.ReceivedBytes != 4 {
		t.Fatalf("chunk: %+v %v", state, err)
	}
	var got bytes.Buffer
	if _, err := c.DownloadVolumeArchive(ctx, 5, 2, &got); err != nil || got.String() != "tar" {
		t.Fatalf("download: %v %q", err, got.String())
	}
	want := "POST /daemon/v1/volume-archives/5 ,PUT /daemon/v1/volume-archives/5?offset=0 ,GET /daemon/v1/volume-archives/5 bytes=2-"
	if strings.Join(calls, ",") != want {
		t.Errorf("calls\n%s\nwant\n%s", strings.Join(calls, ","), want)
	}
}
