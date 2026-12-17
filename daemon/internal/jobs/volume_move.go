package jobs

import (
	"archive/tar"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/labfs"
)

// Job types of a lab move: the source host exports each volume of the lab as a
// tar uploaded to NetStudio, the target host imports it into a new volume of the same name.
const (
	VolumeExport = "volume.export"
	VolumeImport = "volume.import"
)

// VolumeFiles is the part of the daemon API a volume move uses (api.Client implements it).
type VolumeFiles interface {
	StartVolumeUpload(ctx context.Context, id int64, size int64) (api.UploadState, error)
	PutVolumeChunk(ctx context.Context, id int64, offset int64, chunk io.Reader, length int64) (api.UploadState, error)
	DownloadVolumeArchive(ctx context.Context, id int64, offset int64, w io.Writer) (api.Download, error)
}

// VolumeDocker is what a volume move needs from Docker (docker.Socket implements it).
type VolumeDocker interface {
	VolumeInspect(ctx context.Context, name string) (docker.Volume, error)
	VolumeCreate(ctx context.Context, name string, labels map[string]string) error
	VolumeRemove(ctx context.Context, name string) error
	ContainerList(ctx context.Context, labels map[string]string) ([]docker.Container, error)
}

// VolumeMoves handles volume.export and volume.import. The archive is written to a file of
// Dir (the upload and the download resume from it after a cut) and always removed.
type VolumeMoves struct {
	Docker VolumeDocker
	Files  VolumeFiles
	// Dir holds the archives while they move (default <data_dir>/volume-moves).
	Dir string
	// Space reads the free space of a folder (default DiskSpace).
	Space func(path string) (Space, error)
	// Chown restores the owners of the files at an import (the daemon runs as root; off in
	// the tests of a user that cannot give a file away).
	Chown bool
	// Budget, Backoff, Sleep and Now drive the resumes of a cut transfer, as for builds.
	Budget  time.Duration
	Backoff api.Backoff
	Sleep   func(ctx context.Context, d time.Duration) error
	Now     func() time.Time
}

// NewVolumeMoves returns the volume move handler, working in dir.
func NewVolumeMoves(d VolumeDocker, files VolumeFiles, dir string) *VolumeMoves {
	return &VolumeMoves{
		Docker:  d,
		Files:   files,
		Dir:     dir,
		Space:   DiskSpace,
		Chown:   os.Geteuid() == 0,
		Budget:  ResumeBudget,
		Backoff: api.Backoff{Base: time.Second, Max: resumeMaxDelay},
		Sleep:   api.Sleep,
		Now:     time.Now,
	}
}

// volumeExportPayload is the payload of volume.export.
type volumeExportPayload struct {
	Volume    string `json:"volume"`
	ArchiveID int64  `json:"archive_id"`
}

// volumeImportPayload is the payload of volume.import: the volume to create with the labels of
// lab LabID and volume VolumeID, and the archive the source host sent, checked by its size and
// sha256.
type volumeImportPayload struct {
	Volume    string `json:"volume"`
	LabID     int64  `json:"lab_id"`
	VolumeID  int64  `json:"volume_id"`
	ArchiveID int64  `json:"archive_id"`
	SizeBytes int64  `json:"size_bytes"`
	SHA256    string `json:"sha256"`
}

// VolumeArchiveResult is the result of volume.export and volume.import: the archive as the
// daemon wrote or read it, and how many entries it holds.
type VolumeArchiveResult struct {
	Volume    string `json:"volume"`
	SizeBytes int64  `json:"size_bytes"`
	SHA256    string `json:"sha256"`
	Files     int    `json:"files"`
}

var sha256Hex = regexp.MustCompile(`^[0-9a-f]{64}$`)

// busyStates are the container states that may be writing to a volume.
var busyStates = []string{"running", "paused", "restarting"}

func (m *VolumeMoves) transfer() transfer {
	return transfer{Budget: m.Budget, Backoff: m.Backoff, Sleep: m.Sleep, Now: m.Now}
}

func (m *VolumeMoves) archivePath(id int64) (string, error) {
	if err := os.MkdirAll(m.Dir, 0o700); err != nil {
		return "", fmt.Errorf("cannot create %s: %w", m.Dir, err)
	}
	return filepath.Join(m.Dir, "volume-"+strconv.FormatInt(id, 10)+".tar"), nil
}

