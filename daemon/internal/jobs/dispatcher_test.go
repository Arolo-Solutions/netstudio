package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
)

// fakeAPI records the job calls.
type fakeAPI struct {
	mu       sync.Mutex
	claimed  []int64
	claimErr error
	status   string // status answered by claim (default claimed)
	logs     [][]string
	seqs     []int64
	logErr   error
	// logDown fails that many Log calls as an unreachable NetStudio would (nothing stored).
	logDown   int
	results   map[int64]api.ResultRequest
	resultErr error
	// resultFail are the errors the next Result calls answer, one each, before the one that
	// works: a NetStudio that cannot be reached, then back. resultCalls counts every call.
	resultFail  []error
	resultCalls int
	types       map[int64]string
}

// job registers a queued job, so that claim answers with its type.
func (f *fakeAPI) job(id int64, jobType string) api.Job {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.types == nil {
		f.types = map[int64]string{}
	}
	f.types[id] = jobType
	return api.Job{ID: id, Type: jobType, Payload: json.RawMessage("{}"), Status: api.JobQueued}
}

func (f *fakeAPI) Claim(_ context.Context, id int64) (api.Job, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.claimed = append(f.claimed, id)
	status := f.status
	if status == "" {
		status = api.JobClaimed
	}
	return api.Job{ID: id, Type: f.types[id], Payload: json.RawMessage("{}"), Attempt: 1, Status: status}, f.claimErr
}

func (f *fakeAPI) Log(_ context.Context, _ int64, seq int64, lines []string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.logDown > 0 {
		f.logDown--
		return &api.Error{Status: http.StatusBadGateway, Message: "NetStudio is restarting"}
	}
	f.seqs = append(f.seqs, seq)
	f.logs = append(f.logs, lines)
	return f.logErr
}

func (f *fakeAPI) Result(_ context.Context, id int64, req api.ResultRequest) (api.Job, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.resultCalls++
	if len(f.resultFail) > 0 {
		err := f.resultFail[0]
		f.resultFail = f.resultFail[1:]
		return api.Job{}, err
	}
	if f.results == nil {
		f.results = map[int64]api.ResultRequest{}
	}
	f.results[id] = req
	return api.Job{ID: id, Status: req.Status}, f.resultErr
}

func (f *fakeAPI) allLines() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	var all []string
	for _, batch := range f.logs {
		all = append(all, batch...)
	}
	return all
}

