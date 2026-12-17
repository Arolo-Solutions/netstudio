package terminal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"

	"netstudio/daemon/internal/api"
)

// Bounds and pace of the relay.
const (
	// MaxPendingOutput is the output of a session kept while NetStudio has not taken it: the
	// shell is not read beyond it, so a node that prints fast is slowed down by SSH or the
	// TTY instead of filling the memory.
	MaxPendingOutput = 256 << 10
	// MaxChunk is the most output of one session in one call.
	MaxChunk = 64 << 10
	// MaxInputQueue is the number of input chunks of a session waiting to be written.
	MaxInputQueue = 256
	// DefaultFlushDelay gathers the output of a burst (an echo, a prompt) into one call.
	DefaultFlushDelay = 20 * time.Millisecond
	// DefaultRetryDelay spaces the calls after an error.
	DefaultRetryDelay = time.Second
	// blockedDelay spaces the polls while a node does not read its input.
	blockedDelay = 200 * time.Millisecond
	// busyDelay spaces the polls NetStudio answered at once for want of a thread.
	busyDelay = time.Second
	// unlistedDelay spaces the polls while NetStudio names a session the daemon does not run
	// yet (claimed, its handler starting).
	unlistedDelay = 200 * time.Millisecond
	// endFlush bounds the sending of the last output of a session.
	endFlush = 5 * time.Second
	// resizeTimeout bounds a resize call.
	resizeTimeout = 5 * time.Second
	// readChunk is the most one read of a shell takes.
	readChunk = 32 << 10
)

// Reasons a session ends, as the user reads them.
const (
	ReasonClosed        = "closed by the user"
	ReasonNodeClosed    = "the node ended the session"
	ReasonNodeLost      = "the node stopped answering (no reply to the SSH keepalives)"
	ReasonMaxLength     = "the longest a terminal may stay open was reached"
	ReasonDaemonStopped = "the daemon stopped"
	ReasonOldServer     = "NetStudio does not relay terminals (older server): update NetStudio"
)

// Relay is the part of the daemon API the manager uses (api.Client implements it).
type Relay interface {
	TerminalPoll(ctx context.Context, req api.TerminalPollRequest) (api.TerminalPollResponse, error)
	TerminalOutput(ctx context.Context, req api.TerminalOutputRequest) (api.TerminalOutputResponse, error)
}

// Output is what a session reports in its job log (jobs.Output implements it).
type Output interface {
	Log(format string, args ...any)
}

// Result is the result of a terminal.session job (tests/contract/terminals.json).
type Result struct {
	Reason          string `json:"reason"`
	DurationSeconds int64  `json:"duration_seconds"`
	BytesIn         int64  `json:"bytes_in"`
	BytesOut        int64  `json:"bytes_out"`
	HostKey         string `json:"host_key,omitempty"`
	HostKeyChanged  bool   `json:"host_key_changed,omitempty"`
	Prompt          string `json:"prompt,omitempty"`
	// Packets, PcapBytes and PcapError are the end of a capture: tcpdump's count, the size of
	// the pcap sent to NetStudio, or why none was.
	Packets   int64  `json:"packets,omitempty"`
	PcapBytes int64  `json:"pcap_bytes,omitempty"`
	PcapError string `json:"pcap_error,omitempty"`
	// PcapTruncated says the pcap was cut at the largest size, PcapTotalBytes what tcpdump
	// wrote.
	PcapTruncated  bool  `json:"pcap_truncated,omitempty"`
	PcapTotalBytes int64 `json:"pcap_total_bytes,omitempty"`
}

// DefaultUploadGrace is how long the pcap upload of a capture goes on once the daemon stops.
const DefaultUploadGrace = 30 * time.Second

// finisher is a shell with work after its end: the pcap of a capture.
type finisher interface {
	Finish(ctx context.Context, upload CaptureUploader) CaptureResult
}

