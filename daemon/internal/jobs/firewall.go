package jobs

import (
	"context"
	"errors"
	"fmt"
	"os/exec"
	"strings"
)

// Firewall reads the iptables rules of a chain of the filter table, as `iptables -S <chain>`
// prints them (for the isolation check), and adds or removes the one rule the daemon writes:
// the forwarding of an external management network (ruleExternal).
type Firewall interface {
	Rules(ctx context.Context, chain string) ([]string, error)
	// Ensure inserts rule at the top of chain unless it is there; true when it added it.
	Ensure(ctx context.Context, chain string, rule []string) (bool, error)
	// Delete removes rule from chain when it is there; true when it removed it.
	Delete(ctx context.Context, chain string, rule []string) (bool, error)
}

// commentExternal marks the DOCKER-USER rule the daemon writes for an external network.
const commentExternal = "set by netstudio"

// ruleExternal accepts the traffic between the ports of the bridge of an external management
// network: its containers, the host and the host interface bridged to the outside,
// as containerlab's own rules do for its networks. Narrower than containerlab's (-i br or
// -o br alone): traffic routed from that bridge to a NetStudio lab bridge still meets
// Docker's DROP rule of that lab: the isolation stays.
func ruleExternal(bridge string) []string {
	return []string{"-i", bridge, "-o", bridge, "-m", "comment", "--comment", commentExternal, "-j", "ACCEPT"}
}

// IPTables runs the iptables command of the host.
type IPTables struct{}

// Rules runs `iptables -S <chain>`. A chain that does not exist gives no rule.
func (IPTables) Rules(ctx context.Context, chain string) ([]string, error) {
	out, err := exec.CommandContext(ctx, "iptables", "-S", chain).CombinedOutput()
	text := strings.TrimSpace(string(out))
	if err != nil {
		if strings.Contains(text, "No chain/target/match") {
			return nil, nil
		}
		return nil, fmt.Errorf("iptables -S %s: %v: %s", chain, err, text)
	}
	var rules []string
	for _, line := range strings.Split(text, "\n") {
		if line = strings.TrimSpace(line); line != "" {
			rules = append(rules, line)
		}
	}
	return rules, nil
}

// exists runs `iptables -C chain rule`: true when the rule is in the chain.
func (IPTables) exists(ctx context.Context, chain string, rule []string) (bool, error) {
	out, err := exec.CommandContext(ctx, "iptables", append([]string{"-C", chain}, rule...)...).CombinedOutput()
	if err == nil {
		return true, nil
	}
	var exit *exec.ExitError
	if errors.As(err, &exit) && exit.ExitCode() == 1 {
		return false, nil
	}
	return false, fmt.Errorf("iptables -C %s: %v: %s", chain, err, strings.TrimSpace(string(out)))
}

// Ensure inserts rule at the top of chain (`iptables -I`) unless `iptables -C` finds it.
func (t IPTables) Ensure(ctx context.Context, chain string, rule []string) (bool, error) {
	if ok, err := t.exists(ctx, chain, rule); err != nil || ok {
		return false, err
	}
	out, err := exec.CommandContext(ctx, "iptables", append([]string{"-I", chain}, rule...)...).CombinedOutput()
	if err != nil {
		return false, fmt.Errorf("iptables -I %s: %v: %s", chain, err, strings.TrimSpace(string(out)))
	}
	return true, nil
}

// Delete removes rule from chain (`iptables -D`) when `iptables -C` finds it.
func (t IPTables) Delete(ctx context.Context, chain string, rule []string) (bool, error) {
	if ok, err := t.exists(ctx, chain, rule); err != nil || !ok {
		return false, err
	}
	out, err := exec.CommandContext(ctx, "iptables", append([]string{"-D", chain}, rule...)...).CombinedOutput()
	if err != nil {
		return false, fmt.Errorf("iptables -D %s: %v: %s", chain, err, strings.TrimSpace(string(out)))
	}
	return true, nil
}

// checkIsolation checks what keeps a lab apart from the other labs: the
// DOCKER chain drops traffic forwarded to the bridge from any other interface, and no
// DOCKER-USER rule accepts traffic naming the bridge.
func checkIsolation(ctx context.Context, fw Firewall, bridge string) error {
	rules, err := fw.Rules(ctx, "DOCKER")
	if err != nil {
		return fmt.Errorf("%w: %v", ErrIsolation, err)
	}
	drop := fmt.Sprintf("-A DOCKER ! -i %s -o %s -j DROP", bridge, bridge)
	found := false
	for _, r := range rules {
		if strings.TrimSpace(r) == drop {
			found = true
			break
		}
	}
	if !found {
		return fmt.Errorf("%w: the DOCKER chain has no %q rule: Docker 28 or later "+
			"with its iptables firewall backend is required (iptables: false and the nftables backend "+
			"are not supported)", ErrIsolation, drop)
	}
	user, err := fw.Rules(ctx, "DOCKER-USER")
	if err != nil {
		return fmt.Errorf("%w: %v", ErrIsolation, err)
	}
	for _, r := range user {
		fields := strings.Fields(r)
		names, accepts := false, false
		for i, f := range fields {
			if f == bridge {
				names = true
			}
			if f == "-j" && i+1 < len(fields) && fields[i+1] == "ACCEPT" {
				accepts = true
			}
		}
		if names && accepts {
			return fmt.Errorf("%w: DOCKER-USER accepts traffic of the lab bridge (%s): remove that rule "+
				"(a lab deployed by hand with containerlab adds such rules)", ErrIsolation, r)
		}
	}
	return nil
}

// bridgeName is the Linux bridge Docker creates for a network: br-<first 12 characters of the id>.
func bridgeName(networkID string) string {
	if len(networkID) > 12 {
		networkID = networkID[:12]
	}
	return "br-" + networkID
}
