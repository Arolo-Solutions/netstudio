package jobs

import (
	"context"
	"errors"
	"slices"
	"strings"
	"testing"

	"netstudio/daemon/internal/docker"
)

func TestProbeIsolation(t *testing.T) {
	h := newLabHost(t)
	unavailable, err := h.labs.ProbeIsolation(context.Background())
	if unavailable != nil || err != nil {
		t.Fatalf("unavailable %v, err %v", unavailable, err)
	}
	if len(h.docker.networks) != 0 {
		t.Errorf("check network left: %v", h.docker.networks)
	}
	want := []string{"network remove " + IsolationNetwork, "network create " + IsolationNetwork, "network remove " + IsolationNetwork}
	if !slices.Equal(h.docker.calls, want) {
		t.Errorf("calls %v, want %v", h.docker.calls, want)
	}
}

func TestProbeIsolationRemovesALeftover(t *testing.T) {
	h := newLabHost(t)
	if _, err := h.docker.NetworkCreate(context.Background(), docker.NetworkSpec{Name: IsolationNetwork}); err != nil {
		t.Fatal(err)
	}
	if unavailable, err := h.labs.ProbeIsolation(context.Background()); unavailable != nil || err != nil {
		t.Fatalf("unavailable %v, err %v", unavailable, err)
	}
	if len(h.docker.networks) != 0 {
		t.Errorf("check network left: %v", h.docker.networks)
	}
}

func TestProbeIsolationUnavailable(t *testing.T) {
	for name, fw := range map[string]fakeFirewall{
		"no drop rule":        {noDrop: true},
		"DOCKER-USER accepts": {userRule: "-A DOCKER-USER -o %s -j ACCEPT"},
		"iptables missing":    {err: errors.New("exec: \"iptables\": executable file not found in $PATH")},
	} {
		t.Run(name, func(t *testing.T) {
			h := newLabHost(t)
			*h.fw = fw
			h.fw.docker = h.docker
			unavailable, err := h.labs.ProbeIsolation(context.Background())
			if err != nil {
				t.Fatal(err)
			}
			if !errors.Is(unavailable, ErrIsolation) {
				t.Fatalf("unavailable %v", unavailable)
			}
			if len(h.docker.networks) != 0 {
				t.Errorf("check network left: %v", h.docker.networks)
			}
		})
	}
}

func TestProbeIsolationDockerDown(t *testing.T) {
	down := errors.New("Docker does not answer on /var/run/docker.sock")
	for _, call := range []string{"network remove", "network create"} {
		t.Run(call, func(t *testing.T) {
			h := newLabHost(t)
			h.docker.errs[call] = down
			unavailable, err := h.labs.ProbeIsolation(context.Background())
			if unavailable != nil || !errors.Is(err, down) {
				t.Fatalf("unavailable %v, err %v", unavailable, err)
			}
			if !strings.Contains(err.Error(), IsolationNetwork) {
				t.Errorf("error %q does not name the network", err)
			}
		})
	}
}
