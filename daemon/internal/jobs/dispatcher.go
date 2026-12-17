// Package jobs runs the jobs NetStudio queues for the host: claim, run the
// handler of the job type, send its log lines in batches, report progress through the
// heartbeat and post the result. One handler per job type; host.facts is the first.
package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"slices"
	"sort"
	"sync"
	"time"

	"netstudio/daemon/internal/api"
)

// API is the part of the daemon API the dispatcher uses (api.Client implements it).
type API interface {
	Claim(ctx context.Context, id int64) (api.Job, error)
	Log(ctx context.Context, id int64, seq int64, lines []string) error
	Result(ctx context.Context, id int64, req api.ResultRequest) (api.Job, error)
}

// Output is what a handler uses to report while it runs.
type Output interface {
	// Log adds a line to the job log shown in NetStudio (and to the daemon log).
	Log(format string, args ...any)
	// Progress sets the progress sent with the next heartbeat.
	Progress(percent int, message string)
}

// Handler runs one job. Its result is encoded as the result payload; an error fails the job
// with the error text as the message the user sees.
type Handler func(ctx context.Context, job api.Job, out Output) (any, error)

// Defaults of the dispatcher.
const (
	// LogInterval is how often the log lines of a running job are sent.
	LogInterval = 500 * time.Millisecond
	// MaxLogLines is the most lines NetStudio accepts in one call.
	MaxLogLines = 1000
	// MaxBufferedLines bounds the lines of a job kept while NetStudio does not take them (an
	// outage, a restart): the oldest go first; NetStudio sees the gap in the line numbers and
	// says how many were lost.
	MaxBufferedLines = 10000
	// resultTimeout bounds posting a result after the daemon was asked to stop.
	resultTimeout = 30 * time.Second
	// ResultRetryWindow is how long the daemon keeps trying to deliver the result of a job while
	// NetStudio cannot be reached (a network cut): it is NetStudio's expiry of a job that stays
	// silent, so a result sent after that would be late anyway.
	ResultRetryWindow = 10 * time.Minute
	// ResultBackoffUnit and ResultBackoffMax space the attempts: 1, 2, 4, 8, 16 s, then every 30 s.
	ResultBackoffUnit = time.Second
	ResultBackoffMax  = 30 * time.Second
)

// Dispatcher runs jobs, each in its own goroutine.
type Dispatcher struct {
	api      API
	log      *slog.Logger
	handlers map[string]Handler

	// LogInterval spaces the log calls of a job (default LogInterval).
	LogInterval time.Duration
	// OnUnauthorized is called when NetStudio refuses the credential (401) during a job.
	OnUnauthorized func(error)
	// ResultRetryWindow, ResultBackoffUnit and ResultBackoffMax tune the delivery of a result
	// (defaults above); tests shorten them.
	ResultRetryWindow time.Duration
	ResultBackoffUnit time.Duration
	ResultBackoffMax  time.Duration
	// OnDone is called after the result of a job was posted (the daemon then sends its
	// inventory after the jobs that change what is on the host).
	OnDone func(job api.Job)
	// OnEnded is called once the handler of a claimed job returned and its result was sent,
	// whether NetStudio took the result or not (before OnDone). What the job did on the host is
	// done: the daemon restarts after daemon.upgrade even when its result is lost.
	OnEnded func(job api.Job)

	mu      sync.Mutex
	running map[int64]*run
	wg      sync.WaitGroup
}

// NewDispatcher returns a dispatcher with no handler.
func NewDispatcher(client API, log *slog.Logger) *Dispatcher {
	return &Dispatcher{
		api:         client,
		log:         log,
		handlers:    map[string]Handler{},
		LogInterval: LogInterval,
		running:     map[int64]*run{},
	}
}

// Register sets the handler of a job type.
func (d *Dispatcher) Register(jobType string, h Handler) {
	d.handlers[jobType] = h
}

// Types returns the job types with a handler, sorted.
func (d *Dispatcher) Types() []string {
	types := make([]string, 0, len(d.handlers))
	for t := range d.handlers {
		types = append(types, t)
	}
	sort.Strings(types)
	return types
}

