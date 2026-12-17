package docker

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"slices"
	"sort"
	"strings"
)

// Errors of the lab calls (networks, volumes, containers), matched with errors.Is.
var (
	// ErrNotFound: Docker answered 404 (no such network, volume or container).
	ErrNotFound = errors.New("not found")
	// ErrConflict: Docker answered 409 (a volume in use, a name taken).
	ErrConflict = errors.New("conflict")
	// ErrInUse: Docker answered 403 to a network removal (endpoints still attached).
	ErrInUse = errors.New("in use")
)

// StatusError is a Docker Engine answer that is not a success, with Docker's message.
type StatusError struct {
	Call    string
	Status  int
	Message string
}

func (e *StatusError) Error() string {
	return fmt.Sprintf("Docker %s: %d %s", e.Call, e.Status, e.Message)
}

// Is maps the status to ErrNotFound, ErrConflict and ErrInUse.
func (e *StatusError) Is(target error) bool {
	switch target {
	case ErrNotFound:
		return e.Status == http.StatusNotFound
	case ErrConflict:
		return e.Status == http.StatusConflict
	case ErrInUse:
		return e.Status == http.StatusForbidden || e.Status == http.StatusConflict
	}
	return false
}

// Network is a Docker network, as the daemon reads it back. Containers is filled by
// NetworkInspect only (the list call leaves it empty).
type Network struct {
	ID         string                     `json:"Id"`
	Name       string                     `json:"Name"`
	Driver     string                     `json:"Driver"`
	Options    map[string]string          `json:"Options"`
	Labels     map[string]string          `json:"Labels"`
	IPAM       NetworkIPAM                `json:"IPAM"`
	Containers map[string]NetworkEndpoint `json:"Containers"`
}

// NetworkIPAM is the address configuration of a network.
type NetworkIPAM struct {
	Config []IPAMConfig `json:"Config"`
}

// IPAMConfig is one subnet of a network, its gateway (the address of the host on it) and its
// IPRange (--ip-range), the only addresses Docker gives a container on it, a fixed one
// included ("" when the whole subnet).
type IPAMConfig struct {
	Subnet  string `json:"Subnet"`
	IPRange string `json:"IPRange,omitempty"`
	Gateway string `json:"Gateway,omitempty"`
}

// NetworkEndpoint is a container attached to a network; IPv4Address is in CIDR form
// (172.31.0.20/24), "" when Docker gives none.
type NetworkEndpoint struct {
	Name        string `json:"Name"`
	IPv4Address string `json:"IPv4Address"`
}

// IPv4 returns the address of the endpoint without its prefix length, or "".
func (e NetworkEndpoint) IPv4() string {
	addr, _, _ := strings.Cut(e.IPv4Address, "/")
	return addr
}

// ipv4Config returns the first IPv4 subnet configuration of the network.
func (n Network) ipv4Config() IPAMConfig {
	for _, c := range n.IPAM.Config {
		if c.Subnet != "" && !strings.Contains(c.Subnet, ":") {
			return c
		}
	}
	return IPAMConfig{}
}

// Subnet returns the first IPv4 subnet of the network, or "" when it has none.
func (n Network) Subnet() string {
	return n.ipv4Config().Subnet
}

// Gateway returns the gateway of the first IPv4 subnet (the address of the host on the
// network), or "" when Docker gives none.
func (n Network) Gateway() string {
	return n.ipv4Config().Gateway
}

// IPRange returns the --ip-range of the first IPv4 subnet, or "" when the network has none
// (every address of the subnet).
func (n Network) IPRange() string {
	return n.ipv4Config().IPRange
}

// Bridge returns the Linux bridge of a bridge network: the name set in its options, else
// br-<first 12 characters of the id> (how Docker names it). "" for another driver.
func (n Network) Bridge() string {
	if n.Driver != "" && n.Driver != "bridge" {
		return ""
	}
	if name := n.Options["com.docker.network.bridge.name"]; name != "" {
		return name
	}
	id := n.ID
	if len(id) > 12 {
		id = id[:12]
	}
	if id == "" {
		return ""
	}
	return "br-" + id
}

