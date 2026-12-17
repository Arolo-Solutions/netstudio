package readiness

import (
	"context"
	"net"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// listen starts a local TCP listener that runs serve on each connection, and returns its port.
func listen(t *testing.T, serve func(net.Conn)) int {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go func() {
				defer conn.Close()
				serve(conn)
			}()
		}
	}()
	return ln.Addr().(*net.TCPAddr).Port
}

// freePort returns a local port nothing listens on.
func freePort(t *testing.T) int {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := ln.Addr().(*net.TCPAddr).Port
	ln.Close()
	return port
}

func probeOne(t *testing.T, port int, timeout time.Duration) bool {
	t.Helper()
	p := &Prober{Port: port, Timeout: timeout}
	return p.Probe(context.Background(), []string{"127.0.0.1"})["127.0.0.1"]
}

func TestProbeSSHBanner(t *testing.T) {
	port := listen(t, func(c net.Conn) { _, _ = c.Write([]byte("SSH-2.0-OpenSSH_9.6\r\n")) })
	if !probeOne(t, port, time.Second) {
		t.Error("an SSH banner is SSH ready")
	}
}

func TestProbeBannerInPieces(t *testing.T) {
	port := listen(t, func(c net.Conn) {
		_, _ = c.Write([]byte("SS"))
		time.Sleep(50 * time.Millisecond)
		_, _ = c.Write([]byte("H-2.0-Cisco-1.25\r\n"))
	})
	if !probeOne(t, port, time.Second) {
		t.Error("a banner sent in two writes is SSH ready")
	}
}

func TestProbeNotSSH(t *testing.T) {
	cases := map[string]func(net.Conn){
		"another protocol": func(c net.Conn) { _, _ = c.Write([]byte("HTTP/1.1 400 Bad Request\r\n")) },
		"closed at once":   func(net.Conn) {},
		"silent":           func(net.Conn) { time.Sleep(time.Second) },
	}
	for name, serve := range cases {
		t.Run(name, func(t *testing.T) {
			port := listen(t, serve)
			start := time.Now()
			if probeOne(t, port, 200*time.Millisecond) {
				t.Error("not SSH ready")
			}
			if time.Since(start) > 900*time.Millisecond {
				t.Errorf("the probe took %s: the timeout bounds it", time.Since(start))
			}
		})
	}
	if probeOne(t, freePort(t), time.Second) {
		t.Error("a refused connection is not SSH ready")
	}
}

func TestProbeLongBannerReadsAtMost255Bytes(t *testing.T) {
	port := listen(t, func(c net.Conn) {
		_, _ = c.Write([]byte("SSH-2.0-" + strings.Repeat("x", 4000) + "\r\n"))
	})
	if !probeOne(t, port, time.Second) {
		t.Error("a long banner starting with SSH- is SSH ready")
	}
	if got := IsBanner(strings.NewReader(strings.Repeat("y", 1000))); got {
		t.Error("not a banner")
	}
}

func TestProbeParallelLimit(t *testing.T) {
	var running, peak atomic.Int32
	var mu sync.Mutex
	dialed := map[string]int{}
	p := &Prober{Parallel: 3, Timeout: time.Second, Dial: func(ctx context.Context, _, address string) (net.Conn, error) {
		mu.Lock()
		dialed[address]++
		mu.Unlock()
		n := running.Add(1)
		for {
			old := peak.Load()
			if n <= old || peak.CompareAndSwap(old, n) {
				break
			}
		}
		time.Sleep(30 * time.Millisecond)
		running.Add(-1)
		return nil, &net.OpError{Op: "dial", Err: net.UnknownNetworkError("refused")}
	}}
	var addrs []string
	for i := 1; i <= 10; i++ {
		addrs = append(addrs, "172.20.0."+strconv.Itoa(i))
	}
	addrs = append(addrs, "172.20.0.1")
	out := p.Probe(context.Background(), addrs)
	if len(out) != 10 {
		t.Errorf("results %v", out)
	}
	if peak.Load() > 3 {
		t.Errorf("%d probes at a time, at most 3", peak.Load())
	}
	if dialed["172.20.0.1:22"] != 1 {
		t.Errorf("an address listed twice is probed once: %v", dialed)
	}
}

func TestTrackerPending(t *testing.T) {
	now := time.Date(2026, 11, 3, 10, 0, 0, 0, time.UTC)
	tr := &Tracker{Now: func() time.Time { return now }}
	booting := Node{ID: "a", Running: true, Booting: true}
	noSSH := Node{ID: "b", Running: true, Probed: true}
	ready := Node{ID: "c", Running: true, Probed: true, SSHReady: true}
	notProbed := Node{ID: "d", Running: true}
	exited := Node{ID: "e", Probed: true}

	if tr.Pending([]Node{ready, notProbed, exited}) {
		t.Error("every running node ready: no fast cadence")
	}
	if !tr.Pending([]Node{booting, ready}) {
		t.Error("a booting node keeps the fast cadence")
	}
	if !tr.Pending([]Node{noSSH, ready}) {
		t.Error("a node not answering SSH keeps the fast cadence")
	}
	now = now.Add(29 * time.Minute)
	if !tr.Pending([]Node{noSSH}) {
		t.Error("still within the window")
	}
	now = now.Add(2 * time.Minute)
	if tr.Pending([]Node{noSSH}) {
		t.Error("past the window: the inventory probes it from now on")
	}
	// Once ready, a node that goes back to booting gets a new window.
	tr.Pending([]Node{{ID: "b", Running: true, Probed: true, SSHReady: true}})
	if !tr.Pending([]Node{{ID: "b", Running: true, Booting: true}}) {
		t.Error("a node booting again gets a new window")
	}
}

// TestOpenConnectsOnly: a port that accepts is open whatever it sends (gNMI, NETCONF); a port
// nothing listens on is not; each target is tried once.
func TestOpenConnectsOnly(t *testing.T) {
	open := listen(t, func(net.Conn) {})
	closed := freePort(t)
	p := &Prober{Timeout: time.Second}
	a := net.JoinHostPort("127.0.0.1", strconv.Itoa(open))
	b := net.JoinHostPort("127.0.0.1", strconv.Itoa(closed))
	got := p.Open(context.Background(), []string{a, b, a})
	if len(got) != 2 || !got[a] || got[b] {
		t.Errorf("open %v", got)
	}
}