// Manager runs the terminal sessions of the host and relays them, all on one poll and one
// output call at a time.
type Manager struct {
	Relay Relay
	SSH   Opener
	// Exec opens the app shells and the CLI consoles, Console the serial consoles, Capture
	// the packet captures (the pcap goes to the Relay when it is a CaptureUploader).
	Exec    Opener
	Console Opener
	Capture Opener
	Log     *slog.Logger
	// PollWait is the wait of a poll, in seconds (default api.TerminalMaxWait).
	PollWait int
	// UploadGrace is how long a pcap upload goes on once the daemon stops (default
	// DefaultUploadGrace; tests shorten it).
	UploadGrace time.Duration
	// FlushDelay and RetryDelay tune the pace (tests shorten them).
	FlushDelay time.Duration
	RetryDelay time.Duration

	once     sync.Once
	mu       sync.Mutex
	life     context.Context
	sessions map[int64]*session
	wake     chan struct{}
	pending  chan struct{}
}

// Start runs the poll and output loops until ctx ends. Run starts them when needed. ctx is
// also the life of the daemon the pcap uploads watch (lifeCtx).
func (m *Manager) Start(ctx context.Context) {
	m.once.Do(func() {
		m.init()
		m.mu.Lock()
		m.life = ctx
		m.mu.Unlock()
		go m.pollLoop(ctx)
		go m.outputLoop(ctx)
	})
}

func (m *Manager) uploadGrace() time.Duration {
	if m.UploadGrace > 0 {
		return m.UploadGrace
	}
	return DefaultUploadGrace
}

// lifeCtx is the context Start was given: it ends when the daemon stops.
func (m *Manager) lifeCtx() context.Context {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.life == nil {
		return context.Background()
	}
	return m.life
}

func (m *Manager) init() {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.sessions == nil {
		m.sessions = map[int64]*session{}
		m.wake = make(chan struct{}, 1)
		m.pending = make(chan struct{}, 1)
	}
	if m.PollWait <= 0 || m.PollWait > api.TerminalMaxWait {
		m.PollWait = api.TerminalMaxWait
	}
	if m.FlushDelay <= 0 {
		m.FlushDelay = DefaultFlushDelay
	}
	if m.RetryDelay <= 0 {
		m.RetryDelay = DefaultRetryDelay
	}
	if m.Log == nil {
		m.Log = slog.New(slog.NewTextHandler(io.Discard, nil))
	}
}

// Run is the handler of a terminal.session job: it opens the shell of the payload, relays it
// until it ends, and returns how it went. A shell that cannot be opened fails the job with
// the reason. ctx ends the session (the daemon stops, NetStudio no longer expects the job).
func (m *Manager) Run(ctx context.Context, payload json.RawMessage, out Output) (any, error) {
	spec, err := ParseSpec(payload)
	if err != nil {
		return nil, err
	}
	m.Start(context.WithoutCancel(ctx))
	opener := m.SSH
	switch spec.Method {
	case MethodExec, MethodCLI:
		opener = m.Exec
	case MethodConsole:
		opener = m.Console
	case MethodCapture:
		opener = m.Capture
	}
	if opener == nil {
		return nil, fmt.Errorf("this daemon cannot open %s terminals", spec.Method)
	}
	s := newSession(spec)
	m.add(s)
	defer m.remove(s)
	started := time.Now()
	switch spec.Method {
	case MethodSSH:
		out.Log("Opening a terminal on %s: SSH as %s to %s", spec.Node, spec.Username, describeAddress(spec))
	case MethodConsole:
		out.Log("Opening the console of %s: serial console of container %s", spec.Node, spec.Container)
	case MethodCLI:
		out.Log("Opening the console of %s: %s in container %s", spec.Node, strings.Join(spec.Command, " "), spec.Container)
	case MethodCapture:
		out.Log("Starting a capture on %s %s, filter %q", spec.Node, spec.Interface, spec.Filter)
	default:
		out.Log("Opening a terminal on %s: shell in container %s", spec.Node, spec.Container)
	}

	// Closing the terminal while it connects stops the connection.
	openCtx, cancelOpen := context.WithCancel(ctx)
	stopOpen := context.AfterFunc(s.closeCtx, cancelOpen)
	opened, err := opener.Open(openCtx, spec)
	stopOpen()
	cancelOpen()
	if err != nil {
		if reason := s.closeReason(); reason != "" {
			return Result{Reason: reason, DurationSeconds: seconds(started)}, nil
		}
		return nil, err
	}
	result := m.relay(ctx, s, opened, out)
	if f, ok := opened.Shell.(finisher); ok {
		uploader, _ := m.Relay.(CaptureUploader)
		// The upload outlives the session and its job (NetStudio may expire the job meanwhile:
		// it still takes the pcap for a while), but not the daemon by more than shutdownUpload.
		uploadCtx, cancelUpload := context.WithCancel(context.WithoutCancel(ctx))
		stopWatch := context.AfterFunc(m.lifeCtx(), func() { time.AfterFunc(m.uploadGrace(), cancelUpload) })
		capture := f.Finish(uploadCtx, uploader)
		stopWatch()
		cancelUpload()
		result.Packets, result.PcapBytes, result.PcapError = capture.Packets, capture.PcapBytes, capture.PcapError
		result.PcapTruncated, result.PcapTotalBytes = capture.Truncated, capture.TotalBytes
		if capture.PcapError != "" {
			out.Log("Capture on %s %s: %d packets, %s", spec.Node, spec.Interface, capture.Packets, capture.PcapError)
		} else {
			out.Log("Capture on %s %s: %d packets, pcap of %d bytes sent to NetStudio", spec.Node, spec.Interface, capture.Packets, capture.PcapBytes)
		}
	}
	result.DurationSeconds = seconds(started)
	out.Log("%s on %s ended after %s: %s", spec.what(), spec.Node, time.Since(started).Round(time.Second), result.Reason)
	return result, nil
}

