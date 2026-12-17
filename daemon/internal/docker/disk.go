package docker

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// diskTimeout bounds docker system df and the build cache prune: Docker sums the sizes of
// every layer and container then, which takes long on a full host.
const diskTimeout = 5 * time.Minute

// DiskUsage is what docker system df reads: images, containers and build cache, with sizes.
type DiskUsage struct {
	Images     []DiskImage
	Containers []DiskContainer
	BuildCache []BuildCacheEntry
}

// DiskImage is one image of docker system df. Containers is Docker's own count, wrong with
// the containerd image store (it counts the images of running containers as unused): the
// daemon counts the users itself from the containers (jobs.Prune).
type DiskImage struct {
	ID       string   `json:"Id"`
	RepoTags []string `json:"RepoTags"`
	Size     int64    `json:"Size"`
}

// DiskContainer is one container of docker system df: the image it was created from (Image,
// the reference or id given at create, and ImageID), its state, labels and writable layer
// size.
type DiskContainer struct {
	ID      string            `json:"Id"`
	Names   []string          `json:"Names"`
	Image   string            `json:"Image"`
	ImageID string            `json:"ImageID"`
	State   string            `json:"State"`
	Labels  map[string]string `json:"Labels"`
	SizeRw  int64             `json:"SizeRw"`
}

// Name returns the container name without its leading slash.
func (c DiskContainer) Name() string {
	if len(c.Names) == 0 {
		return c.ID
	}
	return strings.TrimPrefix(c.Names[0], "/")
}

// BuildCacheEntry is one record of the build cache.
type BuildCacheEntry struct {
	ID    string `json:"ID"`
	Size  int64  `json:"Size"`
	InUse bool   `json:"InUse"`
}

// longCall sends a call bounded by diskTimeout (not by the 30 s of the short calls) and
// decodes the answer into out.
func (s *Socket) longCall(ctx context.Context, what, method, path string, out any) error {
	ctx, cancel := context.WithTimeout(ctx, diskTimeout)
	defer cancel()
	data, err := s.do(ctx, s.stream, method, path, nil, "")
	if err != nil {
		return fmt.Errorf("Docker %s: %w", what, err)
	}
	if out == nil || len(data) == 0 {
		return nil
	}
	if err := json.Unmarshal(data, out); err != nil {
		return fmt.Errorf("Docker %s: unreadable answer: %w", what, err)
	}
	return nil
}

// DiskUsage calls GET /system/df (docker system df -v).
func (s *Socket) DiskUsage(ctx context.Context) (DiskUsage, error) {
	var out struct {
		Images     []DiskImage       `json:"Images"`
		Containers []DiskContainer   `json:"Containers"`
		BuildCache []BuildCacheEntry `json:"BuildCache"`
	}
	if err := s.longCall(ctx, "disk usage", http.MethodGet, "/system/df", &out); err != nil {
		return DiskUsage{}, err
	}
	return DiskUsage{Images: out.Images, Containers: out.Containers, BuildCache: out.BuildCache}, nil
}

// BuildCachePrune removes the whole unused build cache (docker builder prune -a) and returns
// the bytes Docker freed.
func (s *Socket) BuildCachePrune(ctx context.Context) (int64, error) {
	var out struct {
		SpaceReclaimed int64 `json:"SpaceReclaimed"`
	}
	if err := s.longCall(ctx, "build cache prune", http.MethodPost, "/build/prune?all=true", &out); err != nil {
		return 0, err
	}
	return out.SpaceReclaimed, nil
}

// ContainerRemove removes a container without force, so a running one is refused, and
// without its anonymous volumes (docker rm).
func (s *Socket) ContainerRemove(ctx context.Context, id string) error {
	return s.labCall(ctx, "container remove", http.MethodDelete, "/containers/"+url.PathEscape(id), nil, nil)
}