// Export is the handler of volume.export: the volume, labelled as a lab volume and used by no
// running container of its lab, written as a tar (folders, regular files, symbolic links,
// owners, modes and dates) and uploaded to NetStudio in chunks.
func (m *VolumeMoves) Export(ctx context.Context, job api.Job, out Output) (any, error) {
	var p volumeExportPayload
	if err := decode(job, &p, nil); err != nil {
		return nil, err
	}
	if !volumeName.MatchString(p.Volume) {
		return nil, fmt.Errorf("%w: volume name %q is not valid", ErrInvalidPayload, p.Volume)
	}
	if p.ArchiveID <= 0 {
		return nil, fmt.Errorf("%w: no archive id", ErrInvalidPayload)
	}
	v, err := m.Docker.VolumeInspect(ctx, p.Volume)
	if err != nil {
		return nil, fmt.Errorf("volume %s: %w", p.Volume, err)
	}
	lab, ours := v.Labels[labelLab]
	if !ours || lab == "" {
		return nil, fmt.Errorf("%w: %s is not a volume of a lab", ErrInvalidPayload, p.Volume)
	}
	if v.Mountpoint == "" {
		return nil, fmt.Errorf("volume %s has no folder on the host", p.Volume)
	}
	containers, err := m.Docker.ContainerList(ctx, map[string]string{labelLab: lab})
	if err != nil {
		return nil, fmt.Errorf("cannot list the containers of the lab: %w", err)
	}
	for _, c := range containers {
		if slices.Contains(busyStates, c.State) {
			return nil, fmt.Errorf("%w: container %s of the lab is %s, stop the lab first", ErrVolumeInUse, c.Name, c.State)
		}
	}
	archive, err := m.archivePath(p.ArchiveID)
	if err != nil {
		return nil, err
	}
	defer os.Remove(archive)
	need, err := folderBytes(v.Mountpoint)
	if err != nil {
		return nil, fmt.Errorf("cannot read volume %s: %w", p.Volume, err)
	}
	// The tar holds the files and a header per entry: the files plus a margin.
	need += need/50 + 16<<20
	if space, err := m.Space(m.Dir); err == nil && space.Free < uint64(need) {
		return nil, fmt.Errorf("%s free in %s, the archive of %s needs about %s",
			humanBytes(space.Free), m.Dir, p.Volume, humanBytes(uint64(need)))
	}
	out.Progress(0, "writing the archive")
	result, err := writeVolumeTar(v.Mountpoint, archive)
	if err != nil {
		return nil, fmt.Errorf("cannot write the archive of %s: %w", p.Volume, err)
	}
	result.Volume = p.Volume
	out.Log("%s: %d entries, archive of %s", p.Volume, result.Files, humanBytes(uint64(result.SizeBytes)))
	start := func(ctx context.Context, size int64) (api.UploadState, error) {
		return m.Files.StartVolumeUpload(ctx, p.ArchiveID, size)
	}
	put := func(ctx context.Context, offset int64, chunk io.Reader, length int64) (api.UploadState, error) {
		return m.Files.PutVolumeChunk(ctx, p.ArchiveID, offset, chunk, length)
	}
	progress := func(percent int64) {
		out.Progress(40+int(percent*60/100), fmt.Sprintf("upload: %d%% sent", percent))
	}
	if err := m.transfer().upload(ctx, start, put, archive, out, progress, "upload: archive sent"); err != nil {
		return nil, err
	}
	out.Progress(100, "done")
	return result, nil
}

