// Package clab is the thin wrapper over the containerlab library: deploy,
// destroy and the node lifecycle of a lab and the configuration save, each on a fresh CLab loaded from the lab's topology
// file, plus the removal of the parking netns a paused lab leaves behind.
//
// The library builds on Linux only: Library (clab_linux.go) uses it, a stub returns
// ErrUnsupported on other platforms, and Fake lets the job tests run anywhere.
package clab

import (
	"context"
	"errors"
	"fmt"
	"path/filepath"
	"slices"
	"strings"
	"sync"
)

// ErrUnsupported is returned off Linux, where the containerlab library does not build.
var ErrUnsupported = errors.New("containerlab runs on Linux only: this daemon build cannot run lab jobs")

// ErrLoad wraps the error of Destroy when containerlab cannot load the topology file (a kind
// a newer containerlab no longer knows, a file cut short), before it touches anything.
var ErrLoad = errors.New("containerlab cannot load the topology")

// ParkPrefix starts the name of the netns where containerlab parks the veths of a stopped
// node: clab-park-<container name>.
const ParkPrefix = "clab-park-"

// Runner is what the lab jobs need from containerlab. topo is the absolute path of the lab's
// topology file; containerlab keeps its lab directory next to it.
type Runner interface {
	// Deploy deploys the lab from scratch (the caller destroys any earlier deployment first).
	Deploy(ctx context.Context, topo string) error
	// Destroy removes the lab with cleanup (lab directory, /etc/hosts, ssh config), skipping
	// the bind path check. Named volumes and the pre-created bridge stay.
	Destroy(ctx context.Context, topo string) error
	// DestroyKeep removes the containers of the lab of a topology file written by hand, like
	// `containerlab destroy -t <file>`: no cleanup (the topology file and the files next to it
	// are the user's), the management network and the named volumes stay.
	DestroyKeep(ctx context.Context, topo string) error
	// StopNodes and StartNodes run the node lifecycle of the lab; nodes
	// nil means every node.
	StopNodes(ctx context.Context, topo string, nodes []string) error
	StartNodes(ctx context.Context, topo string, nodes []string) error
	// RestartNode restarts one node and recreates the links of the node that are gone, as
	// those of a node whose container had exited. The error is for
	// containerlab failing; Restart.Missing lists what is still missing after it.
	RestartNode(ctx context.Context, topo string, node string) (Restart, error)
	// DestroyNodes removes the containers of nodes (and their network namespaces) from a
	// deployed lab, keeping the lab folder, the management network and the other nodes.
	DestroyNodes(ctx context.Context, topo string, nodes []string) error
	// PlanApply says what Apply would change in the deployed lab, changing nothing (the dry run
	// of a deploy over a deployed lab).
	PlanApply(ctx context.Context, topo string) (Plan, error)
	// Apply reconciles the deployed lab with its topology file: the nodes without a container
	// are created, with their post-deploy commands (containerlab 0.81 deploy over a deployed
	// lab).
	Apply(ctx context.Context, topo string) error
	// DeleteNetns removes a named netns and says whether it was there; one that does not
	// exist is not an error.
	DeleteNetns(name string) (bool, error)
	// SaveConfigs runs containerlab's save action of each node of nodes, one by one
	// (not CLab.Save, which hides the error of a node), and returns one entry per node in
	// that order. The error is for the whole call (topology that cannot be loaded). logins
	// replaces the credentials of the topology file for the nodes it names (a login changed in
	// NetStudio while the lab runs); nil keeps the file's.
	SaveConfigs(ctx context.Context, topo string, nodes []string, logins map[string]Login) ([]Saved, error)
}

// Login is the username and password containerlab signs in with to save a node's configuration
// (SSH or NETCONF, vrnetlab kinds and XRd).
type Login struct {
	Username string
	Password string
}

// Restart is what RestartNode did. Links are written "a:eth1 -- b:eth1".
type Restart struct {
	// Exited: the container was not running before the restart. Its network namespace, and
	// the veths of its links with it (both ends), were gone.
	Exited bool
	// Parked: the container was stopped by lab.stop_nodes (a node stopped from
	// NetStudio): its veths wait in its parking netns, Start moves them back and no
	// link is recreated. Not Exited.
	Parked bool
	// Recreated are the links recreated after the start, to the peers.
	Recreated []string
	// Skipped are the links of the node that were not checked or not recreated, each with its
	// reason (a peer that is not running, a link type a restart does not recreate).
	Skipped []string
	// Missing are the interfaces of the node that are still missing after the restart, as
	// "eth1 (a:eth1 -- b:eth1)": the restart did not give the node its links back.
	Missing []string
	// Peers are the nodes of the lab at the other end of a recreated link, in link order.
	Peers []string
	// Rewired are the vrnetlab peers whose tc wiring of a recreated end was applied again, as
	// "r5-nx: eth2 <-> tap2".
	Rewired []string
	// Notes are what else the job log should say (the exec commands of the topology that
	// failed when run again once the links were back, a tc wiring that failed).
	Notes []string
}

