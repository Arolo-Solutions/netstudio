package jobs

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

var nginxLayers = []string{
	"sha256:97e4ece8f8a4d01b66df2c55c1f1e8a2860597b54dffbbc0df2f9942062cb34d",
	"sha256:1b7ca3f0c0b0b1a4c3d55e6a2f9b8e7d6c5b4a39281706f5e4d3c2b1a0f9e8d7",
}

// fakeArchives serves archives by library id. cuts[i] > 0 cuts the i-th download after that
// many bytes with a network error.
type fakeArchives struct {
	mu       sync.Mutex
	archives map[int64][]byte
	cuts     []int
	outage   int // calls after the cut ones that fail at once, as while NetStudio is down
	status   int // a non-2xx answer to every call
	offsets  []int64
	block    chan struct{}
	active   int
	maxSeen  int
}

func (f *fakeArchives) DownloadArchive(ctx context.Context, id int64, offset int64, w io.Writer) (api.Download, error) {
	f.mu.Lock()
	call := len(f.offsets)
	f.offsets = append(f.offsets, offset)
	f.active++
	f.maxSeen = max(f.maxSeen, f.active)
	block, archive, status := f.block, f.archives[id], f.status
	cut := 0
	if call < len(f.cuts) {
		cut = f.cuts[call]
	}
	down := call >= len(f.cuts) && call < len(f.cuts)+f.outage
	f.mu.Unlock()
	defer func() {
		f.mu.Lock()
		f.active--
		f.mu.Unlock()
	}()
	if block != nil {
		select {
		case <-block:
		case <-ctx.Done():
			return api.Download{}, ctx.Err()
		}
	}
	if status != 0 {
		return api.Download{}, &api.Error{Status: status, Code: "x", Message: http.StatusText(status)}
	}
	if down {
		return api.Download{}, errors.New("connect: connection refused")
	}
	if archive == nil {
		return api.Download{}, &api.Error{Status: 404, Code: "not_found", Message: "no archive"}
	}
	if offset > int64(len(archive)) {
		return api.Download{}, &api.Error{Status: 416, Code: "range_not_satisfiable", Message: "past the end"}
	}
	rest := archive[offset:]
	d := api.Download{Status: http.StatusOK, Size: int64(len(archive))}
	if offset > 0 {
		d.Status = http.StatusPartialContent
	}
	if cut > 0 && cut < len(rest) {
		n, _ := w.Write(rest[:cut])
		d.Written = int64(n)
		return d, errors.New("unexpected EOF")
	}
	n, err := w.Write(rest)
	d.Written = int64(n)
	return d, err
}

func (f *fakeArchives) calls() []int64 {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]int64(nil), f.offsets...)
}

// recorder is an Output that keeps lines and progress.
type recorder struct {
	mu      sync.Mutex
	lines   []string
	percent int
	message string
}

func (r *recorder) Log(format string, args ...any) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.lines = append(r.lines, fmt.Sprintf(format, args...))
}

func (r *recorder) Progress(percent int, message string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.percent, r.message = percent, message
}

func (r *recorder) text() string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return strings.Join(r.lines, "\n")
}

type setup struct {
	docker   *docker.Fake
	archives *fakeArchives
	images   *Images
	out      *recorder
	sleeps   int
	// now is the fake clock of the downloads: each wait moves it on.
	now time.Time
}

func newSetup(t *testing.T) *setup {
	s := &setup{docker: &docker.Fake{}, archives: &fakeArchives{archives: map[int64][]byte{}}, out: &recorder{}}
	s.images = NewImages(s.docker, s.archives, filepath.Join(t.TempDir(), "images"))
	s.images.Space = func(string) (Space, error) { return Space{Free: 1 << 40, Device: 1}, nil }
	s.now = time.Date(2026, 10, 28, 9, 0, 0, 0, time.UTC)
	s.images.Now = func() time.Time { return s.now }
	s.images.Sleep = func(_ context.Context, d time.Duration) error {
		s.sleeps++
		s.now = s.now.Add(d)
		return nil
	}
	return s
}