// NetworkSpec is a bridge network to create.
type NetworkSpec struct {
	Name    string
	Subnet  string
	Gateway string
	Options map[string]string
	Labels  map[string]string
}

// Volume is a Docker volume.
type Volume struct {
	Name   string            `json:"Name"`
	Labels map[string]string `json:"Labels"`
	// Mountpoint is the folder of the volume on the host (local driver).
	Mountpoint string `json:"Mountpoint"`
}

// VolumeUsage is the disk use of a volume, as docker system df -v counts it.
type VolumeUsage struct {
	SizeBytes int64
	RefCount  int
}

// Container is a container of a lab: id, name, state ("running", "exited"...), the id of its
// image (sha256:...), labels, the IPv4 address on each network it is attached to (empty when
// Docker gives none) and the host ports Docker publishes for it. Health is the
// status of its Docker healthcheck (HealthStarting, HealthHealthy, HealthUnhealthy), "" when
// the image has none.
type Container struct {
	ID       string
	Name     string
	State    string
	Health   string
	ImageID  string
	Labels   map[string]string
	Networks map[string]string
	Ports    []PublishedPort
	// NodePorts are the ports of the node published on the host (their container side):
	// the management services the daemon probes.
	NodePorts []NodePort
}

// NodePort is a published port as the node sees it.
type NodePort struct {
	Port     int
	Protocol string
}

// Health statuses of a container healthcheck, as Docker reports them (State.Health.Status).
const (
	HealthStarting  = "starting"
	HealthHealthy   = "healthy"
	HealthUnhealthy = "unhealthy"
)

// containerHealth returns the healthcheck status of a listed container: the Health object of
// the list (Docker API 1.52 and later), else the end of its Status text, as docker ps shows
// it ("Up 3 minutes (health: starting)", "(healthy)", "(unhealthy)"); "" without a
// healthcheck. Reading the list avoids one inspect call per container.
func containerHealth(status, health string) string {
	switch health {
	case HealthStarting, HealthHealthy, HealthUnhealthy:
		return health
	}
	switch {
	case strings.HasSuffix(status, "(health: starting)"):
		return HealthStarting
	case strings.HasSuffix(status, "(unhealthy)"):
		return HealthUnhealthy
	case strings.HasSuffix(status, "(healthy)"):
		return HealthHealthy
	}
	return ""
}

// PublishedPort is a host port Docker publishes for a container, once per port and protocol
// (Docker lists it for 0.0.0.0 and for [::]).
type PublishedPort struct {
	HostPort int
	Protocol string
}

// NetworkInspect returns the network called name (ErrNotFound when there is none).
func (s *Socket) NetworkInspect(ctx context.Context, name string) (Network, error) {
	var n Network
	err := s.labCall(ctx, "network inspect", http.MethodGet, "/networks/"+url.PathEscape(name), nil, &n)
	return n, err
}

// NetworkList lists the networks of the host (without their containers: NetworkInspect
// gives them).
func (s *Socket) NetworkList(ctx context.Context) ([]Network, error) {
	var out []Network
	err := s.labCall(ctx, "network list", http.MethodGet, "/networks", nil, &out)
	return out, err
}

// NetworkCreate creates a bridge network and returns its id.
func (s *Socket) NetworkCreate(ctx context.Context, spec NetworkSpec) (string, error) {
	ipam := map[string]any{"Driver": "default"}
	if spec.Subnet != "" {
		cfg := map[string]string{"Subnet": spec.Subnet}
		if spec.Gateway != "" {
			cfg["Gateway"] = spec.Gateway
		}
		ipam["Config"] = []map[string]string{cfg}
	}
	body := map[string]any{
		"Name":    spec.Name,
		"Driver":  "bridge",
		"IPAM":    ipam,
		"Options": spec.Options,
		"Labels":  spec.Labels,
	}
	var out struct {
		ID string `json:"Id"`
	}
	if err := s.labCall(ctx, "network create", http.MethodPost, "/networks/create", body, &out); err != nil {
		return "", err
	}
	return out.ID, nil
}

// NetworkRemove removes a network by name or id.
func (s *Socket) NetworkRemove(ctx context.Context, name string) error {
	return s.labCall(ctx, "network remove", http.MethodDelete, "/networks/"+url.PathEscape(name), nil, nil)
}

