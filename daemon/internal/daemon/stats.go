package daemon

import (
	"context"
	"errors"
	"net/http"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/jobs"
	"netstudio/daemon/internal/stats"
)

// DefaultStats is how often the resource use of the lab containers is sent.
const DefaultStats = time.Minute

// statsLoop sends the CPU and memory of the lab containers every interval (POST /stats). A
// NetStudio that does not know the call (older server, 404) is told once in the log; the
// loop keeps trying, so an update of the server is picked up without restarting the daemon.
func (a *Daemon) statsLoop(ctx context.Context, client *api.Client, _ *jobs.Dispatcher, revoke func(error)) {
	source, ok := a.Docker.(stats.Source)
	if !ok {
		return
	}
	interval := a.Stats
	if interval <= 0 {
		interval = DefaultStats
	}
	collector := &stats.Collector{Docker: source}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	warnedOld := false
	for {
		report, err := collector.Collect(ctx)
		switch {
		case err != nil && ctx.Err() == nil:
			a.Log.Debug("resource use not sent", "error", err)
		case err == nil:
			err = client.SendStats(ctx, report)
			var apiErr *api.Error
			switch {
			case api.IsUnauthorized(err):
				revoke(err)
				return
			case errors.As(err, &apiErr) && apiErr.Status == http.StatusNotFound:
				if !warnedOld {
					a.Log.Info("NetStudio does not take resource reports yet (server older than the daemon)")
					warnedOld = true
				}
			case err != nil && ctx.Err() == nil:
				a.Log.Debug("resource use not sent", "error", err)
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
