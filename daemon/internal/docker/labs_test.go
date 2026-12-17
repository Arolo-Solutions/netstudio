package docker

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"testing"
	"time"
)

// recorder answers each call with the canned answer of its method and path.
type recorder struct {
	t       *testing.T
	answers map[string]answer
	bodies  map[string]map[string]any
	queries map[string]string
}

type answer struct {
	status int
	body   string
}

func (r *recorder) ServeHTTP(w http.ResponseWriter, req *http.Request) {
	key := req.Method + " " + req.URL.EscapedPath()
	data, _ := io.ReadAll(req.Body)
	if len(data) > 0 {
		var body map[string]any
		if err := json.Unmarshal(data, &body); err != nil {
			r.t.Errorf("%s: body %s: %v", key, data, err)
		}
		r.bodies[key] = body
	}
	r.queries[key] = req.URL.RawQuery
	a, ok := r.answers[key]
	if !ok {
		r.t.Errorf("unexpected call %s", key)
		http.NotFound(w, req)
		return
	}
	w.WriteHeader(a.status)
	_, _ = w.Write([]byte(a.body))
}

func newRecorder(t *testing.T, answers map[string]answer) (*recorder, *Socket) {
	r := &recorder{t: t, answers: answers, bodies: map[string]map[string]any{}, queries: map[string]string{}}
	return r, NewSocket(serveUnix(t, r))
}

func TestNetworkCalls(t *testing.T) {
	rec, s := newRecorder(t, map[string]answer{
		"POST /networks/create":  {201, `{"Id": "abcdef0123456789", "Warning": ""}`},
		"GET /networks/lab-x":    {200, `{"Id": "abcdef0123456789", "Name": "lab-x", "Driver": "bridge", "Labels": {"netstudio.lab": "4"}}`},
		"GET /networks/lab-y":    {404, `{"message": "network lab-y not found"}`},
		"DELETE /networks/lab-x": {204, ``},
		"DELETE /networks/lab-z": {403, `{"message": "error while removing network: network lab-z has active endpoints"}`},
	})
	ctx := context.Background()
	id, err := s.NetworkCreate(ctx, NetworkSpec{
		Name: "lab-x", Subnet: "172.20.3.0/24", Gateway: "172.20.3.1",
		Options: map[string]string{"com.docker.network.driver.mtu": "1500"},
		Labels:  map[string]string{"netstudio.lab": "4"},
	})
	if err != nil || id != "abcdef0123456789" {
		t.Fatalf("create: %q %v", id, err)
	}
	body := rec.bodies["POST /networks/create"]
	ipam := body["IPAM"].(map[string]any)["Config"].([]any)[0].(map[string]any)
	if body["Name"] != "lab-x" || body["Driver"] != "bridge" || ipam["Subnet"] != "172.20.3.0/24" ||
		ipam["Gateway"] != "172.20.3.1" || body["Labels"].(map[string]any)["netstudio.lab"] != "4" {
		t.Errorf("create body %v", body)
	}

	n, err := s.NetworkInspect(ctx, "lab-x")
	if err != nil || n.ID != "abcdef0123456789" || n.Labels["netstudio.lab"] != "4" {
		t.Errorf("inspect: %+v %v", n, err)
	}
	if _, err := s.NetworkInspect(ctx, "lab-y"); !errors.Is(err, ErrNotFound) {
		t.Errorf("inspect missing: %v", err)
	}
	if err := s.NetworkRemove(ctx, "lab-x"); err != nil {
		t.Errorf("remove: %v", err)
	}
	err = s.NetworkRemove(ctx, "lab-z")
	if !errors.Is(err, ErrInUse) || errors.Is(err, ErrNotFound) {
		t.Errorf("remove in use: %v", err)
	}
	if want := "Docker network remove: 403 error while removing network: network lab-z has active endpoints"; err.Error() != want {
		t.Errorf("message %q", err)
	}
}

