package jobs

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"sort"
	"strings"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

// Job types of "Free disk space" on the host page.
const (
	// HostDiskUsage reads what can be freed: images with their users, stopped containers,
	// build cache.
	HostDiskUsage = "host.disk_usage"
	// HostPrune frees the types the administrator chose.
	HostPrune = "host.prune"
)

// Labels that keep a container out of the prune: containerlab's (a lab of NetStudio or an
// unmanaged lab) and any netstudio.* label.
const (
	labelContainerlab    = "containerlab"
	labelNetstudioPrefix = "netstudio."
)

// DiskDocker is what the prune jobs need from Docker (docker.Socket has it).
type DiskDocker interface {
	DiskUsage(ctx context.Context) (docker.DiskUsage, error)
	InspectImage(ctx context.Context, name string) (docker.Image, error)
	RemoveImage(ctx context.Context, reference string) error
	ContainerRemove(ctx context.Context, id string) error
	BuildCachePrune(ctx context.Context) (int64, error)
}

// Prune runs host.disk_usage and host.prune.
type Prune struct {
	docker DiskDocker
}

// NewPrune returns the prune handlers on d.
func NewPrune(d DiskDocker) *Prune {
	return &Prune{docker: d}
}

// DiskImageGroup is one image as the user sees it: every Docker image with the same layers
// (one image under several names, or loaded twice), with all its ids and references. Size is
// counted once. Containers are the containers created from it, any state.
type DiskImageGroup struct {
	IDs        []string `json:"ids"`
	References []string `json:"references"`
	SizeBytes  int64    `json:"size_bytes"`
	Containers []string `json:"containers"`
	Running    bool     `json:"running"`
}

// DiskContainerItem is one container of the host.
type DiskContainerItem struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	Image     string `json:"image"`
	State     string `json:"state"`
	SizeBytes int64  `json:"size_bytes"`
	// Lab is the containerlab label (a lab of NetStudio or an unmanaged lab), "" otherwise.
	Lab string `json:"lab"`
	// Netstudio is true when the container carries a netstudio.* label.
	Netstudio bool `json:"netstudio"`
	// Prunable is true for a stopped container of no lab and without a NetStudio label: the
	// "stopped containers" type of the prune.
	Prunable bool `json:"prunable"`
}

// BuildCacheSize is the build cache: its entries, their size, and what is not in use.
type BuildCacheSize struct {
	Entries          int   `json:"entries"`
	SizeBytes        int64 `json:"size_bytes"`
	ReclaimableBytes int64 `json:"reclaimable_bytes"`
}

// DiskUsageResult is the result of host.disk_usage (tests/contract/prune.json).
type DiskUsageResult struct {
	Images     []DiskImageGroup    `json:"images"`
	Containers []DiskContainerItem `json:"containers"`
	BuildCache BuildCacheSize      `json:"build_cache"`
}