// Plan is what Apply would change in a deployed lab, by node name.
type Plan struct {
	// Added are the nodes of the topology that have no container.
	Added []string
	// Deleted are the containers of the lab that the topology no longer has.
	Deleted []string
	// Recreated are the nodes whose container differs from the topology (config drift) and
	// would be deleted and created again.
	Recreated []string
	// Started are the nodes whose container is stopped and would be started.
	Started []string
	// Restarted are the nodes that would be restarted.
	Restarted []string
}

// OnlyAdds says whether the plan changes nothing besides the Added nodes.
func (p Plan) OnlyAdds() bool {
	return len(p.Deleted)+len(p.Recreated)+len(p.Started)+len(p.Restarted) == 0
}

// Saved is what containerlab's save action did for one node.
type Saved struct {
	Node string
	// LabDir is the node's lab directory (clab-<lab>/<node>/ next to the topology file).
	LabDir string
	// Path is the saved file containerlab reports, empty when the kind reports none.
	Path string
	// Err is the error of this node's save.
	Err error
}

// Fake is a Runner for tests: it records the calls and returns Errs[<call>] when set.
type Fake struct {
	mu    sync.Mutex
	Calls []string
	Errs  map[string]error
	// Netns are the named netns that exist; DeleteNetns removes from it.
	Netns []string
	// Saves are the results of SaveConfigs per node; a node without an entry gets its lab
	// directory (clab-<lab>/<node> next to the topology file) and no reported file.
	Saves map[string]Saved
	// Logins are the logins of the last SaveConfigs call.
	Logins map[string]Login
	// Restarts are the results of RestartNode per node (none: a running node, links intact).
	Restarts map[string]Restart
	// Plans is what PlanApply returns (the zero Plan when unset).
	Plans Plan
	// OnCall runs at each call (after recording it), e.g. to change the fake Docker.
	OnCall func(call string)
}

func (f *Fake) record(call string, topo string, nodes []string) error {
	f.mu.Lock()
	entry := call + " " + topo
	if nodes != nil {
		entry += fmt.Sprintf(" %v", nodes)
	}
	f.Calls = append(f.Calls, entry)
	err := f.Errs[call]
	onCall := f.OnCall
	f.mu.Unlock()
	if onCall != nil {
		onCall(call)
	}
	return err
}

// Deploy records the call.
func (f *Fake) Deploy(_ context.Context, topo string) error { return f.record("deploy", topo, nil) }

// Destroy records the call.
func (f *Fake) Destroy(_ context.Context, topo string) error { return f.record("destroy", topo, nil) }

// DestroyKeep records the call.
func (f *Fake) DestroyKeep(_ context.Context, topo string) error {
	return f.record("destroy_keep", topo, nil)
}

// StopNodes records the call.
func (f *Fake) StopNodes(_ context.Context, topo string, nodes []string) error {
	return f.record("stop", topo, nodes)
}

// StartNodes records the call.
func (f *Fake) StartNodes(_ context.Context, topo string, nodes []string) error {
	return f.record("start", topo, nodes)
}

// RestartNode records the call and returns Restarts[node].
func (f *Fake) RestartNode(_ context.Context, topo string, node string) (Restart, error) {
	if err := f.record("restart", topo, []string{node}); err != nil {
		return Restart{}, err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.Restarts[node], nil
}

// DestroyNodes records the call.
func (f *Fake) DestroyNodes(_ context.Context, topo string, nodes []string) error {
	return f.record("destroy_nodes", topo, nodes)
}

// PlanApply records the call and returns Plans.
func (f *Fake) PlanApply(_ context.Context, topo string) (Plan, error) {
	if err := f.record("plan", topo, nil); err != nil {
		return Plan{}, err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.Plans, nil
}

// Apply records the call.
func (f *Fake) Apply(_ context.Context, topo string) error { return f.record("apply", topo, nil) }

// DeleteNetns removes name from Netns.
func (f *Fake) DeleteNetns(name string) (bool, error) {
	if err := f.record("netns-delete", name, nil); err != nil {
		return false, err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	found := slices.Contains(f.Netns, name)
	f.Netns = slices.DeleteFunc(f.Netns, func(n string) bool { return n == name })
	return found, nil
}

// SaveConfigs records the call and returns Saves.
func (f *Fake) SaveConfigs(_ context.Context, topo string, nodes []string, logins map[string]Login) ([]Saved, error) {
	if err := f.record("save", topo, nodes); err != nil {
		return nil, err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.Logins = logins
	lab := strings.TrimSuffix(filepath.Base(topo), ".clab.yml")
	out := make([]Saved, 0, len(nodes))
	for _, n := range nodes {
		s, ok := f.Saves[n]
		if !ok {
			s = Saved{LabDir: filepath.Join(filepath.Dir(topo), "clab-"+lab, n)}
		}
		s.Node = n
		out = append(out, s)
	}
	return out, nil
}

// CallList returns a copy of the recorded calls.
func (f *Fake) CallList() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.Calls)
}
