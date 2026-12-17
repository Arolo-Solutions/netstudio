package jobs

import (
	"context"
	"fmt"
	"strconv"
	"strings"

	"netstudio/daemon/internal/ports"
)

// hostPort is a host port the topology publishes for a node (`ports:`).
type hostPort struct {
	node     string
	port     int
	protocol string
}

func (h hostPort) key() string { return ports.Key(h.port, h.protocol) }

// hostPorts reads the `ports:` of every node, as NetStudio writes them:
// `<host port>:<node port>[/tcp|udp]`, optionally with a host address first
// (`0.0.0.0:<host>:<node>`). Anything else (port ranges, a random host port) is refused, as is
// one host port published twice, which Docker would refuse in the middle of the deploy.
func (t topology) hostPorts() ([]hostPort, error) {
	var out []hostPort
	seen := map[string]string{}
	for _, node := range t.nodeNames() {
		for _, entry := range t.Topology.Nodes[node].Ports {
			spec, protocol, found := strings.Cut(entry, "/")
			if !found {
				protocol = ports.TCP
			}
			parts := strings.Split(spec, ":")
			var port uint64
			var err error
			if len(parts) == 2 || len(parts) == 3 {
				port, err = strconv.ParseUint(parts[len(parts)-2], 10, 16)
			}
			if len(parts) < 2 || len(parts) > 3 || err != nil || port == 0 ||
				(protocol != ports.TCP && protocol != ports.UDP) {
				return nil, fmt.Errorf("%w: node %s: port %q is not <host port>:<node port>/<tcp|udp>",
					ErrInvalidPayload, node, entry)
			}
			h := hostPort{node: node, port: int(port), protocol: protocol}
			if other, ok := seen[h.key()]; ok {
				return nil, fmt.Errorf("%w: host port %s is published by nodes %s and %s",
					ErrInvalidPayload, h.key(), other, node)
			}
			seen[h.key()] = node
			out = append(out, h)
		}
	}
	return out, nil
}

// checkPorts fails with ErrPortInUse when a host port of the topology is held by a process
// or by a container of another lab: containerlab does not check, and Docker would
// refuse the node about 25 s into the deploy. Ports held by the lab's own containers are
// released by the teardown of the earlier deployment. When the ports cannot be read the
// deploy goes on: Docker's refusal is still mapped to ErrPortInUse.
func (l *Labs) checkPorts(ctx context.Context, lab string, wanted []hostPort, out Output) error {
	if l.Ports == nil || len(wanted) == 0 {
		return nil
	}
	bound, err := l.Ports.Bound(ctx)
	if err != nil {
		out.Log("host ports not checked before the deploy: %v", err)
		return nil
	}
	held := make(map[string]ports.Bound, len(bound))
	for _, b := range bound {
		held[b.Key()] = b
	}
	var taken []string
	for _, w := range wanted {
		if b, ok := held[w.key()]; ok && (b.Container == "" || b.Lab != lab) {
			taken = append(taken, fmt.Sprintf("%s (node %s) is held by %s", w.key(), w.node, b.Holder))
		}
	}
	if len(taken) > 0 {
		return fmt.Errorf("%w: %s; free the port or change the forward rule", ErrPortInUse, strings.Join(taken, ", "))
	}
	out.Log("host ports free: %s", portList(wanted))
	return nil
}

func portList(list []hostPort) string {
	keys := make([]string, len(list))
	for i, h := range list {
		keys[i] = h.key()
	}
	return strings.Join(keys, " ")
}
