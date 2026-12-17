package api

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"
)

// TestPutCaptureRetries sends the pcap again, whole, after a 503 and a 429, and stops on a
// final answer.
func TestPutCaptureRetries(t *testing.T) {
	var mu sync.Mutex
	var bodies [][]byte
	answers := []int{http.StatusServiceUnavailable, http.StatusTooManyRequests, http.StatusOK}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPut || r.URL.Path != "/daemon/v1/terminals/41/pcap" ||
			r.Header.Get("Content-Type") != "application/vnd.tcpdump.pcap" ||
			r.Header.Get("Authorization") != "Bearer 7.s" {
			t.Errorf("call %s %s %v", r.Method, r.URL.Path, r.Header)
		}
		body, _ := io.ReadAll(r.Body)
		mu.Lock()
		bodies = append(bodies, body)
		code := answers[min(len(bodies)-1, len(answers)-1)]
		mu.Unlock()
		w.WriteHeader(code)
		_, _ = w.Write([]byte(`{"code": "x", "message": "y"}`))
	}))
	defer server.Close()
	noSleep := func(context.Context, time.Duration) error { return nil }
	c := New(server.URL, Options{Sleep: noSleep})
	c.SetCredential(&Credential{DaemonID: 7, Secret: "s"})
	file := bytes.NewReader([]byte("PCAPDATA-and-more-not-sent"))
	if err := c.PutCapture(context.Background(), 41, file, 8); err != nil {
		t.Fatal(err)
	}
	if len(bodies) != 3 {
		t.Fatalf("%d attempts", len(bodies))
	}
	for _, body := range bodies {
		if string(body) != "PCAPDATA" {
			t.Errorf("body %q", body)
		}
	}

	// A final answer (409: already sent or too late) is not sent again.
	bodies, answers = nil, []int{http.StatusConflict}
	if err := c.PutCapture(context.Background(), 41, file, 8); err == nil || len(bodies) != 1 {
		t.Errorf("409: %v after %d attempts", err, len(bodies))
	}
	// At most three attempts, whatever the Attempts of the client.
	bodies, answers = nil, []int{http.StatusBadGateway}
	if err := c.PutCapture(context.Background(), 41, file, 8); err == nil || len(bodies) != 3 {
		t.Errorf("502: %v after %d attempts", err, len(bodies))
	}
}