func TestVolumeCalls(t *testing.T) {
	rec, s := newRecorder(t, map[string]answer{
		"POST /volumes/create":          {201, `{"Name": "netstudio-4-9"}`},
		"GET /volumes/netstudio-4-9":    {200, `{"Name": "netstudio-4-9", "Labels": {"netstudio.volume": "9"}}`},
		"GET /volumes/netstudio-4-8":    {404, `{"message": "get netstudio-4-8: no such volume"}`},
		"DELETE /volumes/netstudio-4-9": {409, `{"message": "remove netstudio-4-9: volume is in use - [00d1]"}`},
		"DELETE /volumes/netstudio-4-8": {404, `{"message": "get netstudio-4-8: no such volume"}`},
		"DELETE /volumes/netstudio-4-7": {204, ``},
	})
	ctx := context.Background()
	if err := s.VolumeCreate(ctx, "netstudio-4-9", map[string]string{"netstudio.lab": "4"}); err != nil {
		t.Fatal(err)
	}
	if b := rec.bodies["POST /volumes/create"]; b["Driver"] != "local" || b["Name"] != "netstudio-4-9" {
		t.Errorf("create body %v", b)
	}
	if v, err := s.VolumeInspect(ctx, "netstudio-4-9"); err != nil || v.Labels["netstudio.volume"] != "9" {
		t.Errorf("inspect %+v %v", v, err)
	}
	if _, err := s.VolumeInspect(ctx, "netstudio-4-8"); !errors.Is(err, ErrNotFound) {
		t.Errorf("inspect missing %v", err)
	}
	if err := s.VolumeRemove(ctx, "netstudio-4-9"); !errors.Is(err, ErrConflict) {
		t.Errorf("remove in use %v", err)
	}
	if err := s.VolumeRemove(ctx, "netstudio-4-8"); !errors.Is(err, ErrNotFound) {
		t.Errorf("remove missing %v", err)
	}
	if err := s.VolumeRemove(ctx, "netstudio-4-7"); err != nil {
		t.Errorf("remove %v", err)
	}
	if q := rec.queries["DELETE /volumes/netstudio-4-7"]; q != "" {
		t.Errorf("remove with query %q: no force", q)
	}
}

func TestContainerList(t *testing.T) {
	rec, s := newRecorder(t, map[string]answer{
		"GET /containers/json": {200, `[
			{"Id": "e886cf1bcdad01", "Names": ["/clab-x-n1"], "State": "running", "ImageID": "sha256:5f1e",
			 "Labels": {"containerlab": "x", "clab-node-name": "n1"},
			 "NetworkSettings": {"Networks": {"lab-x": {"IPAddress": "172.20.3.11"}}}},
			{"Id": "92c91c6e4d6e02", "Names": ["/clab-x-n3"], "State": "exited",
			 "Labels": {"containerlab": "x", "clab-node-name": "n3"},
			 "NetworkSettings": {"Networks": {"none": {"IPAddress": ""}}}}
		]`},
	})
	got, err := s.ContainerList(context.Background(), map[string]string{"containerlab": "x"})
	if err != nil || len(got) != 2 {
		t.Fatalf("list %+v %v", got, err)
	}
	if got[0].Name != "clab-x-n1" || got[0].State != "running" || got[0].Networks["lab-x"] != "172.20.3.11" ||
		got[0].Labels["clab-node-name"] != "n1" || got[0].ImageID != "sha256:5f1e" || got[1].State != "exited" {
		t.Errorf("list %+v", got)
	}
	if q := rec.queries["GET /containers/json"]; q != `all=1&filters=%7B%22label%22%3A%5B%22containerlab%3Dx%22%5D%7D` {
		t.Errorf("query %q", q)
	}
}

// An SR Linux node of containerlab 0.83.0 and later: its address and its ports are on the
// container that holds its network.
func TestContainerListNetnsHolder(t *testing.T) {
	const holder = `{"Id": "h", "Names": ["/clab-x-srl1-netns"], "State": "running",
		 "Labels": {"containerlab": "x", "clab-node-name": "srl1-netns", "clab-internal-node": "true",
		  "clab-root-node-name": "srl1", "clab-root-node-longname": "clab-x-srl1"},
		 "NetworkSettings": {"Networks": {"lab-x": {"IPAddress": "172.20.3.13"}}},
		 "Ports": [{"IP": "0.0.0.0", "PrivatePort": 22, "PublicPort": 20022, "Type": "tcp"}]}`
	const node = `{"Id": "n", "Names": ["/clab-x-srl1"], "State": "running",
		 "Labels": {"containerlab": "x", "clab-node-name": "srl1"}, "NetworkSettings": {"Networks": {}}}`
	ctx := context.Background()

	_, s := newRecorder(t, map[string]answer{"GET /containers/json": {200, "[" + holder + "," + node + "]"}})
	got, err := s.ContainerList(ctx, map[string]string{"containerlab": "x"})
	if err != nil || len(got) != 1 {
		t.Fatalf("list %+v %v, want the node only", got, err)
	}
	if got[0].ID != "n" || got[0].Networks["lab-x"] != "172.20.3.13" ||
		len(got[0].Ports) != 1 || got[0].Ports[0] != (PublishedPort{20022, "tcp"}) ||
		len(got[0].NodePorts) != 1 || got[0].NodePorts[0] != (NodePort{22, "tcp"}) {
		t.Errorf("node %+v", got[0])
	}
	if address, err := s.ContainerAddress(ctx, "clab-x-srl1"); err != nil || address != "172.20.3.13" {
		t.Errorf("address %q %v", address, err)
	}

	_, s = newRecorder(t, map[string]answer{"GET /containers/json": {200, "[" + holder + "]"}})
	if got, err := s.ContainerList(ctx, nil); err != nil || len(got) != 1 || got[0].ID != "h" {
		t.Errorf("list %+v %v, want the holder left without its node", got, err)
	}
}