// relay runs an open shell until it ends and returns why.
func (m *Manager) relay(ctx context.Context, s *session, opened Opened, out Output) Result {
	result := Result{HostKey: opened.HostKey}
	if opened.HostKey != "" {
		result.HostKeyChanged = s.spec.KnownHostKey != "" && s.spec.KnownHostKey != opened.HostKey
		out.Log("Connected to %s, host key %s", opened.Target, opened.HostKey)
		if result.HostKeyChanged {
			out.Log("The host key changed since the previous session of this container (was %s)", s.spec.KnownHostKey)
		}
	} else {
		out.Log("Connected to %s", opened.Target)
	}
	s.open(opened.Shell, api.TerminalOutput{
		ID: s.spec.SessionID, State: "open", HostKey: opened.HostKey, HostKeyChanged: result.HostKeyChanged,
	})
	m.signal(m.pending)

	var watcher *login
	if s.spec.Method == MethodSSH {
		watcher = newLogin(s.spec.Kind, s.spec.Password,
			func(text string) { s.queueInput([]byte(text)) },
			func(prompt string) {
				s.mu.Lock()
				s.prompt = prompt
				s.mu.Unlock()
				out.Log("Signed in, prompt %q", prompt)
			})
		watcher.typedSince = s.typedSince
	}
	readDone := make(chan error, 1)
	go func() { readDone <- s.readLoop(watcher, func() { m.signal(m.pending) }) }()
	go s.writeLoop()

	timer := time.NewTimer(s.spec.MaxLength())
	defer timer.Stop()
	readEnded := false
	select {
	case err := <-readDone:
		readEnded = true
		result.Reason = ReasonNodeClosed
		if lost, ok := opened.Shell.(interface{ Lost() bool }); ok && lost.Lost() {
			result.Reason = ReasonNodeLost
		}
		if ender, ok := opened.Shell.(interface{ EndReason() string }); ok && ender.EndReason() != "" {
			result.Reason = ender.EndReason()
		}
		if err != nil && !errors.Is(err, io.EOF) && s.closeReason() == "" {
			m.Log.Info("terminal read ended", "session", s.spec.SessionID, "error", err)
		}
	case <-s.closeCtx.Done():
	case <-ctx.Done():
		result.Reason = ReasonDaemonStopped
	case <-timer.C:
		result.Reason = ReasonMaxLength
	}
	if reason := s.closeReason(); reason != "" {
		result.Reason = reason
	}
	s.requestClose(result.Reason)
	_ = opened.Shell.Close()
	if !readEnded {
		select {
		case <-readDone:
		case <-time.After(endFlush):
		}
	}
	// The last output (the goodbye of the node) still goes to the browser.
	m.signal(m.pending)
	s.waitFlushed(endFlush)
	result.BytesIn, result.BytesOut = s.counts()
	s.mu.Lock()
	result.Prompt = s.prompt
	s.mu.Unlock()
	return result
}