// library adds an archive for library image id and returns its payload item.
func (s *setup) library(id int64, reference string, layers []string) ImageItem {
	archive, imageID := docker.BuildArchive([]string{reference}, layers)
	s.archives.archives[id] = archive
	return ImageItem{
		ID: id, Reference: reference, ImageID: imageID, Layers: layers,
		SizeBytes: int64(len(archive)), URL: "https://netstudio.example/daemon/v1/images/" + strconv.FormatInt(id, 10) + "/archive",
	}
}

func job(jobType string, items ...ImageItem) api.Job {
	payload, _ := json.Marshal(map[string]any{"images": items})
	return api.Job{ID: 41, Type: jobType, Payload: payload, Status: api.JobClaimed}
}

func outcomes(t *testing.T, result any) []ImageOutcome {
	t.Helper()
	r, ok := result.(ImagesResult)
	if !ok {
		t.Fatalf("result %#v", result)
	}
	return r.Images
}

func TestEnsureDownloadsAndLoads(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)

	result, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err != nil {
		t.Fatal(err)
	}
	got := outcomes(t, result)
	if len(got) != 1 || got[0] != (ImageOutcome{ID: 3, Status: ImageLoaded}) {
		t.Fatalf("outcomes %+v", got)
	}
	image, err := s.docker.InspectImage(context.Background(), "nginx:1.29-alpine")
	if err != nil || image.ID != item.ImageID {
		t.Fatalf("image %+v, %v", image, err)
	}
	if entries, _ := os.ReadDir(s.images.Dir); len(entries) != 0 {
		t.Errorf("download folder not emptied: %v", entries)
	}
	if s.out.percent != 100 || s.out.message != "1 of 1 images" {
		t.Errorf("progress %d %q", s.out.percent, s.out.message)
	}
	for _, want := range []string{"nginx:1.29-alpine: downloading", "nginx:1.29-alpine: loading into Docker", "nginx:1.29-alpine: loaded"} {
		if !strings.Contains(s.out.text(), want) {
			t.Errorf("log lacks %q:\n%s", want, s.out.text())
		}
	}
	encoded, _ := json.Marshal(result)
	if string(encoded) != `{"images":[{"id":3,"status":"loaded"}]}` {
		t.Errorf("result JSON %s", encoded)
	}
}

func TestEnsureFindsTheImageAlreadyThere(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	// Classic image store: same ID. containerd image store: another ID, same layers.
	s.docker.Add(docker.Image{ID: item.ImageID, RepoTags: []string{"nginx:1.29-alpine"}})
	other := s.library(4, "ghcr.io/nokia/srlinux:24.10", []string{"sha256:aa"})
	s.docker.Add(docker.Image{ID: "sha256:containerd-digest", RepoTags: []string{"ghcr.io/nokia/srlinux:24.10"}, Layers: []string{"sha256:aa"}})

	result, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item, other), s.out)
	if err != nil {
		t.Fatal(err)
	}
	got := outcomes(t, result)
	if got[0].Status != ImagePresent || got[1].Status != ImagePresent {
		t.Fatalf("outcomes %+v", got)
	}
	if calls := s.archives.calls(); len(calls) != 0 || s.docker.Loads() != 0 {
		t.Errorf("downloads %v, loads %d for images already there", calls, s.docker.Loads())
	}
}

func TestEnsureReplacesAnotherImageUnderTheReference(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	s.docker.Add(docker.Image{ID: "sha256:old", RepoTags: []string{"nginx:1.29-alpine"}, Layers: []string{"sha256:old"}})

	result, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err != nil || outcomes(t, result)[0].Status != ImageLoaded {
		t.Fatalf("result %+v, %v", result, err)
	}
}