func TestContainerListHealth(t *testing.T) {
	_, s := newRecorder(t, map[string]answer{
		"GET /containers/json": {200, `[
			{"Id": "a", "Names": ["/a"], "State": "running", "Status": "Up 2 minutes (health: starting)", "Labels": {}},
			{"Id": "b", "Names": ["/b"], "State": "running", "Status": "Up 9 minutes (unhealthy)", "Labels": {}},
			{"Id": "c", "Names": ["/c"], "State": "running", "Status": "Up 12 minutes (healthy)", "Labels": {}},
			{"Id": "d", "Names": ["/d"], "State": "running", "Status": "Up 12 minutes", "Labels": {}},
			{"Id": "e", "Names": ["/e"], "State": "running", "Status": "Up 1 second", "Health": {"Status": "starting", "FailingStreak": 0}, "Labels": {}},
			{"Id": "f", "Names": ["/f"], "State": "exited", "Status": "Exited (0) 2 minutes ago (unhealthy)", "Labels": {}}
		]`},
	})
	got, err := s.ContainerList(context.Background(), nil)
	if err != nil || len(got) != 6 {
		t.Fatalf("list %+v %v", got, err)
	}
	want := []string{"starting", "unhealthy", "healthy", "", "starting", ""}
	for i, c := range got {
		if c.Health != want[i] {
			t.Errorf("%s: health %q, want %q", c.ID, c.Health, want[i])
		}
	}
}

func TestContainerListPublishedPorts(t *testing.T) {
	rec, s := newRecorder(t, map[string]answer{
		"GET /containers/json": {200, `[
			{"Id": "e886cf1bcdad01", "Names": ["/clab-x-n1"], "State": "running", "Labels": {},
			 "Ports": [
				{"IP": "0.0.0.0", "PrivatePort": 22, "PublicPort": 20022, "Type": "tcp"},
				{"IP": "::", "PrivatePort": 22, "PublicPort": 20022, "Type": "tcp"},
				{"IP": "0.0.0.0", "PrivatePort": 161, "PublicPort": 20161, "Type": "udp"},
				{"PrivatePort": 80, "Type": "tcp"}
			 ]}
		]`},
	})
	got, err := s.ContainerList(context.Background(), nil)
	if err != nil || len(got) != 1 {
		t.Fatalf("list %+v %v", got, err)
	}
	want := []PublishedPort{{20022, "tcp"}, {20161, "udp"}}
	if len(got[0].Ports) != 2 || got[0].Ports[0] != want[0] || got[0].Ports[1] != want[1] {
		t.Errorf("ports %+v, want %+v", got[0].Ports, want)
	}
	if q := rec.queries["GET /containers/json"]; q != "all=1" {
		t.Errorf("query %q: every container without a filter", q)
	}
	// The node side of the published ports: what the management services check probes.
	nodes := []NodePort{{22, "tcp"}, {161, "udp"}}
	if len(got[0].NodePorts) != 2 || got[0].NodePorts[0] != nodes[0] || got[0].NodePorts[1] != nodes[1] {
		t.Errorf("node ports %+v, want %+v", got[0].NodePorts, nodes)
	}
}