// Start runs job in the background, unless it already runs (the same job given twice by the
// long-poll before the claim is seen). The returned channel is closed once the claim is
// answered: the long-poll waits for it, as NetStudio returns a queued job until it is claimed.
func (d *Dispatcher) Start(ctx context.Context, job api.Job) <-chan struct{} {
	d.mu.Lock()
	if r, ok := d.running[job.ID]; ok {
		d.mu.Unlock()
		return r.claimDone
	}
	r := &run{id: job.ID, jobType: job.Type, claimDone: make(chan struct{})}
	d.running[job.ID] = r
	d.mu.Unlock()

	d.wg.Add(1)
	go func() {
		defer d.wg.Done()
		defer func() {
			d.mu.Lock()
			delete(d.running, job.ID)
			d.mu.Unlock()
		}()
		d.run(ctx, job, r)
	}()
	return r.claimDone
}

// Cancel ends the context of the handlers of the given running jobs: NetStudio ended them (a
// start cancelled by a stop) and said so in the answer of a heartbeat. A silent handler gets no
// 409 on its log, so this is the way it learns. Unknown ids are ignored.
func (d *Dispatcher) Cancel(ids []int64) {
	d.mu.Lock()
	runs := make([]*run, 0, len(ids))
	for _, id := range ids {
		if r, ok := d.running[id]; ok {
			runs = append(runs, r)
		}
	}
	d.mu.Unlock()
	for _, r := range runs {
		r.stop()
	}
}

// Wait blocks until every started job has ended.
func (d *Dispatcher) Wait() {
	d.wg.Wait()
}

// Busy returns how many started jobs have not ended, leaving out the types in skip.
func (d *Dispatcher) Busy(skip ...string) int {
	d.mu.Lock()
	defer d.mu.Unlock()
	n := 0
	for _, r := range d.running {
		if !slices.Contains(skip, r.jobType) {
			n++
		}
	}
	return n
}

// Running returns the running jobs with their progress, for the heartbeat; never nil.
func (d *Dispatcher) Running() []api.JobProgress {
	d.mu.Lock()
	defer d.mu.Unlock()
	jobs := make([]api.JobProgress, 0, len(d.running))
	for _, r := range d.running {
		if !r.isClaimed() {
			continue
		}
		jobs = append(jobs, api.JobProgress{ID: r.id, Progress: r.progress()})
	}
	sort.Slice(jobs, func(i, j int) bool { return jobs[i].ID < jobs[j].ID })
	return jobs
}

// run claims job, runs its handler and posts the result.
func (d *Dispatcher) run(ctx context.Context, job api.Job, r *run) {
	log := d.log.With("job", job.ID, "type", job.Type)
	claimed, err := d.api.Claim(ctx, job.ID)
	if err == nil && (claimed.Status == api.JobClaimed || claimed.Status == api.JobRunning) {
		r.claim()
	}
	close(r.claimDone)
	if err != nil {
		d.fail(log, "claim", err)
		return
	}
	if claimed.Status != api.JobClaimed && claimed.Status != api.JobRunning {
		log.Info("job not claimable, skipped", "status", claimed.Status)
		return
	}
	log.Info("job claimed", "attempt", claimed.Attempt, "operation", claimed.OperationID)

	// NetStudio refusing the log of a held job (409: cancelled by an administrator, or
	// expired) stops the handler: its context ends.
	jobCtx, cancelJob := context.WithCancel(ctx)
	defer cancelJob()
	r.setCancel(cancelJob)
	logCtx, stopLog := context.WithCancel(ctx)
	flushed := make(chan struct{})
	go func() {
		defer close(flushed)
		d.sendLog(logCtx, log, r)
	}()

	result, runErr := d.execute(jobCtx, claimed, r, log)
	if runErr != nil && ctx.Err() == nil && jobCtx.Err() != nil {
		runErr = errors.New("NetStudio stopped the job (cancelled, or no longer expected).")
	}
	stopLog()
	<-flushed

	// The result is posted even when the daemon is stopping, so that the job does not wait for
	// the 10 min expiry.
	flushCtx, cancelFlush := context.WithTimeout(context.WithoutCancel(ctx), resultTimeout)
	defer cancelFlush()
	d.flush(flushCtx, log, r)
	req := api.ResultRequest{Status: api.JobSucceeded}
	if runErr != nil && ctx.Err() != nil {
		// The handler gave up because the daemon is stopping: say so rather than "context canceled".
		runErr = errors.New("The daemon stopped while the job was running (daemon restart or revocation): run it again.")
	}
	if runErr != nil {
		// A handler may say what it did before failing (each image of an image job): the
		// result goes with the error, NetStudio reads both.
		req = api.ResultRequest{Status: api.JobFailed, Result: json.RawMessage("{}"), Error: runErr.Error()}
		if result != nil && ctx.Err() == nil {
			if data, err := json.Marshal(result); err == nil {
				req.Result = data
			}
		}
	} else {
		data, err := json.Marshal(result)
		if err != nil {
			req = api.ResultRequest{
				Status: api.JobFailed, Result: json.RawMessage("{}"),
				Error: fmt.Sprintf("The daemon could not encode the result: %v.", err),
			}
		} else {
			req.Result = data
		}
	}
	err = d.postResult(ctx, log, r, job.ID, req)
	if d.OnEnded != nil {
		d.OnEnded(claimed)
	}
	if err != nil {
		d.fail(log, "result", err)
		return
	}
	log.Info("job ended", "status", req.Status, "error", req.Error)
	if d.OnDone != nil {
		d.OnDone(claimed)
	}
}

