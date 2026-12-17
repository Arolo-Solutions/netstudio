package clab

import (
	"context"
	"errors"
	"slices"
	"testing"
)

// fakeLinks is linkOps on interfaces kept in a map: Recreate makes both ends present and
// paired, unless keepMissing (a recreation that does not give the interface back).
type fakeLinks struct {
	ifaces      map[[2]int]iface
	recreated   []int
	execs       int
	recreateErr error
	execErr     error
	keepMissing bool
	// taps are what Rewire finds per end, rewireErr its error.
	taps      map[[2]int]string
	rewireErr error
	rewired   [][2]int
}

func (f *fakeLinks) Rewire(_ context.Context, l, e int) (string, error) {
	f.rewired = append(f.rewired, [2]int{l, e})
	return f.taps[[2]int{l, e}], f.rewireErr
}

func (f *fakeLinks) Iface(_ context.Context, l, e int) (iface, error) {
	return f.ifaces[[2]int{l, e}], nil
}

func (f *fakeLinks) Recreate(_ context.Context, l int) error {
	if f.recreateErr != nil {
		return f.recreateErr
	}
	f.recreated = append(f.recreated, l)
	if !f.keepMissing {
		f.ifaces[[2]int{l, 0}] = iface{present: true, veth: true, index: 10 + l, peerIndex: 20 + l}
		f.ifaces[[2]int{l, 1}] = iface{present: true, veth: true, index: 20 + l, peerIndex: 10 + l}
	}
	return nil
}

func (f *fakeLinks) ExecAgain(context.Context) error {
	f.execs++
	return f.execErr
}

func pair(index, peer int) iface {
	return iface{present: true, veth: true, index: index, peerIndex: peer}
}

// r5Links are the three links of r5-nx in the multivendor lab of the dev lab host.
func r5Links() []linkSpec {
	return []linkSpec{
		{Ends: []linkEnd{{Node: "r5-nx", Label: "eth1"}, {Node: "r1", Label: "e1-5", Peer: true}}},
		{Ends: []linkEnd{{Node: "r5-nx", Label: "eth2"}, {Node: "r2", Label: "Ethernet5", Peer: true}}},
		{Ends: []linkEnd{{Node: "r3", Label: "eth5", Peer: true}, {Node: "r5-nx", Label: "eth3"}}},
	}
}

// TestRelinkExitedNode: the node had exited, every veth of its links is gone on both sides:
// each link is recreated, the exec commands run again, nothing is missing at the end.
func TestRelinkExitedNode(t *testing.T) {
	ops := &fakeLinks{ifaces: map[[2]int]iface{}}
	var r Restart
	if err := relink(context.Background(), "r5-nx", r5Links(), ops, &r); err != nil {
		t.Fatal(err)
	}
	want := []string{"r5-nx:eth1 -- r1:e1-5", "r5-nx:eth2 -- r2:Ethernet5", "r3:eth5 -- r5-nx:eth3"}
	if !slices.Equal(r.Recreated, want) || !slices.Equal(ops.recreated, []int{0, 1, 2}) {
		t.Errorf("recreated %v (%v), want %v", r.Recreated, ops.recreated, want)
	}
	if len(r.Missing) != 0 || len(r.Skipped) != 0 || ops.execs != 1 {
		t.Errorf("missing %v, skipped %v, execs %d", r.Missing, r.Skipped, ops.execs)
	}
}

// TestRelinkIntact: a running node whose links came back from the parking netns: nothing is
// recreated and the exec commands are not run again (Start ran them).
func TestRelinkIntact(t *testing.T) {
	ops := &fakeLinks{ifaces: map[[2]int]iface{
		{0, 0}: pair(5, 6), {0, 1}: pair(6, 5),
		{1, 0}: pair(7, 8), {1, 1}: pair(8, 7),
		{2, 0}: pair(9, 3), {2, 1}: pair(3, 9),
	}}
	var r Restart
	if err := relink(context.Background(), "r5-nx", r5Links(), ops, &r); err != nil {
		t.Fatal(err)
	}
	if len(r.Recreated) != 0 || len(r.Missing) != 0 || ops.execs != 0 {
		t.Errorf("%+v, execs %d", r, ops.execs)
	}
}

