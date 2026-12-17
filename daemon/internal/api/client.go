// Package api is the typed client of the NetStudio daemon API, /daemon/v1.
//
// The contract lives in tests/contract/ at the repository root; contract_test.go replays it
// against this client. Calls that fail on the network or with 429/5xx are sent again with
// backoff, except enroll: its token works once, so a lost answer must not be retried blindly.
package api

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Response headers sent by NetStudio on every answer. A server older than the
// rename sends only HeaderMinAgentVersion, read when HeaderMinDaemonVersion is missing.
const (
	HeaderVersion          = "X-NetStudio-Version"
	HeaderMinDaemonVersion = "X-NetStudio-Min-Daemon-Version"
	HeaderMinAgentVersion  = "X-NetStudio-Min-Agent-Version"
)

// prefix of every call.
const prefix = "/daemon/v1"

// MaxWait is the longest long-poll NetStudio accepts, in seconds.
const MaxWait = 25

// callTimeout bounds a call that is not a long-poll; a long-poll gets its wait on top.
const callTimeout = 30 * time.Second

// DefaultDownloadIdle is how long a download may receive nothing, headers included, before it
// is cut: a stalled connection would hold a transfer slot for ever, while a cut one is resumed
// by the caller from what it has.
const DefaultDownloadIdle = 2 * time.Minute

// Credential is the daemon id and secret issued at enrollment.
type Credential struct {
	DaemonID int64
	Secret   string
}

// Versions are the server version and the minimum daemon version NetStudio last announced.
type Versions struct {
	Server    string
	MinDaemon string
}

// Options configure a Client. Zero values take the defaults.
type Options struct {
	// HTTPClient sends the requests (default: a client without a global timeout; each call
	// has its own).
	HTTPClient *http.Client
	// UserAgent is sent in the User-Agent header.
	UserAgent string
	// Attempts is how many times a retryable call is sent at most (default 5).
	Attempts int
	// Backoff spaces the attempts (default DefaultBackoff).
	Backoff Backoff
	// Sleep waits between attempts (default Sleep); tests replace it.
	Sleep func(ctx context.Context, d time.Duration) error
	// OnVersions is called when the version headers change.
	OnVersions func(Versions)
	// DownloadIdle cuts a download that receives nothing for this long (default
	// DefaultDownloadIdle), so that the caller resumes it.
	DownloadIdle time.Duration
}

// Client calls the daemon API of one NetStudio server. It is safe for concurrent use.
type Client struct {
	baseURL string
	opts    Options

	mu         sync.Mutex
	credential *Credential
	versions   Versions
}

// New returns a client of the NetStudio server at baseURL (scheme and host, with an optional
// path prefix).
func New(baseURL string, opts Options) *Client {
	if opts.HTTPClient == nil {
		opts.HTTPClient = &http.Client{}
	}
	if opts.Attempts <= 0 {
		opts.Attempts = 5
	}
	if opts.Backoff == (Backoff{}) {
		opts.Backoff = DefaultBackoff
	}
	if opts.Sleep == nil {
		opts.Sleep = Sleep
	}
	if opts.DownloadIdle <= 0 {
		opts.DownloadIdle = DefaultDownloadIdle
	}
	return &Client{baseURL: strings.TrimRight(baseURL, "/"), opts: opts}
}

// SetCredential sets the credential sent in the Authorization header; nil sends none.
func (c *Client) SetCredential(cred *Credential) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.credential = cred
}

// Versions returns the version headers of the last answer.
func (c *Client) Versions() Versions {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.versions
}

// Enroll trades the enrollment token for the daemon credential (POST /enroll). It is
// sent once: a lost answer leaves the token used, and a new one is needed.
func (c *Client) Enroll(ctx context.Context, req EnrollRequest) (EnrollResponse, error) {
	var out EnrollResponse
	err := c.call(ctx, call{method: http.MethodPost, path: "/enroll", body: req, out: &out})
	return out, err
}

// Heartbeat sends versions, facts and running jobs (POST /heartbeat).
func (c *Client) Heartbeat(ctx context.Context, req HeartbeatRequest) (HeartbeatResponse, error) {
	var out HeartbeatResponse
	err := c.call(ctx, call{
		method: http.MethodPost, path: "/heartbeat", body: req, out: &out, retry: true,
	})
	return out, err
}

