package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

// Job types of the image transfers.
const (
	ImagesEnsure = "images.ensure"
	ImagesRemove = "images.remove"
)

// Statuses of one image in the result of an image job (tests/contract/README.md).
const (
	ImageLoaded  = "loaded"
	ImagePresent = "present"
	ImageRemoved = "removed"
	ImageAbsent  = "absent"
	ImageInUse   = "in_use"
	ImageError   = "error"
)

// Defaults of the image transfers.
const (
	// MaxTransfers is how many archives are downloaded and loaded at once.
	MaxTransfers = 2
	// ResumeBudget is how long a cut download keeps being resumed without receiving a byte
	// before the image fails: a NetStudio restart (~20 s) or a short network outage must not
	// fail a push or a lab start. Each byte received starts the budget again.
	ResumeBudget = 2 * time.Minute
	// resumeMaxDelay caps the delay between two resumes: 1 s, 2 s, 4 s ... up to 15 s, so that a download
	// goes on soon after NetStudio is back.
	resumeMaxDelay = 15 * time.Second
	// StalePart is the age after which a partial download nobody resumed is deleted.
	StalePart = 7 * 24 * time.Hour
	// DefaultDockerRoot is Docker's data root, where a loaded image takes its space.
	DefaultDockerRoot = "/var/lib/docker"
	partSuffix        = ".tar.part"
)

// ErrDiskFull fails an image that does not fit on the host.
var ErrDiskFull = errors.New("not enough free disk on the host")

// ImageItem is one image of an image job payload.
type ImageItem struct {
	ID        int64    `json:"id"`
	Reference string   `json:"reference"`
	ImageID   string   `json:"image_id"`
	Layers    []string `json:"layers"`
	SizeBytes int64    `json:"size_bytes"`
	URL       string   `json:"url"`
}

// ImageOutcome is what the daemon did with one image.
type ImageOutcome struct {
	ID     int64  `json:"id"`
	Status string `json:"status"`
	Error  string `json:"error,omitempty"`
}

// ImagesResult is the result of images.ensure and images.remove.
type ImagesResult struct {
	Images []ImageOutcome `json:"images"`
}

// Space is the free space of a filesystem and its device, to know whether two folders share it.
type Space struct {
	Free   uint64
	Device uint64
}

// Archives downloads image archives from NetStudio (api.Client implements it).
type Archives interface {
	DownloadArchive(ctx context.Context, id int64, offset int64, w io.Writer) (api.Download, error)
}

// Images handles images.ensure and images.remove: it downloads archives (resuming a cut
// download with Range), loads them into Docker and removes references. An image is on the
// host when its reference names an image with the same ID or the same layers.
type Images struct {
	Docker   docker.Client
	Archives Archives
	// Dir holds the archives being downloaded; a partial file is resumed by the next attempt.
	Dir string
	// DockerRoot is checked for free space with Dir (default DefaultDockerRoot).
	DockerRoot string
	// Space reads the free space of a folder (default DiskSpace).
	Space func(path string) (Space, error)
	// Budget, Backoff, Sleep and Now drive the resumes of a cut download: resumed while it
	// received a byte within the last Budget.
	Budget  time.Duration
	Backoff api.Backoff
	Sleep   func(ctx context.Context, d time.Duration) error
	Now     func() time.Time

	slots chan struct{}
	mu    sync.Mutex
	locks map[string]*sync.Mutex
}

// NewImages returns the image handlers, downloading into dir.
func NewImages(d docker.Client, archives Archives, dir string) *Images {
	return &Images{
		Docker:     d,
		Archives:   archives,
		Dir:        dir,
		DockerRoot: DefaultDockerRoot,
		Space:      DiskSpace,
		Budget:     ResumeBudget,
		Backoff:    api.Backoff{Base: time.Second, Max: resumeMaxDelay},
		Sleep:      api.Sleep,
		Now:        time.Now,
		slots:      make(chan struct{}, MaxTransfers),
		locks:      map[string]*sync.Mutex{},
	}
}

