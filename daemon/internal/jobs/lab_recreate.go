package jobs

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/clab"
)

// LabRecreateNodes is the job type that puts some nodes of a deployed lab back to their start
// state (provisioning, back to the start state of a stack instance): their containers are
// recreated and their volumes emptied, the other nodes of the lab are not touched.
const LabRecreateNodes = "lab.recreate_nodes"

// recreatePayload is the payload of lab.recreate_nodes. Volumes are the volumes of the nodes
// to empty (created again empty, with their labels, as lab.deploy does).
type recreatePayload struct {
	Name    string         `json:"name"`
	LabID   int64          `json:"lab_id"`
	Nodes   []string       `json:"nodes"`
	Volumes []deployVolume `json:"volumes"`
}

// RecreateResult is the result of lab.recreate_nodes: the volumes made again and the state of
// every node of the lab.
type RecreateResult struct {
	Volumes []DeployedVolume `json:"volumes"`
	Nodes   []NodeState      `json:"nodes"`
}

// recreateNodes runs lab.recreate_nodes. Steps: destroy the containers of the nodes (netns
// included, lab folder and management network kept), remove and create their volumes empty,
// ask containerlab what a deploy over the lab would change and refuse unless that is the
// creation of these nodes only (a stopped node would be started, a drifted one recreated),
// then let containerlab create them with their post-deploy commands. When the nodes are all the
// nodes of the lab (or no container is left), containerlab no longer sees a deployed lab: a
// normal deployment creates them. A failed creation is tried again as a full deployment.
//
// The nodes must have no data link: the links of a recreated node are not drawn again (the
// members of a stack have none). A node that fails after its container was destroyed is left
// missing: the job says so and the lab shows it as such until the nodes are created again.
func (l *Labs) recreateNodes(ctx context.Context, job api.Job, out Output) (any, error) {
	var p recreatePayload
	if err := decode(job, &p, &p.Name); err != nil {
		return nil, err
	}
	if len(p.Nodes) == 0 {
		return nil, fmt.Errorf("%w: no node to recreate", ErrInvalidPayload)
	}
	for _, v := range p.Volumes {
		if !volumeName.MatchString(v.DockerName) {
			return nil, fmt.Errorf("%w: volume name %q is not valid", ErrInvalidPayload, v.DockerName)
		}
	}
	unlock, err := l.lock(ctx, p.Name, out)
	if err != nil {
		return nil, err
	}
	defer unlock()
	t, err := l.readTopology(p.Name)
	if err != nil {
		return nil, err
	}
	nodes := slices.Clone(p.Nodes)
	slices.Sort(nodes)
	if len(slices.Compact(slices.Clone(nodes))) != len(nodes) {
		return nil, fmt.Errorf("%w: a node is listed twice", ErrInvalidPayload)
	}
	for _, n := range nodes {
		if !slices.Contains(t.nodeNames(), n) {
			return nil, fmt.Errorf("%w: %q is not a node of lab %s", ErrInvalidPayload, n, p.Name)
		}
		for _, link := range t.Topology.Links {
			if slices.ContainsFunc(link.Endpoints, func(e string) bool { return strings.HasPrefix(e, n+":") }) {
				return nil, fmt.Errorf("%w: node %s has a data link, recreate it with the whole lab", ErrInvalidPayload, n)
			}
		}
	}
	topo := l.topoPath(p.Name)
	start := time.Now()

	out.Progress(10, "destroying "+strings.Join(nodes, ", "))
	out.Log("destroying the containers of %s in lab %s (the other nodes keep running)", strings.Join(nodes, ", "), p.Name)
	if err := l.Clab.DestroyNodes(ctx, topo, nodes); err != nil {
		return nil, fmt.Errorf("containerlab could not destroy %s of %s: %w", strings.Join(nodes, ", "), p.Name, err)
	}

	out.Progress(40, "emptying the volumes")
	volumes := make([]deployVolume, 0, len(p.Volumes))
	for _, v := range p.Volumes {
		volumes = append(volumes, deployVolume{ID: v.ID, DockerName: v.DockerName, Recreate: true})
	}
	made, err := l.ensureVolumes(ctx, deployPayload{LabID: p.LabID, Volumes: volumes}, out)
	if err != nil {
		return nil, err
	}

	// Nothing else to protect (the nodes are all the nodes of the lab, or no container of the lab
	// is left): containerlab no longer sees a deployed lab, so a plan means nothing and a normal
	// deployment is what creates the nodes.
	remaining, err := l.labContainers(ctx, p.Name)
	if err != nil {
		return nil, err
	}
	all := slices.Equal(sortedCopy(t.nodeNames()), nodes)
	if all || len(remaining) == 0 {
		why := "no other node of the lab is left"
		if all {
			why = "these are all the nodes of the lab"
		}
		out.Progress(60, "deploying the lab")
		out.Log("%s: a full deployment creates %s (nothing else to protect)", why, strings.Join(nodes, ", "))
		if err := l.Clab.Deploy(ctx, topo); err != nil {
			return nil, fmt.Errorf("%s destroyed, containerlab could not deploy the lab again: %w", strings.Join(nodes, ", "), err)
		}
	} else {
		out.Progress(60, "checking what containerlab would change")
		plan, err := l.Clab.PlanApply(ctx, topo)
		if err != nil {
			return nil, fmt.Errorf("%s destroyed, containerlab could not plan their creation: %w", strings.Join(nodes, ", "), err)
		}
		if !slices.Equal(sortedCopy(plan.Added), nodes) || !plan.OnlyAdds() {
			return nil, fmt.Errorf("%s destroyed, but creating them would not change only them (%s): nothing was created, redeploy the lab (Apply now)",
				strings.Join(nodes, ", "), describePlan(plan, nodes))
		}
		out.Progress(70, "creating "+strings.Join(nodes, ", "))
		out.Log("creating %s", strings.Join(nodes, ", "))
		if err := l.Clab.Apply(ctx, topo); err != nil {
			// Last resort: the nodes are destroyed, so leave the lab whole if a deployment can.
			out.Log("creating %s failed (%v): trying a full deployment of the lab as a last resort", strings.Join(nodes, ", "), err)
			if derr := l.Clab.Deploy(ctx, topo); derr != nil {
				return nil, fmt.Errorf("containerlab could not create %s of %s: %w; the full deployment tried next failed too: %v",
					strings.Join(nodes, ", "), p.Name, err, derr)
			}
			out.Log("the full deployment of lab %s worked", p.Name)
		}
	}
	states, err := l.nodeStates(ctx, p.Name, t)
	if err != nil {
		return nil, err
	}
	out.Log("%s of lab %s recreated in %s", strings.Join(nodes, ", "), p.Name, time.Since(start).Round(100*time.Millisecond))
	logStates(out, states)
	out.Progress(100, "recreated")
	return RecreateResult{Volumes: made, Nodes: states}, nil
}

func sortedCopy(s []string) []string {
	c := slices.Clone(s)
	slices.Sort(c)
	return c
}

// describePlan says what a plan changes, for an error message: the nodes it would create when
// they are not the ones asked (wanted), then the other changes. It never says less than the plan.
func describePlan(p clab.Plan, wanted []string) string {
	var parts []string
	if !slices.Equal(sortedCopy(p.Added), wanted) {
		created := "no node"
		if len(p.Added) > 0 {
			created = strings.Join(sortedCopy(p.Added), ", ")
		}
		parts = append(parts, "it would create "+created+" instead of "+strings.Join(wanted, ", "))
	}
	for _, group := range []struct {
		verb  string
		nodes []string
	}{
		{"delete", p.Deleted}, {"recreate", p.Recreated}, {"start", p.Started}, {"restart", p.Restarted},
	} {
		if len(group.nodes) > 0 {
			parts = append(parts, group.verb+" "+strings.Join(group.nodes, ", "))
		}
	}
	if len(parts) == 0 {
		return "the plan is the creation of the nodes asked"
	}
	return strings.Join(parts, "; ")
}