// VolumeInspect returns the volume called name (ErrNotFound when there is none).
func (s *Socket) VolumeInspect(ctx context.Context, name string) (Volume, error) {
	var v Volume
	err := s.labCall(ctx, "volume inspect", http.MethodGet, "/volumes/"+url.PathEscape(name), nil, &v)
	return v, err
}

// VolumeCreate creates a local volume with labels.
func (s *Socket) VolumeCreate(ctx context.Context, name string, labels map[string]string) error {
	body := map[string]any{"Name": name, "Driver": "local", "Labels": labels}
	return s.labCall(ctx, "volume create", http.MethodPost, "/volumes/create", body, nil)
}

// VolumeRemove removes a volume, without force: ErrConflict while a container uses
// it, ErrNotFound when it is gone.
func (s *Socket) VolumeRemove(ctx context.Context, name string) error {
	return s.labCall(ctx, "volume remove", http.MethodDelete, "/volumes/"+url.PathEscape(name), nil, nil)
}

// labelFilters is the filters query value that keeps the objects carrying every label of
// labels: key=value, or the key alone (any value) when value is empty.
func labelFilters(labels map[string]string) (string, error) {
	var filter []string
	for k, v := range labels {
		if v == "" {
			filter = append(filter, k)
		} else {
			filter = append(filter, k+"="+v)
		}
	}
	sort.Strings(filter)
	data, err := json.Marshal(map[string][]string{"label": filter})
	if err != nil {
		return "", err
	}
	return url.QueryEscape(string(data)), nil
}

// VolumeList lists the volumes that carry every label of labels (an empty value matches any
// value of the key).
func (s *Socket) VolumeList(ctx context.Context, labels map[string]string) ([]Volume, error) {
	filters, err := labelFilters(labels)
	if err != nil {
		return nil, err
	}
	var out struct {
		Volumes []Volume `json:"Volumes"`
	}
	if err := s.labCall(ctx, "volume list", http.MethodGet, "/volumes?filters="+filters, nil, &out); err != nil {
		return nil, err
	}
	return out.Volumes, nil
}

// VolumeUsage returns the size and reference count of every volume, by name, from the disk
// usage of the volumes (docker system df -v; Docker counts the sizes at each call, which takes
// long on a full host: a long call, as DiskUsage).
func (s *Socket) VolumeUsage(ctx context.Context) (map[string]VolumeUsage, error) {
	var out struct {
		Volumes []struct {
			Name      string `json:"Name"`
			UsageData *struct {
				Size     int64 `json:"Size"`
				RefCount int   `json:"RefCount"`
			} `json:"UsageData"`
		} `json:"Volumes"`
	}
	if err := s.longCall(ctx, "disk usage", http.MethodGet, "/system/df?type=volume", &out); err != nil {
		return nil, err
	}
	usage := make(map[string]VolumeUsage, len(out.Volumes))
	for _, v := range out.Volumes {
		u := VolumeUsage{SizeBytes: -1, RefCount: -1}
		if v.UsageData != nil {
			u = VolumeUsage{SizeBytes: v.UsageData.Size, RefCount: v.UsageData.RefCount}
		}
		usage[v.Name] = u
	}
	return usage, nil
}