// TestRelinkUnpaired: both interfaces are there but are not each other's peer (a stale end):
// the link is recreated.
func TestRelinkUnpaired(t *testing.T) {
	links := r5Links()[:1]
	ops := &fakeLinks{ifaces: map[[2]int]iface{{0, 0}: pair(5, 6), {0, 1}: pair(7, 99)}}
	var r Restart
	if err := relink(context.Background(), "r5-nx", links, ops, &r); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(r.Recreated, []string{"r5-nx:eth1 -- r1:e1-5"}) {
		t.Errorf("recreated %v", r.Recreated)
	}
}

// TestRelinkSkipped: a peer that is not running and a link type a restart does not recreate
// are skipped with their reason; an interface of the node still missing is reported.
func TestRelinkSkipped(t *testing.T) {
	links := r5Links()[:2]
	links[0].Ends[1].Skip = "peer r1 is stopped: start it, then restart this node again"
	links[1].Unsupported = "a macvlan link is not recreated by a restart (redeploy the lab)"
	ops := &fakeLinks{ifaces: map[[2]int]iface{{1, 0}: {present: true}}}
	var r Restart
	if err := relink(context.Background(), "r5-nx", links, ops, &r); err != nil {
		t.Fatal(err)
	}
	wantSkipped := []string{
		"r5-nx:eth1 -- r1:e1-5: peer r1 is stopped: start it, then restart this node again",
		"r5-nx:eth2 -- r2:Ethernet5: a macvlan link is not recreated by a restart (redeploy the lab)",
	}
	if !slices.Equal(r.Skipped, wantSkipped) || len(r.Recreated) != 0 {
		t.Errorf("skipped %v, recreated %v", r.Skipped, r.Recreated)
	}
	if !slices.Equal(r.Missing, []string{"eth1 (r5-nx:eth1 -- r1:e1-5)"}) {
		t.Errorf("missing %v", r.Missing)
	}
}

// TestRelinkStillMissing: a recreation that does not give the interface back leaves it in
// Missing (the job then fails); a failed exec is a note, not an error.
func TestRelinkStillMissing(t *testing.T) {
	ops := &fakeLinks{ifaces: map[[2]int]iface{}, keepMissing: true, execErr: errors.New("ip: exit 1")}
	var r Restart
	if err := relink(context.Background(), "r5-nx", r5Links()[:1], ops, &r); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(r.Missing, []string{"eth1 (r5-nx:eth1 -- r1:e1-5)"}) {
		t.Errorf("missing %v", r.Missing)
	}
	if !slices.Equal(r.Notes, []string{"exec commands of r5-nx run again once its links were back: ip: exit 1"}) {
		t.Errorf("notes %v", r.Notes)
	}
}

// TestRelinkRecreateError: a recreation that fails is the error of the restart.
func TestRelinkRecreateError(t *testing.T) {
	ops := &fakeLinks{ifaces: map[[2]int]iface{}, recreateErr: errors.New("file exists")}
	var r Restart
	err := relink(context.Background(), "r5-nx", r5Links(), ops, &r)
	if err == nil || err.Error() != "recreate link r5-nx:eth1 -- r1:e1-5: file exists" {
		t.Errorf("error %v", err)
	}
}