// writeVolumeTar writes the folder root as a tar to file and returns its size, sha256 and the
// number of entries. Symbolic links are stored, never followed; other special files (FIFOs,
// sockets, devices) are left out.
func writeVolumeTar(root, file string) (VolumeArchiveResult, error) {
	var result VolumeArchiveResult
	f, err := os.OpenFile(file, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600)
	if err != nil {
		return result, err
	}
	defer f.Close()
	r, err := os.OpenRoot(root)
	if err != nil {
		return result, err
	}
	defer r.Close()
	h := sha256.New()
	counted := &countWriter{w: io.MultiWriter(f, h)}
	tw := tar.NewWriter(counted)
	err = filepath.WalkDir(root, func(name string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(root, name)
		if err != nil {
			return err
		}
		rel = filepath.ToSlash(rel)
		info, err := d.Info()
		if err != nil {
			return err
		}
		if rel == "." {
			// The root folder: its owner and mode matter (an image that owns its mount point,
			// postgres 999:999 0700). Written as "./", not counted as an entry.
			hdr, err := tar.FileInfoHeader(info, "")
			if err != nil {
				return err
			}
			hdr.Name, hdr.Uname, hdr.Gname, hdr.Format = "./", "", "", tar.FormatPAX
			return tw.WriteHeader(hdr)
		}
		link := ""
		switch {
		case info.Mode()&fs.ModeSymlink != 0:
			if link, err = os.Readlink(name); err != nil {
				return err
			}
		case info.IsDir(), info.Mode().IsRegular():
		default:
			return nil
		}
		hdr, err := tar.FileInfoHeader(info, link)
		if err != nil {
			return err
		}
		hdr.Name, hdr.Uname, hdr.Gname, hdr.Format = rel, "", "", tar.FormatPAX
		if info.IsDir() {
			hdr.Name += "/"
		}
		if err := tw.WriteHeader(hdr); err != nil {
			return err
		}
		result.Files++
		if !info.Mode().IsRegular() {
			return nil
		}
		// Through the root, without following a link: a file swapped for a link or a FIFO
		// since the walk is refused.
		src, _, err := labfs.OpenRegular(r, rel)
		if err != nil {
			return fmt.Errorf("%s: %w", rel, err)
		}
		defer src.Close()
		if n, err := io.Copy(tw, io.LimitReader(src, hdr.Size)); err != nil || n != hdr.Size {
			return fmt.Errorf("%s changed while it was read (%d of %d bytes): %v", rel, n, hdr.Size, err)
		}
		return nil
	})
	if err != nil {
		return result, err
	}
	if err := tw.Close(); err != nil {
		return result, err
	}
	if err := f.Close(); err != nil {
		return result, err
	}
	result.SizeBytes, result.SHA256 = counted.n, hex.EncodeToString(h.Sum(nil))
	return result, nil
}

// folderBytes returns the size of the regular files under folder, links not followed.
func folderBytes(folder string) (int64, error) {
	var total int64
	err := filepath.WalkDir(folder, func(_ string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.Type().IsRegular() {
			info, err := d.Info()
			if err != nil {
				return err
			}
			total += info.Size()
		}
		return nil
	})
	return total, err
}

// Sweep removes the archives a daemon stopped hard (SIGKILL, a crash) left in Dir: no job
// runs at start, so none is in use.
func (m *VolumeMoves) Sweep() {
	matches, _ := filepath.Glob(filepath.Join(m.Dir, "volume-*.tar"))
	for _, name := range matches {
		_ = os.Remove(name)
	}
}

// countWriter counts the bytes written through it.
type countWriter struct {
	w io.Writer
	n int64
}

func (c *countWriter) Write(b []byte) (int, error) {
	n, err := c.w.Write(b)
	c.n += int64(n)
	return n, err
}

