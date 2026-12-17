//go:build linux

package clab

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"github.com/containernetworking/plugins/pkg/ns"
	clabcore "github.com/srl-labs/containerlab/core"
	clabexec "github.com/srl-labs/containerlab/exec"
	clablinks "github.com/srl-labs/containerlab/links"
	clabnodes "github.com/srl-labs/containerlab/nodes"
	clabruntime "github.com/srl-labs/containerlab/runtime"
	"github.com/vishvananda/netlink"
)

// restartNode restarts node name of lab as CLab.RestartNodes does (Node.Stop when its
// container runs, then Node.Start), then recreates its broken links (relink.go).
func restartNode(ctx context.Context, lab *clabcore.CLab, name string) (Restart, error) {
	var r Restart
	if err := lab.ResolveLinks(); err != nil {
		return r, err
	}
	node, ok := lab.Nodes[name]
	if !ok {
		return r, fmt.Errorf("the topology has no node %q", name)
	}
	switch status := node.GetContainerStatus(ctx); {
	case status == clabruntime.NotFound:
		return r, fmt.Errorf("node %s has no container: redeploy the lab", name)
	case clabruntime.ContainerHasJoinableNetns(status):
		// Running: Stop parks the veths, Start moves them back.
		if err := node.Stop(ctx); err != nil {
			return r, err
		}
	case parked(node.Config().LongName):
		// Stopped by lab.stop_nodes: Start moves the parked veths back.
		r.Parked = true
	default:
		r.Exited = true
	}
	if err := node.Start(ctx); err != nil {
		return r, err
	}
	ops := &libLinks{lab: lab, node: node, links: nodeLinks(lab, name)}
	return r, relink(ctx, name, ops.specs(ctx), ops, &r)
}

// nodeLinks returns the links of lab with an end on node name, in the order of the topology.
func nodeLinks(lab *clabcore.CLab, name string) []clablinks.Link {
	idx := make([]int, 0, len(lab.Links))
	for i := range lab.Links {
		idx = append(idx, i)
	}
	slices.Sort(idx)
	var out []clablinks.Link
	for _, i := range idx {
		link := lab.Links[i]
		for _, ep := range clablinks.RuntimeEndpoints(link) {
			if ep.GetNode().GetShortName() == name {
				out = append(out, link)
				break
			}
		}
	}
	return out
}

// libLinks is linkOps on the links of a node of a CLab, with netlink.
type libLinks struct {
	lab   *clabcore.CLab
	node  clabnodes.Node
	links []clablinks.Link
}

// specs describes the links: a veth between nodes of the lab or the host is recreated; any
// other type, or an end on the management network, is not. A peer whose network namespace
// cannot be joined (not running) is not read.
func (o *libLinks) specs(ctx context.Context) []linkSpec {
	self := o.node.GetShortName()
	specs := make([]linkSpec, 0, len(o.links))
	for _, link := range o.links {
		var spec linkSpec
		if _, ok := link.(*clablinks.LinkVEth); !ok {
			spec.Unsupported = fmt.Sprintf("a %s link is not recreated by a restart (redeploy the lab)", link.GetType())
		}
		for _, ep := range clablinks.RuntimeEndpoints(link) {
			end := linkEnd{Node: ep.GetNode().GetShortName(), Label: ep.GetIfaceDisplayName()}
			n, inLab := o.lab.Nodes[end.Node]
			end.Peer = inLab && end.Node != self
			switch {
			case !inLab && ep.GetNode().GetLinkEndpointType() != clablinks.LinkEndpointTypeHost:
				end.Skip = fmt.Sprintf("an end on %s is not recreated by a restart (redeploy the lab)", end.Node)
			case !inLab || end.Node == self || n.Config().IsRootNamespaceBased:
			default:
				if status := n.GetContainerStatus(ctx); !clabruntime.ContainerHasJoinableNetns(status) {
					end.Skip = fmt.Sprintf("peer %s is %s: start it, then restart this node again",
						end.Node, strings.ToLower(string(status)))
				}
			}
			spec.Ends = append(spec.Ends, end)
		}
		specs = append(specs, spec)
	}
	return specs
}

// Iface looks for the interface of the end in the network namespace of its node.
func (o *libLinks) Iface(ctx context.Context, l, e int) (iface, error) {
	ep := clablinks.RuntimeEndpoints(o.links[l])[e]
	var info iface
	err := ep.GetNode().ExecFunction(ctx, func(ns.NetNS) error {
		link, err := netlink.LinkByName(ep.GetIfaceName())
		var notFound netlink.LinkNotFoundError
		if errors.As(err, &notFound) {
			return nil
		}
		if err != nil {
			return err
		}
		info.present, info.index = true, link.Attrs().Index
		if link.Type() == "veth" {
			peer, err := netlink.VethPeerIndex(&netlink.Veth{LinkAttrs: *link.Attrs()})
			if err != nil {
				return err
			}
			info.veth, info.peerIndex = true, peer
		}
		return nil
	})
	return info, err
}

