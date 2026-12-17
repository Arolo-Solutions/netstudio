package main

import (
	"strings"
	"testing"

	"netstudio/daemon/internal/licenses"
)

// The committed file is the one of the modules linked now: a new or updated dependency fails
// here until `make licenses` is run.
func TestLicensesUpToDate(t *testing.T) {
	want, err := generate("../..")
	if err != nil {
		t.Fatal(err)
	}
	if licenses.Text != want {
		t.Error("internal/licenses/THIRD_PARTY_LICENSES.txt is out of date: run `make licenses`")
	}
}

// The NeXt UI page of containerlab (EPL-1.0, Cisco Sans fonts) is not linked into the daemon.
func TestNoNextUI(t *testing.T) {
	packages, err := list("../..", "amd64")
	if err != nil {
		t.Fatal(err)
	}
	seen := false
	for _, p := range packages {
		if p.Module == nil || p.Module.Path != "github.com/srl-labs/containerlab" {
			continue
		}
		seen = true
		for _, file := range p.EmbedFiles {
			if strings.Contains(file, "nextui") {
				t.Errorf("%s is embedded: use a containerlab newer than 0.83.0", file)
			}
		}
	}
	if !seen {
		t.Error("no containerlab package in the daemon")
	}
}
