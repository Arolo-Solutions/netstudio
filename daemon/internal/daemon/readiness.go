package daemon

import (
	"context"
	"errors"
	"net/http"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/inventory"
	"netstudio/daemon/internal/jobs"
)

// readinessLoop sends the health and SSH probe of the lab containers every Readiness interval
// (30 s) while a node of the host is booting or does not answer SSH yet;
// the inventory decides it first, then each report. Once every node is ready (or was
// waited for readiness.Window), the loop waits for an inventory that finds one not ready. A
// NetStudio that does not know the call (older server, 404) is told once in the log, and the
// fast cadence stops until the next inventory.
func (a *Daemon) readinessLoop(ctx context.Context, client *api.Client, _ *jobs.Dispatcher, revoke func(error)) {
	if a.collector == nil || a.collector.Labs == nil {
		return
	}
	ticker := time.NewTicker(a.Readiness)
	defer ticker.Stop()
	warnedOld := false
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
		if !a.pending.Load() {
			continue
		}
		report, err := a.collector.Readiness(ctx)
		if err != nil {
			if ctx.Err() == nil {
				a.Log.Debug("readiness not sent", "error", err)
			}
			continue
		}
		a.pending.Store(a.tracker.Pending(inventory.ReadinessNodes(report.Containers)))
		err = client.SendReadiness(ctx, report)
		var apiErr *api.Error
		switch {
		case api.IsUnauthorized(err):
			revoke(err)
			return
		case errors.As(err, &apiErr) && apiErr.Status == http.StatusNotFound:
			if !warnedOld {
				a.Log.Info("NetStudio does not take readiness reports yet (server older than the daemon)")
				warnedOld = true
			}
			a.pending.Store(false)
		case err != nil && ctx.Err() == nil:
			a.Log.Debug("readiness not sent", "error", err)
		case err == nil:
			a.Log.Debug("readiness sent", "containers", len(report.Containers), "pending", a.pending.Load())
		}
	}
}
