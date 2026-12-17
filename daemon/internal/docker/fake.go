package docker

import (
	"archive/tar"
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"slices"
	"sort"
	"strings"
	"sync"
)

// Fake is a Client for tests: an image store in memory. LoadImage reads a real
// docker-archive (manifest.json and the config of each image), so that tests send the same
// archives as NetStudio; the image ID is the config digest, as the classic image store gives.
type Fake struct {
	DockerVersion string
	// Err fails every call.
	Err error
	// LoadErr fails LoadImage after reading the archive.
	LoadErr error
	// InUse holds the IDs of images a container uses: removing their last tag conflicts.
	InUse map[string]bool

	// DataRoot is what RootDir answers (Docker's data root).
	DataRoot string

	mu         sync.Mutex
	images     map[string]*Image
	containers []Container
	loads      int
}

// Version returns the fake version or error.
func (f *Fake) Version(context.Context) (string, error) {
	return f.DockerVersion, f.Err
}

// Add puts an image in the store.
func (f *Fake) Add(image Image) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.add(image)
}

func (f *Fake) add(image Image) {
	if f.images == nil {
		f.images = map[string]*Image{}
	}
	// A reference names one image: loading another one under it moves the tag.
	for _, other := range f.images {
		other.RepoTags = slices.DeleteFunc(other.RepoTags, func(t string) bool {
			return slices.Contains(image.RepoTags, t)
		})
	}
	if current, ok := f.images[image.ID]; ok {
		for _, tag := range image.RepoTags {
			if !slices.Contains(current.RepoTags, tag) {
				current.RepoTags = append(current.RepoTags, tag)
			}
		}
		return
	}
	copied := image
	copied.RepoTags = slices.Clone(image.RepoTags)
	f.images[image.ID] = &copied
}

// Loads returns how many archives LoadImage read.
func (f *Fake) Loads() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.loads
}

