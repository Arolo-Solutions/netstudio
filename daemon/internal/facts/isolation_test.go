package facts

import (
	"context"
	"encoding/json"
	"errors"
	"testing"

	"netstudio/daemon/internal/docker"
)

// probe answers the queued results in order, then the last one.
type probe struct {
	answers []struct{ unavailable, err error }
	calls   int
}

func (p *probe) run(context.Context) (error, error) {
	a := p.answers[min(p.calls, len(p.answers)-1)]
	p.calls++
	return a.unavailable, a.err
}

func TestIsolationRetriesUntilKnown(t *testing.T) {
	why := errors.New("lab isolation cannot be enforced: no DROP rule")
	p := &probe{answers: []struct{ unavailable, err error }{
		{nil, errors.New("Docker does not answer")},
		{why, nil},
		{nil, nil},
	}}
	i := &Isolation{Probe: p.run}
	if known, _ := i.Result(context.Background()); known {
		t.Fatal("known while Docker does not answer")
	}
	for range 2 {
		known, unavailable := i.Result(context.Background())
		if !known || unavailable != why {
			t.Fatalf("known %v, unavailable %v", known, unavailable)
		}
	}
	if p.calls != 2 {
		t.Errorf("probe ran %d times, want 2 (kept once known)", p.calls)
	}
}

func TestCollectorReportIsolation(t *testing.T) {
	sys := &Fake{Facts: SystemFacts{CPUCount: 4}}
	why := errors.New("lab isolation cannot be enforced: no DROP rule")
	for _, tc := range []struct {
		name   string
		docker *docker.Fake
		answer struct{ unavailable, err error }
		want   string
	}{
		{"works", &docker.Fake{DockerVersion: "29.0.2"}, struct{ unavailable, err error }{},
			`"docker_ok":true,"isolation_ok":true,"destroy_checks_lab_id":true}`},
		{"cannot work", &docker.Fake{DockerVersion: "29.0.2"}, struct{ unavailable, err error }{why, nil},
			`"docker_ok":true,"isolation_ok":false,"isolation_error":"lab isolation cannot be enforced: no DROP rule","destroy_checks_lab_id":true}`},
		{"not checked yet", &docker.Fake{DockerVersion: "29.0.2"}, struct{ unavailable, err error }{nil, errors.New("timeout")},
			`"docker_ok":true,"destroy_checks_lab_id":true}`},
		{"Docker down", &docker.Fake{Err: errors.New("no socket")}, struct{ unavailable, err error }{why, nil},
			`"docker_ok":false,"docker_error":"no socket","destroy_checks_lab_id":true}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := &probe{answers: []struct{ unavailable, err error }{tc.answer}}
			c := &Collector{Docker: tc.docker, System: sys, DaemonVersion: "0.1.0",
				Isolation: &Isolation{Probe: p.run}}
			data, _ := json.Marshal(c.Report(context.Background()).Facts)
			want := `{"cpu_count":4,` + tc.want
			if string(data) != want {
				t.Errorf("facts\n  %s\nwant\n  %s", data, want)
			}
			if tc.name == "Docker down" && p.calls != 0 {
				t.Error("probe ran while Docker does not answer")
			}
		})
	}
}