// postResult delivers the result of a job. A network cut (an unreachable NetStudio, a timeout,
// a 429 or a 5xx) is not the end of the job: the call is sent again with a growing wait (1, 2, 4,
// 8, 16, then every 30 s) for up to ResultRetryWindow, and the job stays in the running list, so
// the heartbeats keep telling NetStudio it is alive. An answer that is not a network error (a 409:
// the job was cancelled or has expired; another 4xx) is final: it is not sent again and the log
// says what NetStudio answered. When the daemon is stopping, one attempt bounded by
// resultTimeout is made (the stop must not wait for the window).
func (d *Dispatcher) postResult(ctx context.Context, log *slog.Logger, r *run, id int64, req api.ResultRequest) error {
	window, unit, maxWait := d.ResultRetryWindow, d.ResultBackoffUnit, d.ResultBackoffMax
	if window <= 0 {
		window = ResultRetryWindow
	}
	if unit <= 0 {
		unit = ResultBackoffUnit
	}
	if maxWait <= 0 {
		maxWait = ResultBackoffMax
	}
	deadline := time.Now().Add(window)
	wait := unit
	for attempt := 1; ; attempt++ {
		callCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), resultTimeout)
		_, err := d.api.Result(callCtx, id, req)
		cancel()
		if err == nil {
			if attempt > 1 {
				log.Info("result delivered after a network cut", "attempts", attempt)
			}
			return nil
		}
		if !api.IsRetryable(err) {
			status := api.StatusOf(err)
			log.Error("NetStudio refused the result, not sent again", "status", status, "error", err)
			return fmt.Errorf("NetStudio answered %d, the result is not sent again: %w", status, err)
		}
		if ctx.Err() != nil {
			return fmt.Errorf("the daemon is stopping, the result was not delivered: %w", err)
		}
		if time.Now().Add(wait).After(deadline) {
			return fmt.Errorf("the result could not be delivered within %s: %w", window.Round(time.Second), err)
		}
		log.Warn("result not delivered, trying again", "attempt", attempt, "in", wait, "error", err)
		r.setMessage("delivering the result: NetStudio is unreachable")
		select {
		case <-ctx.Done():
		case <-time.After(wait):
		}
		wait = min(wait*2, maxWait)
	}
}

// execute runs the handler of the job type, turning a panic into a failure.
func (d *Dispatcher) execute(ctx context.Context, job api.Job, r *run, log *slog.Logger) (result any, err error) {
	handler, ok := d.handlers[job.Type]
	if !ok {
		return nil, fmt.Errorf("This daemon does not handle %q jobs (it handles %v): update the daemon.",
			job.Type, d.Types())
	}
	defer func() {
		if p := recover(); p != nil {
			log.Error("job handler panicked", "panic", p)
			result, err = nil, fmt.Errorf("The daemon failed on an internal error: %v.", p)
		}
	}()
	return handler(ctx, job, &output{run: r, log: log})
}

// sendLog sends the buffered lines every LogInterval until ctx ends.
func (d *Dispatcher) sendLog(ctx context.Context, log *slog.Logger, r *run) {
	ticker := time.NewTicker(d.LogInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			d.flush(ctx, log, r)
		}
	}
}