func TestInventoryCalls(t *testing.T) {
	rec, s := newRecorder(t, map[string]answer{
		"GET /volumes": {200, `{"Volumes": [{"Name": "netstudio-4-9", "Labels": {"netstudio.lab": "4", "netstudio.volume": "9"}}], "Warnings": null}`},
		"GET /system/df": {200, `{"Volumes": [
			{"Name": "netstudio-4-9", "UsageData": {"Size": 1048576, "RefCount": 1}},
			{"Name": "other", "UsageData": null}
		]}`},
		"GET /networks/clab":   {200, `{"Id": "77", "Name": "clab", "IPAM": {"Config": [{"Subnet": "3fff:172:20:20::/64"}, {"Subnet": "172.20.20.0/24", "Gateway": "172.20.20.1"}]}}`},
		"GET /containers/json": {200, `[]`},
	})
	ctx := context.Background()
	volumes, err := s.VolumeList(ctx, map[string]string{"netstudio.lab": ""})
	if err != nil || len(volumes) != 1 || volumes[0].Labels["netstudio.volume"] != "9" {
		t.Fatalf("volume list %+v %v", volumes, err)
	}
	if q := rec.queries["GET /volumes"]; q != `filters=%7B%22label%22%3A%5B%22netstudio.lab%22%5D%7D` {
		t.Errorf("volume list query %q", q)
	}
	usage, err := s.VolumeUsage(ctx)
	if err != nil || usage["netstudio-4-9"] != (VolumeUsage{SizeBytes: 1048576, RefCount: 1}) ||
		usage["other"] != (VolumeUsage{SizeBytes: -1, RefCount: -1}) {
		t.Errorf("usage %+v %v", usage, err)
	}
	if q := rec.queries["GET /system/df"]; q != "type=volume" {
		t.Errorf("df query %q", q)
	}
	n, err := s.NetworkInspect(ctx, "clab")
	if err != nil || n.Subnet() != "172.20.20.0/24" {
		t.Errorf("subnet %q %v", n.Subnet(), err)
	}
	if _, err := s.ContainerList(ctx, map[string]string{"containerlab": ""}); err != nil {
		t.Fatal(err)
	}
	if q := rec.queries["GET /containers/json"]; q != `all=1&filters=%7B%22label%22%3A%5B%22containerlab%22%5D%7D` {
		t.Errorf("container list query %q", q)
	}
}

func TestNetworkListAndEndpoints(t *testing.T) {
	_, s := newRecorder(t, map[string]answer{
		"GET /networks": {200, `[{"Id": "9e0a2a7bb79a0123", "Name": "clab-devmgmt", "Driver": "bridge",
			"IPAM": {"Config": [{"Subnet": "172.31.0.0/24", "Gateway": "172.31.0.250"}]}},
			{"Id": "77", "Name": "host", "Driver": "host", "IPAM": {"Config": []}}]`},
		"GET /networks/clab-devmgmt": {200, `{"Id": "9e0a2a7bb79a0123", "Name": "clab-devmgmt", "Driver": "bridge",
			"Options": {"com.docker.network.bridge.enable_ip_masquerade": "false"},
			"IPAM": {"Config": [{"Subnet": "fd00::/64"}, {"Subnet": "172.31.0.0/24", "IPRange": "172.31.0.128/26", "Gateway": "172.31.0.250"}]},
			"Containers": {"c1": {"Name": "clab-multivendor-r1-srl", "IPv4Address": "172.31.0.20/24"}}}`},
	})
	ctx := context.Background()
	list, err := s.NetworkList(ctx)
	if err != nil || len(list) != 2 || list[0].Bridge() != "br-9e0a2a7bb79a" || list[1].Bridge() != "" {
		t.Fatalf("list %+v %v", list, err)
	}
	n, err := s.NetworkInspect(ctx, "clab-devmgmt")
	if err != nil || n.Subnet() != "172.31.0.0/24" || n.Gateway() != "172.31.0.250" ||
		n.IPRange() != "172.31.0.128/26" {
		t.Fatalf("inspect %+v %v", n, err)
	}
	if e := n.Containers["c1"]; e.Name != "clab-multivendor-r1-srl" || e.IPv4() != "172.31.0.20" {
		t.Errorf("endpoint %+v", e)
	}
	named := Network{ID: "abc", Driver: "bridge", Options: map[string]string{"com.docker.network.bridge.name": "br-mgmt"}}
	if named.Bridge() != "br-mgmt" {
		t.Errorf("bridge name option: %q", named.Bridge())
	}
}

// TestVolumeUsageIsALongCall: Docker counts the size of every volume at each /system/df call,
// which takes longer than the 30 s of the short calls on a full host. The call gets the bound
// of the disk usage calls instead.
func TestVolumeUsageIsALongCall(t *testing.T) {
	s := NewSocket(serveUnix(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		time.Sleep(300 * time.Millisecond)
		_, _ = w.Write([]byte(`{"Volumes": [{"Name": "netstudio-4-9", "UsageData": {"Size": 7, "RefCount": 0}}]}`))
	})))
	s.http.Timeout = 50 * time.Millisecond // the short calls time out long before the answer
	usage, err := s.VolumeUsage(context.Background())
	if err != nil || usage["netstudio-4-9"].SizeBytes != 7 {
		t.Fatalf("usage %+v %v", usage, err)
	}
}
