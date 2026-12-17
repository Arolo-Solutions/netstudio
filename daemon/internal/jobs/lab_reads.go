package jobs

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"slices"
	"strings"
	"syscall"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/labfs"
)

// Read-only jobs of the instance panel: the last lines of the log
// of a container, the files of a volume. They change nothing on the host.
const (
	ContainerLogs = "container.logs"
	VolumeList    = "volume.list"
	VolumeRead    = "volume.read"
)

// Limits of the read-only jobs.
const (
	// maxLogLines is the most lines a log read gives; maxLogBytes the most bytes it keeps (the
	// end of the log is kept).
	maxLogLines = 1000
	maxLogBytes = 64 << 10
	// maxEntries is the most entries a folder listing gives.
	maxEntries = 500
	// maxReadBytes is the largest file a volume read gives.
	maxReadBytes = 1 << 20
	// minMaskLen is the shortest secret hidden from a log.
	minMaskLen = 4
)

// logsPayload is the payload of container.logs. Mask lists values hidden from the text (the
// secrets and the tokens of the instance).
type logsPayload struct {
	Lab   string   `json:"lab"`
	Node  string   `json:"node"`
	Lines int      `json:"lines"`
	Mask  []string `json:"mask,omitempty"`
}

// LogsResult is the result of container.logs.
type LogsResult struct {
	Node      string `json:"node"`
	Lines     int    `json:"lines"`
	Truncated bool   `json:"truncated"`
	Text      string `json:"text"`
}

// containerLogs runs container.logs: the last lines of the log of the container of a node,
// at most maxLogBytes, with the values of Mask replaced by ***.
func (l *Labs) containerLogs(ctx context.Context, job api.Job, out Output) (any, error) {
	var p logsPayload
	if err := decode(job, &p, &p.Lab); err != nil {
		return nil, err
	}
	if p.Node == "" {
		return nil, fmt.Errorf("%w: no node", ErrInvalidPayload)
	}
	if p.Lines <= 0 || p.Lines > maxLogLines {
		return nil, fmt.Errorf("%w: lines is between 1 and %d", ErrInvalidPayload, maxLogLines)
	}
	containers, err := l.labContainers(ctx, p.Lab)
	if err != nil {
		return nil, err
	}
	var id string
	for _, c := range containers {
		if c.Labels[labelClabNode] == p.Node {
			id = c.ID
		}
	}
	if id == "" {
		return nil, fmt.Errorf("node %s of lab %s has no container on the host", p.Node, p.Lab)
	}
	data, err := l.Docker.TailLogs(ctx, id, p.Lines)
	if err != nil {
		return nil, fmt.Errorf("cannot read the log of %s: %w", p.Node, err)
	}
	truncated := len(data) > maxLogBytes
	if truncated {
		data = data[len(data)-maxLogBytes:]
		if i := strings.IndexByte(string(data), '\n'); i >= 0 && i < len(data)-1 {
			data = data[i+1:]
		}
	}
	text := maskValues(strings.ToValidUTF8(string(data), "�"), p.Mask)
	out.Log("log of %s: %d bytes", p.Node, len(data))
	return LogsResult{Node: p.Node, Lines: strings.Count(text, "\n"), Truncated: truncated, Text: text}, nil
}

// maskValues replaces every value of mask (at least minMaskLen characters) by ***.
func maskValues(text string, mask []string) string {
	values := slices.Clone(mask)
	slices.SortFunc(values, func(a, b string) int { return len(b) - len(a) })
	for _, v := range values {
		if len(v) >= minMaskLen {
			text = strings.ReplaceAll(text, v, "***")
		}
	}
	return text
}

// volumePayload is the payload of volume.list and volume.read. Path is inside the volume,
// "/" for its root.
type volumePayload struct {
	Volume   string `json:"volume"`
	Path     string `json:"path"`
	MaxBytes int64  `json:"max_bytes,omitempty"`
}

// VolumeEntry is one entry of a folder of a volume.
type VolumeEntry struct {
	Name  string    `json:"name"`
	Type  string    `json:"type"` // dir, file, other
	Size  int64     `json:"size"`
	MTime time.Time `json:"mtime"`
}

// VolumeListing is the result of volume.list.
type VolumeListing struct {
	Path      string        `json:"path"`
	Entries   []VolumeEntry `json:"entries"`
	Truncated bool          `json:"truncated"`
}

// VolumeFile is the result of volume.read: the content in base64.
type VolumeFile struct {
	Path    string `json:"path"`
	Size    int64  `json:"size"`
	Content string `json:"content"`
}

// cleanVolumePath returns the path relative to the volume root ("." for the root), or
// ErrInvalidPayload for a path that is not absolute, holds a .. or a NUL.
func cleanVolumePath(p string) (string, error) {
	if !strings.HasPrefix(p, "/") || strings.ContainsRune(p, 0) {
		return "", fmt.Errorf("%w: the path of a volume starts with /", ErrInvalidPayload)
	}
	if slices.Contains(strings.Split(p, "/"), "..") {
		return "", fmt.Errorf("%w: no .. in a path", ErrInvalidPayload)
	}
	rel := strings.TrimPrefix(path.Clean(p), "/")
	if rel == "" {
		return ".", nil
	}
	return rel, nil
}