// Recreate removes the ends containerlab created that are left, then deploys the link as
// CLab.deployLinks does: Endpoint.Deploy of each end (the first creates the veth in its node,
// the second moves the other end to the peer), Link.PostDeploy, Node.PostDeployEndpoints.
func (o *libLinks) Recreate(ctx context.Context, l int) error {
	link := o.links[l]
	eps := clablinks.RuntimeEndpoints(link)
	for _, ep := range eps {
		if err := clablinks.RemoveOwnedInterface(ctx, ep.GetNode(), ep.GetIfaceName()); err != nil {
			return fmt.Errorf("remove what is left of %s:%s: %w", ep.GetNode().GetShortName(), ep.GetIfaceName(), err)
		}
	}
	for _, ep := range eps {
		if err := ep.Deploy(ctx); err != nil {
			return err
		}
	}
	if err := link.PostDeploy(ctx); err != nil {
		return err
	}
	for _, ep := range eps {
		if n, ok := o.lab.Nodes[ep.GetNode().GetShortName()]; ok {
			if err := n.PostDeployEndpoints(ctx); err != nil {
				return err
			}
		}
	}
	return nil
}

// ExecAgain runs the exec commands of the node from the topology, as Node.Start does.
func (o *libLinks) ExecAgain(ctx context.Context) error {
	if len(o.node.Config().Exec) == 0 {
		return nil
	}
	ec := clabexec.NewExecCollection()
	err := o.node.RunExecFromConfig(ctx, ec)
	ec.Log(ctx)
	return err
}

// Rewire runs rewireTap in the netns of the node of end e of link l (a container peer).
func (o *libLinks) Rewire(ctx context.Context, l, e int) (string, error) {
	ep := clablinks.RuntimeEndpoints(o.links[l])[e]
	if n, ok := o.lab.Nodes[ep.GetNode().GetShortName()]; !ok || n.Config().IsRootNamespaceBased {
		return "", nil
	}
	var tap string
	err := ep.GetNode().ExecFunction(ctx, func(ns.NetNS) error {
		var err error
		tap, err = rewireTap(ep.GetIfaceName(), netlinkTC{})
		return err
	})
	return tap, err
}

// ethPAll is ETH_P_ALL, the protocol of a tc filter that matches every packet ("tc filter add
// ... flower" without protocol).
const ethPAll = 0x0003

// netlinkTC is tcNetns on the netns of the calling thread (inside ExecFunction).
type netlinkTC struct{}

func (netlinkTC) Exists(name string) (bool, error) {
	_, err := netlink.LinkByName(name)
	var notFound netlink.LinkNotFoundError
	if errors.As(err, &notFound) {
		return false, nil
	}
	return err == nil, err
}

func (netlinkTC) HasIngress(name string) (bool, error) {
	link, err := netlink.LinkByName(name)
	if err != nil {
		return false, err
	}
	filters, err := netlink.FilterList(link, netlink.HANDLE_MIN_INGRESS)
	return len(filters) > 0, err
}

func (netlinkTC) Redirect(from, to string) error {
	src, err := netlink.LinkByName(from)
	if err != nil {
		return err
	}
	dst, err := netlink.LinkByName(to)
	if err != nil {
		return err
	}
	idx := src.Attrs().Index
	qdisc := &netlink.Clsact{QdiscAttrs: netlink.QdiscAttrs{
		LinkIndex: idx, Handle: netlink.MakeHandle(0xffff, 0), Parent: netlink.HANDLE_CLSACT,
	}}
	if err := netlink.QdiscReplace(qdisc); err != nil {
		return fmt.Errorf("clsact qdisc on %s: %w", from, err)
	}
	old, err := netlink.FilterList(src, netlink.HANDLE_MIN_INGRESS)
	if err != nil {
		return err
	}
	for _, f := range old {
		if err := netlink.FilterDel(f); err != nil {
			return fmt.Errorf("remove the ingress filter of %s: %w", from, err)
		}
	}
	filter := &netlink.Flower{
		FilterAttrs: netlink.FilterAttrs{LinkIndex: idx, Parent: netlink.HANDLE_MIN_INGRESS, Protocol: ethPAll},
		Actions:     []netlink.Action{netlink.NewMirredAction(dst.Attrs().Index)},
	}
	if err := netlink.FilterAdd(filter); err != nil {
		return fmt.Errorf("redirect %s to %s: %w", from, to, err)
	}
	return nil
}

// parked reports whether the parking netns of container exists (StopNodes made it).
func parked(container string) bool {
	_, err := os.Stat(filepath.Join(netnsDir, ParkPrefix+container))
	return err == nil
}