// describeAddress names the SSH target of spec for the log.
func describeAddress(spec Spec) string {
	if spec.Address != "" {
		return fmt.Sprintf("%s port %d", spec.Address, spec.Port)
	}
	return fmt.Sprintf("the address of container %s, port %d", spec.Container, spec.Port)
}

func seconds(since time.Time) int64 {
	return int64(time.Since(since).Round(time.Second) / time.Second)
}

func (m *Manager) add(s *session) {
	m.mu.Lock()
	m.sessions[s.spec.SessionID] = s
	m.mu.Unlock()
	m.signal(m.wake)
}

func (m *Manager) remove(s *session) {
	m.mu.Lock()
	if m.sessions[s.spec.SessionID] == s {
		delete(m.sessions, s.spec.SessionID)
	}
	m.mu.Unlock()
	s.requestClose(ReasonClosed)
}

func (m *Manager) get(id int64) *session {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.sessions[id]
}

// list returns the sessions, by id.
func (m *Manager) list() []*session {
	m.mu.Lock()
	defer m.mu.Unlock()
	list := make([]*session, 0, len(m.sessions))
	for _, s := range m.sessions {
		list = append(list, s)
	}
	sort.Slice(list, func(i, j int) bool { return list[i].spec.SessionID < list[j].spec.SessionID })
	return list
}

// signal wakes a loop without blocking.
func (m *Manager) signal(ch chan struct{}) {
	select {
	case ch <- struct{}{}:
	default:
	}
}

// sleep waits d or the end of ctx; false when ctx ended.
func sleep(ctx context.Context, d time.Duration) bool {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}

// pollLoop long-polls the input of the sessions while there are some.
func (m *Manager) pollLoop(ctx context.Context) {
	for ctx.Err() == nil {
		sessions := m.list()
		if len(sessions) == 0 {
			select {
			case <-ctx.Done():
				return
			case <-m.wake:
			}
			continue
		}
		req := api.TerminalPollRequest{Wait: m.PollWait}
		for _, s := range sessions {
			req.Sessions = append(req.Sessions, s.pollItem())
		}
		resp, err := m.Relay.TerminalPoll(ctx, req)
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			if api.StatusOf(err) == http.StatusNotFound {
				for _, s := range sessions {
					s.requestClose(ReasonOldServer)
				}
			}
			m.Log.Warn("terminal poll failed", "error", err)
			sleep(ctx, m.RetryDelay)
			continue
		}
		blocked := false
		for _, news := range resp.Sessions {
			if s := m.get(news.ID); s != nil && !s.apply(news) {
				blocked = true
			}
		}
		switch {
		case blocked:
			// A node does not read its input: NetStudio gives the rest again; poll a little
			// later rather than at once, which would only bring back the same chunks.
			sleep(ctx, blockedDelay)
		case resp.Busy:
			// NetStudio has no thread to wait with: poll again in a second.
			sleep(ctx, busyDelay)
		}
		for _, id := range resp.Unlisted {
			if m.get(id) == nil {
				sleep(ctx, unlistedDelay)
				break
			}
		}
	}
}

// outputLoop sends the output and state changes of the sessions, one call at a time.
func (m *Manager) outputLoop(ctx context.Context) {
	for {
		select {
		case <-ctx.Done():
			return
		case <-m.pending:
		}
		if !sleep(ctx, m.FlushDelay) {
			return
		}
		sessions := m.list()
		var req api.TerminalOutputRequest
		bySession := map[int64]*session{}
		for _, s := range sessions {
			if item, ok := s.nextOutput(); ok {
				req.Sessions = append(req.Sessions, item)
				bySession[item.ID] = s
			}
		}
		if len(req.Sessions) == 0 {
			continue
		}
		resp, err := m.Relay.TerminalOutput(ctx, req)
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			m.Log.Warn("terminal output failed", "error", err)
			if api.StatusOf(err) == http.StatusNotFound {
				for _, s := range bySession {
					s.requestClose(ReasonOldServer)
					s.dropPending()
				}
			}
			sleep(ctx, m.RetryDelay)
			m.signal(m.pending)
			continue
		}
		acked := map[int64]bool{}
		for _, ack := range resp.Sessions {
			if s := bySession[ack.ID]; s != nil {
				acked[ack.ID] = true
				s.ack(ack)
			}
		}
		// A session NetStudio did not answer for is gone there: nothing to send any more.
		for id, s := range bySession {
			if !acked[id] {
				s.dropPending()
				s.requestClose(ReasonClosed)
			}
		}
		for _, s := range sessions {
			if s.hasOutput() {
				m.signal(m.pending)
				break
			}
		}
	}
}

