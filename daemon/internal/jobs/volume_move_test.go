package jobs

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

// moveDocker is the Docker of a volume move: volumes with a folder each, and containers.
type moveDocker struct {
	mu         sync.Mutex
	root       string
	volumes    map[string]docker.Volume
	containers []docker.Container
	calls      []string
}

func newMoveDocker(t *testing.T) *moveDocker {
	return &moveDocker{root: t.TempDir(), volumes: map[string]docker.Volume{}}
}

func (d *moveDocker) VolumeInspect(_ context.Context, name string) (docker.Volume, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.calls = append(d.calls, "volume inspect "+name)
	v, ok := d.volumes[name]
	if !ok {
		return v, notFound("volume inspect", "get "+name+": no such volume")
	}
	return v, nil
}

func (d *moveDocker) VolumeCreate(_ context.Context, name string, labels map[string]string) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.calls = append(d.calls, "volume create "+name)
	folder := filepath.Join(d.root, name)
	if err := os.MkdirAll(folder, 0o755); err != nil {
		return err
	}
	d.volumes[name] = docker.Volume{Name: name, Labels: labels, Mountpoint: folder}
	return nil
}

func (d *moveDocker) VolumeRemove(_ context.Context, name string) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.calls = append(d.calls, "volume remove "+name)
	v, ok := d.volumes[name]
	if !ok {
		return notFound("volume remove", "no such volume")
	}
	delete(d.volumes, name)
	return os.RemoveAll(v.Mountpoint)
}

func (d *moveDocker) ContainerList(_ context.Context, labels map[string]string) ([]docker.Container, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	var out []docker.Container
	for _, c := range d.containers {
		keep := true
		for k, v := range labels {
			if c.Labels[k] != v {
				keep = false
			}
		}
		if keep {
			out = append(out, c)
		}
	}
	return out, nil
}

// archiveStore stands for the volume archives NetStudio keeps during a move.
type archiveStore struct {
	mu       sync.Mutex
	archives map[int64]*bytes.Buffer
	size     map[int64]int64
	chunk    int64
	// cutAt cuts the first download of an archive after that many bytes (0: never).
	cutAt int64
	cut   bool
}

func newArchiveStore() *archiveStore {
	return &archiveStore{archives: map[int64]*bytes.Buffer{}, size: map[int64]int64{}, chunk: 7}
}

func (s *archiveStore) StartVolumeUpload(_ context.Context, id, size int64) (api.UploadState, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.archives[id] == nil {
		s.archives[id], s.size[id] = &bytes.Buffer{}, size
	}
	return s.state(id), nil
}

func (s *archiveStore) PutVolumeChunk(_ context.Context, id, offset int64, chunk io.Reader, _ int64) (api.UploadState, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	buf := s.archives[id]
	if int64(buf.Len()) != offset {
		return api.UploadState{}, &api.Error{Status: 409, Code: "offset_mismatch"}
	}
	if _, err := io.Copy(buf, chunk); err != nil {
		return api.UploadState{}, err
	}
	return s.state(id), nil
}

func (s *archiveStore) state(id int64) api.UploadState {
	status := uploadReceiving
	if int64(s.archives[id].Len()) >= s.size[id] {
		status = uploadVerifying
	}
	return api.UploadState{Status: status, ReceivedBytes: int64(s.archives[id].Len()), ChunkSize: s.chunk}
}

func (s *archiveStore) DownloadVolumeArchive(_ context.Context, id, offset int64, w io.Writer) (api.Download, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	buf, ok := s.archives[id]
	if !ok {
		return api.Download{}, &api.Error{Status: 404, Code: "not_found"}
	}
	data := buf.Bytes()[offset:]
	if s.cutAt > 0 && !s.cut {
		s.cut = true
		n, _ := w.Write(data[:s.cutAt])
		return api.Download{Status: 206, Written: int64(n), Size: int64(buf.Len())}, errors.New("connection reset")
	}
	n, err := w.Write(data)
	return api.Download{Status: 206, Written: int64(n), Size: int64(buf.Len())}, err
}