func TestEnsureResumesACutDownload(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	s.archives.cuts = []int{1000, 500}

	result, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err != nil || outcomes(t, result)[0].Status != ImageLoaded {
		t.Fatalf("result %+v, %v\n%s", result, err, s.out.text())
	}
	if got := fmt.Sprint(s.archives.calls()); got != "[0 1000 1500]" {
		t.Errorf("download offsets %s, want [0 1000 1500]", got)
	}
	if s.sleeps != 2 {
		t.Errorf("%d waits before resuming, want 2", s.sleeps)
	}
	if !strings.Contains(s.out.text(), "download cut at 1000 bytes") ||
		!strings.Contains(s.out.text(), "resuming the download at 1.5 KB") {
		t.Errorf("log:\n%s", s.out.text())
	}
}

func TestEnsureResumesAPartialFileOfAnEarlierAttempt(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	if err := os.MkdirAll(s.images.Dir, 0o700); err != nil {
		t.Fatal(err)
	}
	part := filepath.Join(s.images.Dir, partName(item))
	if err := os.WriteFile(part, s.archives.archives[3][:2048], 0o600); err != nil {
		t.Fatal(err)
	}
	result, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err != nil || outcomes(t, result)[0].Status != ImageLoaded {
		t.Fatalf("result %+v, %v", result, err)
	}
	if got := fmt.Sprint(s.archives.calls()); got != "[2048]" {
		t.Errorf("download offsets %s, want [2048]", got)
	}
}

func TestEnsureStartsAgainWhenThePartIsNotAPrefix(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	_ = os.MkdirAll(s.images.Dir, 0o700)
	part := filepath.Join(s.images.Dir, partName(item))
	// Longer than the archive: the server answers 416, the daemon starts from 0.
	item.SizeBytes = 0
	_ = os.WriteFile(part, bytes.Repeat([]byte("x"), len(s.archives.archives[3])+10), 0o600)
	result, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err != nil || outcomes(t, result)[0].Status != ImageLoaded {
		t.Fatalf("result %+v, %v\n%s", result, err, s.out.text())
	}
	if got := fmt.Sprint(s.archives.calls()); got != fmt.Sprintf("[%d 0]", len(s.archives.archives[3])+10) {
		t.Errorf("download offsets %s", got)
	}
}

func TestEnsureGivesUpAfterTheBudget(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	s.archives.cuts = []int{100, 100, 100, 100, 100}
	s.archives.outage = 1000

	result, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err == nil || !strings.Contains(err.Error(), "nginx:1.29-alpine: the download of nginx:1.29-alpine received nothing for") {
		t.Fatalf("error %v", err)
	}
	if idle := s.now.Sub(time.Date(2026, 10, 28, 9, 0, 0, 0, time.UTC)); idle > 3*ResumeBudget {
		t.Errorf("gave up after %s", idle)
	}
	if got := outcomes(t, result); got[0].Status != ImageError || got[0].Error == "" {
		t.Fatalf("outcomes %+v", got)
	}
	// The part stays for the next attempt of the job.
	info, statErr := os.Stat(filepath.Join(s.images.Dir, partName(item)))
	if statErr != nil || info.Size() != 500 {
		t.Errorf("partial file %v %v", info, statErr)
	}
}

func TestEnsureFailsWhenTheArchiveIsGone(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	delete(s.archives.archives, 3)
	_, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err == nil || !strings.Contains(err.Error(), "NetStudio has no archive for nginx:1.29-alpine") {
		t.Fatalf("error %v", err)
	}
	if len(s.archives.calls()) != 1 || s.sleeps != 0 {
		t.Errorf("a 404 is retried: %v", s.archives.calls())
	}
}

func TestEnsureRetriesServerErrors(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	s.archives.status = http.StatusBadGateway
	_, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err == nil || len(s.archives.calls()) < 5 || s.now.Sub(time.Date(2026, 10, 28, 9, 0, 0, 0, time.UTC)) > ResumeBudget {
		t.Fatalf("error %v after %d calls", err, len(s.archives.calls()))
	}
}