// session is one terminal the daemon runs.
type session struct {
	spec Spec

	closeCtx    context.Context
	cancelClose context.CancelFunc

	input chan []byte
	// resize wakes sizeLoop: the size to apply is cols x rows.
	resize chan struct{}

	mu       sync.Mutex
	cond     *sync.Cond
	shell    Shell
	reason   string
	inputSeq int64
	cols     int
	rows     int
	// early holds the input typed before the shell opened.
	early [][]byte
	// out is the output not sent yet; inflight the chunk sent and not acknowledged.
	out      []byte
	inflight *api.TerminalOutput
	event    *api.TerminalOutput
	outSeq   int64
	bytesIn  int64
	bytesOut int64
	prompt   string
	// typedAt is when the user last typed (the login watcher types nothing after it).
	typedAt time.Time
}

func newSession(spec Spec) *session {
	ctx, cancel := context.WithCancel(context.Background())
	s := &session{spec: spec, closeCtx: ctx, cancelClose: cancel, cols: spec.Cols, rows: spec.Rows,
		input: make(chan []byte, MaxInputQueue), resize: make(chan struct{}, 1)}
	s.cond = sync.NewCond(&s.mu)
	return s
}

// requestClose ends the session with reason, the first one given.
func (s *session) requestClose(reason string) {
	s.mu.Lock()
	if s.reason == "" {
		s.reason = reason
	}
	s.cond.Broadcast()
	s.mu.Unlock()
	s.cancelClose()
}

func (s *session) closeReason() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.reason
}

func (s *session) pollItem() api.TerminalPollItem {
	s.mu.Lock()
	defer s.mu.Unlock()
	return api.TerminalPollItem{ID: s.spec.SessionID, InputSeq: s.inputSeq, Cols: s.cols, Rows: s.rows}
}

// apply takes the news of a poll: input in order, the size, the end. It returns false when
// the input could not all be taken (the node does not read): the chunks from the first one
// refused on are left for a later poll, so nothing is lost or written out of order.
func (s *session) apply(news api.TerminalNews) bool {
	taken := true
	for _, chunk := range news.Input {
		s.mu.Lock()
		if chunk.Seq <= s.inputSeq {
			s.mu.Unlock()
			continue
		}
		if s.shell == nil {
			if len(s.early) >= MaxInputQueue {
				s.mu.Unlock()
				taken = false
				break
			}
			s.early = append(s.early, chunk.Data)
			s.inputSeq = chunk.Seq
			s.typedAt = time.Now()
			s.mu.Unlock()
			continue
		}
		s.mu.Unlock()
		select {
		case s.input <- chunk.Data:
			s.mu.Lock()
			s.inputSeq = chunk.Seq
			s.typedAt = time.Now()
			s.mu.Unlock()
		default:
			taken = false
		}
		if !taken {
			break
		}
	}
	if news.Cols > 0 && news.Rows > 0 {
		cols, rows := clamp(news.Cols, MinCols, MaxCols, 80), clamp(news.Rows, MinRows, MaxRows, 24)
		s.mu.Lock()
		changed := cols != s.cols || rows != s.rows
		s.cols, s.rows = cols, rows
		s.mu.Unlock()
		if changed {
			// Applied by sizeLoop: a resize can block (docker exec, a busy SSH connection),
			// and the poll loop serves every session of the host.
			s.signalSize()
		}
	}
	if news.Close {
		reason := news.Reason
		if reason == "" {
			reason = ReasonClosed
		}
		s.requestClose(reason)
	}
	return taken
}

// signalSize tells sizeLoop that the size changed (the latest size wins).
func (s *session) signalSize() {
	select {
	case s.resize <- struct{}{}:
	default:
	}
}

