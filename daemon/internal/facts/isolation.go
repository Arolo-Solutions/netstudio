package facts

import (
	"context"
	"log/slog"
	"sync"
)

// Isolation is the result of the start-up check that lab isolation can work on the host.
// The check runs at the first report (enrollment or the first
// heartbeat) and again at each report until it gives an answer (Docker not answering at
// start-up); then the answer is kept until the daemon restarts.
type Isolation struct {
	// Probe runs the check (jobs.Labs.ProbeIsolation): unavailable is why isolation cannot
	// work, err that the check could not run.
	Probe func(ctx context.Context) (unavailable, err error)
	// Log gets one line with the answer; nil logs nothing.
	Log *slog.Logger

	mu    sync.Mutex
	known bool
	why   error
}

// Result returns whether the answer is known and, when isolation cannot work, why.
func (i *Isolation) Result(ctx context.Context) (known bool, unavailable error) {
	i.mu.Lock()
	defer i.mu.Unlock()
	if i.known {
		return true, i.why
	}
	why, err := i.Probe(ctx)
	if err != nil {
		if i.Log != nil {
			i.Log.Warn("lab isolation not checked yet, retried at the next heartbeat", "error", err)
		}
		return false, nil
	}
	i.known, i.why = true, why
	if i.Log != nil {
		if why != nil {
			i.Log.Error("lab isolation cannot work on this host: NetStudio shows the host in error "+
				"and refuses deploys; fix Docker, then restart the daemon", "error", why)
		} else {
			i.Log.Info("lab isolation checked")
		}
	}
	return true, why
}