// ContainerList lists the containers, stopped ones included, that carry every label of
// labels (key=value; an empty value matches any value of the key); no label lists every
// container. The container that only holds the network of a node is merged into the node
// (mergeNetnsHolders).
func (s *Socket) ContainerList(ctx context.Context, labels map[string]string) ([]Container, error) {
	path := "/containers/json?all=1"
	if len(labels) > 0 {
		filters, err := labelFilters(labels)
		if err != nil {
			return nil, err
		}
		path += "&filters=" + filters
	}
	var raw []struct {
		ID     string   `json:"Id"`
		Names  []string `json:"Names"`
		State  string   `json:"State"`
		Status string   `json:"Status"`
		Health *struct {
			Status string `json:"Status"`
		} `json:"Health"`
		ImageID         string            `json:"ImageID"`
		Labels          map[string]string `json:"Labels"`
		NetworkSettings struct {
			Networks map[string]struct {
				IPAddress string `json:"IPAddress"`
			} `json:"Networks"`
		} `json:"NetworkSettings"`
		Ports []struct {
			PrivatePort int    `json:"PrivatePort"`
			PublicPort  int    `json:"PublicPort"`
			Type        string `json:"Type"`
		} `json:"Ports"`
	}
	if err := s.labCall(ctx, "container list", http.MethodGet, path, nil, &raw); err != nil {
		return nil, err
	}
	out := make([]Container, 0, len(raw))
	for _, c := range raw {
		ctr := Container{ID: c.ID, State: c.State, ImageID: c.ImageID, Labels: c.Labels, Networks: map[string]string{}}
		if c.State == "running" {
			health := ""
			if c.Health != nil {
				health = c.Health.Status
			}
			ctr.Health = containerHealth(strings.TrimSpace(c.Status), health)
		}
		if len(c.Names) > 0 {
			ctr.Name = strings.TrimPrefix(c.Names[0], "/")
		}
		for name, n := range c.NetworkSettings.Networks {
			ctr.Networks[name] = n.IPAddress
		}
		for _, p := range c.Ports {
			// Exposed ports that are not published have no PublicPort.
			pub := PublishedPort{HostPort: p.PublicPort, Protocol: p.Type}
			if p.PublicPort > 0 && !slices.Contains(ctr.Ports, pub) {
				ctr.Ports = append(ctr.Ports, pub)
			}
			node := NodePort{Port: p.PrivatePort, Protocol: p.Type}
			if p.PublicPort > 0 && p.PrivatePort > 0 && !slices.Contains(ctr.NodePorts, node) {
				ctr.NodePorts = append(ctr.NodePorts, node)
			}
		}
		out = append(out, ctr)
	}
	return mergeNetnsHolders(out), nil
}

// Labels of a container containerlab adds to a node for itself.
const (
	labelInternalNode = "clab-internal-node"
	labelRootLongName = "clab-root-node-longname"
)

// mergeNetnsHolders gives each node the networks and the published ports of its network
// namespace holder, and leaves the holder out. Since 0.83.0 containerlab runs an SR Linux node
// as two containers: the node, without any network for Docker, and "<node>-netns", which holds
// its management address and its ports. A holder whose node is gone stays in the list: it is a
// leftover to see and to remove.
func mergeNetnsHolders(containers []Container) []Container {
	byName := make(map[string]int, len(containers))
	for i, c := range containers {
		byName[c.Name] = i
	}
	merged := map[int]bool{}
	for i, c := range containers {
		if c.Labels[labelInternalNode] != "true" {
			continue
		}
		node, ok := byName[c.Labels[labelRootLongName]]
		if !ok || node == i {
			continue
		}
		containers[node].Networks = c.Networks
		containers[node].Ports = c.Ports
		containers[node].NodePorts = c.NodePorts
		merged[i] = true
	}
	if len(merged) == 0 {
		return containers
	}
	out := make([]Container, 0, len(containers)-len(merged))
	for i, c := range containers {
		if !merged[i] {
			out = append(out, c)
		}
	}
	return out
}

// labCall sends one call with a JSON body (nil for none) and decodes the answer into out
// (nil to drop it). An answer that is not a success is a *StatusError.
func (s *Socket) labCall(ctx context.Context, what, method, path string, body, out any) error {
	var reader io.Reader
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			return err
		}
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(ctx, method, "http://docker"+path, reader)
	if err != nil {
		return err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := s.http.Do(req)
	if err != nil {
		return fmt.Errorf("Docker does not answer on %s: %w", s.Path, err)
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
	if err != nil {
		return fmt.Errorf("Docker %s: %w", what, err)
	}
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		var msg struct {
			Message string `json:"message"`
		}
		text := strings.TrimSpace(string(data))
		if json.Unmarshal(data, &msg) == nil && msg.Message != "" {
			text = msg.Message
		}
		return &StatusError{Call: what, Status: resp.StatusCode, Message: text}
	}
	if out == nil || len(data) == 0 {
		return nil
	}
	if err := json.Unmarshal(data, out); err != nil {
		return fmt.Errorf("Docker %s: unreadable answer: %w", what, err)
	}
	return nil
}