// ListImages returns the images, sorted by ID.
func (f *Fake) ListImages(context.Context) ([]Image, error) {
	if f.Err != nil {
		return nil, f.Err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	images := make([]Image, 0, len(f.images))
	for _, image := range f.images {
		copied := *image
		copied.RepoTags = slices.Clone(image.RepoTags)
		images = append(images, copied)
	}
	sort.Slice(images, func(i, j int) bool { return images[i].ID < images[j].ID })
	return images, nil
}

// InspectImage finds an image by ID or reference.
func (f *Fake) InspectImage(_ context.Context, name string) (Image, error) {
	if f.Err != nil {
		return Image{}, f.Err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if image := f.find(name); image != nil {
		copied := *image
		copied.RepoTags = slices.Clone(image.RepoTags)
		return copied, nil
	}
	return Image{}, &Error{Status: http.StatusNotFound, Message: "No such image: " + name}
}

func (f *Fake) find(name string) *Image {
	if image, ok := f.images[name]; ok {
		return image
	}
	for _, image := range f.images {
		if slices.Contains(image.RepoTags, name) {
			return image
		}
	}
	return nil
}

// LoadImage reads the docker-archive and stores its images.
func (f *Fake) LoadImage(_ context.Context, archive io.Reader) error {
	if f.Err != nil {
		return f.Err
	}
	images, err := ReadArchive(archive)
	f.mu.Lock()
	defer f.mu.Unlock()
	f.loads++
	if err != nil {
		return fmt.Errorf("docker load: %w", err)
	}
	if f.LoadErr != nil {
		return f.LoadErr
	}
	for _, image := range images {
		f.add(image)
	}
	return nil
}

// RemoveImage removes a reference, and the image with its last tag unless it is in use.
func (f *Fake) RemoveImage(_ context.Context, reference string) error {
	if f.Err != nil {
		return f.Err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	image := f.find(reference)
	if image == nil {
		return &Error{Status: http.StatusNotFound, Message: "No such image: " + reference}
	}
	if len(image.RepoTags) <= 1 && f.InUse[image.ID] {
		return &Error{Status: http.StatusConflict, Message: fmt.Sprintf(
			"conflict: unable to remove repository reference %q (must force) - container 0123abcd is using its referenced image %s",
			reference, image.ID)}
	}
	image.RepoTags = slices.DeleteFunc(image.RepoTags, func(t string) bool { return t == reference })
	if len(image.RepoTags) == 0 {
		delete(f.images, image.ID)
	}
	return nil
}

// ReadArchive reads the images of a docker-archive (tar or tar.gz): tags from manifest.json,
// layers from each config, ID the config digest. Tests use it to build what Docker would load.
func ReadArchive(r io.Reader) ([]Image, error) {
	buffered := bufio.NewReader(r)
	if head, _ := buffered.Peek(2); len(head) == 2 && head[0] == 0x1f && head[1] == 0x8b {
		gz, err := gzip.NewReader(buffered)
		if err != nil {
			return nil, err
		}
		defer gz.Close()
		r = gz
	} else {
		r = buffered
	}
	files := map[string][]byte{}
	tr := tar.NewReader(r)
	for {
		hdr, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, fmt.Errorf("not a docker archive: %w", err)
		}
		if hdr.Typeflag != tar.TypeReg || hdr.Size > 16<<20 {
			continue // layers: the fake does not need them
		}
		data, err := io.ReadAll(tr)
		if err != nil {
			return nil, fmt.Errorf("not a docker archive: %w", err)
		}
		files[hdr.Name] = data
	}
	var manifest []struct {
		Config   string   `json:"Config"`
		RepoTags []string `json:"RepoTags"`
	}
	data, ok := files["manifest.json"]
	if !ok {
		return nil, fmt.Errorf("not a docker archive: no manifest.json")
	}
	if err := json.Unmarshal(data, &manifest); err != nil {
		return nil, fmt.Errorf("manifest.json: %w", err)
	}
	var images []Image
	for _, entry := range manifest {
		config, ok := files[entry.Config]
		if !ok {
			return nil, fmt.Errorf("the archive has no config %s", entry.Config)
		}
		var cfg struct {
			RootFS struct {
				DiffIDs []string `json:"diff_ids"`
			} `json:"rootfs"`
		}
		if err := json.Unmarshal(config, &cfg); err != nil {
			return nil, fmt.Errorf("config %s: %w", entry.Config, err)
		}
		sum := sha256.Sum256(config)
		images = append(images, Image{
			ID:       "sha256:" + hex.EncodeToString(sum[:]),
			RepoTags: entry.RepoTags,
			Size:     int64(len(config)),
			Layers:   cfg.RootFS.DiffIDs,
		})
	}
	return images, nil
}

// BuildArchive returns a small docker-archive of one image with these tags and layer
// diff IDs, and that image's ID (the config digest). For tests.
func BuildArchive(tags []string, layers []string) ([]byte, string) {
	config, _ := json.Marshal(map[string]any{
		"architecture": "amd64",
		"os":           "linux",
		"rootfs":       map[string]any{"type": "layers", "diff_ids": layers},
	})
	sum := sha256.Sum256(config)
	digest := hex.EncodeToString(sum[:])
	manifest, _ := json.Marshal([]map[string]any{{
		"Config": "blobs/sha256/" + digest, "RepoTags": tags, "Layers": []string{},
	}})
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	for _, file := range []struct {
		name string
		data []byte
	}{{"blobs/sha256/" + digest, config}, {"manifest.json", manifest}} {
		_ = tw.WriteHeader(&tar.Header{Name: file.name, Mode: 0o644, Size: int64(len(file.data))})
		_, _ = tw.Write(file.data)
	}
	_ = tw.Close()
	return buf.Bytes(), "sha256:" + digest
}

// TagImage adds reference to the image source names (moving it from another image).
func (f *Fake) TagImage(_ context.Context, source, reference string) error {
	if f.Err != nil {
		return f.Err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	image := f.find(source)
	if image == nil {
		return &Error{Status: http.StatusNotFound, Message: "No such image: " + source}
	}
	tagged := *image
	tagged.RepoTags = []string{reference}
	f.add(tagged)
	return nil
}

// SaveImage writes a docker-archive of the image reference names: manifest.json with the
// reference and the config with the layers (no layer data), readable by ReadArchive.
func (f *Fake) SaveImage(_ context.Context, reference string, w io.Writer) error {
	if f.Err != nil {
		return f.Err
	}
	f.mu.Lock()
	image := f.find(reference)
	var copied Image
	if image != nil {
		copied = *image
	}
	f.mu.Unlock()
	if image == nil {
		return &Error{Status: http.StatusNotFound, Message: "No such image: " + reference}
	}
	return WriteArchive(w, reference, copied)
}

// WriteArchive writes a small docker-archive of image under reference (tests).
func WriteArchive(w io.Writer, reference string, image Image) error {
	digest := strings.TrimPrefix(image.ID, "sha256:")
	config, _ := json.Marshal(map[string]any{"rootfs": map[string]any{"type": "layers", "diff_ids": image.Layers}})
	manifest, _ := json.Marshal([]map[string]any{{"Config": digest + ".json", "RepoTags": []string{reference}, "Layers": []string{}}})
	tw := tar.NewWriter(w)
	for _, file := range []struct {
		name string
		data []byte
	}{{"manifest.json", manifest}, {digest + ".json", config}} {
		if err := tw.WriteHeader(&tar.Header{Name: file.name, Mode: 0o644, Size: int64(len(file.data))}); err != nil {
			return err
		}
		if _, err := tw.Write(file.data); err != nil {
			return err
		}
	}
	return tw.Close()
}

// AddContainer puts a container in the fake (builds list and remove them).
func (f *Fake) AddContainer(c Container) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.containers = append(f.containers, c)
}

// ContainerList returns the containers added, labels ignored.
func (f *Fake) ContainerList(context.Context, map[string]string) ([]Container, error) {
	if f.Err != nil {
		return nil, f.Err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.containers), nil
}

// ContainerForceRemove removes a container added.
func (f *Fake) ContainerForceRemove(_ context.Context, id string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.containers = slices.DeleteFunc(f.containers, func(c Container) bool { return c.ID == id })
	return nil
}

// RootDir returns DataRoot.
func (f *Fake) RootDir(context.Context) (string, error) {
	return f.DataRoot, f.Err
}
