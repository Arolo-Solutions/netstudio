package jobs

import (
	"context"

	"netstudio/daemon/internal/api"
)

// HostFacts is the job type that reports the host facts on demand ("Refresh").
const HostFacts = "host.facts"

// Reporter builds the host report (facts.Collector implements it).
type Reporter interface {
	Report(ctx context.Context) api.Report
}

// HostFactsHandler returns the handler of host.facts: the versions and facts, as with the
// heartbeat. Docker not answering is part of the facts, not a job failure.
func HostFactsHandler(reporter Reporter) Handler {
	return func(ctx context.Context, job api.Job, out Output) (any, error) {
		out.Progress(0, "reading facts")
		out.Log("reading facts")
		report := reporter.Report(ctx)
		if report.Facts != nil && report.Facts.DockerOK != nil && *report.Facts.DockerOK {
			out.Log("docker %s answers", report.DockerVersion)
		} else if report.Facts != nil {
			out.Log("docker does not answer: %s", report.Facts.DockerError)
		}
		out.Progress(100, "facts read")
		return report, nil
	}
}