// readItems reads the images of an image job payload.
func readItems(payload json.RawMessage, download bool) ([]ImageItem, error) {
	var body struct {
		Images []ImageItem `json:"images"`
	}
	if err := json.Unmarshal(payload, &body); err != nil {
		return nil, fmt.Errorf("The job payload is not readable by this daemon (%v): update the daemon.", err)
	}
	for _, item := range body.Images {
		switch {
		case item.ID <= 0 || strings.TrimSpace(item.Reference) == "":
			return nil, fmt.Errorf("The job payload has an image without id or reference (%+v).", item)
		case item.ImageID == "" && len(item.Layers) == 0:
			return nil, fmt.Errorf("The job payload gives neither the image id nor the layers of %s.", item.Reference)
		case download && item.SizeBytes < 0:
			return nil, fmt.Errorf("The job payload gives a negative size for %s.", item.Reference)
		}
	}
	return body.Images, nil
}

// Ensure is the handler of images.ensure: each image is found already there (present), or
// downloaded and loaded (loaded). Up to MaxTransfers images of all jobs move at once. The
// job fails when an image fails; the result still says what happened to each one.
func (m *Images) Ensure(ctx context.Context, job api.Job, out Output) (any, error) {
	items, err := readItems(job.Payload, true)
	if err != nil {
		return nil, err
	}
	m.cleanStale(out)
	progress := newBatchProgress(out, len(items), "images")
	outcomes := make([]ImageOutcome, len(items))
	var wg sync.WaitGroup
	for i, item := range items {
		wg.Add(1)
		go func() {
			defer wg.Done()
			status, err := m.ensure(ctx, item, out, func(f float64) { progress.set(i, f) })
			outcomes[i] = outcome(item, status, err)
			progress.set(i, 1)
		}()
	}
	wg.Wait()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	return finish(outcomes, items)
}

// Remove is the handler of images.remove: each reference is removed when it names the
// library image (removed), was not there (absent), or is kept because a container uses it
// (in_use, which fails the job like an error).
func (m *Images) Remove(ctx context.Context, job api.Job, out Output) (any, error) {
	items, err := readItems(job.Payload, false)
	if err != nil {
		return nil, err
	}
	progress := newBatchProgress(out, len(items), "images")
	outcomes := make([]ImageOutcome, len(items))
	for i, item := range items {
		status, err := m.remove(ctx, item, out)
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		outcomes[i] = outcome(item, status, err)
		progress.set(i, 1)
	}
	return finish(outcomes, items)
}

func outcome(item ImageItem, status string, err error) ImageOutcome {
	if err != nil {
		if status == "" {
			status = ImageError
		}
		return ImageOutcome{ID: item.ID, Status: status, Error: err.Error()}
	}
	return ImageOutcome{ID: item.ID, Status: status}
}

// finish returns the result, and an error naming the images that failed or stayed in use.
func finish(outcomes []ImageOutcome, items []ImageItem) (any, error) {
	result := ImagesResult{Images: outcomes}
	var failed []string
	for i, o := range outcomes {
		if o.Status == ImageError || o.Status == ImageInUse {
			failed = append(failed, items[i].Reference+": "+o.Error)
		}
	}
	switch {
	case len(failed) == 1:
		return result, errors.New(failed[0])
	case len(failed) > 1:
		return result, fmt.Errorf("%d of %d images failed: %s", len(failed), len(items), strings.Join(failed, "; "))
	}
	return result, nil
}

// normalize spells a reference as the library does: Docker Hub images short.
func normalize(reference string) string {
	for _, prefix := range []string{"docker.io/library/", "index.docker.io/library/", "docker.io/"} {
		if strings.HasPrefix(reference, prefix) {
			return reference[len(prefix):]
		}
	}
	return reference
}

// find returns the image the reference names on the host, if any.
func (m *Images) find(ctx context.Context, reference string) (docker.Image, bool, error) {
	image, err := m.Docker.InspectImage(ctx, reference)
	if docker.IsNotFound(err) {
		return docker.Image{}, false, nil
	}
	if err != nil {
		return docker.Image{}, false, fmt.Errorf("Docker cannot inspect %s: %w", reference, err)
	}
	// Inspect also takes an ID prefix: the reference must be one of the image tags.
	want := normalize(reference)
	for _, tag := range image.RepoTags {
		if normalize(tag) == want {
			return image, true, nil
		}
	}
	return docker.Image{}, false, nil
}