// NextJob long-polls for the next job of the host (GET /jobs/next?wait=<wait>). It returns
// nil and no error when no job came within wait seconds (204).
func (c *Client) NextJob(ctx context.Context, wait int) (*Job, error) {
	var out Job
	status := 0
	err := c.call(ctx, call{
		method:  http.MethodGet,
		path:    "/jobs/next?wait=" + strconv.Itoa(wait),
		out:     &out,
		retry:   true,
		timeout: callTimeout + time.Duration(max(wait, 0))*time.Second,
		status:  &status,
	})
	if err != nil || status == http.StatusNoContent {
		return nil, err
	}
	return &out, nil
}

// Claim claims a job for this daemon (POST /jobs/<id>/claim); claiming twice is harmless.
func (c *Client) Claim(ctx context.Context, id int64) (Job, error) {
	var out Job
	err := c.call(ctx, call{method: http.MethodPost, path: jobPath(id, "claim"), out: &out, retry: true})
	return out, err
}

// Log appends lines to the log of a job (POST /jobs/<id>/log); seq is the number of the
// first line within the claim (see LogRequest), which makes the retries of the call safe.
func (c *Client) Log(ctx context.Context, id int64, seq int64, lines []string) error {
	return c.call(ctx, call{
		method: http.MethodPost, path: jobPath(id, "log"), body: LogRequest{Seq: seq, Lines: lines}, retry: true,
	})
}

// Result posts the final status of a job (POST /jobs/<id>/result); sending the same result
// twice is harmless.
func (c *Client) Result(ctx context.Context, id int64, req ResultRequest) (Job, error) {
	var out Job
	err := c.call(ctx, call{
		method: http.MethodPost, path: jobPath(id, "result"), body: req, out: &out, retry: true,
	})
	return out, err
}

// SendInventory posts what is on the host (POST /inventory).
func (c *Client) SendInventory(ctx context.Context, inv Inventory) error {
	return c.call(ctx, call{method: http.MethodPost, path: "/inventory", body: inv, retry: true})
}

// Download is what DownloadArchive wrote.
type Download struct {
	// Status is 200 (the whole archive from byte 0) or 206 (the rest, from the offset).
	Status int
	// Written is the number of bytes written to the writer.
	Written int64
	// Size is the size of the whole archive, when the answer gives it.
	Size int64
}

// Restarter is a writer that can start again from byte 0 (a file it truncates).
type Restarter interface {
	Restart() error
}

// DownloadArchive writes the docker-archive of image id to w (GET /images/<id>/archive).
// With offset > 0 it asks for the rest of a cut download (Range: bytes=<offset>-):
// the answer is 206 with that part, or 200 with the whole archive when the server ignores the
// range, so the caller must start its file again from 0 then: when w is a Restarter, its
// Restart is called before the first byte is written. 416 means the offset is past the end.
// Not retried here: the caller resumes from what it has written.
func (c *Client) DownloadArchive(ctx context.Context, id int64, offset int64, w io.Writer) (Download, error) {
	return c.download(ctx, "/images/"+strconv.FormatInt(id, 10)+"/archive", offset, w)
}

// DownloadVolumeArchive writes the tar of a volume during a move to w
// (GET /volume-archives/<id>), resuming from offset like DownloadArchive.
func (c *Client) DownloadVolumeArchive(ctx context.Context, id int64, offset int64, w io.Writer) (Download, error) {
	return c.download(ctx, volumeArchivePath(id), offset, w)
}

// Files of a build NetStudio serves to the build host.
const (
	BuildRecipe     = "recipe"
	BuildVendorFile = "vendor-file"
)

// DownloadBuildFile writes a file of build id to w (GET /builds/<id>/recipe or
// /builds/<id>/vendor-file), resuming from offset like DownloadArchive.
func (c *Client) DownloadBuildFile(ctx context.Context, id int64, name string, offset int64, w io.Writer) (Download, error) {
	return c.download(ctx, "/builds/"+strconv.FormatInt(id, 10)+"/"+name, offset, w)
}

// errStalled is the cause of a download cut by its idle deadline.
var errStalled = errors.New("stalled")