func quiet() *slog.Logger {
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

type staticReporter api.Report

func (s staticReporter) Report(context.Context) api.Report { return api.Report(s) }

func newReport() api.Report {
	ok, cpus := true, 4
	return api.Report{
		DaemonVersion: "0.1.0", DockerVersion: "29.0.2", ClabVersion: "0.81.1",
		Facts: &api.Facts{CPUCount: &cpus, DockerOK: &ok},
	}
}

func TestHostFactsJob(t *testing.T) {
	client := &fakeAPI{}
	d := NewDispatcher(client, quiet())
	d.Register(HostFacts, HostFactsHandler(staticReporter(newReport())))

	d.Start(context.Background(), client.job(41, HostFacts))
	d.Wait()

	res, ok := client.results[41]
	if !ok || res.Status != api.JobSucceeded || res.Error != "" {
		t.Fatalf("result %+v", res)
	}
	want := `{"daemon_version":"0.1.0","docker_version":"29.0.2","clab_version":"0.81.1",` +
		`"facts":{"cpu_count":4,"docker_ok":true}}`
	if string(res.Result) != want {
		t.Errorf("result payload\n  %s\nwant\n  %s", res.Result, want)
	}
	if got := strings.Join(client.allLines(), "|"); got != "reading facts|docker 29.0.2 answers" {
		t.Errorf("log lines %q", got)
	}
	if len(d.Running()) != 0 {
		t.Errorf("running %+v after the end", d.Running())
	}
}

func TestUnknownJobTypeFails(t *testing.T) {
	client := &fakeAPI{}
	d := NewDispatcher(client, quiet())
	d.Register(HostFacts, HostFactsHandler(staticReporter(newReport())))

	d.Start(context.Background(), client.job(5, "lab.deploy"))
	d.Wait()

	res := client.results[5]
	if res.Status != api.JobFailed || !strings.Contains(res.Error, `"lab.deploy"`) || string(res.Result) != "{}" {
		t.Fatalf("result %+v", res)
	}
}

func TestHandlerErrorAndPanicFailTheJob(t *testing.T) {
	client := &fakeAPI{}
	d := NewDispatcher(client, quiet())
	d.Register("boom", func(context.Context, api.Job, Output) (any, error) {
		return nil, errors.New("Port 8080 is used by sshd.")
	})
	d.Register("panic", func(context.Context, api.Job, Output) (any, error) {
		panic("nil map")
	})
	d.Start(context.Background(), client.job(1, "boom"))
	d.Start(context.Background(), client.job(2, "panic"))
	d.Wait()

	if res := client.results[1]; res.Status != api.JobFailed || res.Error != "Port 8080 is used by sshd." {
		t.Errorf("boom result %+v", res)
	}
	if res := client.results[2]; res.Status != api.JobFailed || !strings.Contains(res.Error, "nil map") {
		t.Errorf("panic result %+v", res)
	}
}

func TestJobNotClaimableIsSkipped(t *testing.T) {
	client := &fakeAPI{status: api.JobSucceeded}
	d := NewDispatcher(client, quiet())
	d.Register(HostFacts, HostFactsHandler(staticReporter(newReport())))
	d.Start(context.Background(), client.job(3, HostFacts))
	d.Wait()
	if len(client.results) != 0 {
		t.Fatalf("results %+v for a job already ended", client.results)
	}
}

func TestUnauthorizedClaimIsReported(t *testing.T) {
	client := &fakeAPI{claimErr: &api.Error{Status: http.StatusUnauthorized, Code: api.CodeUnauthorized}}
	d := NewDispatcher(client, quiet())
	var got error
	d.OnUnauthorized = func(err error) { got = err }
	d.Start(context.Background(), client.job(4, HostFacts))
	d.Wait()
	if !api.IsUnauthorized(got) {
		t.Fatalf("OnUnauthorized got %v", got)
	}
}

func TestProgressAndBatchedLog(t *testing.T) {
	client := &fakeAPI{}
	d := NewDispatcher(client, quiet())
	d.LogInterval = 10 * time.Millisecond
	step := make(chan struct{})
	done := make(chan struct{})
	d.Register("slow", func(ctx context.Context, job api.Job, out Output) (any, error) {
		out.Progress(50, "half way")
		out.Log("first")
		<-step
		out.Log("second")
		return map[string]int{"n": 1}, nil
	})
	d.Start(context.Background(), client.job(9, "slow"))

	// While it runs: the heartbeat sees its progress and the first line is sent alone.
	deadline := time.Now().Add(2 * time.Second)
	for len(client.allLines()) == 0 && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	running := d.Running()
	if len(running) != 1 || running[0].ID != 9 || running[0].Progress != (api.Progress{Percent: 50, Message: "half way"}) {
		t.Fatalf("running %+v", running)
	}
	if got := client.allLines(); len(got) != 1 || got[0] != "first" {
		t.Fatalf("lines while running %q", got)
	}
	close(step)
	go func() { d.Wait(); close(done) }()
	<-done
	if got := strings.Join(client.allLines(), "|"); got != "first|second" {
		t.Errorf("lines %q", got)
	}
	if res := client.results[9]; res.Status != api.JobSucceeded || string(res.Result) != `{"n":1}` {
		t.Errorf("result %+v", res)
	}
}

func TestLogIsSentInChunks(t *testing.T) {
	client := &fakeAPI{}
	d := NewDispatcher(client, quiet())
	d.Register("chatty", func(ctx context.Context, job api.Job, out Output) (any, error) {
		for i := 0; i < MaxLogLines+5; i++ {
			out.Log("line %d", i)
		}
		return struct{}{}, nil
	})
	d.Start(context.Background(), client.job(10, "chatty"))
	d.Wait()
	if len(client.logs) != 2 || len(client.logs[0]) != MaxLogLines || len(client.logs[1]) != 5 {
		t.Fatalf("batches of %d calls", len(client.logs))
	}
}

func TestResultIsPostedAfterCancel(t *testing.T) {
	client := &fakeAPI{}
	d := NewDispatcher(client, quiet())
	ctx, cancel := context.WithCancel(context.Background())
	d.Register("wait", func(ctx context.Context, job api.Job, out Output) (any, error) {
		cancel()
		<-ctx.Done()
		return nil, ctx.Err()
	})
	d.Start(ctx, client.job(11, "wait"))
	d.Wait()
	if res := client.results[11]; res.Status != api.JobFailed || !strings.HasPrefix(res.Error, "The daemon stopped while the job was running") {
		t.Fatalf("result %+v", res)
	}
}

// A silent job gets no 409 on its log: the heartbeat of NetStudio names it, Cancel ends it.
func TestCancelStopsARunningJob(t *testing.T) {
	client := &fakeAPI{}
	d := NewDispatcher(client, quiet())
	started := make(chan struct{})
	d.Register("wait", func(ctx context.Context, job api.Job, out Output) (any, error) {
		close(started)
		<-ctx.Done()
		return nil, ctx.Err()
	})
	d.Start(context.Background(), client.job(12, "wait"))
	<-started
	d.Cancel([]int64{99, 12}) // an unknown id is ignored
	d.Wait()
	res := client.results[12]
	if res.Status != api.JobFailed || !strings.HasPrefix(res.Error, "NetStudio stopped the job") {
		t.Fatalf("result %+v", res)
	}
}

func TestFailedJobKeepsItsResultAndOnDone(t *testing.T) {
	client := &fakeAPI{}
	d := NewDispatcher(client, quiet())
	d.Register("partial", func(context.Context, api.Job, Output) (any, error) {
		return ImagesResult{Images: []ImageOutcome{{ID: 3, Status: ImageError, Error: "boom"}}}, errors.New("nginx: boom")
	})
	var done []string
	var mu sync.Mutex
	d.OnDone = func(job api.Job) {
		mu.Lock()
		defer mu.Unlock()
		done = append(done, job.Type)
	}
	d.Start(context.Background(), client.job(9, "partial"))
	d.Wait()

	res := client.results[9]
	if res.Status != api.JobFailed || res.Error != "nginx: boom" ||
		string(res.Result) != `{"images":[{"id":3,"status":"error","error":"boom"}]}` {
		t.Fatalf("result %+v (%s)", res, res.Result)
	}
	if len(done) != 1 || done[0] != "partial" {
		t.Errorf("OnDone calls %v", done)
	}
}

func TestLogKeptWhileNetStudioIsUnreachable(t *testing.T) {
	client := &fakeAPI{logDown: 3}
	d := NewDispatcher(client, quiet())
	d.LogInterval = 5 * time.Millisecond
	d.Register("slow", func(_ context.Context, _ api.Job, out Output) (any, error) {
		out.Log("download cut, resuming")
		time.Sleep(20 * time.Millisecond)
		out.Log("downloaded")
		time.Sleep(20 * time.Millisecond)
		return map[string]any{}, nil
	})
	d.Start(context.Background(), client.job(7, "slow"))
	d.Wait()
	if got := strings.Join(client.allLines(), "|"); got != "download cut, resuming|downloaded" {
		t.Errorf("log lines %q: lines sent while NetStudio was down must come later", got)
	}
}

func TestRefusedLogIsDropped(t *testing.T) {
	r := &run{}
	client := &fakeAPI{logErr: &api.Error{Status: http.StatusBadRequest, Message: "bad"}}
	d := NewDispatcher(client, quiet())
	r.lines = []string{"a"}
	d.flush(context.Background(), quiet(), r)
	if len(r.lines) != 0 {
		t.Errorf("a refused batch is kept: %q", r.lines)
	}
}

func TestBufferedLogIsBounded(t *testing.T) {
	r := &run{}
	out := &output{run: r, log: quiet()}
	for i := range MaxBufferedLines + 5 {
		out.Log("line %d", i)
	}
	seq, lines := r.takeLines(MaxLogLines)
	if seq != 6 || lines[0] != "line 5" {
		t.Errorf("first line %d %q: the 5 oldest are dropped, their numbers skipped", seq, lines[0])
	}
}

// TestPutBackAfterTrim: a batch fails while the job writes more than the buffer holds, so
// the buffer dropped lines newer than the batch. Every line left must keep its own number: the
// batch is older than the dropped lines, it goes too and NetStudio sees one gap.
func TestPutBackAfterTrim(t *testing.T) {
	r := &run{}
	out := &output{run: r, log: quiet()}
	for i := 1; i <= 5; i++ {
		out.Log("%d", i)
	}
	seq, batch := r.takeLines(MaxLogLines)
	for i := 6; i <= MaxBufferedLines+8; i++ { // 3 lines over the bound while the batch is out
		out.Log("%d", i)
	}
	r.putBack(seq, batch)
	first, lines := r.takeLines(MaxBufferedLines + 10)
	if len(lines) != MaxBufferedLines {
		t.Fatalf("%d lines kept", len(lines))
	}
	for i, line := range lines {
		if want := strconv.FormatInt(first+int64(i), 10); line != want {
			t.Fatalf("line numbered %s is %q (first %d)", want, line, first)
		}
	}
	if first != 9 {
		t.Errorf("first line %d, want 9: 6, 7 and 8 were dropped", first)
	}
}

func TestLogBatchesAreNumbered(t *testing.T) {
	client := &fakeAPI{logDown: 1}
	d := NewDispatcher(client, quiet())
	r := &run{id: 3}
	out := &output{run: r, log: quiet()}
	out.Log("one")
	out.Log("two")
	d.flush(context.Background(), quiet(), r) // NetStudio down: put back
	out.Log("three")
	d.flush(context.Background(), quiet(), r)
	out.Log("four")
	d.flush(context.Background(), quiet(), r)
	if !slices.Equal(client.seqs, []int64{1, 4}) || strings.Join(client.allLines(), "|") != "one|two|three|four" {
		t.Errorf("seqs %v lines %q", client.seqs, client.allLines())
	}
}

func TestLogConflictStopsTheJob(t *testing.T) {
	client := &fakeAPI{logErr: &api.Error{Status: http.StatusConflict, Code: "job_conflict", Message: "Job 9 is failed"}}
	d := NewDispatcher(client, quiet())
	d.LogInterval = 5 * time.Millisecond
	d.Register("long", func(ctx context.Context, _ api.Job, out Output) (any, error) {
		out.Log("working")
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(5 * time.Second):
			return nil, errors.New("not stopped")
		}
	})
	d.Start(context.Background(), client.job(9, "long"))
	d.Wait()
	res := client.results[9]
	if res.Status != api.JobFailed || !strings.Contains(res.Error, "NetStudio stopped the job") {
		t.Fatalf("result %+v", res)
	}
}