// matches reports whether the host image is the library image of item.
func matches(image docker.Image, item ImageItem) bool {
	if item.ImageID != "" && image.ID == item.ImageID {
		return true
	}
	return len(item.Layers) > 0 && slices.Equal(image.Layers, item.Layers)
}

// lock serialises the jobs that touch the same image (and its partial download).
func (m *Images) lock(item ImageItem) func() {
	key := item.ImageID
	if key == "" {
		key = normalize(item.Reference)
	}
	m.mu.Lock()
	l, ok := m.locks[key]
	if !ok {
		l = &sync.Mutex{}
		m.locks[key] = l
	}
	m.mu.Unlock()
	l.Lock()
	return l.Unlock
}

// ensure makes one image present on the host.
func (m *Images) ensure(ctx context.Context, item ImageItem, out Output, progress func(float64)) (string, error) {
	if image, ok, err := m.find(ctx, item.Reference); err != nil {
		return "", err
	} else if ok && matches(image, item) {
		out.Log("%s is already on the host", item.Reference)
		return ImagePresent, nil
	}

	unlock := m.lock(item)
	defer unlock()
	select {
	case m.slots <- struct{}{}:
	default:
		out.Log("%s: waiting for a transfer slot (%d at a time)", item.Reference, MaxTransfers)
		select {
		case m.slots <- struct{}{}:
		case <-ctx.Done():
			return "", ctx.Err()
		}
	}
	defer func() { <-m.slots }()

	// Another job may have loaded it while this one waited.
	if image, ok, err := m.find(ctx, item.Reference); err != nil {
		return "", err
	} else if ok && matches(image, item) {
		out.Log("%s is already on the host", item.Reference)
		return ImagePresent, nil
	}

	if err := os.MkdirAll(m.Dir, 0o700); err != nil {
		return "", fmt.Errorf("cannot create the download folder: %w", err)
	}
	path := filepath.Join(m.Dir, partName(item))
	if err := m.checkSpace(item, path, out); err != nil {
		return "", err
	}
	if err := m.download(ctx, item, path, out, func(f float64) { progress(f * 0.9) }); err != nil {
		return "", err
	}

	out.Log("%s: loading into Docker", item.Reference)
	err := m.load(ctx, path)
	if ctx.Err() != nil {
		return "", ctx.Err()
	}
	// A failed load is often a damaged archive: the next attempt downloads it again.
	_ = os.Remove(path)
	if err != nil {
		return "", fmt.Errorf("Docker could not load the archive: %w", err)
	}
	image, ok, err := m.find(ctx, item.Reference)
	if err != nil {
		return "", err
	}
	if !ok || !matches(image, item) {
		return "", fmt.Errorf("the archive was loaded, but %s is not on the host with the expected layers: "+
			"the archive in the library does not carry this reference", item.Reference)
	}
	out.Log("%s: loaded", item.Reference)
	return ImageLoaded, nil
}

func (m *Images) load(ctx context.Context, path string) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	return m.Docker.LoadImage(ctx, f)
}

// partName names the download file of item: the library id and the image id.
func partName(item ImageItem) string {
	hex := strings.TrimPrefix(item.ImageID, "sha256:")
	if len(hex) > 16 {
		hex = hex[:16]
	}
	if hex == "" || strings.ContainsAny(hex, `/\.`) {
		return fmt.Sprintf("image-%d%s", item.ID, partSuffix)
	}
	return fmt.Sprintf("image-%d-%s%s", item.ID, hex, partSuffix)
}