// openVolume opens the root of a named volume of NetStudio for reading: os.Root keeps every
// access inside it, whatever the symbolic links of the volume say.
func (l *Labs) openVolume(ctx context.Context, name string) (*os.Root, error) {
	if !volumeName.MatchString(name) {
		return nil, fmt.Errorf("%w: volume name %q is not valid", ErrInvalidPayload, name)
	}
	v, err := l.Docker.VolumeInspect(ctx, name)
	if err != nil {
		return nil, fmt.Errorf("volume %s: %w", name, err)
	}
	if _, ours := v.Labels[labelLab]; !ours {
		return nil, fmt.Errorf("%w: %s is not a volume of a lab", ErrInvalidPayload, name)
	}
	if v.Mountpoint == "" {
		return nil, fmt.Errorf("volume %s has no folder on the host", name)
	}
	return os.OpenRoot(v.Mountpoint)
}

// listVolume runs volume.list: the entries of a folder of a volume (a name, a type, a size and
// a date), folders first, at most maxEntries.
func (l *Labs) listVolume(ctx context.Context, job api.Job, out Output) (any, error) {
	var p volumePayload
	if err := decode(job, &p, nil); err != nil {
		return nil, err
	}
	rel, err := cleanVolumePath(p.Path)
	if err != nil {
		return nil, err
	}
	root, err := l.openVolume(ctx, p.Volume)
	if err != nil {
		return nil, err
	}
	defer root.Close()
	// Non-blocking: a FIFO at that path must fail below as "not a folder", not wait for a writer.
	dir, err := root.OpenFile(rel, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, fmt.Errorf("cannot open %s: %w", p.Path, cleanPathError(err))
	}
	defer dir.Close()
	items, err := dir.ReadDir(-1)
	if err != nil {
		return nil, fmt.Errorf("%s is not a folder: %w", p.Path, cleanPathError(err))
	}
	result := VolumeListing{Path: "/" + strings.TrimPrefix(rel, "."), Entries: []VolumeEntry{}}
	if rel == "." {
		result.Path = "/"
	}
	for _, item := range items {
		info, ierr := item.Info()
		if ierr != nil {
			continue
		}
		kind := "other"
		switch {
		case info.IsDir():
			kind = "dir"
		case info.Mode().IsRegular():
			kind = "file"
		}
		result.Entries = append(result.Entries, VolumeEntry{Name: item.Name(), Type: kind, Size: info.Size(), MTime: info.ModTime().UTC()})
	}
	slices.SortFunc(result.Entries, func(a, b VolumeEntry) int {
		if (a.Type == "dir") != (b.Type == "dir") {
			if a.Type == "dir" {
				return -1
			}
			return 1
		}
		return strings.Compare(a.Name, b.Name)
	})
	if len(result.Entries) > maxEntries {
		result.Entries, result.Truncated = result.Entries[:maxEntries], true
	}
	out.Log("%s: %d entries", p.Path, len(result.Entries))
	return result, nil
}

// readVolume runs volume.read: one regular file of a volume, at most MaxBytes (1 MB by
// default and at most): a bigger file is refused, not cut.
func (l *Labs) readVolume(ctx context.Context, job api.Job, out Output) (any, error) {
	var p volumePayload
	if err := decode(job, &p, nil); err != nil {
		return nil, err
	}
	limit := p.MaxBytes
	if limit <= 0 || limit > maxReadBytes {
		limit = maxReadBytes
	}
	rel, err := cleanVolumePath(p.Path)
	if err != nil {
		return nil, err
	}
	if rel == "." {
		return nil, fmt.Errorf("%w: give the path of a file", ErrInvalidPayload)
	}
	root, err := l.openVolume(ctx, p.Volume)
	if err != nil {
		return nil, err
	}
	defer root.Close()
	// The volume is writable from inside the node: a FIFO planted there must not block.
	file, info, err := labfs.OpenRegular(root, rel)
	if errors.Is(err, labfs.ErrNotRegular) {
		return nil, fmt.Errorf("%s is not a regular file", p.Path)
	}
	if err != nil {
		return nil, fmt.Errorf("cannot open %s: %w", p.Path, cleanPathError(err))
	}
	defer file.Close()
	if info.Size() > limit {
		return nil, fmt.Errorf("%s is %d bytes: a file over %d bytes is not read", p.Path, info.Size(), limit)
	}
	data, err := io.ReadAll(io.LimitReader(file, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		return nil, fmt.Errorf("%s grew past %d bytes while it was read", p.Path, limit)
	}
	out.Log("%s: %d bytes", p.Path, len(data))
	return VolumeFile{Path: "/" + rel, Size: int64(len(data)), Content: base64.StdEncoding.EncodeToString(data)}, nil
}

// cleanPathError turns the errors of os.Root into short words: an escape attempt, a file that
// is not there.
func cleanPathError(err error) error {
	switch {
	case errors.Is(err, fs.ErrNotExist):
		return errors.New("no such file or folder")
	case strings.Contains(err.Error(), "escapes from parent"):
		return errors.New("the path leaves the volume")
	}
	return err
}