// quick makes the delivery of a result fast: the waits are in milliseconds.
func quick(d *Dispatcher) {
	d.ResultBackoffUnit = time.Millisecond
	d.ResultBackoffMax = 8 * time.Millisecond
	d.ResultRetryWindow = 2 * time.Second
}

func cut() error { return errors.New("heartbeat failed: context deadline exceeded") }

func TestResultIsSentAgainAfterANetworkCut(t *testing.T) {
	client := &fakeAPI{resultFail: []error{cut(), cut(), &api.Error{Status: http.StatusBadGateway}, cut()}}
	d := NewDispatcher(client, quiet())
	quick(d)
	done := false
	d.OnDone = func(api.Job) { done = true }
	d.Register("ok", func(ctx context.Context, job api.Job, out Output) (any, error) {
		out.Log("ten steps ok")
		return map[string]int{"steps": 10}, nil
	})
	d.Start(context.Background(), client.job(21, "ok"))
	d.Wait()
	if client.resultCalls != 5 {
		t.Errorf("%d result calls, want 4 failures then the one that works", client.resultCalls)
	}
	if res := client.results[21]; res.Status != api.JobSucceeded || string(res.Result) != `{"steps":10}` {
		t.Errorf("the result that arrives is the real one: %+v", res)
	}
	if !done {
		t.Error("OnDone is called once the result is delivered")
	}
}