// TestRelinkPeers: the peers of the recreated links are listed once, the tc wiring of a
// vrnetlab peer is applied again and a failed one is a note; the restarted node's own ends and
// host ends are not rewired.
func TestRelinkPeers(t *testing.T) {
	links := []linkSpec{
		{Ends: []linkEnd{{Node: "r1-srl", Label: "e1-1"}, {Node: "r2-ceos", Label: "eth1", Peer: true}}},
		{Ends: []linkEnd{{Node: "r1-srl", Label: "e1-2"}, {Node: "r5-nx", Label: "eth2", Peer: true}}},
		{Ends: []linkEnd{{Node: "r1-srl", Label: "e1-3"}, {Node: "r2-ceos", Label: "eth2", Peer: true}}},
		{Ends: []linkEnd{{Node: "r1-srl", Label: "e1-4"}, {Node: "host", Label: "r1-out"}}},
	}
	ops := &fakeLinks{ifaces: map[[2]int]iface{}, taps: map[[2]int]string{{1, 1}: "tap2"}}
	var r Restart
	if err := relink(context.Background(), "r1-srl", links, ops, &r); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(r.Peers, []string{"r2-ceos", "r5-nx"}) {
		t.Errorf("peers %v", r.Peers)
	}
	if !slices.Equal(r.Rewired, []string{"r5-nx: eth2 <-> tap2"}) {
		t.Errorf("rewired %v", r.Rewired)
	}
	if !slices.Equal(ops.rewired, [][2]int{{0, 1}, {1, 1}, {2, 1}}) {
		t.Errorf("rewire calls %v", ops.rewired)
	}

	ops = &fakeLinks{ifaces: map[[2]int]iface{}, rewireErr: errors.New("operation not permitted")}
	r = Restart{}
	if err := relink(context.Background(), "r1-srl", links[1:2], ops, &r); err != nil {
		t.Fatal(err)
	}
	want := "tc wiring of r5-nx:eth2 to its VM not applied again: operation not permitted (restart r5-nx)"
	if !slices.Equal(r.Notes, []string{want}) || len(r.Rewired) != 0 {
		t.Errorf("notes %v, rewired %v", r.Notes, r.Rewired)
	}
}

// fakeTC is tcNetns on a set of interfaces and the ingress redirects between them.
type fakeTC struct {
	ifaces    []string
	redirects map[string]string
}

func (f *fakeTC) Exists(name string) (bool, error) { return slices.Contains(f.ifaces, name), nil }

func (f *fakeTC) HasIngress(name string) (bool, error) {
	_, ok := f.redirects[name]
	return ok, nil
}

func (f *fakeTC) Redirect(from, to string) error {
	f.redirects[from] = to
	return nil
}

// TestRewireTap: ethN of a vrnetlab node is wired to tapN both ways again, the stale tapN
// filter replaced; nothing is done without a wired tapN or for another interface name.
func TestRewireTap(t *testing.T) {
	// r5-nx after the recreate: eth2 is new, tap2 still redirects to the old eth2 (ifindex gone).
	tc := &fakeTC{ifaces: []string{"eth1", "eth2", "tap1", "tap2"}, redirects: map[string]string{
		"eth1": "tap1", "tap1": "eth1", "tap2": "*",
	}}
	tap, err := rewireTap("eth2", tc)
	if err != nil || tap != "tap2" || tc.redirects["eth2"] != "tap2" || tc.redirects["tap2"] != "eth2" {
		t.Errorf("eth2: %q %v %v", tap, err, tc.redirects)
	}
	for _, eth := range []string{"eth3", "e1-1", "eth", "eth02", "Ethernet1/1"} {
		if tap, err := rewireTap(eth, tc); tap != "" || err != nil {
			t.Errorf("%s: %q %v", eth, tap, err)
		}
	}
	// A tap without filter (another vrnetlab connection mode): left as it is.
	tc = &fakeTC{ifaces: []string{"eth1", "tap1"}, redirects: map[string]string{}}
	if tap, err := rewireTap("eth1", tc); tap != "" || err != nil || len(tc.redirects) != 0 {
		t.Errorf("tap without filter: %q %v %v", tap, err, tc.redirects)
	}
}