func newTestMoves(t *testing.T, d *moveDocker, store *archiveStore) *VolumeMoves {
	m := NewVolumeMoves(d, store, t.TempDir())
	m.Sleep = func(context.Context, time.Duration) error { return nil }
	m.Space = func(string) (Space, error) { return Space{Free: 1 << 40}, nil }
	return m
}

func moveJob(t *testing.T, typ string, payload any) api.Job {
	raw, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	return api.Job{ID: 1, Type: typ, Payload: raw}
}

// sourceVolume fills the volume netstudio-12-40 of lab 12 with folders, files, links and a
// FIFO (not copied).
func sourceVolume(t *testing.T, d *moveDocker) string {
	t.Helper()
	if err := d.VolumeCreate(context.Background(), "netstudio-12-40", map[string]string{labelLab: "12", labelVolume: "40"}); err != nil {
		t.Fatal(err)
	}
	folder := d.volumes["netstudio-12-40"].Mountpoint
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	must(os.MkdirAll(filepath.Join(folder, "pg", "base"), 0o700))
	must(os.WriteFile(filepath.Join(folder, "pg", "base", "1"), bytes.Repeat([]byte{0, 1, 2, 255}, 50), 0o600))
	must(os.WriteFile(filepath.Join(folder, "conf.yml"), []byte("a: 1\n"), 0o640))
	must(os.Symlink("conf.yml", filepath.Join(folder, "inside")))
	must(os.Symlink("/etc/passwd", filepath.Join(folder, "absolute")))
	must(os.Symlink("../../outside", filepath.Join(folder, "pg", "up")))
	when := time.Date(2026, 11, 1, 10, 0, 0, 0, time.UTC)
	must(os.Chtimes(filepath.Join(folder, "conf.yml"), when, when))
	// The root folder has its own mode (postgres: 0700 on its data folder).
	must(os.Chmod(folder, 0o700))
	return folder
}

func TestVolumeMoveRoundTrip(t *testing.T) {
	ctx := context.Background()
	d, store := newMoveDocker(t), newArchiveStore()
	folder := sourceVolume(t, d)
	m := newTestMoves(t, d, store)

	res, err := m.Export(ctx, moveJob(t, VolumeExport, map[string]any{"volume": "netstudio-12-40", "archive_id": 9}), discard{})
	if err != nil {
		t.Fatal(err)
	}
	exported := res.(VolumeArchiveResult)
	sum := sha256.Sum256(store.archives[9].Bytes())
	if exported.SizeBytes != int64(store.archives[9].Len()) || exported.SHA256 != hex.EncodeToString(sum[:]) {
		t.Fatalf("export result %+v, archive %d bytes", exported, store.archives[9].Len())
	}
	if exported.Files != 7 {
		t.Errorf("files %d, want 7 (2 folders, 2 files, 3 links)", exported.Files)
	}

	// The same Docker name on the target host: another Docker.
	target := newMoveDocker(t)
	tm := newTestMoves(t, target, store)
	store.cutAt = 10 // the download is cut once and resumes
	res, err = tm.Import(ctx, moveJob(t, VolumeImport, map[string]any{
		"volume": "netstudio-12-40", "lab_id": 12, "volume_id": 40, "archive_id": 9,
		"size_bytes": exported.SizeBytes, "sha256": exported.SHA256,
	}), discard{})
	if err != nil {
		t.Fatal(err)
	}
	imported := res.(VolumeArchiveResult)
	if imported.SHA256 != exported.SHA256 || imported.SizeBytes != exported.SizeBytes {
		t.Fatalf("import %+v, export %+v", imported, exported)
	}
	v := target.volumes["netstudio-12-40"]
	if v.Labels[labelLab] != "12" || v.Labels[labelVolume] != "40" {
		t.Errorf("labels %v", v.Labels)
	}
	got := v.Mountpoint
	for _, name := range []string{"pg/base/1", "conf.yml"} {
		want, _ := os.ReadFile(filepath.Join(folder, name))
		have, err := os.ReadFile(filepath.Join(got, name))
		if err != nil || !bytes.Equal(want, have) {
			t.Errorf("%s: %v", name, err)
		}
	}
	for name, target := range map[string]string{"inside": "conf.yml", "absolute": "/etc/passwd", "pg/up": "../../outside"} {
		if link, err := os.Readlink(filepath.Join(got, name)); err != nil || link != target {
			t.Errorf("link %s: %q %v", name, link, err)
		}
	}
	if info, err := os.Stat(got); err != nil || info.Mode().Perm() != 0o700 {
		t.Errorf("root folder mode %v %v, want 0700", info, err)
	}
	if info, err := os.Stat(filepath.Join(got, "pg")); err != nil || info.Mode().Perm() != 0o700 {
		t.Errorf("pg mode %v %v", info, err)
	}
	if info, err := os.Lstat(filepath.Join(got, "conf.yml")); err != nil || info.Mode().Perm() != 0o640 ||
		!info.ModTime().Equal(time.Date(2026, 11, 1, 10, 0, 0, 0, time.UTC)) {
		t.Errorf("conf.yml %v %v", info, err)
	}
	for _, m := range []*VolumeMoves{m, tm} {
		if entries, _ := os.ReadDir(m.Dir); len(entries) != 0 {
			t.Errorf("work folder %s kept %d entries", m.Dir, len(entries))
		}
	}
}