// checkSpace fails with ErrDiskFull when the rest of the archive plus the loaded image do
// not fit. The loaded image is counted at the size of the archive.
func (m *Images) checkSpace(item ImageItem, path string, out Output) error {
	if item.SizeBytes <= 0 || m.Space == nil {
		return nil
	}
	var have int64
	if info, err := os.Stat(path); err == nil {
		have = min(info.Size(), item.SizeBytes)
	}
	archive := uint64(item.SizeBytes - have)
	loaded := uint64(item.SizeBytes)
	dir, err := m.Space(m.Dir)
	if err != nil {
		out.Log("%s: free space not checked (%v)", item.Reference, err)
		return nil
	}
	root, err := m.Space(m.DockerRoot)
	if err != nil {
		out.Log("%s: free space not checked (%v)", item.Reference, err)
		return nil
	}
	if dir.Device == root.Device {
		if archive+loaded > dir.Free {
			return fmt.Errorf("%w: %s needs %s (archive and loaded image), %s free",
				ErrDiskFull, item.Reference, humanBytes(archive+loaded), humanBytes(dir.Free))
		}
		return nil
	}
	if archive > dir.Free {
		return fmt.Errorf("%w: the archive of %s needs %s in %s, %s free",
			ErrDiskFull, item.Reference, humanBytes(archive), m.Dir, humanBytes(dir.Free))
	}
	if loaded > root.Free {
		return fmt.Errorf("%w: %s needs %s in %s, %s free",
			ErrDiskFull, item.Reference, humanBytes(loaded), m.DockerRoot, humanBytes(root.Free))
	}
	return nil
}

// download writes the archive of item to path, resuming from what is already there and
// again after each cut, as long as a byte arrived within the last Budget.
func (m *Images) download(ctx context.Context, item ImageItem, path string, out Output, progress func(float64)) error {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return fmt.Errorf("cannot write the archive to %s: %w", path, err)
	}
	defer f.Close()
	w := &partFile{f: f, size: item.SizeBytes, progress: progress, out: out, reference: item.Reference}
	lastByte := m.Now()
	failures := 0 // cuts since the last byte received: the backoff grows with them
	for attempt := 1; ; attempt++ {
		offset, err := w.resume()
		if err != nil {
			return fmt.Errorf("cannot write the archive to %s: %w", path, err)
		}
		if item.SizeBytes > 0 && offset == item.SizeBytes {
			out.Log("%s: archive already downloaded", item.Reference)
			return nil
		}
		if item.SizeBytes > 0 && offset > item.SizeBytes {
			if err := w.Restart(); err != nil {
				return fmt.Errorf("cannot write the archive to %s: %w", path, err)
			}
			offset = 0
		}
		if offset > 0 {
			out.Log("%s: resuming the download at %s of %s", item.Reference, humanBytes(uint64(offset)), humanBytes(uint64(item.SizeBytes)))
		} else {
			out.Log("%s: downloading %s", item.Reference, humanBytes(uint64(item.SizeBytes)))
		}
		d, err := m.Archives.DownloadArchive(ctx, item.ID, offset, w)
		if w.n > offset {
			lastByte, failures = m.Now(), 0
		}
		if w.err != nil {
			return fmt.Errorf("cannot write the archive to %s: %w", path, w.err)
		}
		if err == nil {
			want := item.SizeBytes
			if want <= 0 {
				want = d.Size
			}
			if want <= 0 || w.n == want {
				out.Log("%s: downloaded", item.Reference)
				return nil
			}
			err = fmt.Errorf("the archive has %d bytes, %d expected", w.n, want)
			if w.n > want {
				_ = w.Restart()
			}
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		switch status := api.StatusOf(err); {
		case status == http.StatusRequestedRangeNotSatisfiable:
			// The partial file is not a prefix of this archive: start again.
			if rerr := w.Restart(); rerr != nil {
				return fmt.Errorf("cannot write the archive to %s: %w", path, rerr)
			}
		case status == http.StatusNotFound:
			return fmt.Errorf("NetStudio has no archive for %s (library image %d): it was deleted or is not ready", item.Reference, item.ID)
		case status != 0 && !api.IsRetryable(err):
			return fmt.Errorf("NetStudio refused the download of %s: %w", item.Reference, err)
		}
		delay := m.Backoff.Delay(failures)
		failures++
		if idle := m.Now().Sub(lastByte); idle+delay > m.Budget {
			return fmt.Errorf("the download of %s received nothing for %s (%d attempts), last: %v",
				item.Reference, idle.Round(time.Second), attempt, err)
		}
		out.Log("%s: download cut at %s (%v), resuming in %s (attempt %d)", item.Reference,
			humanBytes(uint64(w.n)), err, delay.Round(time.Second), attempt+1)
		if err := m.Sleep(ctx, delay); err != nil {
			return err
		}
	}
}

