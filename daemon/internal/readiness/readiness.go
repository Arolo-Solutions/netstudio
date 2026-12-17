// Package readiness tells when the nodes of a lab are ready to use: the
// SSH probe of each running node, and the tracker that decides whether the daemon reports
// readiness every 30 s (a node booting or not answering SSH yet) or leaves it to the
// 5-minute inventory.
package readiness

import (
	"context"
	"io"
	"net"
	"strconv"
	"sync"
	"time"
)

// Limits of the probe and of the fast cadence.
const (
	// Port is the SSH port probed on the management address of each node.
	Port = 22
	// Timeout bounds one probe: the TCP connection and the banner read together.
	Timeout = 3 * time.Second
	// MaxBanner is the most bytes read from the port (RFC 4253: the identification line
	// is at most 255 bytes).
	MaxBanner = 255
	// Parallel is the most probes at a time.
	Parallel = 20
	// Interval is the cadence of the readiness report while a node is not ready.
	Interval = 30 * time.Second
	// Window is how long a node that stays not ready keeps the fast cadence going, from the
	// first report that saw it so: after it, only the inventory probes it again (an app
	// without SSH, a node that never boots).
	Window = 30 * time.Minute
)

// Prober opens a TCP connection to port 22 of each address and reads its banner: the node is
// SSH ready when the banner starts with "SSH-". Zero values take the defaults above.
type Prober struct {
	// Port overrides Port (tests listen on a free local port).
	Port int
	// Timeout overrides Timeout.
	Timeout time.Duration
	// Parallel overrides Parallel.
	Parallel int
	// Dial overrides the dialer (nil: net.Dialer).
	Dial func(ctx context.Context, network, address string) (net.Conn, error)
}

// Probe probes each address, at most Parallel at a time, and returns whether each answered
// with an SSH banner. Addresses that repeat are probed once.
func (p *Prober) Probe(ctx context.Context, addrs []string) map[string]bool {
	return p.each(ctx, addrs, p.probe)
}

// Open opens a TCP connection to each "host:port" target, at most Parallel at a time, and
// returns whether each accepted it within the timeout: the check of the management services
// of the nodes. Nothing is read or sent.
func (p *Prober) Open(ctx context.Context, targets []string) map[string]bool {
	return p.each(ctx, targets, p.open)
}

// each runs check on each item, at most Parallel at a time; items that repeat run once.
func (p *Prober) each(ctx context.Context, addrs []string, check func(context.Context, string) bool) map[string]bool {
	parallel := p.Parallel
	if parallel <= 0 {
		parallel = Parallel
	}
	out := make(map[string]bool, len(addrs))
	var mu sync.Mutex
	var wg sync.WaitGroup
	slots := make(chan struct{}, parallel)
	for _, addr := range addrs {
		mu.Lock()
		_, seen := out[addr]
		out[addr] = false
		mu.Unlock()
		if seen {
			continue
		}
		select {
		case slots <- struct{}{}:
		case <-ctx.Done():
			wg.Wait()
			return out
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			defer func() { <-slots }()
			ready := check(ctx, addr)
			mu.Lock()
			out[addr] = ready
			mu.Unlock()
		}()
	}
	wg.Wait()
	return out
}

// probe connects to addr and reports whether it sends an SSH banner within the timeout.
func (p *Prober) probe(ctx context.Context, addr string) bool {
	timeout := p.Timeout
	if timeout <= 0 {
		timeout = Timeout
	}
	port := p.Port
	if port <= 0 {
		port = Port
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	dial := p.Dial
	if dial == nil {
		dial = (&net.Dialer{}).DialContext
	}
	conn, err := dial(ctx, "tcp", net.JoinHostPort(addr, strconv.Itoa(port)))
	if err != nil {
		return false
	}
	defer conn.Close()
	if deadline, ok := ctx.Deadline(); ok {
		_ = conn.SetReadDeadline(deadline)
	}
	return IsBanner(conn)
}

// open connects to the "host:port" target within the timeout.
func (p *Prober) open(ctx context.Context, target string) bool {
	timeout := p.Timeout
	if timeout <= 0 {
		timeout = Timeout
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	dial := p.Dial
	if dial == nil {
		dial = (&net.Dialer{}).DialContext
	}
	conn, err := dial(ctx, "tcp", target)
	if err != nil {
		return false
	}
	_ = conn.Close()
	return true
}

// IsBanner reads at most MaxBanner bytes from r, until a line ends or r stops, and reports
// whether they start with "SSH-".
func IsBanner(r io.Reader) bool {
	buf := make([]byte, MaxBanner)
	n := 0
	for n < len(buf) {
		m, err := r.Read(buf[n:])
		n += m
		if n >= 4 || err != nil {
			break
		}
	}
	return n >= 4 && string(buf[:4]) == "SSH-"
}

// Tracker keeps, per container, when a report first saw it not ready, so that the fast
// cadence stops once every node is ready or has been waited for Window.
type Tracker struct {
	// Window overrides Window.
	Window time.Duration
	// Now overrides time.Now (tests).
	Now func() time.Time

	mu    sync.Mutex
	first map[string]time.Time
}

// Node is what the tracker needs of one container of a report.
type Node struct {
	ID       string
	Running  bool
	Booting  bool
	Probed   bool
	SSHReady bool
}

// Ready reports whether the node is up for this check: running, its health not starting or
// unhealthy, and SSH answering when it was probed.
func (n Node) Ready() bool {
	return n.Running && !n.Booting && (!n.Probed || n.SSHReady)
}

// Pending records the nodes of a report and returns whether a node is not ready yet and was
// first seen so less than Window ago: the fast cadence goes on. Containers not running, ready
// or gone are forgotten (a node that stops being ready later starts a new window).
func (t *Tracker) Pending(nodes []Node) bool {
	window := t.Window
	if window <= 0 {
		window = Window
	}
	now := time.Now()
	if t.Now != nil {
		now = t.Now()
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	seen := make(map[string]time.Time, len(nodes))
	pending := false
	for _, n := range nodes {
		if !n.Running || n.Ready() {
			continue
		}
		first, ok := t.first[n.ID]
		if !ok {
			first = now
		}
		seen[n.ID] = first
		if now.Sub(first) < window {
			pending = true
		}
	}
	t.first = seen
	return pending
}
