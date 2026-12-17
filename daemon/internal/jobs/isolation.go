package jobs

import (
	"context"
	"errors"
	"fmt"
	"time"

	"netstudio/daemon/internal/docker"
)

// IsolationNetwork is the bridge the start-up isolation check creates and removes at once.
// It carries no netstudio.lab label: the inventory ignores it.
const IsolationNetwork = "netstudio-isolation-check"

// labelProbe marks the check bridge, so a leftover one is recognisable on the host.
const labelProbe = "netstudio.probe"

// ProbeIsolation checks, on a short-lived bridge created like a lab bridge, that Docker
// writes the rules that keep the labs apart. It returns:
//
//   - unavailable, an error wrapping ErrIsolation, when lab isolation cannot work on this
//     host (no DROP rule, a DOCKER-USER ACCEPT rule, no iptables): every deploy would fail;
//   - err when the check could not run (Docker does not answer): nothing is known yet.
//
// Both nil: isolation works.
func (l *Labs) ProbeIsolation(ctx context.Context) (unavailable, err error) {
	// A bridge left by a daemon that died during the check.
	if err := l.Docker.NetworkRemove(ctx, IsolationNetwork); err != nil && !errors.Is(err, docker.ErrNotFound) {
		return nil, fmt.Errorf("remove the %s network left by a previous check: %w", IsolationNetwork, err)
	}
	id, err := l.Docker.NetworkCreate(ctx, docker.NetworkSpec{
		Name:    IsolationNetwork,
		Options: map[string]string{optionMTU: "1500"},
		Labels:  map[string]string{labelProbe: "isolation"},
	})
	if err != nil {
		return nil, fmt.Errorf("create the %s network: %w", IsolationNetwork, err)
	}
	defer func() {
		// Removed even when ctx ends (the daemon stopping during the check).
		rctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		defer cancel()
		if rerr := l.Docker.NetworkRemove(rctx, IsolationNetwork); rerr != nil && err == nil && unavailable == nil {
			err = fmt.Errorf("remove the %s network: %w", IsolationNetwork, rerr)
		}
	}()
	if err := checkIsolation(ctx, l.Firewall, bridgeName(id)); err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return err, nil
	}
	return nil, nil
}