// usage reads docker system df and groups it.
func (p *Prune) usage(ctx context.Context) (DiskUsageResult, error) {
	df, err := p.docker.DiskUsage(ctx)
	if err != nil {
		return DiskUsageResult{}, err
	}
	result := DiskUsageResult{Images: []DiskImageGroup{}, Containers: []DiskContainerItem{}}
	for _, entry := range df.BuildCache {
		result.BuildCache.Entries++
		result.BuildCache.SizeBytes += entry.Size
		if !entry.InUse {
			result.BuildCache.ReclaimableBytes += entry.Size
		}
	}

	groups := map[string]*DiskImageGroup{}
	var order []string
	byID := map[string]*DiskImageGroup{}
	byRef := map[string]*DiskImageGroup{}
	for _, image := range df.Images {
		key := image.ID
		if inspected, err := p.docker.InspectImage(ctx, image.ID); err == nil && len(inspected.Layers) > 0 {
			key = strings.Join(inspected.Layers, ",")
		}
		group, ok := groups[key]
		if !ok {
			group = &DiskImageGroup{IDs: []string{}, References: []string{}, Containers: []string{}}
			groups[key] = group
			order = append(order, key)
		}
		group.IDs = append(group.IDs, image.ID)
		group.SizeBytes = max(group.SizeBytes, image.Size)
		byID[image.ID] = group
		for _, tag := range image.RepoTags {
			if tag != "" && tag != "<none>:<none>" && !slices.Contains(group.References, tag) {
				group.References = append(group.References, tag)
				byRef[tag] = group
			}
		}
	}

	for _, c := range df.Containers {
		item := DiskContainerItem{
			ID: c.ID, Name: c.Name(), Image: c.Image, State: c.State, SizeBytes: c.SizeRw,
			Lab: c.Labels[labelContainerlab],
		}
		for label := range c.Labels {
			if strings.HasPrefix(label, labelNetstudioPrefix) {
				item.Netstudio = true
			}
		}
		_, inLab := c.Labels[labelContainerlab]
		item.Prunable = stopped(c.State) && !inLab && !item.Netstudio
		result.Containers = append(result.Containers, item)
		// The users of an image: by id, else by the reference or id the container names.
		group := byID[c.ImageID]
		if group == nil {
			group = byRef[c.Image]
		}
		if group == nil {
			group = byID[c.Image]
		}
		if group != nil {
			group.Containers = append(group.Containers, item.Name)
			group.Running = group.Running || c.State == "running"
		}
	}
	for _, key := range order {
		group := groups[key]
		sort.Strings(group.References)
		sort.Strings(group.Containers)
		result.Images = append(result.Images, *group)
	}
	sort.SliceStable(result.Images, func(i, j int) bool {
		return result.Images[i].SizeBytes > result.Images[j].SizeBytes
	})
	sort.Slice(result.Containers, func(i, j int) bool { return result.Containers[i].Name < result.Containers[j].Name })
	return result, nil
}

// stopped reports whether a container in this state does not run (docker container prune
// takes the same states).
func stopped(state string) bool {
	return state == "exited" || state == "created" || state == "dead"
}

// Usage is the handler of host.disk_usage: what each type of the prune can free.
func (p *Prune) Usage(ctx context.Context, _ api.Job, out Output) (any, error) {
	out.Progress(0, "reading the disk usage")
	out.Log("reading the disk usage of Docker (docker system df)")
	result, err := p.usage(ctx)
	if err != nil {
		return nil, err
	}
	out.Log("%d images, %d containers, build cache %d entries", len(result.Images),
		len(result.Containers), result.BuildCache.Entries)
	out.Progress(100, "disk usage read")
	return result, nil
}

// PrunePayload is the payload of host.prune: the types the administrator chose. KeepImageIDs
// are never removed (the images of the NetStudio library on the host and of the labs of the
// host, sent by NetStudio); RemoveImageIDs are library images used by no lab that the
// administrator chose to remove.
type PrunePayload struct {
	BuildCache        bool     `json:"build_cache"`
	UnusedImages      bool     `json:"unused_images"`
	StoppedContainers bool     `json:"stopped_containers"`
	KeepImageIDs      []string `json:"keep_image_ids"`
	RemoveImageIDs    []string `json:"remove_image_ids"`
}

// PrunedImage is what the prune did with one image (all its references).
type PrunedImage struct {
	IDs        []string `json:"ids"`
	References []string `json:"references"`
	SizeBytes  int64    `json:"size_bytes"`
	// Status is removed, in_use (a container uses it now) or error.
	Status string `json:"status"`
	Error  string `json:"error,omitempty"`
}

// PrunedContainer is what the prune did with one stopped container.
type PrunedContainer struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	SizeBytes int64  `json:"size_bytes"`
	Status    string `json:"status"`
	Error     string `json:"error,omitempty"`
}

// PruneResult is the result of host.prune (tests/contract/prune.json). ReclaimedBytes adds
// the build cache Docker reports freed, the stopped containers and the images removed (their
// size: layers another image shares stay, so it is an upper bound).
type PruneResult struct {
	ReclaimedBytes        int64             `json:"reclaimed_bytes"`
	BuildCacheReclaimed   int64             `json:"build_cache_reclaimed_bytes"`
	BuildCacheError       string            `json:"build_cache_error,omitempty"`
	Images                []PrunedImage     `json:"images"`
	Containers            []PrunedContainer `json:"containers"`
	BuildCachePruned      bool              `json:"build_cache_pruned"`
	StoppedContainersDone bool              `json:"stopped_containers"`
}