// DownloadInstallFile writes a file NetStudio serves for the install (GET /install/<name>),
// such as the daemon binary of a self update, to w. The call carries the
// credential although /install is public. Not resumed: the caller starts again.
func (c *Client) DownloadInstallFile(ctx context.Context, name string, w io.Writer) (Download, error) {
	return c.downloadURL(ctx, "", "/install/"+name, 0, w)
}

// download writes the file at path to w, from offset (Range) when it is above 0.
func (c *Client) download(ctx context.Context, path string, offset int64, w io.Writer) (Download, error) {
	return c.downloadURL(ctx, prefix, path, offset, w)
}

// downloadURL is download under base ("" for the root of the server); errors name path. It is
// cut when nothing arrives for opts.DownloadIdle.
func (c *Client) downloadURL(ctx context.Context, base, path string, offset int64, w io.Writer) (Download, error) {
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	idle := time.AfterFunc(c.opts.DownloadIdle, func() { cancel(errStalled) })
	defer idle.Stop()
	out, err := c.downloadOnce(ctx, base, path, offset, &idleReader{idle: idle, d: c.opts.DownloadIdle}, w)
	if err != nil && errors.Is(context.Cause(ctx), errStalled) {
		err = fmt.Errorf("GET %s: nothing received for %s, connection cut: %w", path, c.opts.DownloadIdle, err)
	}
	return out, err
}

// idleReader pushes back the idle deadline of a download at each byte read.
type idleReader struct {
	r    io.Reader
	idle *time.Timer
	d    time.Duration
}

func (r *idleReader) Read(p []byte) (int, error) {
	n, err := r.r.Read(p)
	if n > 0 {
		r.idle.Reset(r.d)
	}
	return n, err
}

func (c *Client) downloadOnce(ctx context.Context, base, path string, offset int64, body *idleReader, w io.Writer) (Download, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+base+path, nil)
	if err != nil {
		return Download{}, fmt.Errorf("GET %s: %w", path, err)
	}
	if offset > 0 {
		req.Header.Set("Range", "bytes="+strconv.FormatInt(offset, 10)+"-")
	}
	if c.opts.UserAgent != "" {
		req.Header.Set("User-Agent", c.opts.UserAgent)
	}
	c.mu.Lock()
	cred := c.credential
	c.mu.Unlock()
	if cred != nil {
		req.Header.Set("Authorization", fmt.Sprintf("Bearer %d.%s", cred.DaemonID, cred.Secret))
	}
	resp, err := c.opts.HTTPClient.Do(req)
	if err != nil {
		return Download{}, fmt.Errorf("GET %s: %w", path, err)
	}
	defer resp.Body.Close()
	c.noteVersions(resp.Header)
	if resp.StatusCode != http.StatusOK && resp.StatusCode != http.StatusPartialContent {
		data, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
		return Download{}, answerError(resp.StatusCode, data)
	}
	out := Download{Status: resp.StatusCode, Size: resp.ContentLength}
	if resp.StatusCode == http.StatusPartialContent {
		out.Size = rangeSize(resp.Header.Get("Content-Range"))
	}
	if offset > 0 && resp.StatusCode == http.StatusOK {
		if r, ok := w.(Restarter); ok {
			if err := r.Restart(); err != nil {
				return out, fmt.Errorf("GET %s: start the archive again: %w", path, err)
			}
		}
	}
	body.r = resp.Body
	out.Written, err = io.Copy(w, body)
	if err != nil {
		return out, fmt.Errorf("GET %s: read the answer: %w", path, err)
	}
	return out, nil
}

// rangeSize returns the full size of "bytes <from>-<to>/<size>", or -1 when unknown.
func rangeSize(contentRange string) int64 {
	_, size, ok := strings.Cut(contentRange, "/")
	if !ok {
		return -1
	}
	n, err := strconv.ParseInt(size, 10, 64)
	if err != nil {
		return -1
	}
	return n
}

// StartBuildUpload starts, or resumes, the upload of the archive of build id
// (POST /builds/<id>/archive): NetStudio answers the bytes it already holds.
func (c *Client) StartBuildUpload(ctx context.Context, id int64, size int64) (UploadState, error) {
	return c.startUpload(ctx, buildArchivePath(id), size)
}