func TestEnsureResumesAfterANetStudioRestart(t *testing.T) {
	// A case seen in testing: NetStudio restarts during the transfer (about 20 s down). Five
	// fixed attempts gave up after about 15 s; the time budget waits for it.
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	s.archives.cuts = []int{1000}
	s.archives.outage = 6
	start := s.now

	result, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err != nil || outcomes(t, result)[0].Status != ImageLoaded {
		t.Fatalf("result %+v, %v\n%s", result, err, s.out.text())
	}
	if down := s.now.Sub(start); down < 18*time.Second {
		t.Errorf("the outage lasted %s only: make it longer than the old ~15 s budget", down)
	}
	if calls := s.archives.calls(); len(calls) != 8 || calls[7] != 1000 {
		t.Errorf("download offsets %v", calls)
	}
}

func TestEnsureBudgetRestartsWithEachByte(t *testing.T) {
	// Many cuts, each after some progress: never given up, however long it takes.
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	s.archives.cuts = []int{10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10}
	s.images.Budget = 3 * time.Second

	if _, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out); err != nil {
		t.Fatalf("%v\n%s", err, s.out.text())
	}
}

func TestEnsureChecksFreeSpace(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	item.SizeBytes = 3 << 30 // what the payload says
	s.images.Space = func(path string) (Space, error) { return Space{Free: 5 << 30, Device: 1}, nil }

	result, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err == nil || !errors.Is(err, ErrDiskFull) && !strings.Contains(err.Error(), "not enough free disk") {
		t.Fatalf("error %v", err)
	}
	want := "not enough free disk on the host: nginx:1.29-alpine needs 6.0 GB (archive and loaded image), 5.0 GB free"
	if got := outcomes(t, result)[0]; got.Status != ImageError || got.Error != want {
		t.Fatalf("outcome %+v", got)
	}
	if len(s.archives.calls()) != 0 {
		t.Error("downloaded although it does not fit")
	}

	// Docker on another disk: each one is checked alone.
	s.images.Space = func(path string) (Space, error) {
		if path == s.images.DockerRoot {
			return Space{Free: 1 << 30, Device: 2}, nil
		}
		return Space{Free: 5 << 30, Device: 1}, nil
	}
	_, err = s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err == nil || !strings.Contains(err.Error(), "needs 3.0 GB in /var/lib/docker, 1.0 GB free") {
		t.Fatalf("error %v", err)
	}
}

func TestEnsureFreeSpaceUnknownIsNotChecked(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	s.images.Space = func(string) (Space, error) { return Space{}, errors.New("unsupported platform") }
	if _, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(s.out.text(), "free space not checked (unsupported platform)") {
		t.Errorf("log:\n%s", s.out.text())
	}
}

func TestEnsureArchiveWithoutTheReference(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	s.archives.archives[3], _ = docker.BuildArchive([]string{"other:1"}, nginxLayers)
	item.SizeBytes = int64(len(s.archives.archives[3]))
	_, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err == nil || !strings.Contains(err.Error(), "is not on the host with the expected layers") {
		t.Fatalf("error %v", err)
	}
}

func TestEnsureLoadFailureDropsTheArchive(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	s.docker.LoadErr = errors.New("docker load: no space left on device")
	_, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err == nil || !strings.Contains(err.Error(), "Docker could not load the archive: docker load: no space left on device") {
		t.Fatalf("error %v", err)
	}
	if _, statErr := os.Stat(filepath.Join(s.images.Dir, partName(item))); !os.IsNotExist(statErr) {
		t.Errorf("archive kept after a failed load: %v", statErr)
	}
}