// Prune is the handler of host.prune. It reads the disk usage again and decides from it:
// never a running container, never a container of a lab (containerlab label) or with a
// NetStudio label, never an image any container uses (whatever its state) or that NetStudio
// asked to keep, never a volume. The images unused before the containers are removed are the
// only ones removed, so removing a stopped container does not take its image with it. One
// item that fails does not stop the others; the job fails only when Docker does not answer.
func (p *Prune) Prune(ctx context.Context, job api.Job, out Output) (any, error) {
	var payload PrunePayload
	if err := json.Unmarshal(job.Payload, &payload); err != nil {
		return nil, fmt.Errorf("invalid job: %w", err)
	}
	out.Progress(0, "reading the disk usage")
	usage, err := p.usage(ctx)
	if err != nil {
		return nil, err
	}
	result := PruneResult{Images: []PrunedImage{}, Containers: []PrunedContainer{}}
	keep := map[string]bool{}
	for _, id := range payload.KeepImageIDs {
		keep[id] = true
	}
	chosen := map[string]bool{}
	for _, id := range payload.RemoveImageIDs {
		chosen[id] = true
	}

	var images []DiskImageGroup
	for _, group := range usage.Images {
		if len(group.Containers) > 0 || slices.ContainsFunc(group.IDs, func(id string) bool { return keep[id] }) {
			continue
		}
		if payload.UnusedImages || slices.ContainsFunc(group.IDs, func(id string) bool { return chosen[id] }) {
			images = append(images, group)
		}
	}

	if payload.StoppedContainers {
		result.StoppedContainersDone = true
		for _, c := range usage.Containers {
			if !c.Prunable {
				continue
			}
			item := PrunedContainer{ID: c.ID, Name: c.Name, SizeBytes: c.SizeBytes, Status: "removed"}
			if err := p.docker.ContainerRemove(ctx, c.ID); err != nil {
				item.Status, item.Error = "error", err.Error()
				out.Log("container %s not removed: %v", c.Name, err)
			} else {
				result.ReclaimedBytes += c.SizeBytes
				out.Log("container %s removed", c.Name)
			}
			result.Containers = append(result.Containers, item)
		}
	}

	for i, group := range images {
		out.Progress(30+60*i/max(len(images), 1), "removing images")
		item := p.removeImage(ctx, group)
		if item.Status == "removed" {
			result.ReclaimedBytes += group.SizeBytes
			out.Log("image %s removed", imageName(group))
		} else {
			out.Log("image %s not removed (%s): %s", imageName(group), item.Status, item.Error)
		}
		result.Images = append(result.Images, item)
	}

	if payload.BuildCache {
		out.Progress(90, "pruning the build cache")
		result.BuildCachePruned = true
		freed, err := p.docker.BuildCachePrune(ctx)
		if err != nil {
			result.BuildCacheError = err.Error()
			out.Log("build cache not pruned: %v", err)
		} else {
			result.BuildCacheReclaimed = freed
			result.ReclaimedBytes += freed
			out.Log("build cache pruned: %d bytes freed", freed)
		}
	}
	out.Progress(100, "done")
	return result, nil
}

// removeImage removes every reference of the group, then the ids left (an image without
// reference), as docker rmi without force: Docker refuses an image a container uses.
func (p *Prune) removeImage(ctx context.Context, group DiskImageGroup) PrunedImage {
	item := PrunedImage{IDs: group.IDs, References: group.References, SizeBytes: group.SizeBytes, Status: "removed"}
	fail := func(err error) {
		if docker.IsConflict(err) {
			item.Status = "in_use"
		} else {
			item.Status = "error"
		}
		item.Error = err.Error()
	}
	for _, ref := range group.References {
		if err := p.docker.RemoveImage(ctx, ref); err != nil && !docker.IsNotFound(err) {
			fail(err)
			return item
		}
	}
	for _, id := range group.IDs {
		if _, err := p.docker.InspectImage(ctx, id); docker.IsNotFound(err) {
			continue
		}
		if err := p.docker.RemoveImage(ctx, id); err != nil && !docker.IsNotFound(err) {
			fail(err)
			return item
		}
	}
	return item
}

// imageName is the first reference of the group, or its first id.
func imageName(group DiskImageGroup) string {
	if len(group.References) > 0 {
		return group.References[0]
	}
	if len(group.IDs) > 0 {
		return group.IDs[0]
	}
	return "image"
}