// StartVolumeUpload starts, or resumes, the upload of the tar of a volume during a move
// (POST /volume-archives/<id>), as StartBuildUpload.
func (c *Client) StartVolumeUpload(ctx context.Context, id int64, size int64) (UploadState, error) {
	return c.startUpload(ctx, volumeArchivePath(id), size)
}

// startUpload asks NetStudio for the state of the upload at path.
func (c *Client) startUpload(ctx context.Context, path string, size int64) (UploadState, error) {
	var out UploadState
	err := c.call(ctx, call{
		method: http.MethodPost, path: path, body: UploadStartRequest{SizeBytes: size},
		out: &out, retry: true,
	})
	return out, err
}

// chunkTimeout bounds the PUT of one chunk (64 MiB on a slow link).
const chunkTimeout = 10 * time.Minute

// PutBuildChunk sends one chunk of the archive of build id at offset
// (PUT /builds/<id>/archive?offset=N, raw body). Not retried here: on an error the caller
// asks for the state again (StartBuildUpload) and sends from received_bytes. A 409 is an
// *Error; its state is lost, the caller resyncs.
func (c *Client) PutBuildChunk(ctx context.Context, id int64, offset int64, chunk io.Reader, length int64) (UploadState, error) {
	return c.putChunk(ctx, buildArchivePath(id), offset, chunk, length)
}

// PutVolumeChunk sends one chunk of the tar of a volume at offset
// (PUT /volume-archives/<id>?offset=N), as PutBuildChunk.
func (c *Client) PutVolumeChunk(ctx context.Context, id int64, offset int64, chunk io.Reader, length int64) (UploadState, error) {
	return c.putChunk(ctx, volumeArchivePath(id), offset, chunk, length)
}

// putChunk sends one chunk of the upload at base, at offset.
func (c *Client) putChunk(ctx context.Context, base string, offset int64, chunk io.Reader, length int64) (UploadState, error) {
	ctx, cancel := context.WithTimeout(ctx, chunkTimeout)
	defer cancel()
	path := base + "?offset=" + strconv.FormatInt(offset, 10)
	data, err := c.putRaw(ctx, path, chunk, length, "application/octet-stream")
	if err != nil {
		return UploadState{}, err
	}
	var out UploadState
	if err := json.Unmarshal(data, &out); err != nil {
		return UploadState{}, fmt.Errorf("PUT %s: decode the answer: %w", path, err)
	}
	return out, nil
}

// putRaw sends one PUT of length bytes of body at path (after /daemon/v1) with its
// Content-Type, and returns the answer of a success; any other answer is an *Error.
func (c *Client) putRaw(ctx context.Context, path string, body io.Reader, length int64, contentType string) ([]byte, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPut, c.baseURL+prefix+path, body)
	if err != nil {
		return nil, fmt.Errorf("PUT %s: %w", path, err)
	}
	req.ContentLength = length
	req.Header.Set("Content-Type", contentType)
	req.Header.Set("Accept", "application/json")
	if c.opts.UserAgent != "" {
		req.Header.Set("User-Agent", c.opts.UserAgent)
	}
	c.mu.Lock()
	cred := c.credential
	c.mu.Unlock()
	if cred != nil {
		req.Header.Set("Authorization", fmt.Sprintf("Bearer %d.%s", cred.DaemonID, cred.Secret))
	}
	resp, err := c.opts.HTTPClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("PUT %s: %w", path, err)
	}
	defer resp.Body.Close()
	c.noteVersions(resp.Header)
	data, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return nil, fmt.Errorf("PUT %s: read the answer: %w", path, err)
	}
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		return nil, answerError(resp.StatusCode, data)
	}
	return data, nil
}

func buildArchivePath(id int64) string {
	return "/builds/" + strconv.FormatInt(id, 10) + "/archive"
}

func volumeArchivePath(id int64) string {
	return "/volume-archives/" + strconv.FormatInt(id, 10)
}

func jobPath(id int64, action string) string {
	return "/jobs/" + strconv.FormatInt(id, 10) + "/" + action
}

// call is one API call.
type call struct {
	method string
	path   string // after /daemon/v1, with the query string
	body   any    // encoded as JSON; nil sends no body
	raw    []byte // sent as is instead of body (tests send bodies that are not JSON)
	out    any    // decoded from a 2xx answer that has a body
	retry  bool
	// timeout of one attempt (default callTimeout).
	timeout time.Duration
	// status receives the HTTP status of a successful answer.
	status *int
}