func TestTheJobStaysRunningWhileItsResultIsNotDelivered(t *testing.T) {
	// The heartbeats read Running(): the job must be there, saying why, until the result is in.
	gate := make(chan struct{})
	client := &gatedAPI{fakeAPI: fakeAPI{}, gate: gate}
	d := NewDispatcher(client, quiet())
	quick(d)
	d.ResultBackoffMax = 5 * time.Millisecond
	d.Register("ok", func(ctx context.Context, job api.Job, out Output) (any, error) {
		out.Progress(100, "all steps done")
		return struct{}{}, nil
	})
	d.Start(context.Background(), client.job(22, "ok"))
	deadline := time.Now().Add(2 * time.Second)
	for client.calls() < 3 && time.Now().Before(deadline) {
		time.Sleep(2 * time.Millisecond)
	}
	running := d.Running()
	if len(running) != 1 || running[0].ID != 22 || running[0].Progress.Percent != 100 ||
		!strings.Contains(running[0].Progress.Message, "delivering the result") {
		t.Fatalf("running %+v: the job is alive and says its result is not delivered", running)
	}
	close(gate)
	d.Wait()
	if len(d.Running()) != 0 || client.results[22].Status != api.JobSucceeded {
		t.Errorf("after the network is back: running %+v result %+v", d.Running(), client.results[22])
	}
}

// gatedAPI fails Result as an unreachable NetStudio until gate is closed.
type gatedAPI struct {
	fakeAPI
	gate chan struct{}
	n    int
}