func TestEnsureSeveralImagesOneFails(t *testing.T) {
	s := newSetup(t)
	a := s.library(3, "nginx:1.29-alpine", nginxLayers)
	b := s.library(4, "alpine:3.22", []string{"sha256:bb"})
	delete(s.archives.archives, 4)
	result, err := s.images.Ensure(context.Background(), job(ImagesEnsure, a, b), s.out)
	if err == nil || !strings.HasPrefix(err.Error(), "alpine:3.22: NetStudio has no archive") {
		t.Fatalf("error %v", err)
	}
	got := outcomes(t, result)
	if got[0].Status != ImageLoaded || got[1].Status != ImageError {
		t.Fatalf("outcomes %+v", got)
	}
}

func TestEnsureLimitsParallelTransfers(t *testing.T) {
	s := newSetup(t)
	var items []ImageItem
	for i := int64(1); i <= 4; i++ {
		items = append(items, s.library(i, fmt.Sprintf("img%d:1", i), []string{fmt.Sprintf("sha256:%d", i)}))
	}
	s.archives.block = make(chan struct{})
	done := make(chan error, 1)
	go func() {
		_, err := s.images.Ensure(context.Background(), job(ImagesEnsure, items...), s.out)
		done <- err
	}()
	deadline := time.Now().Add(5 * time.Second)
	for len(s.archives.calls()) < MaxTransfers && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	time.Sleep(50 * time.Millisecond)
	if n := len(s.archives.calls()); n != MaxTransfers {
		t.Errorf("%d downloads at once, want %d", n, MaxTransfers)
	}
	close(s.archives.block)
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if s.archives.maxSeen != MaxTransfers {
		t.Errorf("at most %d downloads at once, want %d", s.archives.maxSeen, MaxTransfers)
	}
	if !strings.Contains(s.out.text(), "waiting for a transfer slot") {
		t.Errorf("log:\n%s", s.out.text())
	}
}

func TestEnsureStopsWithTheDaemon(t *testing.T) {
	s := newSetup(t)
	item := s.library(3, "nginx:1.29-alpine", nginxLayers)
	s.archives.block = make(chan struct{})
	ctx, cancel := context.WithCancel(context.Background())
	go func() {
		for len(s.archives.calls()) == 0 {
			time.Sleep(time.Millisecond)
		}
		cancel()
	}()
	if _, err := s.images.Ensure(ctx, job(ImagesEnsure, item), s.out); !errors.Is(err, context.Canceled) {
		t.Fatalf("error %v", err)
	}
}

func TestBadPayloads(t *testing.T) {
	s := newSetup(t)
	for payload, want := range map[string]string{
		`{"images": "x"}`: "not readable by this daemon",
		`{"images": [{"id": 0, "reference": "a:1", "image_id": "sha256:a"}]}`: "without id or reference",
		`{"images": [{"id": 1, "reference": "a:1"}]}`:                         "neither the image id nor the layers",
	} {
		_, err := s.images.Ensure(context.Background(), api.Job{Payload: json.RawMessage(payload)}, s.out)
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: error %v, want %q", payload, err, want)
		}
	}
}

func TestRemove(t *testing.T) {
	s := newSetup(t)
	gone := s.library(1, "nginx:1.29-alpine", nginxLayers)
	s.docker.Add(docker.Image{ID: gone.ImageID, RepoTags: []string{"nginx:1.29-alpine"}, Layers: nginxLayers})
	missing := s.library(2, "alpine:3.22", []string{"sha256:a"})
	other := s.library(3, "busybox:1", []string{"sha256:b"})
	s.docker.Add(docker.Image{ID: "sha256:another", RepoTags: []string{"busybox:1"}, Layers: []string{"sha256:zz"}})
	used := s.library(4, "srl:1", []string{"sha256:c"})
	s.docker.Add(docker.Image{ID: "sha256:used", RepoTags: []string{"srl:1"}, Layers: []string{"sha256:c"}})
	s.docker.InUse = map[string]bool{"sha256:used": true}

	result, err := s.images.Remove(context.Background(), job(ImagesRemove, gone, missing, other, used), s.out)
	if err == nil || !strings.HasPrefix(err.Error(), "srl:1: not removed, a container uses it (conflict: unable to remove") {
		t.Fatalf("error %v", err)
	}
	got := outcomes(t, result)
	want := []string{ImageRemoved, ImageAbsent, ImageAbsent, ImageInUse}
	for i, o := range got {
		if o.Status != want[i] {
			t.Errorf("image %d: %+v, want %s", o.ID, o, want[i])
		}
	}
	if _, err := s.docker.InspectImage(context.Background(), "nginx:1.29-alpine"); !docker.IsNotFound(err) {
		t.Errorf("nginx still there: %v", err)
	}
	if _, err := s.docker.InspectImage(context.Background(), "busybox:1"); err != nil {
		t.Errorf("another image under the reference was removed: %v", err)
	}
}