func TestVolumeExportRefusals(t *testing.T) {
	ctx := context.Background()
	d, store := newMoveDocker(t), newArchiveStore()
	sourceVolume(t, d)
	if err := d.VolumeCreate(ctx, "other", map[string]string{}); err != nil {
		t.Fatal(err)
	}
	m := newTestMoves(t, d, store)
	cases := map[string]map[string]any{
		"not valid":      {"volume": "-x", "archive_id": 9},
		"no archive":     {"volume": "netstudio-12-40"},
		"not of a lab":   {"volume": "other", "archive_id": 9},
		"no such volume": {"volume": "netstudio-12-99", "archive_id": 9},
	}
	for name, payload := range cases {
		if _, err := m.Export(ctx, moveJob(t, VolumeExport, payload), discard{}); err == nil {
			t.Errorf("%s: exported", name)
		}
	}
	d.containers = []docker.Container{{ID: "c1", Name: "clab-a-db", State: "running", Labels: map[string]string{labelLab: "12"}}}
	_, err := m.Export(ctx, moveJob(t, VolumeExport, map[string]any{"volume": "netstudio-12-40", "archive_id": 9}), discard{})
	if !errors.Is(err, ErrVolumeInUse) {
		t.Errorf("running container: %v", err)
	}
	if len(store.archives) != 0 {
		t.Errorf("an archive was sent: %v", store.archives)
	}
}