func (g *gatedAPI) calls() int {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.n
}

func (g *gatedAPI) Result(ctx context.Context, id int64, req api.ResultRequest) (api.Job, error) {
	select {
	case <-g.gate:
		return g.fakeAPI.Result(ctx, id, req)
	default:
		g.mu.Lock()
		g.n++
		g.mu.Unlock()
		return api.Job{}, cut()
	}
}

func TestResultRefusedByNetStudioIsNotSentAgain(t *testing.T) {
	for _, status := range []int{http.StatusConflict, http.StatusNotFound, http.StatusBadRequest, http.StatusForbidden} {
		client := &fakeAPI{resultFail: []error{&api.Error{Status: status, Message: "job is no longer held"}}}
		var logs strings.Builder
		d := NewDispatcher(client, slog.New(slog.NewTextHandler(&logs, nil)))
		quick(d)
		d.Register("ok", func(ctx context.Context, job api.Job, out Output) (any, error) { return struct{}{}, nil })
		d.Start(context.Background(), client.job(23, "ok"))
		d.Wait()
		if client.resultCalls != 1 {
			t.Errorf("status %d: %d calls, the answer is final", status, client.resultCalls)
		}
		if !strings.Contains(logs.String(), "NetStudio refused the result, not sent again") ||
			!strings.Contains(logs.String(), "status="+strconv.Itoa(status)) {
			t.Errorf("status %d: the log says what happened:\n%s", status, logs.String())
		}
	}
}

func TestResultGivesUpAfterTheWindow(t *testing.T) {
	client := &fakeAPI{}
	for i := 0; i < 1000; i++ {
		client.resultFail = append(client.resultFail, cut())
	}
	var logs strings.Builder
	d := NewDispatcher(client, slog.New(slog.NewTextHandler(&logs, nil)))
	d.ResultBackoffUnit, d.ResultBackoffMax, d.ResultRetryWindow = time.Millisecond, 4*time.Millisecond, 60*time.Millisecond
	d.Register("ok", func(ctx context.Context, job api.Job, out Output) (any, error) { return struct{}{}, nil })
	start := time.Now()
	d.Start(context.Background(), client.job(24, "ok"))
	d.Wait()
	if took := time.Since(start); took < 40*time.Millisecond || took > 2*time.Second {
		t.Errorf("gave up after %s, around the 60 ms window", took)
	}
	if client.resultCalls < 4 {
		t.Errorf("%d attempts", client.resultCalls)
	}
	if !strings.Contains(logs.String(), "the result could not be delivered within") {
		t.Errorf("the log says it gave up:\n%s", logs.String())
	}
}

func TestResultBackoffGrowsThenStaysAtTheMaximum(t *testing.T) {
	client := &fakeAPI{}
	for i := 0; i < 7; i++ {
		client.resultFail = append(client.resultFail, cut())
	}
	var logs strings.Builder
	d := NewDispatcher(client, slog.New(slog.NewTextHandler(&logs, nil)))
	d.ResultBackoffUnit, d.ResultBackoffMax, d.ResultRetryWindow = time.Millisecond, 16*time.Millisecond, 5*time.Second
	d.Register("ok", func(ctx context.Context, job api.Job, out Output) (any, error) { return struct{}{}, nil })
	d.Start(context.Background(), client.job(25, "ok"))
	d.Wait()
	var waits []string
	for _, line := range strings.Split(logs.String(), "\n") {
		if i := strings.Index(line, " in="); i >= 0 && strings.Contains(line, "result not delivered") {
			waits = append(waits, strings.Fields(line[i+4:])[0])
		}
	}
	want := []string{"1ms", "2ms", "4ms", "8ms", "16ms", "16ms", "16ms"}
	if strings.Join(waits, " ") != strings.Join(want, " ") {
		t.Errorf("waits %v, want %v (1, 2, 4, 8, 16, then the maximum)", waits, want)
	}
}

func TestStoppingDaemonDoesNotWaitForTheWindow(t *testing.T) {
	client := &fakeAPI{}
	for i := 0; i < 50; i++ {
		client.resultFail = append(client.resultFail, cut())
	}
	d := NewDispatcher(client, quiet())
	d.ResultBackoffUnit, d.ResultBackoffMax, d.ResultRetryWindow = 50*time.Millisecond, time.Second, time.Minute
	ctx, cancel := context.WithCancel(context.Background())
	d.Register("wait", func(ctx context.Context, job api.Job, out Output) (any, error) {
		cancel()
		<-ctx.Done()
		return nil, ctx.Err()
	})
	start := time.Now()
	d.Start(ctx, client.job(26, "wait"))
	d.Wait()
	if took := time.Since(start); took > time.Second || client.resultCalls != 1 {
		t.Errorf("stopped after %s and %d calls: one attempt, no waiting", took, client.resultCalls)
	}
}