// partFile is the download file: it counts what it holds and reports the progress.
type partFile struct {
	f         *os.File
	n         int64
	size      int64
	err       error
	progress  func(float64)
	out       Output
	reference string
	logged    int64 // last quarter logged
}

func (p *partFile) Write(b []byte) (int, error) {
	n, err := p.f.Write(b)
	p.n += int64(n)
	if err != nil {
		p.err = err
		return n, err
	}
	if p.size > 0 {
		p.progress(float64(min(p.n, p.size)) / float64(p.size))
		if quarter := p.n * 4 / p.size; quarter > p.logged && quarter < 4 {
			p.logged = quarter
			p.out.Log("%s: %d%% downloaded", p.reference, quarter*25)
		}
	}
	return n, nil
}

// Restart empties the file: the server sent the whole archive, or the part was wrong.
func (p *partFile) Restart() error {
	if err := p.f.Truncate(0); err != nil {
		return err
	}
	_, err := p.f.Seek(0, io.SeekStart)
	p.n, p.logged = 0, 0
	return err
}

// resume moves to the end of what the file holds and returns its size.
func (p *partFile) resume() (int64, error) {
	offset, err := p.f.Seek(0, io.SeekEnd)
	p.n = offset
	return offset, err
}

// remove removes the reference of one image when it names the library image.
func (m *Images) remove(ctx context.Context, item ImageItem, out Output) (string, error) {
	unlock := m.lock(item)
	defer unlock()
	image, ok, err := m.find(ctx, item.Reference)
	if err != nil {
		return "", err
	}
	if !ok {
		out.Log("%s is not on the host", item.Reference)
		return ImageAbsent, nil
	}
	if !matches(image, item) {
		out.Log("%s names another image on the host (%s): left in place", item.Reference, image.ID)
		return ImageAbsent, nil
	}
	err = m.Docker.RemoveImage(ctx, item.Reference)
	switch {
	case docker.IsNotFound(err):
		out.Log("%s is not on the host", item.Reference)
		return ImageAbsent, nil
	case docker.IsConflict(err):
		var derr *docker.Error
		errors.As(err, &derr)
		return ImageInUse, fmt.Errorf("not removed, a container uses it (%s)", derr.Message)
	case err != nil:
		return "", fmt.Errorf("Docker could not remove it: %w", err)
	}
	out.Log("%s: removed", item.Reference)
	return ImageRemoved, nil
}

// cleanStale deletes partial downloads left untouched for StalePart (an image removed from
// the library, a job never retried).
func (m *Images) cleanStale(out Output) {
	entries, err := os.ReadDir(m.Dir)
	if err != nil {
		return
	}
	for _, entry := range entries {
		if !strings.HasSuffix(entry.Name(), partSuffix) {
			continue
		}
		info, err := entry.Info()
		if err != nil || time.Since(info.ModTime()) < StalePart {
			continue
		}
		if os.Remove(filepath.Join(m.Dir, entry.Name())) == nil {
			out.Log("deleted the stale partial download %s", entry.Name())
		}
	}
}

// batchProgress turns the progress of each item into the progress of the job.
type batchProgress struct {
	out   Output
	what  string
	mu    sync.Mutex
	parts []float64
}

func newBatchProgress(out Output, n int, what string) *batchProgress {
	out.Progress(0, fmt.Sprintf("0 of %d %s", n, what))
	return &batchProgress{out: out, what: what, parts: make([]float64, n)}
}

func (b *batchProgress) set(i int, f float64) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.parts[i] = f
	var sum float64
	done := 0
	for _, p := range b.parts {
		sum += p
		if p >= 1 {
			done++
		}
	}
	b.out.Progress(int(sum*100/float64(len(b.parts))), fmt.Sprintf("%d of %d %s", done, len(b.parts), b.what))
}

// humanBytes writes a size as NetStudio shows it (binary units).
func humanBytes(n uint64) string {
	const unit = 1024
	if n < unit {
		return fmt.Sprintf("%d bytes", n)
	}
	value, exp := float64(n)/unit, 0
	for value >= unit && exp < 4 {
		value /= unit
		exp++
	}
	return fmt.Sprintf("%.1f %cB", value, "KMGTP"[exp])
}