// sizeLoop applies the latest size to the shell until the session ends.
func (s *session) sizeLoop() {
	applied := [2]int{s.spec.Cols, s.spec.Rows}
	for {
		select {
		case <-s.closeCtx.Done():
			return
		case <-s.resize:
		}
		s.mu.Lock()
		size, shell := [2]int{s.cols, s.rows}, s.shell
		s.mu.Unlock()
		if shell != nil && size != applied {
			_ = shell.Resize(size[0], size[1])
			applied = size
		}
	}
}

// typedSince says whether the user typed after t (the login watcher types nothing then).
func (s *session) typedSince(t time.Time) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.typedAt.After(t)
}

// open sets the shell up: the early input queued, the size applied, the state to send.
func (s *session) open(shell Shell, event api.TerminalOutput) {
	s.mu.Lock()
	s.shell = shell
	s.event = &event
	early := s.early
	s.early = nil
	s.mu.Unlock()
	for _, data := range early {
		s.queueInput(data)
	}
	go s.sizeLoop()
	s.signalSize()
}

// queueInput adds data for the shell (the input of the user, or the login watcher's).
func (s *session) queueInput(data []byte) {
	select {
	case s.input <- data:
	default:
	}
}

// writeLoop writes the input to the shell until the session ends.
func (s *session) writeLoop() {
	for {
		select {
		case <-s.closeCtx.Done():
			return
		case data := <-s.input:
			s.mu.Lock()
			shell := s.shell
			s.mu.Unlock()
			n, err := shell.Write(data)
			s.mu.Lock()
			s.bytesIn += int64(n)
			s.mu.Unlock()
			if err != nil {
				return
			}
		}
	}
}

// readLoop reads the shell into the pending output, waiting while it is full, until the
// shell ends. watcher (nil for docker exec) sees the start of the session.
func (s *session) readLoop(watcher *login, notify func()) error {
	buffer := make([]byte, readChunk)
	for {
		n, err := s.shell.Read(buffer)
		if n > 0 {
			data := buffer[:n]
			if watcher != nil {
				watcher.feed(data)
			}
			s.mu.Lock()
			for len(s.out) >= MaxPendingOutput && s.reason == "" {
				s.cond.Wait()
			}
			s.out = append(s.out, data...)
			s.bytesOut += int64(n)
			s.mu.Unlock()
			notify()
		}
		if err != nil {
			return err
		}
	}
}

// nextOutput returns what to send for the session: the chunk in flight again, else the next
// one and the state change; false when there is nothing.
func (s *session) nextOutput() (api.TerminalOutput, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.inflight == nil && len(s.out) > 0 {
		size := min(len(s.out), MaxChunk)
		s.outSeq++
		s.inflight = &api.TerminalOutput{ID: s.spec.SessionID, Seq: s.outSeq, Data: append([]byte(nil), s.out[:size]...)}
		s.out = s.out[size:]
		s.cond.Broadcast()
	}
	item := api.TerminalOutput{ID: s.spec.SessionID}
	if s.inflight != nil {
		item = *s.inflight
	}
	if s.event != nil {
		item.State, item.HostKey, item.HostKeyChanged = s.event.State, s.event.HostKey, s.event.HostKeyChanged
	}
	if item.Seq == 0 && item.State == "" {
		return item, false
	}
	return item, true
}

// ack takes the answer of NetStudio for the session.
func (s *session) ack(ack api.TerminalAck) {
	s.mu.Lock()
	if s.inflight != nil && ack.Seq >= s.inflight.Seq {
		s.inflight = nil
	}
	s.event = nil
	s.cond.Broadcast()
	s.mu.Unlock()
	if ack.Close {
		reason := ack.Reason
		if reason == "" {
			reason = ReasonClosed
		}
		s.requestClose(reason)
	}
}

// dropPending forgets the output NetStudio will not take.
func (s *session) dropPending() {
	s.mu.Lock()
	s.out, s.inflight, s.event = nil, nil, nil
	s.cond.Broadcast()
	s.mu.Unlock()
}

func (s *session) hasOutput() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.out) > 0 || s.inflight != nil || s.event != nil
}

// waitFlushed waits until the output is sent, at most d.
func (s *session) waitFlushed(d time.Duration) {
	deadline := time.Now().Add(d)
	for s.hasOutput() && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
}

func (s *session) counts() (int64, int64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.bytesIn, s.bytesOut
}