func TestLogLinesComeBackInTheBufferDuringACutAndAreSentLater(t *testing.T) {
	client := &fakeAPI{logDown: 3}
	d := NewDispatcher(client, quiet())
	d.LogInterval = 5 * time.Millisecond
	quick(d)
	step := make(chan struct{})
	d.Register("slow", func(ctx context.Context, job api.Job, out Output) (any, error) {
		out.Log("one")
		out.Log("two")
		time.Sleep(60 * time.Millisecond) // the cut lasts: the first three log calls fail
		out.Log("three")
		close(step)
		return struct{}{}, nil
	})
	d.Start(context.Background(), client.job(27, "slow"))
	d.Wait()
	<-step
	if got := strings.Join(client.allLines(), "|"); got != "one|two|three" {
		t.Errorf("lines %q: nothing lost, nothing twice", got)
	}
	if client.seqs[0] != 1 {
		t.Errorf("the lines kept their numbers: %v", client.seqs)
	}
}

func TestLogRefusedByNetStudioIsNotSentAgainAndStopsTheJob(t *testing.T) {
	client := &fakeAPI{logErr: &api.Error{Status: http.StatusConflict, Message: "job expired"}}
	var logs strings.Builder
	d := NewDispatcher(client, slog.New(slog.NewTextHandler(&logs, nil)))
	d.LogInterval = 5 * time.Millisecond
	quick(d)
	d.Register("long", func(ctx context.Context, job api.Job, out Output) (any, error) {
		out.Log("a line")
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(2 * time.Second):
			return struct{}{}, nil
		}
	})
	start := time.Now()
	d.Start(context.Background(), client.job(28, "long"))
	d.Wait()
	if time.Since(start) > time.Second {
		t.Error("a 409 on the log stops the job")
	}
	if !strings.Contains(logs.String(), "NetStudio no longer accepts this job") {
		t.Errorf("the log says why:\n%s", logs.String())
	}
	if len(client.logs) != 1 {
		t.Errorf("%d log calls: a refused batch is dropped, not sent again", len(client.logs))
	}
}

// TestResultSurvivesACutWithTheRealClient: a server that drops the connections of the result
// calls for a while, then comes back; the real client and the dispatcher deliver the result
// that was computed before the cut.
func TestResultSurvivesACutWithTheRealClient(t *testing.T) {
	var mu sync.Mutex
	var drops, posted int
	var body string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasSuffix(r.URL.Path, "/claim"):
			_, _ = w.Write([]byte(`{"id": 31, "type": "ok", "status": "claimed", "attempt": 1, "payload": {}}`))
		case strings.HasSuffix(r.URL.Path, "/log"):
			_, _ = w.Write([]byte(`{}`))
		case strings.HasSuffix(r.URL.Path, "/result"):
			mu.Lock()
			defer mu.Unlock()
			if drops < 7 { // the network is cut: the connection dies without an answer
				drops++
				conn, _, _ := w.(http.Hijacker).Hijack()
				_ = conn.Close()
				return
			}
			data, _ := io.ReadAll(r.Body)
			posted++
			body = string(data)
			_, _ = w.Write([]byte(`{"id": 31, "status": "succeeded"}`))
		}
	}))
	t.Cleanup(server.Close)
	client := api.New(server.URL, api.Options{
		Attempts: 2,
		Sleep:    func(context.Context, time.Duration) error { return nil },
	})
	client.SetCredential(&api.Credential{})
	d := NewDispatcher(client, quiet())
	quick(d)
	d.Register("ok", func(ctx context.Context, job api.Job, out Output) (any, error) {
		return map[string]string{"steps": "ten, all ok"}, nil
	})
	d.Start(context.Background(), api.Job{ID: 31, Type: "ok", Payload: json.RawMessage("{}"), Status: api.JobQueued})
	d.Wait()
	mu.Lock()
	defer mu.Unlock()
	if posted != 1 || !strings.Contains(body, "ten, all ok") || !strings.Contains(body, `"succeeded"`) {
		t.Errorf("posted %d times, body %s (after %d dropped calls)", posted, body, drops)
	}
}
