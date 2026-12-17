package jobs

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"time"

	"netstudio/daemon/internal/api"
)

// transfer drives the resumes of a cut transfer between the daemon and NetStudio: the files
// of a build and the archives of a volume move.
type transfer struct {
	Budget  time.Duration
	Backoff api.Backoff
	Sleep   func(ctx context.Context, d time.Duration) error
	Now     func() time.Time
}

// fetchFunc downloads a file from offset into w (api.Client.DownloadBuildFile and the like).
type fetchFunc func(ctx context.Context, offset int64, w io.Writer) (api.Download, error)

// startFunc starts or resumes an upload of size bytes; putFunc sends one chunk at offset.
type (
	startFunc func(ctx context.Context, size int64) (api.UploadState, error)
	putFunc   func(ctx context.Context, offset int64, chunk io.Reader, length int64) (api.UploadState, error)
)

// fetch downloads a file to dest with get, resuming a cut download while a byte arrived within
// Budget. gone is the error of a 404 (NetStudio no longer serves the file); what names the file
// in a refusal ("the recipe").
func (t transfer) fetch(ctx context.Context, get fetchFunc, dest string, size int64, label string, out Output, progress func(float64), gone, what string) error {
	f, err := os.OpenFile(dest, os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return fmt.Errorf("cannot write %s: %w", dest, err)
	}
	defer f.Close()
	if progress == nil {
		progress = func(float64) {}
	}
	w := &partFile{f: f, size: size, progress: progress, out: out, reference: label}
	lastByte, failures := t.Now(), 0
	for attempt := 1; ; attempt++ {
		offset, err := w.resume()
		if err != nil {
			return fmt.Errorf("cannot write %s: %w", dest, err)
		}
		if size > 0 && offset == size {
			return nil
		}
		if size > 0 && offset > size {
			if err := w.Restart(); err != nil {
				return err
			}
			offset = 0
		}
		d, err := get(ctx, offset, w)
		if w.n > offset {
			lastByte, failures = t.Now(), 0
		}
		if w.err != nil {
			return fmt.Errorf("cannot write %s: %w", dest, w.err)
		}
		if err == nil {
			want := size
			if want <= 0 {
				want = d.Size
			}
			if want <= 0 || w.n == want {
				out.Log("%s: downloaded, %s", label, humanBytes(uint64(w.n)))
				return nil
			}
			err = fmt.Errorf("the file has %d bytes, %d expected", w.n, want)
			if w.n > want {
				_ = w.Restart()
			}
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		switch status := api.StatusOf(err); {
		case status == http.StatusRequestedRangeNotSatisfiable:
			if rerr := w.Restart(); rerr != nil {
				return rerr
			}
		case status == http.StatusNotFound:
			return errors.New(gone)
		case status != 0 && !api.IsRetryable(err):
			return fmt.Errorf("NetStudio refused the download of %s: %w", what, err)
		}
		delay := t.Backoff.Delay(failures)
		failures++
		if idle := t.Now().Sub(lastByte); idle+delay > t.Budget {
			return fmt.Errorf("the download of %s received nothing for %s (%d attempts), last: %v",
				label, idle.Round(time.Second), attempt, err)
		}
		out.Log("%s: download cut at %s (%v), resuming in %s", label, humanBytes(uint64(w.n)), err, delay.Round(time.Second))
		if err := t.Sleep(ctx, delay); err != nil {
			return err
		}
	}
}

// upload sends the file archive in chunks from what NetStudio holds (start answers the state,
// put sends one chunk), resyncing after a cut while NetStudio received a byte within Budget.
// progress gets the percent sent after each chunk; sent is the log line once all is in.
func (t transfer) upload(ctx context.Context, start startFunc, put putFunc, archive string, out Output, progress func(percent int64), sent string) error {
	f, err := os.Open(archive)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	size := info.Size()
	state, err := start(ctx, size)
	if err != nil {
		return fmt.Errorf("NetStudio refused the archive: %w", err)
	}
	if state.ReceivedBytes > 0 && state.Status == uploadReceiving {
		out.Log("upload: resuming at %s of %s", humanBytes(uint64(state.ReceivedBytes)), humanBytes(uint64(size)))
	}
	lastByte, failures := t.Now(), 0
	logged := int64(0)
	for state.Status == uploadReceiving {
		offset := state.ReceivedBytes
		length := min(state.ChunkSize, size-offset)
		if length <= 0 {
			return fmt.Errorf("NetStudio expects the archive from byte %d of %d", offset, size)
		}
		next, err := put(ctx, offset, io.NewSectionReader(f, offset, length), length)
		if err == nil {
			state = next
			if state.ReceivedBytes > offset {
				lastByte, failures = t.Now(), 0
			}
			percent := state.ReceivedBytes * 100 / size
			progress(percent)
			if quarter := state.ReceivedBytes * 4 / size; quarter > logged && quarter < 4 {
				logged = quarter
				out.Log("upload: %d%% sent", quarter*25)
			}
			continue
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		var apiErr *api.Error
		status := api.StatusOf(err)
		retry := status == 0 || api.IsRetryable(err) || status == http.StatusConflict ||
			(errors.As(err, &apiErr) && apiErr.Code == "chunk_incomplete")
		if !retry {
			return fmt.Errorf("NetStudio refused the archive: %w", err)
		}
		delay := t.Backoff.Delay(failures)
		failures++
		if idle := t.Now().Sub(lastByte); idle+delay > t.Budget {
			return fmt.Errorf("the upload of the archive progressed for nothing in %s, last: %v", idle.Round(time.Second), err)
		}
		out.Log("upload: cut at %s (%v), resuming in %s", humanBytes(uint64(offset)), err, delay.Round(time.Second))
		if err := t.Sleep(ctx, delay); err != nil {
			return err
		}
		// Resync: NetStudio may hold the whole archive already (the answer to the last chunk
		// was lost): then the state is verifying or done and the loop ends.
		fresh, err := start(ctx, size)
		if err != nil {
			if status := api.StatusOf(err); status != 0 && !api.IsRetryable(err) {
				return fmt.Errorf("NetStudio refused the archive: %w", err)
			}
			out.Log("upload: NetStudio not reachable (%v)", err)
			continue
		}
		if fresh.ReceivedBytes > offset {
			lastByte, failures = t.Now(), 0
		}
		state = fresh
	}
	switch state.Status {
	case uploadVerifying, uploadDone:
		out.Log("%s", sent)
		return nil
	}
	return fmt.Errorf("NetStudio refused the archive: %s", nonEmpty(state.StatusMessage, state.Status))
}