// tarOf returns a tar holding entries, and its sha256.
func tarOf(t *testing.T, entries ...tar.Header) ([]byte, string) {
	t.Helper()
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	for _, h := range entries {
		h := h
		body := []byte(strings.Repeat("x", int(h.Size)))
		if err := tw.WriteHeader(&h); err != nil {
			t.Fatal(err)
		}
		if _, err := tw.Write(body); err != nil {
			t.Fatal(err)
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(buf.Bytes())
	return buf.Bytes(), hex.EncodeToString(sum[:])
}

func importPayload(size int, sum string) map[string]any {
	return map[string]any{
		"volume": "netstudio-12-40", "lab_id": 12, "volume_id": 40, "archive_id": 9,
		"size_bytes": size, "sha256": sum,
	}
}

func TestVolumeImportRefusals(t *testing.T) {
	ctx := context.Background()
	good, goodSum := tarOf(t, tar.Header{Name: "a.txt", Mode: 0o644, Size: 3, Typeflag: tar.TypeReg})

	t.Run("volume already there", func(t *testing.T) {
		d, store := newMoveDocker(t), newArchiveStore()
		sourceVolume(t, d)
		store.archives[9] = bytes.NewBuffer(good)
		_, err := newTestMoves(t, d, store).Import(ctx, moveJob(t, VolumeImport, importPayload(len(good), goodSum)), discard{})
		if err == nil || !strings.Contains(err.Error(), "already") {
			t.Fatalf("existing volume: %v", err)
		}
		if _, err := os.Stat(filepath.Join(d.volumes["netstudio-12-40"].Mountpoint, "conf.yml")); err != nil {
			t.Errorf("the existing volume was touched: %v", err)
		}
	})

	t.Run("checksum differs", func(t *testing.T) {
		d, store := newMoveDocker(t), newArchiveStore()
		store.archives[9] = bytes.NewBuffer(good)
		_, err := newTestMoves(t, d, store).Import(ctx, moveJob(t, VolumeImport, importPayload(len(good), strings.Repeat("0", 64))), discard{})
		if err == nil || !strings.Contains(err.Error(), "sha256") {
			t.Fatalf("bad checksum: %v", err)
		}
		if len(d.volumes) != 0 {
			t.Errorf("volume left: %v", d.volumes)
		}
	})

	escapes := map[string]tar.Header{
		"dot dot":        {Name: "../evil", Mode: 0o644, Size: 1, Typeflag: tar.TypeReg},
		"absolute":       {Name: "/etc/evil", Mode: 0o644, Size: 1, Typeflag: tar.TypeReg},
		"device":         {Name: "dev", Mode: 0o644, Typeflag: tar.TypeChar, Devmajor: 1, Devminor: 3},
		"through a link": {Name: "up/evil", Mode: 0o644, Size: 1, Typeflag: tar.TypeReg},
	}
	for name, h := range escapes {
		t.Run(name, func(t *testing.T) {
			d, store := newMoveDocker(t), newArchiveStore()
			outside := filepath.Join(d.root, "outside")
			entries := []tar.Header{{Name: "up", Linkname: d.root, Typeflag: tar.TypeSymlink, Mode: 0o777}, h}
			data, sum := tarOf(t, entries...)
			store.archives[9] = bytes.NewBuffer(data)
			_, err := newTestMoves(t, d, store).Import(ctx, moveJob(t, VolumeImport, importPayload(len(data), sum)), discard{})
			if err == nil {
				t.Fatal("imported")
			}
			t.Logf("refused: %v", err)
			if len(d.volumes) != 0 {
				t.Errorf("volume left: %v", d.volumes)
			}
			if _, err := os.Stat(outside); err == nil {
				t.Errorf("a file was written outside the volume")
			}
			if _, err := os.Stat(filepath.Join(d.root, "evil")); err == nil {
				t.Errorf("a file was written outside the volume")
			}
		})
	}
}

// discard is an Output that keeps nothing.
type discard struct{}

func (discard) Log(string, ...any)   {}
func (discard) Progress(int, string) {}

func TestVolumeExportNeedsSpaceForTheTar(t *testing.T) {
	d, store := newMoveDocker(t), newArchiveStore()
	sourceVolume(t, d)
	m := newTestMoves(t, d, store)
	m.Space = func(string) (Space, error) { return Space{Free: 1 << 20}, nil }
	_, err := m.Export(context.Background(), moveJob(t, VolumeExport, map[string]any{"volume": "netstudio-12-40", "archive_id": 9}), discard{})
	if err == nil || !strings.Contains(err.Error(), "needs about") {
		t.Fatalf("export with 1 MB free: %v", err)
	}
	if len(store.archives) != 0 {
		t.Errorf("an archive was sent")
	}
}

func TestVolumeMovesSweep(t *testing.T) {
	m := newTestMoves(t, newMoveDocker(t), newArchiveStore())
	for _, name := range []string{"volume-3.tar", "keep.txt"} {
		if err := os.WriteFile(filepath.Join(m.Dir, name), []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	m.Sweep()
	if _, err := os.Stat(filepath.Join(m.Dir, "volume-3.tar")); err == nil {
		t.Error("the tar left by a hard stop is still there")
	}
	if _, err := os.Stat(filepath.Join(m.Dir, "keep.txt")); err != nil {
		t.Error("another file was removed")
	}
}