func TestRemoveSucceeds(t *testing.T) {
	s := newSetup(t)
	item := s.library(1, "nginx:1.29-alpine", nginxLayers)
	result, err := s.images.Remove(context.Background(), job(ImagesRemove, item), s.out)
	if err != nil || outcomes(t, result)[0].Status != ImageAbsent {
		t.Fatalf("result %+v, %v", result, err)
	}
}

func TestStalePartsAreDeleted(t *testing.T) {
	s := newSetup(t)
	_ = os.MkdirAll(s.images.Dir, 0o700)
	old := filepath.Join(s.images.Dir, "image-9-abc.tar.part")
	fresh := filepath.Join(s.images.Dir, "image-8-def.tar.part")
	_ = os.WriteFile(old, []byte("x"), 0o600)
	_ = os.WriteFile(fresh, []byte("x"), 0o600)
	past := time.Now().Add(-StalePart - time.Hour)
	_ = os.Chtimes(old, past, past)

	if _, err := s.images.Ensure(context.Background(), job(ImagesEnsure), s.out); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(old); !os.IsNotExist(err) {
		t.Error("stale part kept")
	}
	if _, err := os.Stat(fresh); err != nil {
		t.Error("fresh part deleted")
	}
}

// TestEnsureOverHTTPWithACutConnection runs the real client against a server that closes
// the connection in the middle of the archive, then ignores Range once (200 again).
func TestEnsureOverHTTPWithACutConnection(t *testing.T) {
	archive, imageID := docker.BuildArchive([]string{"nginx:1.29-alpine"}, nginxLayers)
	var mu sync.Mutex
	var ranges []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		call := len(ranges)
		ranges = append(ranges, r.Header.Get("Range"))
		mu.Unlock()
		switch call {
		case 0: // half the archive, then the connection drops
			w.Header().Set("Content-Length", strconv.Itoa(len(archive)))
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(archive[:len(archive)/2])
			w.(http.Flusher).Flush()
			conn, _, _ := w.(http.Hijacker).Hijack()
			conn.Close()
		case 1: // the range is ignored: the whole archive again
			_, _ = w.Write(archive)
		}
	}))
	defer server.Close()

	s := newSetup(t)
	client := api.New(server.URL, api.Options{})
	s.images.Archives = client
	// First download cut, second ignored the range and gave all; check what is on disk.
	item := ImageItem{ID: 3, Reference: "nginx:1.29-alpine", ImageID: imageID, Layers: nginxLayers, SizeBytes: int64(len(archive))}
	result, err := s.images.Ensure(context.Background(), job(ImagesEnsure, item), s.out)
	if err != nil || outcomes(t, result)[0].Status != ImageLoaded {
		t.Fatalf("result %+v, %v\n%s", result, err, s.out.text())
	}
	half := len(archive) / 2
	if got := strings.Join(ranges, ","); got != ",bytes="+strconv.Itoa(half)+"-" {
		t.Errorf("ranges %q", got)
	}
}

// the real client must be an Archives.
var _ Archives = (*api.Client)(nil)
