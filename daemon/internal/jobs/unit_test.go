package jobs

import (
	"bufio"
	"os"
	"strings"
	"testing"
	"time"
)

// TestUnitStopTimeoutCoversTheDeployCleanup: a failed deploy is destroyed even when the
// daemon is stopping (systemctl restart during a deploy), then its log and result are sent.
// systemd kills the daemon at TimeoutStopSec: below that sum, the kill lands in the middle of
// the cleanup and leaves half a lab on the host with no result.
func TestUnitStopTimeoutCoversTheDeployCleanup(t *testing.T) {
	f, err := os.Open("../../install/netstudio-daemon.service")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	var stop time.Duration
	scanner := bufio.NewScanner(f)
	for scanner.Scan() {
		if value, ok := strings.CutPrefix(strings.TrimSpace(scanner.Text()), "TimeoutStopSec="); ok {
			if stop, err = time.ParseDuration(value + "s"); err != nil {
				t.Fatalf("TimeoutStopSec=%s: give it in seconds: %v", value, err)
			}
		}
	}
	// The log flush and the result call are bounded by resultTimeout each.
	if need := DeployCleanupTimeout + 2*resultTimeout; stop <= need {
		t.Errorf("TimeoutStopSec is %s, the stop of a daemon in a deploy cleanup may take %s", stop, need)
	}
}
