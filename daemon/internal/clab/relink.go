package clab

// The links of a restarted node.
//
// When a container exits, Docker removes its network namespace: the veths of its links go with
// it, and so does the other end of each veth, in the peer. containerlab's RestartNodes
// (Node.Stop then Node.Start) skips the stop of a stopped container, starts it, and moves back
// only what Stop parked in clab-park-<container>: nothing, so the node boots without its data
// interfaces (a vrnetlab node waits for them forever). After the start, relink checks each link
// of the node and recreates the broken ones as containerlab deploy does (relink_linux.go), then
// checks that the node has every interface of its links. The checks run here, on linkOps, so
// that the tests run anywhere.

import (
	"context"
	"fmt"
	"slices"
	"strconv"
	"strings"
)

// linkEnd is one end of a link of the restarted node.
type linkEnd struct {
	// Node is the node of the end ("host" for a host end).
	Node string
	// Peer: the end is on another node of the lab than the restarted one.
	Peer bool
	// Label is the interface as the topology names it (its alias when it has one).
	Label string
	// Skip is why this end cannot be read, empty when it can: a peer that is not running (its
	// network namespace cannot be joined) or an end a restart does not recreate.
	Skip string
}

// linkSpec is one link of the restarted node.
type linkSpec struct {
	// Unsupported is why a restart does not recreate this link, empty for a veth link.
	Unsupported string
	Ends        []linkEnd
}

// name is "a:eth1 -- b:eth1".
func (l linkSpec) name() string {
	s := ""
	for i, e := range l.Ends {
		if i > 0 {
			s += " -- "
		}
		s += e.Node + ":" + e.Label
	}
	return s
}

// iface is what was found of the interface of a link end in the network namespace of its node.
type iface struct {
	present          bool
	veth             bool
	index, peerIndex int
}

// linkOps reads and recreates the links of the restarted node.
type linkOps interface {
	// Iface reads end e of link l.
	Iface(ctx context.Context, l, e int) (iface, error)
	// Recreate removes what is left of link l and deploys both its ends again.
	Recreate(ctx context.Context, l int) error
	// ExecAgain runs the exec commands of the topology of the node again (none: nil).
	ExecAgain(ctx context.Context) error
	// Rewire applies again, in the netns of the peer of end e of link l, the tc wiring a
	// vrnetlab node set at boot between that interface and the tap of its VM (rewireTap);
	// tap is empty when the peer has no such wiring.
	Rewire(ctx context.Context, l, e int) (tap string, err error)
}

// relink recreates the broken links of node among links, then fills r.Missing with the
// interfaces of node still missing. The error is for a read or a recreation that fails.
func relink(ctx context.Context, node string, links []linkSpec, ops linkOps, r *Restart) error {
	for i, link := range links {
		skip, broken, err := checkLink(ctx, link, i, ops)
		switch {
		case err != nil:
			return fmt.Errorf("check link %s: %w", link.name(), err)
		case skip != "":
			r.Skipped = append(r.Skipped, link.name()+": "+skip)
		case broken:
			if err := ops.Recreate(ctx, i); err != nil {
				return fmt.Errorf("recreate link %s: %w", link.name(), err)
			}
			r.Recreated = append(r.Recreated, link.name())
			for e, end := range link.Ends {
				if !end.Peer {
					continue
				}
				if !slices.Contains(r.Peers, end.Node) {
					r.Peers = append(r.Peers, end.Node)
				}
				switch tap, err := ops.Rewire(ctx, i, e); {
				case err != nil:
					r.Notes = append(r.Notes, fmt.Sprintf("tc wiring of %s:%s to its VM not applied again: %v (restart %s)",
						end.Node, end.Label, err, end.Node))
				case tap != "":
					r.Rewired = append(r.Rewired, fmt.Sprintf("%s: %s <-> %s", end.Node, end.Label, tap))
				}
			}
		}
	}
	if len(r.Recreated) > 0 {
		// Start ran the exec commands of the topology before the links were back (an address
		// on eth1 failed): they run again now that the node has its interfaces.
		if err := ops.ExecAgain(ctx); err != nil {
			r.Notes = append(r.Notes, fmt.Sprintf("exec commands of %s run again once its links were back: %v", node, err))
		}
	}
	for i, link := range links {
		for e, end := range link.Ends {
			if end.Node != node {
				continue
			}
			label := fmt.Sprintf("%s (%s)", end.Label, link.name())
			info, err := ops.Iface(ctx, i, e)
			switch {
			case err != nil:
				r.Missing = append(r.Missing, fmt.Sprintf("%s: %v", label, err))
			case !info.present:
				r.Missing = append(r.Missing, label)
			}
		}
	}
	return nil
}

// checkLink says whether link l is broken: an end missing, or two veth ends that are not each
// other's peer. skip is set, with the reason, for a link that is not checked.
func checkLink(ctx context.Context, link linkSpec, l int, ops linkOps) (skip string, broken bool, err error) {
	if link.Unsupported != "" {
		return link.Unsupported, false, nil
	}
	for _, end := range link.Ends {
		if end.Skip != "" {
			return end.Skip, false, nil
		}
	}
	infos := make([]iface, 0, len(link.Ends))
	for e := range link.Ends {
		info, err := ops.Iface(ctx, l, e)
		if err != nil {
			return "", false, err
		}
		if !info.present {
			return "", true, nil
		}
		infos = append(infos, info)
	}
	if len(infos) == 2 && infos[0].veth && infos[1].veth {
		paired := infos[0].peerIndex == infos[1].index && infos[1].peerIndex == infos[0].index
		return "", !paired, nil
	}
	return "", false, nil
}

// tcNetns is the tc of the network namespace of a vrnetlab peer (rewireTap).
type tcNetns interface {
	// Exists says whether the interface is there.
	Exists(name string) (bool, error)
	// HasIngress says whether the interface has an ingress filter.
	HasIngress(name string) (bool, error)
	// Redirect gives from a clsact qdisc and, in place of its ingress filters, one flower
	// filter matching every packet with action mirred egress redirect to to.
	Redirect(from, to string) error
}

// rewireTap applies again the wiring vrnetlab (tc connection mode, the default) sets at boot
// between ethN and tapN, the tap of the VM: "tc qdisc add dev ethN clsact" and "tc filter add
// dev ethN ingress flower action mirred egress redirect dev tapN", and the same from tapN to
// ethN. A recreated ethN has neither, and the filter of tapN still redirects to the ifindex of
// the old ethN (seen on r5-nx). Nothing is done when eth is not ethN or
// the netns has no tapN with an ingress filter (not vrnetlab, or another connection mode);
// tap is then empty.
func rewireTap(eth string, tc tcNetns) (tap string, err error) {
	n, ok := strings.CutPrefix(eth, "eth")
	if i, err := strconv.Atoi(n); !ok || err != nil || i < 1 || strconv.Itoa(i) != n {
		return "", nil
	}
	tap = "tap" + n
	if found, err := tc.Exists(tap); err != nil || !found {
		return "", err
	}
	if wired, err := tc.HasIngress(tap); err != nil || !wired {
		return "", err
	}
	if err := tc.Redirect(eth, tap); err != nil {
		return "", err
	}
	if err := tc.Redirect(tap, eth); err != nil {
		return "", err
	}
	return tap, nil
}
