package version

import (
	"os"
	"regexp"
	"testing"
)

// TestClabMatchesGoMod keeps Clab in step with the containerlab library pinned in go.mod.
func TestClabMatchesGoMod(t *testing.T) {
	data, err := os.ReadFile("../../go.mod")
	if err != nil {
		t.Fatal(err)
	}
	m := regexp.MustCompile(`(?m)^\s*github\.com/srl-labs/containerlab v(\S+)`).FindSubmatch(data)
	if m == nil {
		t.Fatal("go.mod does not require github.com/srl-labs/containerlab")
	}
	pinned := regexp.MustCompile(`-[0-9a-f]{12}$`).ReplaceAllString(string(m[1]), "")
	if pinned != Clab {
		t.Errorf("go.mod pins containerlab %s, version.Clab is %s", pinned, Clab)
	}
	// MAX_VERSION of apps/daemonapi/payloads.py.
	if len(Clab) > 32 {
		t.Errorf("version.Clab has %d characters, NetStudio keeps 32", len(Clab))
	}
}