// Import is the handler of volume.import: it downloads the archive, checks its size and
// sha256, creates the volume with the labels of its lab and extracts the archive into it. A
// volume of that name already on the host is refused and left alone; any failure after the
// creation removes the new volume.
func (m *VolumeMoves) Import(ctx context.Context, job api.Job, out Output) (any, error) {
	var p volumeImportPayload
	if err := decode(job, &p, nil); err != nil {
		return nil, err
	}
	switch {
	case !volumeName.MatchString(p.Volume):
		return nil, fmt.Errorf("%w: volume name %q is not valid", ErrInvalidPayload, p.Volume)
	case p.LabID <= 0 || p.VolumeID <= 0 || p.ArchiveID <= 0:
		return nil, fmt.Errorf("%w: lab_id, volume_id and archive_id are required", ErrInvalidPayload)
	case p.SizeBytes <= 0 || !sha256Hex.MatchString(p.SHA256):
		return nil, fmt.Errorf("%w: size_bytes and sha256 of the archive are required", ErrInvalidPayload)
	}
	_, err := m.Docker.VolumeInspect(ctx, p.Volume)
	switch {
	case err == nil:
		return nil, fmt.Errorf("volume %s is already on this host: it is not replaced", p.Volume)
	case !errors.Is(err, docker.ErrNotFound):
		return nil, fmt.Errorf("volume %s: %w", p.Volume, err)
	}
	archive, err := m.archivePath(p.ArchiveID)
	if err != nil {
		return nil, err
	}
	defer os.Remove(archive)
	if space, err := m.Space(m.Dir); err == nil && space.Free < uint64(p.SizeBytes) {
		return nil, fmt.Errorf("%s free in %s, the archive needs %s", humanBytes(space.Free), m.Dir, humanBytes(uint64(p.SizeBytes)))
	}
	get := func(ctx context.Context, offset int64, w io.Writer) (api.Download, error) {
		return m.Files.DownloadVolumeArchive(ctx, p.ArchiveID, offset, w)
	}
	progress := func(f float64) { out.Progress(int(f*60), "download") }
	if err := m.transfer().fetch(ctx, get, archive, p.SizeBytes, p.Volume, out, progress,
		fmt.Sprintf("NetStudio no longer serves the archive of %s: the move was cancelled or ended", p.Volume),
		"the archive"); err != nil {
		return nil, err
	}
	sum, err := fileSHA256(archive)
	if err != nil {
		return nil, err
	}
	if sum != p.SHA256 {
		return nil, fmt.Errorf("the archive of %s has the sha256 %s, %s expected: it is not imported", p.Volume, sum, p.SHA256)
	}
	labels := map[string]string{
		labelLab:    strconv.FormatInt(p.LabID, 10),
		labelVolume: strconv.FormatInt(p.VolumeID, 10),
	}
	if err := m.Docker.VolumeCreate(ctx, p.Volume, labels); err != nil {
		return nil, fmt.Errorf("create volume %s: %w", p.Volume, err)
	}
	result, err := m.fill(ctx, p, archive, out)
	if err != nil {
		if rerr := m.Docker.VolumeRemove(context.WithoutCancel(ctx), p.Volume); rerr != nil {
			out.Log("volume %s not removed after the failure: %v", p.Volume, rerr)
		}
		return nil, err
	}
	out.Progress(100, "done")
	return result, nil
}

// fill extracts the archive into the new volume of p.
func (m *VolumeMoves) fill(ctx context.Context, p volumeImportPayload, archive string, out Output) (VolumeArchiveResult, error) {
	v, err := m.Docker.VolumeInspect(ctx, p.Volume)
	if err != nil {
		return VolumeArchiveResult{}, fmt.Errorf("volume %s: %w", p.Volume, err)
	}
	if v.Mountpoint == "" {
		return VolumeArchiveResult{}, fmt.Errorf("volume %s has no folder on the host", p.Volume)
	}
	if space, err := m.Space(v.Mountpoint); err == nil && space.Free < uint64(p.SizeBytes) {
		return VolumeArchiveResult{}, fmt.Errorf("%s free for the volumes, %s needs %s", humanBytes(space.Free), p.Volume, humanBytes(uint64(p.SizeBytes)))
	}
	out.Progress(60, "extracting")
	files, err := extractVolumeTar(archive, v.Mountpoint, m.Chown)
	if err != nil {
		return VolumeArchiveResult{}, fmt.Errorf("cannot extract the archive of %s: %w", p.Volume, err)
	}
	out.Log("%s: %d entries imported, %s", p.Volume, files, humanBytes(uint64(p.SizeBytes)))
	return VolumeArchiveResult{Volume: p.Volume, SizeBytes: p.SizeBytes, SHA256: p.SHA256, Files: files}, nil
}