// call sends c, again with backoff while the error is retryable and c.retry is set.
func (c *Client) call(ctx context.Context, cl call) error {
	payload := cl.raw
	if payload == nil && cl.body != nil {
		var err error
		if payload, err = json.Marshal(cl.body); err != nil {
			return fmt.Errorf("encode %s %s: %w", cl.method, cl.path, err)
		}
	}
	attempts := 1
	if cl.retry {
		attempts = c.opts.Attempts
	}
	var err error
	for attempt := 0; attempt < attempts; attempt++ {
		if attempt > 0 {
			if sleepErr := c.opts.Sleep(ctx, c.opts.Backoff.Delay(attempt-1)); sleepErr != nil {
				return err
			}
		}
		err = c.send(ctx, cl, payload)
		if err == nil || !retryable(err) || ctx.Err() != nil {
			return err
		}
	}
	return err
}

// send makes one attempt of cl.
func (c *Client) send(ctx context.Context, cl call, payload []byte) error {
	timeout := cl.timeout
	if timeout == 0 {
		timeout = callTimeout
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	var body io.Reader
	if payload != nil {
		body = bytes.NewReader(payload)
	}
	req, err := http.NewRequestWithContext(ctx, cl.method, c.baseURL+prefix+cl.path, body)
	if err != nil {
		return fmt.Errorf("%s %s: %w", cl.method, cl.path, err)
	}
	req.Header.Set("Accept", "application/json")
	if cl.method != http.MethodGet {
		req.Header.Set("Content-Type", "application/json")
	}
	if c.opts.UserAgent != "" {
		req.Header.Set("User-Agent", c.opts.UserAgent)
	}
	c.mu.Lock()
	cred := c.credential
	c.mu.Unlock()
	if cred != nil {
		req.Header.Set("Authorization", fmt.Sprintf("Bearer %d.%s", cred.DaemonID, cred.Secret))
	}

	resp, err := c.opts.HTTPClient.Do(req)
	if err != nil {
		return fmt.Errorf("%s %s: %w", cl.method, cl.path, err)
	}
	defer resp.Body.Close()
	c.noteVersions(resp.Header)
	data, err := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
	if err != nil {
		return fmt.Errorf("%s %s: read the answer: %w", cl.method, cl.path, err)
	}

	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		return answerError(resp.StatusCode, data)
	}
	if cl.status != nil {
		*cl.status = resp.StatusCode
	}
	if cl.out != nil && resp.StatusCode != http.StatusNoContent && len(data) > 0 {
		if err := json.Unmarshal(data, cl.out); err != nil {
			return fmt.Errorf("%s %s: decode the answer: %w", cl.method, cl.path, err)
		}
	}
	return nil
}

// answerError builds the Error of a non-2xx answer; a body that is not {code, message}
// (a proxy error page) is kept, cut, as the message.
func answerError(status int, data []byte) error {
	apiErr := &Error{Status: status}
	if json.Unmarshal(data, apiErr) != nil || apiErr.Code == "" {
		text := strings.TrimSpace(string(data))
		if len(text) > 200 {
			text = text[:200] + "..."
		}
		apiErr.Code = strings.ToLower(strings.ReplaceAll(http.StatusText(status), " ", "_"))
		apiErr.Message = text
		apiErr.foreign = true
	}
	return apiErr
}

// noteVersions keeps the version headers and calls OnVersions when they change.
func (c *Client) noteVersions(h http.Header) {
	v := Versions{Server: h.Get(HeaderVersion), MinDaemon: h.Get(HeaderMinDaemonVersion)}
	if v.MinDaemon == "" {
		v.MinDaemon = h.Get(HeaderMinAgentVersion)
	}
	if v == (Versions{}) {
		return
	}
	c.mu.Lock()
	changed := v != c.versions
	c.versions = v
	c.mu.Unlock()
	if changed && c.opts.OnVersions != nil {
		c.opts.OnVersions(v)
	}
}

// ErrNoCredential is returned by callers that need a credential and have none.
var ErrNoCredential = errors.New("the daemon is not enrolled: run netstudio-daemon enroll --token <token>")