// flush sends the buffered lines, MaxLogLines at a time, each batch with the number of its
// first line. Lines NetStudio could not take because it was unreachable (network error, 429,
// 5xx, or the call cut by the end of the job) go back to the front of the buffer for the next
// flush, so the log keeps what happened during an outage (bounded by MaxBufferedLines); sent
// again with the same numbers, the ones it had stored are not stored twice. Lines it refused
// (4xx) are dropped: the log is a help, the result is what counts.
func (d *Dispatcher) flush(ctx context.Context, log *slog.Logger, r *run) {
	for {
		seq, lines := r.takeLines(MaxLogLines)
		if len(lines) == 0 {
			return
		}
		if err := d.api.Log(ctx, r.id, seq, lines); err != nil {
			if api.IsRetryable(err) {
				r.putBack(seq, lines)
			}
			if api.StatusOf(err) == http.StatusConflict {
				log.Warn("NetStudio no longer accepts this job: stopping it", "error", err)
				r.stop()
			}
			if !errors.Is(err, context.Canceled) {
				d.fail(log, "log", err)
			}
			return
		}
	}
}

// fail logs an API error of a job call and reports a refused credential.
func (d *Dispatcher) fail(log *slog.Logger, what string, err error) {
	log.Error("job call failed", "call", what, "error", err)
	if api.IsUnauthorized(err) && d.OnUnauthorized != nil {
		d.OnUnauthorized(err)
	}
}

// run is the state of one running job.
type run struct {
	id      int64
	jobType string
	// claimDone is closed once the claim is answered.
	claimDone chan struct{}

	mu      sync.Mutex
	cancel  context.CancelFunc
	claimed bool
	percent int
	message string
	// lines waits to be sent; its first line has number firstSeq (1 for the first line of
	// the claim), the next ones follow without gap.
	lines    []string
	firstSeq int64
}

func (r *run) setCancel(cancel context.CancelFunc) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.cancel = cancel
}

// stop ends the context of the job handler.
func (r *run) stop() {
	r.mu.Lock()
	cancel := r.cancel
	r.mu.Unlock()
	if cancel != nil {
		cancel()
	}
}

func (r *run) claim() {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.claimed = true
}

func (r *run) isClaimed() bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.claimed
}

// setMessage changes the message sent with the next heartbeat, keeping the percentage.
func (r *run) setMessage(message string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.message = message
}

func (r *run) progress() api.Progress {
	r.mu.Lock()
	defer r.mu.Unlock()
	return api.Progress{Percent: r.percent, Message: r.message}
}

// takeLines removes up to n lines from the buffer and returns them with the number of the
// first one.
func (r *run) takeLines(n int) (int64, []string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.firstSeq == 0 {
		r.firstSeq = 1
	}
	seq := r.firstSeq
	n = min(n, len(r.lines))
	lines := r.lines[:n:n]
	r.lines = r.lines[n:]
	r.firstSeq += int64(n)
	return seq, lines
}

// putBack returns lines that could not be sent, numbered from seq, to the front of the buffer.
// When the buffer dropped lines while they were out, they are older than those: they are
// dropped too, as trim would, and the buffer keeps its numbers.
func (r *run) putBack(seq int64, lines []string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.firstSeq != seq+int64(len(lines)) {
		return
	}
	r.lines = append(slices.Clip(lines), r.lines...)
	r.firstSeq = seq
	r.trim()
}

// trim drops the oldest lines beyond MaxBufferedLines (r.mu held); their numbers are skipped,
// so NetStudio sees the gap.
func (r *run) trim() {
	if extra := len(r.lines) - MaxBufferedLines; extra > 0 {
		if r.firstSeq == 0 {
			r.firstSeq = 1
		}
		r.lines = r.lines[extra:]
		r.firstSeq += int64(extra)
	}
}

// output is the Output of one run.
type output struct {
	run *run
	log *slog.Logger
}

func (o *output) Log(format string, args ...any) {
	line := fmt.Sprintf(format, args...)
	o.log.Info(line)
	o.run.mu.Lock()
	o.run.lines = append(o.run.lines, line)
	o.run.trim()
	o.run.mu.Unlock()
}

func (o *output) Progress(percent int, message string) {
	o.run.mu.Lock()
	o.run.percent, o.run.message = percent, message
	o.run.mu.Unlock()
}