// extractVolumeTar extracts the tar file into the folder root through an os.Root: no entry,
// and no link, can write outside it. Folders, regular files, symbolic links and hard links
// inside root are created with their modes and dates (and owners with chown); any other entry
// is refused. Folders get their modes last, so a read-only folder still receives its files.
func extractVolumeTar(file, folder string, chown bool) (int, error) {
	f, err := os.Open(file)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	r, err := os.OpenRoot(folder)
	if err != nil {
		return 0, err
	}
	defer r.Close()
	var dirs []*tar.Header
	var root *tar.Header
	count := 0
	tr := tar.NewReader(f)
	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return count, err
		}
		name := path.Clean(hdr.Name)
		if name == "." && hdr.Typeflag == tar.TypeDir {
			root = hdr // its attributes go on the volume folder, last
			continue
		}
		if !filepath.IsLocal(name) || name == "." {
			return count, fmt.Errorf("entry %q is outside the volume", hdr.Name)
		}
		if dir := path.Dir(name); dir != "." {
			if err := r.MkdirAll(dir, 0o700); err != nil {
				return count, fmt.Errorf("%s: %w", name, cleanPathError(err))
			}
		}
		switch hdr.Typeflag {
		case tar.TypeDir:
			if err := r.Mkdir(name, 0o700); err != nil && !errors.Is(err, fs.ErrExist) {
				return count, fmt.Errorf("%s: %w", name, cleanPathError(err))
			}
			dirs = append(dirs, hdr)
		case tar.TypeReg:
			w, err := r.OpenFile(name, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
			if err != nil {
				return count, fmt.Errorf("%s: %w", name, cleanPathError(err))
			}
			n, err := io.Copy(w, tr)
			if cerr := w.Close(); err == nil {
				err = cerr
			}
			if err != nil || n != hdr.Size {
				return count, fmt.Errorf("%s: %d of %d bytes written: %v", name, n, hdr.Size, err)
			}
			if err := setAttributes(r, name, hdr, chown); err != nil {
				return count, err
			}
		case tar.TypeSymlink:
			if err := r.Symlink(hdr.Linkname, name); err != nil {
				return count, fmt.Errorf("%s: %w", name, cleanPathError(err))
			}
			if chown {
				if err := r.Lchown(name, hdr.Uid, hdr.Gid); err != nil {
					return count, fmt.Errorf("%s: %w", name, err)
				}
			}
		case tar.TypeLink:
			target := path.Clean(hdr.Linkname)
			if !filepath.IsLocal(target) {
				return count, fmt.Errorf("hard link %s points outside the volume", name)
			}
			if err := r.Link(target, name); err != nil {
				return count, fmt.Errorf("%s: %w", name, cleanPathError(err))
			}
		default:
			return count, fmt.Errorf("entry %s has the type %q: only folders, files and links are imported", name, hdr.Typeflag)
		}
		count++
	}
	for i := len(dirs) - 1; i >= 0; i-- {
		if err := setAttributes(r, path.Clean(dirs[i].Name), dirs[i], chown); err != nil {
			return count, err
		}
	}
	if root != nil {
		if err := setAttributes(r, ".", root, chown); err != nil {
			return count, err
		}
	}
	return count, nil
}

// setAttributes gives the file or folder name of r the owner, mode and date of hdr.
func setAttributes(r *os.Root, name string, hdr *tar.Header, chown bool) error {
	if chown {
		if err := r.Lchown(name, hdr.Uid, hdr.Gid); err != nil {
			return fmt.Errorf("%s: %w", name, err)
		}
	}
	if err := r.Chmod(name, fs.FileMode(hdr.Mode).Perm()|modeBits(hdr.Mode)); err != nil {
		return fmt.Errorf("%s: %w", name, err)
	}
	if err := r.Chtimes(name, hdr.ModTime, hdr.ModTime); err != nil {
		return fmt.Errorf("%s: %w", name, err)
	}
	return nil
}

// modeBits returns the setuid, setgid and sticky bits of a tar mode as an fs.FileMode.
func modeBits(mode int64) fs.FileMode {
	var m fs.FileMode
	if mode&0o4000 != 0 {
		m |= fs.ModeSetuid
	}
	if mode&0o2000 != 0 {
		m |= fs.ModeSetgid
	}
	if mode&0o1000 != 0 {
		m |= fs.ModeSticky
	}
	return m
}

// The Docker socket is what the daemon registers the handlers with.
var _ VolumeDocker = (*docker.Socket)(nil)
